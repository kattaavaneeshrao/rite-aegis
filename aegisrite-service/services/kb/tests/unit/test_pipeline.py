from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from aegis_kb import ids
from aegis_kb.audit import AuditEvent
from aegis_kb.domain import DocFormat, DocStatus, DocType, Source, SourceKind
from aegis_kb.errors import ValidationFailed
from aegis_kb.ingest import Outcome
from aegis_kb.storage import raw_key
from tests.fake_secrets import fake_api_key, fake_private_key
from tests.unit.conftest import Env, make_pipeline

RUNBOOK = """# Fusion runbook

## F01 502 Bad Gateway

Fusion BI Publisher returned HTTP 502 Bad Gateway for one table. Re-queue the table with a growing wait.

## F16 Staging disk full

The staging filesystem is at 80 percent. Purge staging files older than two days.
"""


async def ingest(env: Env, ref: str, text: str, **kw: Any):  # type: ignore[no-untyped-def]
    return await env.pipeline.ingest(env.source, env.raw(ref, text, **kw))


# ------------------------------------------------------------------------------- happy path


async def test_document_is_indexed_with_full_metadata(env: Env) -> None:
    res = await ingest(
        env, "fusion.md", RUNBOOK, component_ids=["fusion-bip"], entity_ids=["AP_INVOICES_ALL"], version="v7"
    )
    assert res.outcome is Outcome.INDEXED and res.chunks >= 1
    payloads = await env.all_payloads()
    assert len(payloads) == res.chunks
    p = payloads[0]
    assert p["product_id"] == str(env.product) and p["source_id"] == str(env.source.source_id)
    assert p["document_id"] == str(ids.document_id(env.source.source_id, "fusion.md"))
    assert p["acl_groups"] == ["ops"] and p["sensitivity"] == 1 and p["doc_type"] == "runbook"
    assert p["component_ids"] == ["fusion-bip"] and p["entity_ids"] == ["AP_INVOICES_ALL"]
    assert p["title"] == "Fusion runbook" and p["version"] == "v7" and p["external_ref"] == "fusion.md"
    assert p["heading_path"].startswith("Fusion runbook") and p["embed_model"] == "fake-bow"
    assert p["redaction_version"].startswith("r1-") and len(p["doc_version"]) == 16

    rec = await env.repo.get_document(env.product, ids.document_id(env.source.source_id, "fusion.md"))
    assert rec is not None and rec.status is DocStatus.INDEXED and rec.chunk_count == res.chunks
    assert rec.content_sha == ids.sha256_hex(RUNBOOK) and rec.pipeline_fingerprint and rec.indexed_at
    assert rec.embed_model == "fake-bow" and rec.attempts == 0 and rec.last_error is None
    assert AuditEvent.DOCUMENT_INDEXED in env.audit.names()
    assert await env.objects.exists(raw_key(env.product, ids.sha256_hex(RUNBOOK)))  # raw archived by hash


async def test_unchanged_document_is_not_reembedded(env: Env) -> None:
    await ingest(env, "a.md", RUNBOOK)
    n = env.embedder.texts_embedded
    again = await ingest(env, "a.md", RUNBOOK)
    assert again.outcome is Outcome.UNCHANGED and env.embedder.texts_embedded == n
    forced = await env.pipeline.ingest(env.source, env.raw("a.md", RUNBOOK), force=True)
    assert forced.outcome is Outcome.INDEXED and env.embedder.texts_embedded > n


async def test_changed_document_supersedes_old_chunks_even_when_it_shrinks(env: Env) -> None:
    long = "# Doc\n\n" + "\n\n".join(
        f"## Section {i}\n\n" + ("alpha beta gamma delta. " * 90) for i in range(8)
    )
    first = await ingest(env, "d.md", long)
    assert first.chunks > 2
    short = "# Doc\n\nJust a short replacement."
    second = await ingest(env, "d.md", short)
    assert second.outcome is Outcome.INDEXED and second.chunks == 1
    payloads = await env.all_payloads()
    assert len(payloads) == 1 and payloads[0]["content"] == "Just a short replacement."  # no orphans left


