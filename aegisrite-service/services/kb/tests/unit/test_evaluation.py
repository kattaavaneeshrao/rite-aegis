from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from aegis_kb.config import Settings
from aegis_kb.domain import CallerContext, DocFormat, DocType, RawDocument
from aegis_kb.embedding import FakeReranker
from aegis_kb.evaluation import (
    Gates,
    GoldenSet,
    evaluate,
    hit_at_k,
    load_golden,
    recall_at_k,
    reciprocal_rank,
)
from aegis_kb.parsing import parse_document
from aegis_kb.retrieval import Retriever, SimilarIncidentMatcher
from aegis_kb.retrieval.rewrite import load_vocabulary
from aegis_kb.sources import record_to_raw
from tests.unit.conftest import Env

REPO = Path(__file__).resolve().parents[4]
PACK = REPO / "packs" / "ritesync"


def test_metrics() -> None:
    ranked = ["a", "b", "a", "c", "d"]
    assert (
        recall_at_k(ranked, {"c", "z"}, 10) == 0.5
        and recall_at_k(ranked, {"c"}, 2) == 0.0
        and recall_at_k(ranked, set(), 3) == 1.0
    )
    assert reciprocal_rank(ranked, {"c"}, 10) == pytest.approx(
        1 / 3
    )  # the duplicate "a" does not push "c" down
    assert reciprocal_rank(ranked, {"c"}, 2) == 0.0 and reciprocal_rank([], {"c"}, 5) == 0.0
    assert hit_at_k(ranked, {"d"}, 4) and not hit_at_k(ranked, {"d"}, 3)


def test_golden_loader_validates(tmp_path: Path) -> None:
    f = tmp_path / "g.jsonl"
    f.write_text(
        '# comment\n\n{"id":"a","question":"q","relevant":["x"]}\n{"id":"b","question":"q2","unanswerable":true}\n{"type":"similar","id":"s","rule_id":"F01","expected":["fix:1"]}\n'
    )
    g = load_golden(f)
    assert [q.id for q in g.questions] == ["a", "b"] and g.similar[0].expected == ["fix:1"]
    for bad, msg in [
        ('{"id":"a","question":"q"}', "answerable question needs"),
        ('{"id":"a","question":"q","relevant":["x"],"unanswerable":true}', "cannot list"),
        (
            '{"id":"a","question":"q","relevant":["x"]}\n{"id":"a","question":"q","relevant":["x"]}',
            "duplicate id",
        ),
        ("not json", "g.jsonl:1"),
        ('{"id":"a","question":"q","relevant":["x"],"surprise":1}', "g.jsonl:1"),
    ]:
        f.write_text(bad)
        with pytest.raises(ValueError, match=msg):
            load_golden(f)


async def test_evaluate_reports_metrics_misses_and_gates(env: Env) -> None:
    docs = {
        "f01.md": "# F01\n\nFusion returned 502 Bad Gateway for one table. Re-queue the table.",
        "f16.md": "# F16\n\nThe staging filesystem is 80 percent full. Purge staging files.",
        "f23.md": "# F23\n\nORA-12899 value too large for column. A DBA widens the column.",
    }
    for ref, text in docs.items():
        await env.pipeline.ingest(
            env.source,
            RawDocument(
                external_ref=ref, content=text.encode(), format=DocFormat.MARKDOWN, doc_type=DocType.RUNBOOK
            ),
        )
    fix = {
        "fix_id": "A",
        "title": "t",
        "rule_id": "F01",
        "error_text": "502 bad gateway",
        "root_cause": "c",
        "resolution": "r",
        "resolution_type": "action",
    }
    await env.pipeline.ingest(env.source, record_to_raw("fix", fix))

    golden = GoldenSet.model_validate(
        {
            "questions": [
                {"id": "ok1", "question": "502 bad gateway one table", "relevant": ["f01.md"]},
                {"id": "ok2", "question": "staging filesystem full purge", "relevant": ["f16.md"]},
                {
                    "id": "miss",
                    "question": "ORA-12899 column too large",
                    "relevant": ["f23.md", "does-not-exist.md"],
                },
                {"id": "none", "question": "how do I bake sourdough bread", "unanswerable": True},
            ],
            "similar": [
                {"id": "s1", "rule_id": "F01", "error_text": "502 bad gateway", "expected": ["fix:A"]},
                {"id": "s2", "rule_id": "F99", "expected": ["fix:Z"]},
            ],
        }
    )
    settings = Settings(embed_dim=64, min_relevant_passages=1)
    retriever = Retriever(
        settings, store=env.store, embedder=env.embedder, reranker=FakeReranker(), audit=env.audit
    )
    matcher = SimilarIncidentMatcher(settings, store=env.store, embedder=env.embedder)
    caller = CallerContext(
        subject="e",
        product_ids=frozenset({env.product}),
        groups=frozenset({"ops"}),
        max_sensitivity=2,
        scopes=frozenset({"kb.read"}),
    )
    report = await evaluate(retriever, matcher, caller, env.product, golden, embed_model="fake-bow")

    assert report.questions == 3 and report.unanswerable == 1 and report.similar_cases == 2
    assert report.recall_at_10 == pytest.approx((1 + 1 + 0.5) / 3, abs=1e-3)
    assert report.mrr_at_10 and report.mrr_at_10 > 0.8
    assert report.unanswerable_refused == 1.0 and report.answerable_refused == 0.0
    assert report.similar_hit_at_5 == 0.5 and report.similar_misses == ["s2"]
    assert [m.id for m in report.misses] == ["miss"] and report.misses[0].first_hit == "f23.md"
    assert report.embed_model == "fake-bow"

    failures = report.failures(Gates())
    assert any("recall@10" in f for f in failures) and any("similar-fix" in f for f in failures)
    assert (
        report.failures(
            Gates(recall_at_10=0.5, mrr_at_10=0.5, similar_hit_at_5=0.5, unanswerable_refused=0.5)
        )
        == []
    )
    json.loads(report.model_dump_json())  # reports are JSON-serialisable for CI artifacts


