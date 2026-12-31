from __future__ import annotations

from aegis_kb.config import Settings
from aegis_kb.domain import CallerContext, DocFormat, DocType, RawDocument
from aegis_kb.evaluation import GoldenSet
from aegis_kb.evaluation.calibrate import calibrate
from aegis_kb.retrieval import Retriever
from tests.unit.conftest import Env

DOCS = {
    "f01.md": "# F01\n\nFusion returned 502 Bad Gateway for one table. Re-queue the table later.",
    "f16.md": "# F16\n\nThe staging filesystem is 80 percent full. Purge staging files older than two days.",
    "f23.md": "# F23\n\nORA-12899 value too large for column. A DBA widens the target column.",
}


async def test_calibration_separates_answerable_from_unanswerable_and_suggests_a_bar(env: Env) -> None:
    for ref, text in DOCS.items():
        await env.pipeline.ingest(
            env.source,
            RawDocument(
                external_ref=ref, content=text.encode(), format=DocFormat.MARKDOWN, doc_type=DocType.RUNBOOK
            ),
        )
    golden = GoldenSet.model_validate(
        {
            "questions": [
                {"id": "a", "question": "Fusion 502 Bad Gateway table", "relevant": ["f01.md"]},
                {"id": "b", "question": "staging filesystem 80 percent full purge", "relevant": ["f16.md"]},
                {"id": "c", "question": "ORA-12899 value too large column", "relevant": ["f23.md"]},
                {"id": "x", "question": "bake sourdough bread rye flour", "unanswerable": True},
            ]
        }
    )
    retriever = Retriever(
        Settings(embed_dim=64), store=env.store, embedder=env.embedder, reranker=None, audit=env.audit
    )
    caller = CallerContext(
        subject="c", product_ids=frozenset({env.product}), groups=frozenset({"ops"}), scopes=frozenset()
    )
    cal = await calibrate(retriever, caller, env.product, golden, k=1)

    assert cal.k == 1 and len(cal.answerable) == 3 and len(cal.unanswerable) == 1
    assert cal.separable and max(cal.unanswerable) < min(cal.answerable)
    assert max(cal.unanswerable) < cal.suggested < min(cal.answerable)
    assert cal.refused_answerable_at_suggested == 0 and cal.accepted_unanswerable_at_suggested == 0
    text = cal.summary()
    assert "suggested AEGIS_KB_MIN_DENSE_SCORE" in text and "cleanly separated" in text


async def test_overlapping_groups_suggest_a_bar_just_above_the_unrelated_ceiling(env: Env) -> None:
    await env.pipeline.ingest(
        env.source,
        RawDocument(
            external_ref="d.md",
            content=b"# Doc\n\nextractor retries table",
            format=DocFormat.MARKDOWN,
            doc_type=DocType.RUNBOOK,
        ),
    )
    golden = GoldenSet.model_validate(
        {
            "questions": [
                {"id": "a", "question": "completely different words here", "relevant": ["d.md"]},
                {
                    "id": "x",
                    "question": "extractor retries table",
                    "unanswerable": True,
                },  # (deliberately mislabelled)
            ]
        }
    )
    retriever = Retriever(
        Settings(embed_dim=64), store=env.store, embedder=env.embedder, reranker=None, audit=env.audit
    )
    caller = CallerContext(
        subject="c", product_ids=frozenset({env.product}), groups=frozenset({"ops"}), scopes=frozenset()
    )
    cal = await calibrate(retriever, caller, env.product, golden, k=1)
    assert not cal.separable and cal.suggested > max(cal.unanswerable)
    assert "OVERLAP" in cal.summary()