async def test_pipeline_fingerprint_change_reindexes_unchanged_documents(env: Env) -> None:
    await ingest(env, "a.md", RUNBOOK)
    other = make_pipeline(env.store, env.repo, env.objects, env.audit, env.embedder, chunk_max_tokens=700)
    res = await other.ingest(env.source, env.raw("a.md", RUNBOOK))
    assert res.outcome is Outcome.INDEXED  # chunking changed: re-index without any content change
    again = await other.ingest(env.source, env.raw("a.md", RUNBOOK))
    assert again.outcome is Outcome.UNCHANGED


async def test_same_ref_in_two_products_never_collides(env: Env) -> None:
    other = Source(
        product_id=uuid.uuid4(), name="runbooks", kind=SourceKind.FILESYSTEM, default_acl_groups=["ops"]
    )
    await ingest(env, "same.md", RUNBOOK)
    await env.pipeline.ingest(other, env.raw("same.md", RUNBOOK))
    assert await env.store.count(env.product) >= 1 and await env.store.count(other.product_id) >= 1
    assert await env.store.count() == await env.store.count(env.product) + await env.store.count(
        other.product_id
    )


# ------------------------------------------------------------------------------- ACLs


async def test_connector_acl_wins_over_source_default(env: Env) -> None:
    await ingest(env, "fin.md", RUNBOOK, acl_groups=["finance", "ops"], sensitivity=2)
    p = (await env.all_payloads())[0]
    assert p["acl_groups"] == ["finance", "ops"] and p["sensitivity"] == 2


async def test_front_matter_cannot_widen_access(env: Env) -> None:
    sneaky = (
        "---\ntitle: T\nacl_groups: [everyone]\nsensitivity: 1\n---\n# T\n\nbody text here for the runbook."
    )
    await ingest(env, "s.md", sneaky, acl_groups=["finance"], sensitivity=3)
    p = (await env.all_payloads())[0]
    assert p["acl_groups"] == ["finance"] and p["sensitivity"] == 3


async def test_acl_change_updates_the_index_without_reembedding(env: Env) -> None:
    await ingest(env, "a.md", RUNBOOK, acl_groups=["ops"], revision="1")
    n = env.embedder.texts_embedded
    res = await ingest(env, "a.md", RUNBOOK, acl_groups=["finance"], sensitivity=2, revision="2")
    assert res.outcome is Outcome.ACL_UPDATED and env.embedder.texts_embedded == n
    p = (await env.all_payloads())[0]
    assert p["acl_groups"] == ["finance"] and p["sensitivity"] == 2
    rec = await env.repo.get_document(env.product, res.document_id)
    assert rec is not None and rec.acl_groups == ["finance"] and rec.source_revision == "2"
    assert AuditEvent.DOCUMENT_ACL_CHANGED in env.audit.names()


async def test_document_without_any_acl_is_quarantined_and_removed_fail_closed(env: Env) -> None:
    await ingest(env, "a.md", RUNBOOK)  # indexed under the source default ["ops"]
    assert await env.store.count() >= 1
    env.source.default_acl_groups = []  # the default is removed...
    res = await ingest(env, "a.md", RUNBOOK + "\nmore")  # ...and the document changes
    assert res.outcome is Outcome.QUARANTINED and res.reason and res.reason.startswith("no_acl_groups")
    assert await env.store.count() == 0  # nothing stays searchable
    rec = await env.repo.get_document(env.product, res.document_id)
    assert rec is not None and rec.status is DocStatus.QUARANTINED and rec.title is None

    env.source.default_acl_groups = [
        "ops"
    ]  # once an ACL exists it is picked up again, unchanged content or not
    res = await ingest(env, "a.md", RUNBOOK + "\nmore")
    assert res.outcome is Outcome.INDEXED and await env.store.count() >= 1