async def test_empty_golden_set_is_not_an_error(env: Env) -> None:
    settings = Settings(embed_dim=64)
    retriever = Retriever(settings, store=env.store, embedder=env.embedder, reranker=None, audit=env.audit)
    caller = CallerContext(
        subject="e", product_ids=frozenset({env.product}), groups=frozenset({"ops"}), scopes=frozenset()
    )
    report = await evaluate(retriever, None, caller, env.product, GoldenSet())
    assert report.questions == 0 and report.recall_at_10 is None and report.failures(Gates()) == []


# ------------------------------------------------------------------------- the committed RiteSync pack


def test_every_committed_pack_document_parses_and_is_meaningful() -> None:
    catalog = sorted((PACK / "knowledge" / "catalog").rglob("*.json"))
    assert len(catalog) >= 50
    for path in catalog:
        item = json.loads(path.read_text(encoding="utf-8"))
        raw = record_to_raw("catalog", item)
        parsed = parse_document(raw)
        assert parsed.blocks and parsed.metadata["payload"]["item_id"] == item["item_id"], path
        assert raw.external_ref == f"catalog:{path.stem}"
    runbook = PACK / "knowledge" / "runbooks" / "fault-runbook.md"
    parsed = parse_document(
        RawDocument(
            external_ref="fault-runbook.md",
            content=runbook.read_bytes(),
            format=DocFormat.MARKDOWN,
            doc_type=DocType.RUNBOOK,
        )
    )
    assert (
        parsed.title == "RiteSync fault runbook"
        and sum(b.text.startswith("F") for b in parsed.blocks if b.kind.value == "heading") >= 20
    )


def test_committed_golden_set_is_consistent_with_the_pack() -> None:
    golden = load_golden(PACK / "golden" / "questions.jsonl")
    assert len(golden.questions) >= 26 and sum(q.unanswerable for q in golden.questions) >= 4
    fixes = {f"fix:{p.stem}" for p in (PACK / "knowledge" / "fixes").glob("*.json")}
    refs = {f"catalog:{p.stem}" for p in (PACK / "knowledge" / "catalog").rglob("*.json")} | {
        "fault-runbook.md"
    }
    for q in golden.questions:
        assert set(q.relevant) <= refs | fixes, f"{q.id} points at a document the pack does not contain"
    assert golden.similar
    for s in golden.similar:
        assert set(s.expected) <= fixes, f"{s.id} expects a fix the pack does not contain"


def test_the_seeded_fixes_parse_and_say_they_are_seeded() -> None:
    """Story 20: until RiteSync gives real history, past fixes are seeded from its error document."""
    paths = sorted((PACK / "knowledge" / "fixes").glob("*.json"))
    assert 10 <= len(paths) <= 20
    for path in paths:
        record = json.loads(path.read_text(encoding="utf-8"))
        raw = record_to_raw("fix", record)
        parsed = parse_document(raw)
        assert raw.external_ref == f"fix:{path.stem}"
        assert parsed.title.startswith("Seeded from the error document"), path
        assert parsed.metadata["payload"]["rule_id"] == record["rule_id"]


def test_committed_vocabulary_loads() -> None:
    vocab = load_vocabulary(PACK / "vocabulary.yaml")
    assert vocab["bip"] == ["BI Publisher", "Fusion BIP"] and load_vocabulary(PACK / "missing.yaml") == {}
    _ = uuid
