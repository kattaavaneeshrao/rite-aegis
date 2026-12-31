"""The Elasticsearch / OpenSearch store without a server: query, filter and mapping construction, response
parsing, and the store's request wiring (credentials, TLS, retries, error mapping) against a mocked transport."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import random
import ssl
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from aegis_kb.config import Settings
from aegis_kb.domain import DocType
from aegis_kb.errors import DependencyUnavailable, ProviderError
from aegis_kb.providers.registry import BuildContext
from aegis_kb.vectorstore import SearchFilter
from aegis_kb.vectorstore import search_engine as se
from aegis_kb.vectorstore import search_engine_dsl as dsl
from aegis_kb.vectorstore.base import INDEXED_EXTRA_KEYS, build_payload
from aegis_kb.vectorstore.memory import matches
from aegis_kb.vectorstore.search_engine import ElasticsearchStore, OpenSearchStore
from tests.factories import DIM, PRODUCT_A, PRODUCT_B, make_embedded

ES = dsl.ElasticDialect()
OS = dsl.OpenSearchDialect()


def flt(**kw: Any) -> SearchFilter:
    base: dict[str, Any] = {
        "product_ids": frozenset({PRODUCT_A}),
        "groups": frozenset({"ops"}),
        "max_sensitivity": 2,
    }
    base.update(kw)
    return SearchFilter(**base)


# ------------------------------------------------------------------------ names


def test_names_are_deterministic_and_safe() -> None:
    assert dsl.physical_name("kb_chunks", "BAAI/bge-m3", 2) == "kb_chunks__baai-bge-m3_v2"
    assert (
        dsl.physical_name("kb_chunks", "  Qwen3 Embedding 0.6B ", 1) == "kb_chunks__qwen3-embedding-0-6b_v1"
    )
    long = dsl.physical_name("kb", "m" * 400, 3)
    assert len(long) <= 200 and long == dsl.physical_name("kb", "m" * 400, 3)
    assert long != dsl.physical_name("kb", "m" * 399 + "x", 3)  # the hash keeps shortened names apart


def test_generation_names_always_stay_under_the_prefix() -> None:
    assert dsl.generation_index("kb", "kb__baai-bge-m3_v2") == "kb__baai-bge-m3_v2"  # a handle's own name
    assert dsl.generation_index("kb", "users") == "kb__users"  # never an index that is not ours
    again = dsl.generation_index("kb", dsl.generation_index("kb", "My Model; v2"))
    assert again == dsl.generation_index("kb", "My Model; v2") == "kb__my-model-v2"  # idempotent
    for hostile in ("*", "../x", "a,b", "a/b", "_all", "kb__*", "#x", "a:b"):
        name = dsl.generation_index("kb", hostile)
        assert name.startswith("kb__") and not set(name) & set("*/,#:\\ ") and name != "kb__"[:-2], hostile


@pytest.mark.parametrize(
    "bad", ["", "Kb", "-kb", "_kb", "kb chunks", "kb/chunks", "kb__x", "a" * 65, "kb*", "kb,x"]
)
def test_the_index_prefix_from_the_environment_is_validated(bad: str) -> None:
    with pytest.raises(ProviderError, match="AEGIS_KB_VECTOR_INDEX"):
        dsl.check_index_prefix(bad, "AEGIS_KB_VECTOR_INDEX")
    assert dsl.check_index_prefix("kb-chunks_2", "x") == "kb-chunks_2"


# ------------------------------------------------------------------------ filter translation


def test_the_security_conditions_are_always_present() -> None:
    clauses = dsl.filter_clauses(flt())
    assert {"terms": {"product_id": [str(PRODUCT_A)]}} in clauses
    assert {"terms": {"acl_groups": ["ops"]}} in clauses
    assert {"range": {"sensitivity": {"lte": 2}}} in clauses
    assert len(clauses) == 3  # and nothing else when nothing else is asked
    # however much is added, the three stay
    busy = dsl.filter_clauses(
        flt(
            doc_types=frozenset({"fix"}),
            component_ids=frozenset({"c"}),
            entity_ids=frozenset({"e"}),
            updated_after=datetime(2026, 1, 1, tzinfo=UTC),
            extra_equals=(("rule_id", "F1"),),
            extra_any=(("rule_id", "F2"), ("component", "x")),
        )
    )
    for needle in ("product_id", "acl_groups", "sensitivity"):
        assert any(needle in json.dumps(c) for c in busy)
    assert len(busy) == 3 + 6
    assert dsl.filter_query(flt()) == {"bool": {"filter": clauses}}


def test_filter_values_are_sorted_so_a_request_is_reproducible() -> None:
    f = flt(product_ids=frozenset({PRODUCT_B, PRODUCT_A}), groups=frozenset({"sre", "ops", "dba"}))
    first, second, _ = dsl.filter_clauses(f)
    assert first["terms"]["product_id"] == sorted([str(PRODUCT_A), str(PRODUCT_B)])
    assert second["terms"]["acl_groups"] == ["dba", "ops", "sre"]


def test_a_naive_updated_after_is_read_as_utc_like_the_stored_values() -> None:
    (rng,) = [
        c
        for c in dsl.filter_clauses(flt(updated_after=datetime(2026, 3, 1)))
        if "updated_at" in json.dumps(c)
    ]
    assert rng == {"range": {"updated_at": {"gte": "2026-03-01T00:00:00+00:00"}}}


def _values(doc: dict[str, Any], field: str) -> list[Any]:
    node: Any = doc
    for part in field.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, list) else ([] if node is None else [node])


def _matches_clause(clause: dict[str, Any], doc: dict[str, Any]) -> bool:
    """A tiny interpreter for the clause shapes the translator emits: enough to compare it with ``matches``."""
    ((kind, body),) = clause.items()
    if kind == "terms":
        ((field, wanted),) = body.items()
        return any(v in wanted for v in _values(doc, field))
    if kind == "term":
        ((field, wanted),) = body.items()
        return wanted in _values(doc, field)
    if kind == "range":
        ((field, cond),) = body.items()
        for v in _values(doc, field):
            value = datetime.fromisoformat(v) if field == "updated_at" else v
            ok = True
            for op, bound in cond.items():
                bound = datetime.fromisoformat(bound) if field == "updated_at" else bound
                ok = ok and (value <= bound if op == "lte" else value >= bound)
            if ok:
                return True
        return False
    assert kind == "bool", kind
    filters = body.get("filter", [])
    should = body.get("should", [])
    if not all(_matches_clause(c, doc) for c in filters):
        return False
    return not should or sum(_matches_clause(c, doc) for c in should) >= body["minimum_should_match"]


def test_the_translation_selects_exactly_what_the_memory_oracle_selects() -> None:
    """A random corpus and many random filters: the clauses, applied to the indexed documents, must pick the same
    chunks as ``matches`` (the executable definition of a SearchFilter)."""
    rng = random.Random(5)
    groups = ["ops", "sre", "finance", "dba"]
    components = ["loader", "extractor", "target"]
    entities = ["T1", "T2", "T3"]
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    chunks = []
    for i in range(80):
        extra: dict[str, Any] = {}
        for key in ("rule_id", "component", "resolution_type"):
            if rng.random() < 0.5:
                extra[key] = rng.choice(["a", "b", "c"]) if rng.random() < 0.85 else rng.randint(1, 3)
        chunks.append(
            make_embedded(
                f"chunk {i}",
                product=rng.choice([PRODUCT_A, PRODUCT_B]),
                ref=f"c{i}",
                groups=rng.sample(groups, rng.randint(0, 3)),
                sensitivity=rng.randint(1, 4),
                doc_type=rng.choice(list(DocType)),
                components=rng.sample(components, rng.randint(0, 2)),
                entities=rng.sample(entities, rng.randint(0, 2)),
                extra=extra,
                updated_at=t0 + timedelta(days=rng.randint(0, 300)),
            )
        )
    docs = [(dsl.document(c), build_payload(c)) for c in chunks]
    picked = 0
    for _ in range(300):
        kw: dict[str, Any] = {
            "product_ids": frozenset(rng.sample([PRODUCT_A, PRODUCT_B], rng.randint(1, 2))),
            "groups": frozenset(rng.sample(groups, rng.randint(1, 2))),
            "max_sensitivity": rng.randint(1, 4),
        }
        if rng.random() < 0.4:
            kw["doc_types"] = frozenset(rng.sample([d.value for d in DocType], rng.randint(1, 2)))
        if rng.random() < 0.4:
            kw["component_ids"] = frozenset(rng.sample(components, rng.randint(1, 2)))
        if rng.random() < 0.4:
            kw["entity_ids"] = frozenset(rng.sample(entities, rng.randint(1, 2)))
        if rng.random() < 0.4:
            kw["updated_after"] = t0 + timedelta(days=rng.randint(0, 300))
        if rng.random() < 0.4:
            kw["extra_equals"] = tuple(
                (k, rng.choice(["a", "b", "1"]))
                for k in rng.sample(["rule_id", "component"], rng.randint(1, 2))
            )
        if rng.random() < 0.4:
            kw["extra_any"] = (
                ("rule_id", rng.choice(["a", "b"])),
                ("resolution_type", rng.choice(["b", "c"])),
            )
        f = SearchFilter(**kw)
        clauses = dsl.filter_clauses(f)
        for doc, payload in docs:
            got = all(_matches_clause(c, doc) for c in clauses)
            assert got == matches(payload, f), (kw, payload["external_ref"])
            picked += got
    assert picked > 200  # the corpus and the filters are not vacuous


# ------------------------------------------------------------------------ documents


def test_a_document_carries_the_filter_fields_both_vectors_and_the_full_payload() -> None:
    ec = make_embedded(
        "alpha text",
        ref="r1",
        components=["c1"],
        entities=["E1"],
        groups=["ops", "sre"],
        extra={"rule_id": "F01", "component": 7, "entity_id": ["a"], "files_changed": ["a.py"]},
    )
    doc = dsl.document(ec)
    assert doc["payload"] == build_payload(ec)  # a hit's payload is identical to the other stores'
    assert doc["extra"] == {"rule_id": "F01"}  # only string values of indexed keys can equal a filter value
    assert doc["acl_groups"] == ["ops", "sre"] and doc["sensitivity"] == 1
    assert doc["chunk_id"] == str(ec.chunk.chunk_id) and doc["doc_version"] == "v1"
    assert doc["dense"] == pytest.approx(ec.dense, abs=1e-8) and len(doc["dense"]) == DIM
    assert set(doc["sparse"]) == {f"t{i}" for i in ec.sparse_indices}
    assert all(w > 0 for w in doc["sparse"].values())
    json.dumps(doc)  # serialisable as it is


def test_sparse_features_keep_positive_weights_and_the_largest_of_a_repeated_term() -> None:
    assert dsl.sparse_features([1, 2, 1, 3], [0.5, 0.0, 2.0, -1.0]) == {"t1": 2.0}
    assert dsl.sparse_features([4_294_967_295], [1.0]) == {"t4294967295": 1.0}
    assert dsl.sparse_features([], []) == {}


def test_a_chunk_without_terms_has_no_sparse_field() -> None:
    ec = make_embedded("the of and", ref="stop")
    assert ec.sparse_indices == [] and "sparse" not in dsl.document(ec)


def test_bulk_body_is_ndjson_keyed_by_chunk_id() -> None:
    docs = [dsl.document(make_embedded(f"t{i}", ref=f"r{i}")) for i in range(2)]
    body = dsl.bulk_body(docs)
    lines = body.decode().split("\n")
    assert lines[-1] == "" and len(lines) == 5
    assert json.loads(lines[0]) == {"index": {"_id": docs[0]["chunk_id"]}}
    assert json.loads(lines[3])["chunk_id"] == docs[1]["chunk_id"]


def test_the_acl_update_is_parametrised_and_scoped_to_one_document() -> None:
    doc = uuid.uuid4()
    body = dsl.acl_update(PRODUCT_A, doc, ["finance"], 3)
    assert body["script"]["params"] == {"groups": ["finance"], "sensitivity": 3}
    assert "finance" not in body["script"]["source"] and "3" not in body["script"]["source"].replace(
        "ctx", ""
    )
    assert (
        "payload.acl_groups" in body["script"]["source"] and "payload.sensitivity" in body["script"]["source"]
    )
    assert body["query"] == dsl.document_query(PRODUCT_A, doc)


def test_delete_stale_query_excludes_the_kept_version_and_stays_inside_the_product() -> None:
    doc = uuid.uuid4()
    q = dsl.document_query(PRODUCT_A, doc, not_version="v2")
    assert {"term": {"product_id": str(PRODUCT_A)}} in q["bool"]["filter"]
    assert {"term": {"document_id": str(doc)}} in q["bool"]["filter"]
    assert q["bool"]["must_not"] == [{"term": {"doc_version": "v2"}}]
    assert "must_not" not in dsl.document_query(PRODUCT_A, doc)["bool"]


# ------------------------------------------------------------------------ mapping


@pytest.mark.parametrize("dialect", [ES, OS], ids=["elasticsearch", "opensearch"])
def test_the_mapping_is_strict_and_has_every_filter_field(dialect: dsl.Dialect) -> None:
    body = dsl.index_body(dialect, dim=1024, m=24, ef_construction=200, shards=None, replicas=None)
    json.dumps(body)
    mapping = body["mappings"]
    assert mapping["dynamic"] == "strict"
    props = mapping["properties"]
    for field in (
        "chunk_id",
        "product_id",
        "document_id",
        "source_id",
        "doc_type",
        "doc_version",
        "acl_groups",
        "component_ids",
        "entity_ids",
    ):
        assert props[field]["type"] == "keyword", field
    assert props["sensitivity"] == {"type": "integer"} and props["updated_at"] == {"type": "date_nanos"}
    assert set(props["extra"]["properties"]) == set(INDEXED_EXTRA_KEYS)
    assert all(p["type"] == "keyword" for p in props["extra"]["properties"].values())
    assert props["sparse"] == {"type": "rank_features"}
    assert props["payload"] == {"type": "object", "enabled": False}  # stored, never indexed
    assert "number_of_shards" not in body["settings"]["index"]  # the engine's default unless configured


def test_the_elasticsearch_vector_field() -> None:
    field = dsl.index_body(ES, dim=1024, m=24, ef_construction=200, shards=2, replicas=0)
    assert field["mappings"]["properties"]["dense"] == {
        "type": "dense_vector",
        "dims": 1024,
        "index": True,
        "similarity": "cosine",
        "index_options": {"type": "hnsw", "m": 24, "ef_construction": 200},
    }
    assert field["settings"] == {"index": {"number_of_shards": 2, "number_of_replicas": 0}}
    quantised = dsl.index_body(
        dsl.ElasticDialect({"index_type": "int8_hnsw"}),
        dim=8,
        m=16,
        ef_construction=64,
        shards=None,
        replicas=None,
    )
    assert quantised["mappings"]["properties"]["dense"]["index_options"]["type"] == "int8_hnsw"
    with pytest.raises(ProviderError, match="index_type"):
        dsl.ElasticDialect({"index_type": "flat"})


def test_the_opensearch_vector_field_uses_the_lucene_engine() -> None:
    body = dsl.index_body(OS, dim=1024, m=24, ef_construction=200, shards=1, replicas=2)
    assert body["mappings"]["properties"]["dense"] == {
        "type": "knn_vector",
        "dimension": 1024,
        "method": {
            "name": "hnsw",
            "engine": "lucene",  # the engine that runs a kNN filter inside the graph search
            "space_type": "cosinesimil",
            "parameters": {"m": 24, "ef_construction": 200},
        },
    }
    assert body["settings"] == {"index": {"knn": True, "number_of_shards": 1, "number_of_replicas": 2}}


def test_each_call_gets_its_own_settings_dict() -> None:
    first = dsl.index_body(OS, dim=8, m=16, ef_construction=64, shards=3, replicas=None)
    second = dsl.index_body(OS, dim=8, m=16, ef_construction=64, shards=None, replicas=None)
    assert "number_of_shards" not in second["settings"]["index"] and first["settings"]["index"]["knn"] is True


# ------------------------------------------------------------------------ queries


def test_the_dense_filter_is_inside_the_knn_clause() -> None:
    f = dsl.filter_query(flt())
    es = ES.dense_search([0.1, 0.2], f, 10, 100)
    assert es["knn"]["filter"] == f and es["knn"]["k"] == 10 and es["knn"]["num_candidates"] == 100
    assert es["size"] == 10 and es["_source"] == ["payload"] and "query" not in es  # no post-filter query
    os_ = OS.dense_search([0.1, 0.2], f, 10, 100)
    knn = os_["query"]["knn"]["dense"]
    assert knn["filter"] == f and knn["vector"] == [0.1, 0.2] and knn["k"] == 100 and os_["size"] == 10


def test_candidates_follow_ef_and_never_fall_below_the_limit() -> None:
    assert dsl.knn_sizes(10, 100) == (10, 100)
    assert dsl.knn_sizes(50, 10) == (50, 50)  # a limit above ef still returns the limit
    assert dsl.knn_sizes(0, 0) == (1, 1)
    assert dsl.knn_sizes(50_000, 0) == (10_000, 10_000)  # the engines' window
    assert ES.dense_search([1.0], {}, 50, 10)["knn"]["num_candidates"] == 50


def test_the_sparse_query_is_an_inner_product_under_the_same_filter() -> None:
    f = dsl.filter_query(flt())
    body = dsl.sparse_search([7, 9], [2.0, 0.5], f, 5)
    assert body is not None
    query = body["query"]["bool"]
    assert query["filter"] == [f] and query["minimum_should_match"] == 1  # no overlap, no hits
    assert query["should"] == [
        {"rank_feature": {"field": "sparse.t7", "linear": {}, "boost": 2.0}},
        {"rank_feature": {"field": "sparse.t9", "linear": {}, "boost": 0.5}},
    ]
    assert body["size"] == 5


def test_the_sparse_query_merges_repeats_and_drops_non_positive_weights() -> None:
    body = dsl.sparse_search([1, 1, 2, 3], [1.0, 1.5, 0.0, -2.0], {}, 5)
    assert body is not None
    assert [c["rank_feature"]["boost"] for c in body["query"]["bool"]["should"]] == [2.5]
    assert dsl.sparse_search([], [], {}, 5) is None and dsl.sparse_search([1], [0.0], {}, 5) is None


def test_a_long_query_keeps_its_heaviest_terms_under_the_clause_limit() -> None:
    indices = list(range(5000))
    weights = [float(1 + (i * 37) % 997) for i in indices]
    body = dsl.sparse_search(indices, weights, {}, 10)
    assert body is not None
    should = body["query"]["bool"]["should"]
    assert len(should) == dsl.MAX_SPARSE_TERMS == 1000
    kept = sorted(c["rank_feature"]["boost"] for c in should)
    assert kept == sorted(sorted(weights, reverse=True)[:1000])
    assert len(should) + len(dsl.filter_clauses(flt())) < 1024  # room for the filter


def test_find_is_filter_only_newest_first_with_a_stable_tiebreak() -> None:
    body = dsl.find_search(dsl.filter_query(flt()), 7)
    assert body["sort"] == [{"updated_at": "desc"}, {"chunk_id": "desc"}] and body["size"] == 7
    assert "knn" not in body and body["query"] == dsl.filter_query(flt())


def test_scan_pages_by_search_after_on_the_chunk_id() -> None:
    first = dsl.scan_search(256, None)
    assert "search_after" not in first and first["sort"] == [{"chunk_id": "asc"}]
    assert dsl.scan_search(256, "abc")["search_after"] == ["abc"]


# ------------------------------------------------------------------------ responses


def test_cosine_is_recovered_from_the_engines_score() -> None:
    assert dsl.cosine_from_score(1.0) == 1.0 and dsl.cosine_from_score(0.0) == -1.0
    assert dsl.cosine_from_score(0.5) == 0.0 and dsl.cosine_from_score(0.8) == pytest.approx(0.6)
    assert (
        dsl.cosine_from_score(1.0000001) == 1.0 and dsl.cosine_from_score(-0.1) == -1.0
    )  # float noise is clamped


def test_hits_are_parsed_with_payload_and_converted_score() -> None:
    cid = uuid.uuid4()
    body = {"hits": {"hits": [{"_id": str(cid), "_score": 0.75, "_source": {"payload": {"a": 1}}}]}}
    (hit,) = dsl.parse_hits(body, dsl.cosine_from_score)
    assert hit.chunk_id == cid and hit.payload == {"a": 1} and hit.score == pytest.approx(0.5)
    (raw,) = dsl.parse_hits(body)
    assert raw.score == 0.75
    assert dsl.parse_hits({}) == [] and dsl.parse_hits(None) == []
    sorted_hit = {
        "hits": {"hits": [{"_id": str(cid), "_score": None, "_source": {"payload": {}}, "sort": [1, "x"]}]}
    }
    assert dsl.parse_hits(sorted_hit)[0].score == 0.0 and dsl.last_sort_value(sorted_hit) == "1"


def test_bulk_failures_are_found_in_a_response_that_is_a_200() -> None:
    ok = {"errors": False, "items": [{"index": {"_id": "a", "status": 201}}]}
    assert dsl.bulk_failures(ok) == []
    bad = {
        "errors": True,
        "items": [
            {"index": {"_id": "a", "status": 201}},
            {
                "index": {
                    "_id": "b",
                    "status": 400,
                    "error": {"type": "mapper_parsing_exception", "reason": "boom"},
                }
            },
            {
                "index": {
                    "_id": "c",
                    "status": 429,
                    "error": {"type": "es_rejected_execution_exception", "reason": "q"},
                }
            },
        ],
    }
    failures = dsl.bulk_failures(bad)
    assert [(f.doc_id, f.status) for f in failures] == [("b", 400), ("c", 429)]
    assert failures[0].reason == "mapper_parsing_exception: boom"
    nested = {
        "errors": True,
        "items": [
            {
                "index": {
                    "_id": "d",
                    "status": 400,
                    "error": {
                        "type": "mapper_parsing_exception",
                        "reason": "top",
                        "caused_by": {"reason": "Vector dimension mismatch"},
                    },
                }
            }
        ],
    }
    assert dsl.bulk_failures(nested)[0].reason == "mapper_parsing_exception: top (Vector dimension mismatch)"


def test_engine_errors_are_summarised_from_the_root_cause() -> None:
    nested = {
        "error": {"type": "search_phase_execution_exception", "root_cause": [{"type": "x", "reason": "deep"}]}
    }
    assert dsl.error_summary(nested) == "x: deep"
    assert dsl.error_summary({"error": {"type": "a", "reason": "b"}}) == "a: b"
    assert dsl.error_summary({"error": "alias [x] missing"}) == "alias [x] missing"
    assert len(dsl.error_summary({"error": "x" * 1000})) == 400
    assert (
        dsl.error_type({"error": {"type": "resource_already_exists_exception"}})
        == "resource_already_exists_exception"
    )


def test_by_query_results_report_conflicts_and_failures() -> None:
    assert dsl.parse_by_query({"version_conflicts": 2, "failures": []}) == dsl.ByQueryResult(2, [])
    failed = dsl.parse_by_query({"failures": [{"cause": {"type": "script_exception", "reason": "bad"}}]})
    assert failed.failures == ["script_exception: bad"]


def test_server_info_is_parsed() -> None:
    es = dsl.parse_server_info({"version": {"number": "8.15.0"}})
    assert es.number == (8, 15, 0) and es.display == "Elasticsearch 8.15.0"
    os_ = dsl.parse_server_info({"version": {"number": "2.19.6", "distribution": "opensearch"}})
    assert os_.display == "OpenSearch 2.19.6"
    with pytest.raises(ProviderError, match="not Elasticsearch or OpenSearch"):
        dsl.parse_server_info({"status": "ok"})


def test_each_store_refuses_the_other_engine_and_old_versions() -> None:
    elastic = dsl.parse_server_info({"version": {"number": "8.15.0"}})
    opensearch = dsl.parse_server_info({"version": {"number": "2.19.6", "distribution": "opensearch"}})
    ES.check_server(elastic)
    OS.check_server(opensearch)
    dsl.ElasticDialect().check_server(dsl.parse_server_info({"version": {"number": "9.0.1"}}))
    with pytest.raises(ProviderError, match=r"OpenSearch 2\.19\.6, not Elasticsearch.*BACKEND=opensearch"):
        ES.check_server(opensearch)
    with pytest.raises(ProviderError, match=r"Elasticsearch 8\.15\.0, not OpenSearch.*BACKEND=elasticsearch"):
        OS.check_server(elastic)
    with pytest.raises(
        ProviderError, match=r"Elasticsearch 7\.17\.0 is too old.*8\.11 or newer.*dense_vector"
    ):
        ES.check_server(dsl.parse_server_info({"version": {"number": "7.17.0"}}))
    with pytest.raises(ProviderError, match=r"Elasticsearch 8\.10\.4 is too old"):
        ES.check_server(dsl.parse_server_info({"version": {"number": "8.10.4"}}))
    with pytest.raises(ProviderError, match=r"OpenSearch 2\.4\.0 is too old.*2\.11 or newer.*k-NN"):
        OS.check_server(dsl.parse_server_info({"version": {"number": "2.4.0", "distribution": "opensearch"}}))
    # Amazon OpenSearch Service in Elasticsearch-compatibility mode reports 7.10.2 and no distribution
    with pytest.raises(ProviderError, match="compatibility mode"):
        OS.check_server(dsl.parse_server_info({"version": {"number": "7.10.2"}}))


# ------------------------------------------------------------------------ options and construction


def test_options_are_validated() -> None:
    d = dsl.ElasticDialect
    assert se.parse_options({}, d) == se.EngineOptions()
    ok = se.parse_options(
        {
            "verify": "/etc/ca.pem",
            "timeout_s": 5,
            "refresh": "true",
            "shards": 3,
            "replicas": 0,
            "index_type": "hnsw",
        },
        d,
    )
    assert ok == se.EngineOptions(verify="/etc/ca.pem", timeout_s=5.0, refresh="true", shards=3, replicas=0)
    assert se.parse_options({"refresh": False}, d).refresh == "false"  # a JSON boolean is accepted
    assert se.parse_options({"verify": False}, d).verify is False
    for bad, match in (
        ({"ef": 1}, "unknown key"),
        ({"index_type": "x"}, "unknown key"),  # an Elasticsearch knob is unknown to OpenSearch (below)
        ({"refresh": "sometimes"}, "refresh"),
        ({"timeout_s": 0}, "timeout_s"),
        ({"timeout_s": "5"}, "timeout_s"),
        ({"shards": 0}, "shards"),
        ({"replicas": -1}, "replicas"),
        ({"replicas": True}, "replicas"),
        ({"verify": 3}, "verify"),
    ):
        with pytest.raises(ProviderError, match=match):
            se.parse_options(bad, dsl.OpenSearchDialect)
    assert se.parse_options({"index_type": "int8_hnsw"}, d).refresh == "wait_for"  # known to Elasticsearch


def _store(
    cls: type[se.SearchEngineStore] = ElasticsearchStore,
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    **kw: Any,
) -> se.SearchEngineStore:
    args: dict[str, Any] = {
        "url": "http://search.test:9200",
        "index": "kb",
        "model": "fake-bow",
        "version": 1,
        "dim": DIM,
        "transport": httpx.MockTransport(handler or (lambda r: httpx.Response(200, json={}))),
    }
    args.update(kw)
    return cls.from_url(args.pop("url"), **args)


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "env": "local",
        "auth_disabled": True,
        "metadata_backend": "memory",
        "embed_backend": "fake",
        "embed_dim": DIM,
        "vector_backend": "elasticsearch",
        "vector_url": "https://search.test:9200",
    }
    base.update(kw)
    return Settings(**base)


@pytest.mark.parametrize("cls", [ElasticsearchStore, OpenSearchStore])
def test_from_settings_names_the_variable_that_is_wrong(cls: type[se.SearchEngineStore]) -> None:
    ctx = BuildContext()
    with pytest.raises(ProviderError, match="AEGIS_KB_VECTOR_URL is not set"):
        cls.from_settings(_settings(vector_url=None), ctx)
    with pytest.raises(ProviderError, match="USERNAME is set without AEGIS_KB_VECTOR_PASSWORD"):
        cls.from_settings(_settings(vector_username="elastic"), ctx)
    with pytest.raises(ProviderError, match="PASSWORD is set without AEGIS_KB_VECTOR_USERNAME"):
        cls.from_settings(_settings(vector_password=SecretStr("pw")), ctx)
    with pytest.raises(ProviderError, match="either AEGIS_KB_VECTOR_API_KEY or"):
        cls.from_settings(
            _settings(vector_api_key=SecretStr("k"), vector_username="u", vector_password=SecretStr("p")), ctx
        )
    with pytest.raises(ProviderError, match="http"):
        cls.from_settings(_settings(vector_url="search.example.com:9200"), ctx)
    with pytest.raises(ProviderError, match="AEGIS_KB_VECTOR_INDEX"):
        cls.from_settings(_settings(vector_index="Bad Name"), ctx)
    with pytest.raises(ProviderError, match="unknown key"):
        cls.from_settings(_settings(vector_options={"nope": 1}), ctx)
    assert ctx.closers == []  # nothing was built, so nothing is left to close


def test_a_url_with_credentials_is_refused_without_echoing_them() -> None:
    with pytest.raises(ProviderError) as info:
        _store(url="https://elastic:s3cret-pw@search.test:9200")
    assert "s3cret-pw" not in str(info.value) and "AEGIS_KB_VECTOR_USERNAME" in str(info.value)


def test_from_settings_builds_a_store_and_registers_its_closer() -> None:
    ctx = BuildContext()
    store = ElasticsearchStore.from_settings(
        _settings(vector_index="kb", vector_options={"refresh": "true", "shards": 2}), ctx
    )
    assert store.generation == "kb__baai-bge-m3_v1" and len(ctx.closers) == 1
    asyncio.run(ctx.closers[0]())


def test_the_provider_names_resolve_to_the_two_stores() -> None:
    from aegis_kb import providers

    es = asyncio.run(
        providers.build("vector_store", "elasticsearch", _settings(vector_index="kb"), BuildContext())
    )
    os_ = asyncio.run(
        providers.build("vector_store", "opensearch", _settings(vector_index="kb"), BuildContext())
    )
    assert isinstance(es, ElasticsearchStore) and isinstance(os_, OpenSearchStore)
    asyncio.run(es.aclose())
    asyncio.run(os_.aclose())


# ------------------------------------------------------------------------ credentials


def _record(store_headers: list[httpx.Headers]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        store_headers.append(request.headers)
        return httpx.Response(200, json={"status": "green"})

    return handler


async def test_elasticsearch_sends_the_api_key_as_apikey() -> None:
    seen: list[httpx.Headers] = []
    store = _store(ElasticsearchStore, _record(seen), api_key="VGhlS2V5")
    assert await store.health() is True
    assert seen[0]["authorization"] == "ApiKey VGhlS2V5"
    await store.aclose()


async def test_opensearch_sends_the_api_key_as_a_bearer_token() -> None:
    seen: list[httpx.Headers] = []
    store = _store(OpenSearchStore, _record(seen), api_key="jwt.token.value")
    assert await store.health() is True
    assert seen[0]["authorization"] == "Bearer jwt.token.value"
    await store.aclose()


@pytest.mark.parametrize("cls", [ElasticsearchStore, OpenSearchStore])
async def test_basic_authentication_is_sent_when_username_and_password_are_set(
    cls: type[se.SearchEngineStore],
) -> None:
    seen: list[httpx.Headers] = []
    store = _store(cls, _record(seen), username="elastic", password="p@ss:word")
    assert await store.health() is True
    import base64

    assert seen[0]["authorization"] == "Basic " + base64.b64encode(b"elastic:p@ss:word").decode()
    await store.aclose()


async def test_no_credentials_means_no_authorization_header() -> None:
    seen: list[httpx.Headers] = []
    store = _store(ElasticsearchStore, _record(seen))
    await store.health()
    assert "authorization" not in seen[0] and seen[0]["user-agent"] == "aegis-kb"
    await store.aclose()


async def test_a_refused_credential_is_a_clear_error_that_never_repeats_the_secret() -> None:
    secret = "hunter2-very-secret"

    def handler(request: httpx.Request) -> httpx.Response:
        # an engine (or a proxy in front of it) that echoes what it was given
        return httpx.Response(
            401,
            json={"error": {"type": "security_exception", "reason": f"unable to authenticate with {secret}"}},
        )

    store = _store(ElasticsearchStore, handler, username="elastic", password=secret)
    with pytest.raises(ProviderError) as info:
        await store.ensure_ready()
    text = f"{info.value} {info.value.detail!r} {info.value.__cause__!r}"
    assert secret not in text and "HTTP 401" in text and "AEGIS_KB_VECTOR_PASSWORD" in text
    await store.aclose()


async def test_a_forbidden_call_names_the_missing_privilege_not_the_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, json={"version": {"number": "8.15.0"}})
        return httpx.Response(
            403,
            json={
                "error": {
                    "type": "security_exception",
                    "reason": "action [indices:admin/create] is unauthorized",
                }
            },
        )

    store = _store(ElasticsearchStore, handler, api_key="SECRETKEY123")
    with pytest.raises(
        ProviderError, match=r"HTTP 403.*indices:admin/create.*lack a privilege.*kb\*"
    ) as info:
        await store.ensure_ready()
    assert "SECRETKEY123" not in str(info.value)
    await store.aclose()


async def test_a_key_that_may_not_read_the_root_document_skips_the_version_check() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.url.path == "/":
            return httpx.Response(403, json={"error": {"type": "security_exception", "reason": "no monitor"}})
        if request.url.path == "/_alias/kb":
            return httpx.Response(200, json={"kb__fake-bow_v1": {"aliases": {"kb": {}}}})
        return httpx.Response(
            200,
            json={
                "kb__fake-bow_v1": {
                    "mappings": {"properties": {"dense": {"type": "dense_vector", "dims": DIM}}}
                }
            },
        )

    store = _store(ElasticsearchStore, handler, api_key="k")
    await store.ensure_ready()
    assert store.generation == "kb__fake-bow_v1"
    await store.aclose()


# ------------------------------------------------------------------------ transport errors


async def test_connection_failures_are_dependency_errors_without_credentials() -> None:
    store = ElasticsearchStore.from_url(
        "http://127.0.0.1:1",
        index="kb",
        model="m",
        version=1,
        dim=8,
        username="u",
        password="pw-not-in-messages",
    )
    assert await store.health() is False
    for call in (store.ensure_ready(), store.count(), store.upsert([make_embedded("x")])):
        with pytest.raises(
            DependencyUnavailable, match=r"cannot reach Elasticsearch at http://127\.0\.0\.1:1/"
        ) as info:
            await call
        assert "pw-not-in-messages" not in str(info.value)
    await store.aclose()


async def test_server_errors_are_dependency_errors_and_client_errors_are_real_errors() -> None:
    def server_down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"type": "cluster_block_exception", "reason": "blocked"}})

    def bad_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"type": "parsing_exception", "reason": "nope"}})

    with pytest.raises(DependencyUnavailable, match="HTTP 503: cluster_block_exception: blocked"):
        await _store(handler=server_down).count()
    with pytest.raises(ProviderError, match="HTTP 400: parsing_exception: nope"):
        await _store(handler=bad_request).count()


async def test_a_wrong_dimension_error_tells_the_operator_to_reindex() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "type": "x",
                    "root_cause": [{"type": "i", "reason": "has a different number of dimensions [3]"}],
                }
            },
        )

    with pytest.raises(ProviderError, match="different number of dimensions.*aegis-kb reindex"):
        await _store(handler=handler).search_dense([0.1] * DIM, flt(), 5, 50)


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(se, "_BACKOFF_S", 0.0)


async def test_a_busy_engine_is_retried_with_backoff(no_backoff: None) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(
                429, json={"error": {"type": "es_rejected_execution_exception", "reason": "queue"}}
            )
        return httpx.Response(200, json={"count": 7})

    assert await _store(handler=handler).count() == 7 and len(calls) == 3


async def test_a_permanently_busy_engine_gives_up_as_a_dependency_error(no_backoff: None) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(
            429, json={"error": {"type": "es_rejected_execution_exception", "reason": "queue"}}
        )

    with pytest.raises(DependencyUnavailable, match="HTTP 429"):
        await _store(handler=handler).count()
    assert len(calls) == se._MAX_ATTEMPTS


async def test_health_is_false_for_a_red_cluster_and_falls_back_for_a_key_without_monitor_rights() -> None:
    status = {"value": "yellow"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/_cluster/health":
            if status["value"] == "denied":
                return httpx.Response(
                    403, json={"error": {"type": "security_exception", "reason": "no monitor"}}
                )
            return httpx.Response(200, json={"status": status["value"]})
        return httpx.Response(404, json={"error": "alias [kb] missing"})  # the alias lookup of the fallback

    store = _store(handler=handler)
    assert await store.health() is True  # yellow is what a one-node cluster with replicas always is
    status["value"] = "red"
    assert await store.health() is False
    status["value"] = "denied"
    assert await store.health() is True  # the cluster API is closed to this key, but the alias lookup answers

    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    assert await _store(handler=broken).health() is False


async def test_a_connection_that_breaks_mid_request_is_retried(no_backoff: None) -> None:
    calls: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ReadError("connection reset by peer")
        return httpx.Response(200, json={"count": 4})

    assert await _store(handler=flaky).count() == 4 and len(calls) == 3
    calls.clear()

    def always(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.RemoteProtocolError("server disconnected")

    with pytest.raises(DependencyUnavailable, match="RemoteProtocolError"):
        await _store(handler=always).count()
    assert len(calls) == se._MAX_ATTEMPTS


async def test_creating_an_index_is_never_repeated_after_a_broken_connection(no_backoff: None) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ReadError("connection reset by peer")

    with pytest.raises(DependencyUnavailable):
        await _store(handler=handler).create_generation("kb__next")
    assert len(calls) == 1  # a second PUT would answer "already exists" and hide what happened


# ------------------------------------------------------------------------ bulk


def _bulk_response(items: list[dict[str, Any]]) -> httpx.Response:
    return httpx.Response(
        200, json={"errors": any(i["index"]["status"] >= 300 for i in items), "items": items}
    )


async def test_a_partial_bulk_failure_raises_even_though_the_request_was_a_200() -> None:
    chunks = [make_embedded(f"t{i}", ref=f"r{i}") for i in range(3)]
    ids = [str(c.chunk.chunk_id) for c in chunks]

    def handler(request: httpx.Request) -> httpx.Response:
        return _bulk_response(
            [
                {"index": {"_id": ids[0], "status": 201}},
                {
                    "index": {
                        "_id": ids[1],
                        "status": 400,
                        "error": {"type": "mapper_parsing_exception", "reason": "boom"},
                    }
                },
                {"index": {"_id": ids[2], "status": 201}},
            ]
        )

    with pytest.raises(
        ProviderError, match=rf"rejected 1 of 3 chunks: {ids[1]}: mapper_parsing_exception: boom"
    ):
        await _store(handler=handler).upsert(chunks)


async def test_only_the_rejected_items_are_retried(no_backoff: None) -> None:
    chunks = [make_embedded(f"t{i}", ref=f"r{i}") for i in range(3)]
    ids = [str(c.chunk.chunk_id) for c in chunks]
    bodies: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent = [json.loads(line)["index"]["_id"] for line in request.content.decode().split("\n")[:-1:2]]
        bodies.append(sent)
        if len(bodies) == 1:
            reject = {"type": "es_rejected_execution_exception", "reason": "queue"}
            return _bulk_response(
                [
                    {"index": {"_id": ids[0], "status": 201}},
                    {"index": {"_id": ids[1], "status": 429, "error": reject}},
                    {"index": {"_id": ids[2], "status": 429, "error": reject}},
                ]
            )
        return _bulk_response([{"index": {"_id": i, "status": 201}} for i in sent])

    await _store(handler=handler).upsert(chunks)
    assert bodies == [ids, ids[1:]]


async def test_items_that_stay_rejected_end_as_a_dependency_error(no_backoff: None) -> None:
    chunk = make_embedded("t", ref="r")
    cid = str(chunk.chunk.chunk_id)

    def handler(request: httpx.Request) -> httpx.Response:
        reject = {"type": "es_rejected_execution_exception", "reason": "queue"}
        return _bulk_response([{"index": {"_id": cid, "status": 429, "error": reject}}])

    with pytest.raises(DependencyUnavailable, match="rejected 1 of 1 chunks"):
        await _store(handler=handler).upsert([chunk])


async def test_the_refresh_option_applies_to_the_last_batch_only() -> None:
    chunks = [make_embedded(f"t{i}", ref=f"r{i}") for i in range(se._BULK_BATCH + 5)]
    params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params.append(dict(request.url.params))
        sent = [json.loads(line)["index"]["_id"] for line in request.content.decode().split("\n")[:-1:2]]
        return _bulk_response([{"index": {"_id": i, "status": 201}} for i in sent])

    await _store(handler=handler).upsert(chunks)
    assert params == [{}, {"refresh": "wait_for"}]
    params.clear()
    await _store(handler=handler, options={"refresh": "false"}).upsert(chunks[:1])
    assert params == [{"refresh": "false"}]


async def test_an_empty_upsert_sends_nothing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    await _store(handler=handler).upsert([])


async def test_by_query_is_repeated_for_documents_a_concurrent_writer_touched(no_backoff: None) -> None:
    answers = [
        {"total": 5, "version_conflicts": 3, "failures": []},
        {"total": 5, "version_conflicts": 1, "failures": []},
        {"total": 5, "version_conflicts": 0},
    ]
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=answers[len(seen) - 1])

    await _store(handler=handler).set_acl(PRODUCT_A, uuid.uuid4(), ["ops"], 1)
    assert len(seen) == 3 and all(p == {"conflicts": "proceed", "refresh": "true"} for p in seen)


async def test_by_query_gives_up_loudly_rather_than_leave_an_old_acl_behind(no_backoff: None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"total": 5, "version_conflicts": 1, "failures": []})

    with pytest.raises(DependencyUnavailable, match="kept changing"):
        await _store(handler=handler).set_acl(PRODUCT_A, uuid.uuid4(), ["ops"], 1)


async def test_by_query_failures_are_raised_and_refresh_false_skips_the_refresh() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "total": 5,
                "version_conflicts": 0,
                "failures": [{"cause": {"type": "script_exception", "reason": "bad"}}],
            },
        )

    with pytest.raises(ProviderError, match="script_exception: bad"):
        await _store(handler=handler, options={"refresh": "false"}).delete_product(PRODUCT_A)
    assert seen == [{"conflicts": "proceed"}]


# ------------------------------------------------------------------------ aliases


async def test_activation_is_one_atomic_alias_request() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"acknowledged": True})

    store = _store(handler=handler)
    new = await store.create_generation("kb__next", dim=96)
    requests.clear()
    await store.activate_generation(new)
    writes = [r for r in requests if r.method == "POST"]
    assert len(writes) == 1 and writes[0].url.path == "/_aliases"  # remove and add in the same request
    assert json.loads(writes[0].content)["actions"] == [
        {"remove": {"index": "kb__*", "alias": "kb", "must_exist": False}},
        {"add": {"index": "kb__next", "alias": "kb"}},
    ]
    assert store.generation == "kb__next"


async def test_an_alias_that_points_at_two_indexes_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, json={"version": {"number": "8.15.0"}})
        return httpx.Response(
            200, json={"kb__a_v1": {"aliases": {"kb": {}}}, "kb__b_v1": {"aliases": {"kb": {}}}}
        )

    with pytest.raises(ProviderError, match=r"points at 2 indexes \(kb__a_v1, kb__b_v1\)"):
        await _store(handler=handler).ensure_ready()


async def test_ensure_ready_refuses_an_unsupported_server() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"version": {"number": "7.17.0"}})

    with pytest.raises(ProviderError, match="too old.*8.11"):
        await _store(handler=handler).ensure_ready()

    def opensearch(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"version": {"number": "2.19.6", "distribution": "opensearch"}})

    with pytest.raises(ProviderError, match="is OpenSearch 2.19.6, not Elasticsearch"):
        await _store(ElasticsearchStore, opensearch).ensure_ready()


async def test_drop_generation_refuses_the_active_one_and_names_only_our_indexes() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/_alias/kb":
            return httpx.Response(200, json={"kb__active_v1": {"aliases": {"kb": {}}}})
        return httpx.Response(200, json={"acknowledged": True})

    store = _store(handler=handler)
    with pytest.raises(ValueError, match="active generation"):
        await store.drop_generation("kb__active_v1")
    await store.drop_generation("*")  # a wildcard becomes a name under our prefix, never a pattern
    assert [r.url.path for r in requests if r.method == "DELETE"] == ["/kb__"]


# ------------------------------------------------------------------------ TLS


def test_tls_options_reach_the_http_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []
    real = httpx.AsyncClient

    class Spy(real):  # type: ignore[valid-type, misc]
        def __init__(self, **kw: Any) -> None:
            captured.append(kw)
            super().__init__(**kw)

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    for options, expect in (({}, True), ({"verify": False}, False)):
        ElasticsearchStore.from_url(
            "https://search.test:9200", index="kb", model="m", version=1, dim=8, options=options
        )
        assert captured[-1]["verify"] is expect
    ElasticsearchStore.from_url(
        "https://search.test:9200", index="kb", model="m", version=1, dim=8, options={"timeout_s": 7}
    )
    assert captured[-1]["timeout"] == httpx.Timeout(7.0)
    ca = _self_signed(tmp_path)[0]
    OpenSearchStore.from_url(
        "https://search.test:9200", index="kb", model="m", version=1, dim=8, options={"verify": str(ca)}
    )
    assert isinstance(captured[-1]["verify"], ssl.SSLContext)  # a CA file becomes the trust store
    with pytest.raises(ProviderError, match="does not exist"):
        OpenSearchStore.from_url(
            "https://search.test:9200",
            index="kb",
            model="m",
            version=1,
            dim=8,
            options={"verify": str(tmp_path / "x.pem")},
        )
    broken = tmp_path / "broken.pem"
    broken.write_text("not a certificate")
    with pytest.raises(ProviderError, match="cannot load the CA bundle"):
        OpenSearchStore.from_url(
            "https://search.test:9200",
            index="kb",
            model="m",
            version=1,
            dim=8,
            options={"verify": str(broken)},
        )


def _self_signed(directory: Path) -> tuple[Path, Path]:
    """A self-signed certificate for 127.0.0.1 (it is its own CA), as PEM files."""
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return cert_path, key_path


@pytest.fixture
def https_server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """A real TLS endpoint with a self-signed certificate that answers like an Elasticsearch root document."""
    cert, key = _self_signed(tmp_path)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            payload = json.dumps({"version": {"number": "8.15.0"}, "status": "green"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}", cert
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def test_tls_verification_follows_the_verify_option(https_server: tuple[str, Path]) -> None:
    url, ca = https_server

    def build(**options: Any) -> se.SearchEngineStore:
        return ElasticsearchStore.from_url(url, index="kb", model="m", version=1, dim=8, options=options)

    strict = (
        build()
    )  # the default verifies against the system trust store: a self-signed certificate is refused
    with pytest.raises(DependencyUnavailable, match="CERTIFICATE_VERIFY_FAILED"):
        await strict.ensure_ready()
    assert await strict.health() is False
    trusted = build(verify=str(ca))  # a CA bundle that contains it
    assert await trusted.health() is True
    lax = build(verify=False)
    assert await lax.health() is True
    for store in (strict, trusted, lax):
        await store.aclose()