async def test_reapplying_source_defaults_rescopes_inheriting_documents_only(env: Env) -> None:
    await ingest(env, "inherits.md", RUNBOOK)
    await ingest(env, "own.md", RUNBOOK + " own", acl_groups=["finance"])
    env.source.default_acl_groups = ["sre"]
    env.source.sensitivity = 2
    assert await env.pipeline.reapply_source_defaults(env.source) == 1
    by_ref = {p["external_ref"]: p for p in await env.all_payloads()}
    assert by_ref["inherits.md"]["acl_groups"] == ["sre"] and by_ref["inherits.md"]["sensitivity"] == 2
    assert by_ref["own.md"]["acl_groups"] == ["finance"]
    env.source.default_acl_groups = []
    assert (
        await env.pipeline.reapply_source_defaults(env.source) == 1
    )  # removing every default pulls them out
    assert {p["external_ref"] for p in await env.all_payloads()} == {"own.md"}


# ------------------------------------------------------------------------------- privacy


SECRET_DOC = """# Connection notes

Connect with password=hunter2xyz to postgres://app:p4ssw0rd@db.internal:5432/aegis
Owner: jane.doe@example.com, phone +1 (415) 555-2671, host 10.20.30.40
Authorization: Bearer abcDEF123456789xyz
"""


async def test_nothing_unredacted_ever_reaches_the_embedder_or_the_index(env: Env) -> None:
    seen: list[str] = []
    orig = env.embedder.embed

    async def spy(texts: list[str], **kw: Any) -> list[list[float]]:
        seen.extend(texts)
        return await orig(texts, **kw)

    env.embedder.embed = spy  # type: ignore[method-assign]
    in_the_url = fake_api_key("")
    res = await ingest(
        env,
        "notes.md",
        SECRET_DOC,
        title="Notes for jane.doe@example.com",
        url=f"https://x/y?token={in_the_url}",
    )
    assert res.outcome is Outcome.INDEXED and sum(res.redactions.values()) >= 6
    forbidden = [
        "hunter2xyz",
        "p4ssw0rd",
        "jane.doe",
        "555-2671",
        "10.20.30.40",
        "abcDEF123456789xyz",
        in_the_url,
    ]
    blob = json.dumps(await env.all_payloads()) + "\n".join(seen)
    for secret in forbidden:
        assert secret not in blob, secret
    assert "[REDACTED:" in blob
    rec = await env.repo.get_document(env.product, res.document_id)
    assert (
        rec is not None and rec.metadata["redactions"]["SECRET"] >= 1 and rec.sensitivity == 2
    )  # secrets raise sensitivity
    assert all(p["sensitivity"] == 2 for p in await env.all_payloads())


async def test_product_specific_redaction_comes_from_source_config(env: Env) -> None:
    env.source.config = {
        "redaction": {"masked_columns": ["SALARY"], "extra_patterns": {"client_code": r"\bCLI-\d{6}\b"}}
    }
    await ingest(env, "c.md", "# Cols\n\nThe SALARY=120000 column of CLI-445566 is masked in the target.")
    blob = json.dumps(await env.all_payloads())
    assert "120000" not in blob and "CLI-445566" not in blob and "REDACTED:CLIENT_CODE" in blob


async def test_many_secrets_quarantine_the_document_and_release_is_reviewed(env: Env) -> None:
    leaky = "# Env\n\n" + "\n".join(f"password=secret{i}value" for i in range(6))
    res = await ingest(env, "env.md", leaky)
    assert res.outcome is Outcome.QUARANTINED and "sensitive_content" in (res.reason or "")
    assert await env.store.count() == 0
    assert not await env.objects.exists(raw_key(env.product, ids.sha256_hex(leaky)))  # never archived
    assert AuditEvent.DOCUMENT_QUARANTINED in env.audit.names()
    assert (await ingest(env, "env.md", leaky)).outcome is Outcome.UNCHANGED  # stays held; not re-processed

    assert await env.pipeline.release_quarantine(env.product, res.document_id, actor="admin") is True
    released = await ingest(env, "env.md", leaky)
    assert released.outcome is Outcome.INDEXED
    blob = json.dumps(await env.all_payloads())
    assert "secret0value" not in blob and "REDACTED:SECRET" in blob  # released, but still redacted

    # a release covers that exact content only: a changed document is held again and needs a new review
    changed = await ingest(env, "env.md", leaky + "\npassword=anothersecret9")
    assert changed.outcome is Outcome.QUARANTINED
    assert await env.store.count() == 0
    assert await env.pipeline.release_quarantine(env.product, res.document_id, actor="admin") is True
    assert (
        await env.pipeline.release_quarantine(env.product, uuid.uuid4(), actor="admin") is False
    )  # unknown document


async def test_private_key_is_quarantined_and_can_never_be_released(env: Env) -> None:
    key = f"# Deploy\n\nUse this key:\n\n```\n{fake_private_key('MIIEowIBAAKCAQEA')}\n```\n"
    res = await ingest(env, "deploy.md", key)
    assert res.outcome is Outcome.QUARANTINED and res.reason == "private_key_material"
    assert await env.store.count() == 0
    with pytest.raises(ValidationFailed, match="cannot be released"):
        await env.pipeline.release_quarantine(env.product, res.document_id, actor="admin")


async def test_quarantine_replaces_a_previously_indexed_version(env: Env) -> None:
    await ingest(env, "d.md", "# D\n\nharmless text about staging disks.")
    assert await env.store.count() == 1
    res = await ingest(env, "d.md", "# D\n\n-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----")
    assert res.outcome is Outcome.QUARANTINED and await env.store.count() == 0


# ------------------------------------------------------------------------------- failures


async def test_unparseable_document_is_dead_immediately_and_not_retried(env: Env) -> None:
    bad = env.raw("bad.pdf", "%PDF-1.4 not a pdf", fmt=DocFormat.PDF)
    res = await env.pipeline.ingest(env.source, bad)
    assert res.outcome is Outcome.DEAD and res.reason and "ParseError" in res.reason
    rec = await env.repo.get_document(env.product, res.document_id)
    assert rec is not None and rec.status is DocStatus.DEAD and rec.attempts == 1
    assert (await env.pipeline.ingest(env.source, bad)).outcome is Outcome.DEAD  # same bytes: short-circuits
    fixed = env.raw("bad.pdf", "# Now markdown\n\nreal content here.", fmt=DocFormat.MARKDOWN)
    assert (
        await env.pipeline.ingest(env.source, fixed)
    ).outcome is Outcome.INDEXED  # new content gets a fresh try


async def test_infrastructure_outage_does_not_burn_the_retry_budget(env: Env) -> None:
    env.embedder.fail = True
    for _ in range(10):
        res = await ingest(env, "a.md", RUNBOOK)
        assert res.outcome is Outcome.FAILED and res.infrastructure_failure
    rec = await env.repo.get_document(env.product, res.document_id)
    assert rec is not None and rec.status is DocStatus.FAILED and rec.attempts == 0
    env.embedder.fail = False
    assert (await ingest(env, "a.md", RUNBOOK)).outcome is Outcome.INDEXED  # recovers by itself
    rec = await env.repo.get_document(env.product, res.document_id)
    assert rec is not None and rec.attempts == 0 and rec.last_error is None


async def test_unexpected_errors_count_attempts_then_go_dead(env: Env) -> None:
    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("kaboom with password=hunter2xyz")

    env.store.upsert = boom  # type: ignore[method-assign]
    for attempt in range(1, 5):
        res = await ingest(env, "a.md", RUNBOOK)
        assert res.outcome is Outcome.FAILED
        rec = await env.repo.get_document(env.product, res.document_id)
        assert rec is not None and rec.attempts == attempt
        assert "hunter2xyz" not in (rec.last_error or "") and "REDACTED" in (
            rec.last_error or ""
        )  # errors are redacted too
    res = await ingest(env, "a.md", RUNBOOK)
    assert res.outcome is Outcome.DEAD  # fifth failure exhausts max_attempts
    assert AuditEvent.DOCUMENT_DEAD in env.audit.names()


async def test_oversized_documents_are_rejected(env: Env) -> None:
    small = make_pipeline(env.store, env.repo, env.objects, env.audit, env.embedder, max_document_bytes=100)
    res = await small.ingest(env.source, env.raw("big.md", "# Big\n\n" + "x " * 200))
    assert res.outcome is Outcome.DEAD and "limit" in (res.reason or "")


async def test_minimal_fix_record_is_one_chunk(env: Env) -> None:
    res = await ingest(
        env,
        "e.json",
        json.dumps(
            {"fix_id": "F", "title": "t", "root_cause": "r", "resolution": "x", "resolution_type": "action"}
        ),
        fmt=DocFormat.FIX_RECORD,
        doc_type=DocType.FIX,
    )
    assert res.outcome is Outcome.INDEXED and res.chunks == 1


# ------------------------------------------------------------------------------- deletion


async def test_delete_document_removes_chunks_and_tombstones(env: Env) -> None:
    res = await ingest(env, "a.md", RUNBOOK)
    assert await env.pipeline.delete_document(env.product, res.document_id) is True
    assert await env.store.count() == 0
    rec = await env.repo.get_document(env.product, res.document_id)
    assert rec is not None and rec.status is DocStatus.DELETED and rec.deleted_at and rec.chunk_count == 0
    assert await env.pipeline.delete_document(env.product, res.document_id) is False
    assert await env.pipeline.delete_document(uuid.uuid4(), res.document_id) is False  # wrong product
    assert AuditEvent.DOCUMENT_DELETED in env.audit.names()
    again = await ingest(env, "a.md", RUNBOOK)  # a deleted document can come back
    assert again.outcome is Outcome.INDEXED and await env.store.count() >= 1


# ------------------------------------------------------------------------------- record & code payloads


async def test_fix_record_payload_is_searchable_by_exact_keys(env: Env) -> None:
    fix = {
        "fix_id": "FIX-9",
        "title": "BIP 502",
        "rule_id": "F01",
        "log_template_id": "T-7",
        "entity_id": "AP_INVOICES_ALL",
        "component": "fusion-bip",
        "root_cause": "Fusion patching",
        "resolution": "re-queued",
        "resolution_type": "action",
        "verification_outcome": "verified",
        "error_text": "HTTP 502 for jane.doe@example.com",
    }
    res = await ingest(
        env,
        "fix:FIX-9",
        json.dumps(fix),
        fmt=DocFormat.FIX_RECORD,
        doc_type=DocType.FIX,
        component_ids=["fusion-bip"],
        entity_ids=["AP_INVOICES_ALL"],
    )
    assert res.outcome is Outcome.INDEXED
    hits = await env.store.find(env.flt(extra_equals=(("rule_id", "F01"), ("log_template_id", "T-7"))), 10)
    assert len(hits) == 1 and hits[0].payload["extra"]["verification_outcome"] == "verified"
    assert "jane.doe" not in json.dumps(hits[0].payload)


async def test_code_chunks_carry_symbol_metadata(env: Env) -> None:
    src = "import os\n\ndef requeue(table):\n    return table\n\nclass Loader:\n    def run(self):\n        return 1\n"
    res = await ingest(env, "loader/run.py", src, fmt=DocFormat.CODE, doc_type=DocType.CODE)
    assert res.outcome is Outcome.INDEXED
    paths = {p["heading_path"]: p for p in await env.all_payloads()}
    assert (
        "loader/run.py::requeue" in paths
        and paths["loader/run.py::requeue"]["extra"]["signature"] == "def requeue(table):"
    )
    assert paths["loader/run.py::requeue"]["extra"]["language"] == "python"


async def test_ids_are_cleaned_and_capped(env: Env) -> None:
    res = await ingest(
        env,
        "a.md",
        "---\ncomponent_ids: [fusion-bip, '  loader  ', 12, '']\n---\n# T\n\nbody of the document.",
        component_ids=["fusion-bip", "x" * 500],
    )
    assert res.outcome is Outcome.INDEXED
    comps = (await env.all_payloads())[0]["component_ids"]
    assert comps[:2] == ["fusion-bip", "x" * 200] and "loader" in comps and "" not in comps
