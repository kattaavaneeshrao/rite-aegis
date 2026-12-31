"""Diagnose is given only knowledge that is about the incident (Aegis v2 refinement).

kb ranks by meaning and always returns its top passages, so an ORA-00001 anomaly came back with
the syntax-error fault's fixes and was shown them to cite. `app.knowledge.relevance` decides by
the rule, the error codes and the words before the model sees anything; the per-call schema then
allows only what is left."""

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.knowledge import KnowledgeService
from app.knowledge.client import KnowledgeClient
from app.knowledge.relevance import (
    Subject,
    error_codes,
    narrow,
    narrow_past,
    relevant_incidents,
    relevant_passages,
    rules_of,
)
from app.knowledge.types import KNOWLEDGE_BASE, Knowledge, Passage, PastIncident, PastIncidents
from app.solution.context import SolutionContext, gather_context
from app.solution.draft import build_explain_messages, draft_schema, explain_schema
from app.solution.tools import InvestigationTools
from tests.incident_helpers import raise_incident
from tests.test_solution_citations import valid
from tests.test_solution_graph import f04, unknown

ORA_00001 = "ORA-00001: unique constraint (APPS.GL_CODE_COMBINATIONS_U1) violated"


def kb_passage(
    ref: str,
    title: str,
    content: str,
    *,
    kind: str = "catalog",
    heading: str | None = None,
    n: int = 1,
) -> Passage:
    return Passage(f"c{n}", KNOWLEDGE_BASE, kind, ref, title, content, 0.03, heading or title)


# What kb returned for the ORA-00001 anomaly on 2026-10-31 (its dense scores were 0.52 to 0.56).
F19_CATALOG = kb_passage(
    "catalog:F19",
    "F19 \"Incorrect syntax near ','\" on insert",
    "fault: F19\ntitle: Incorrect syntax near ',' on insert\ncomponent: Loader (MSSQL)\n"
    "The MSSQL target rejected the insert statement.",
)
F19_FIX = kb_passage(
    "fix:seed-f19-stallion-prod",
    "Seeded from the error document: F19 \"Incorrect syntax near ','\" on insert",
    "fix: seed-f19-stallion-prod\nproduct: RITESYNC\nrule: F19\nentity: GL_CODE_COMBINATIONS\n"
    "Error: Error While Insert Into Target Instance: Incorrect syntax near ','.",
    kind="fix",
)
A03 = kb_passage("catalog:A03", "A03 Initial load", "action: A03\ntitle: Initial load", n=3)
F20_CATALOG = kb_passage(
    "catalog:F20",
    "F20 Duplicates by primary key",
    "fault: F20\ntitle: Duplicates by primary key\nThe target rejected rows with duplicate "
    "primary keys, so the unique constraint on the key was violated.",
)
F30_CATALOG = kb_passage(
    "catalog:F30",
    "F30 Unreachable, or archiver stuck (ORA-00257, seen 21 Sep)",
    "fault: F30\ntitle: Unreachable, or archiver stuck (ORA-00257)\ncomponent: Control DB",
)
F01_FIX = kb_passage(
    "fix:INC-F01-202610301901-EDE81B",
    "502 Bad Gateway on INV_SUPPLY extraction",
    "fix: INC-F01-202610301901-EDE81B\nproduct: RITESYNC\nrule: F01\nentity: INV_SUPPLY\n"
    "resolution: re-queue the table",
    kind="fix",
)
RUNBOOK_F22 = kb_passage(
    "fault-runbook.md",
    "RiteSync fault runbook",
    "Component: Loader. Default tier: investigate.",
    kind="runbook",
    heading="RiteSync fault runbook > F22 LOADERERROR with an unknown cause",
)


def refs(passages: list[Passage]) -> list[str]:
    return [p.ref for p in passages]


# --- what a passage and an incident name ----------------------------------------------------


def test_error_codes_are_read_from_text_in_any_case() -> None:
    assert error_codes("ORA-00001 and ora-01017, KUP-04040; RS-TGT-001 on 2026-10-31") == {
        "ORA-00001",
        "ORA-01017",
        "KUP-04040",
        "RS-TGT-001",
    }
    assert error_codes("502 Error: Bad Gateway") == set()


def test_the_rules_a_passage_is_about_come_from_its_reference_heading_and_header() -> None:
    assert rules_of(F19_CATALOG) == {"F19"}
    assert rules_of(F19_FIX) == {"F19"}
    assert rules_of(F01_FIX) == {"F01"}  # "fix:INC-F01-...", and "rule: F01"
    assert rules_of(RUNBOOK_F22) == {"F22"}  # a runbook's sections share one reference
    assert rules_of(kb_passage("fault-runbook.md", "RiteSync fault runbook", "overview")) == set()


# --- the F19 fixes are no support for an ORA-00001 anomaly ----------------------------------


def test_an_ora_00001_anomaly_is_not_given_the_syntax_error_faults_fixes() -> None:
    subject = Subject(text=ORA_00001, entity="GL_CODE_COMBINATIONS")
    found = [F19_CATALOG, F19_FIX, A03, RUNBOOK_F22, F30_CATALOG]
    assert relevant_passages(found, subject) == []  # F19's fix is even on the same table


def test_what_is_left_out_is_said_so_the_model_says_the_knowledge_base_had_nothing() -> None:
    subject = Subject(text=ORA_00001, entity="GL_CODE_COMBINATIONS")
    narrowed = narrow(Knowledge(passages=[F19_CATALOG, F19_FIX]), subject)
    assert narrowed.passages == []
    assert narrowed.note is not None and "nothing about this error" in narrowed.note
    # nothing left out: the same object, no note added
    whole = Knowledge(passages=[])
    assert narrow(whole, subject) is whole


def test_a_passage_naming_the_same_error_code_is_kept_even_for_another_fault() -> None:
    subject = Subject(text=ORA_00001, entity="GL_CODE_COMBINATIONS")
    same_code = kb_passage(
        "catalog:F77",
        "F77 Key clashes on a load",
        "fault: F77\nThe load stops with ORA-00001 when a key already exists.",
    )
    assert refs(relevant_passages([F19_CATALOG, same_code], subject)) == ["catalog:F77"]


def test_a_passage_naming_other_codes_than_the_incidents_is_about_another_problem() -> None:
    subject = Subject(text="ORA-04031: unable to allocate 4096 bytes (shared pool)")
    assert relevant_passages([F30_CATALOG], subject) == []  # ORA-00257 is not ORA-04031


def test_an_unknown_anomaly_keeps_another_faults_passage_only_for_the_same_wording() -> None:
    subject = Subject(
        text="Loader thread pool exhausted while loading GL_JE_LINES; heartbeat missed",
        entity="GL_JE_LINES",
    )
    pools = kb_passage(
        "catalog:F31", "F31 Connection pool exhausted", "The control database refuses connections"
    )
    thread_pool = kb_passage(
        "catalog:F32",
        "F32 Loader thread pool exhausted",
        "The loader's thread pool is exhausted and its heartbeat is missed.",
    )
    assert refs(relevant_passages([pools, thread_pool], subject)) == ["catalog:F32"]


# --- a known fault keeps its own passages and no sibling's ----------------------------------


def test_a_known_fault_keeps_its_own_rules_passages_and_drops_the_other_faults() -> None:
    subject = Subject(
        text="The following tables have duplicates: PO_LINES_ALL (duplicate primary key)",
        rule="F20",
        entity="PO_LINES_ALL",
    )
    runbook_f20 = kb_passage(
        "fault-runbook.md",
        "RiteSync fault runbook",
        "Component: Loader.",
        kind="runbook",
        heading="RiteSync fault runbook > F20 Duplicates by primary key",
    )
    sibling = kb_passage(
        "catalog:F21", "F21 Duplicates by ROW_ID", "Duplicates by ROW_ID. duplicate primary key"
    )
    kept = relevant_passages([F20_CATALOG, sibling, runbook_f20, F19_CATALOG], subject)
    assert refs(kept) == ["catalog:F20", "fault-runbook.md"]
    assert [p.citation_id for p in kept] == ["c1", "c2"]  # numbered again, in order


def test_a_known_faults_fix_records_are_its_own_by_their_header() -> None:
    subject = Subject(text="502 Error: Bad Gateway", rule="F01", entity="INV_SUPPLY")
    other_fix = kb_passage(
        "fix:INC-F40-202610220552-93854C", "Test of the flow", "rule: F40\nentity: INV_SUPPLY"
    )
    assert refs(relevant_passages([F01_FIX, other_fix], subject)) == [F01_FIX.ref]


# --- past incidents -------------------------------------------------------------------------


def past(ref: str, summary: str, *reasons: str, title: str = "t") -> PastIncident:
    return PastIncident(ref, title, summary, "database", reasons=list(reasons))


def test_a_past_incident_that_only_shares_the_table_is_dropped() -> None:
    subject = Subject(text=ORA_00001, entity="INV_SUPPLY")
    same_table = past("INC-F01-1", "502 Bad Gateway on INV_SUPPLY", "same table INV_SUPPLY")
    same_rule = past("INC-F20-2", "dups", "same rule F20", "same table INV_SUPPLY")
    similar = past("fix:3", "ORA-00001 on a load", "similar error text (0.52)")
    same_code = past("INC-U01-4", "ORA-00001 on a key", "same table INV_SUPPLY")
    kept = relevant_incidents([same_table, same_rule, similar, same_code], subject)
    assert [i.ref for i in kept] == ["INC-F20-2", "fix:3", "INC-U01-4"]


def test_without_text_to_compare_no_past_incident_is_dropped() -> None:
    only_table = past("INC-F01-1", "502", "same table X")
    assert relevant_incidents([only_table], Subject(text=" ")) == [only_table]
    narrowed = narrow_past(PastIncidents([only_table], note="n"), Subject(text="ORA-1 x"))
    assert (narrowed.incidents, narrowed.note) == ([], "n")


# --- the model is shown, and may cite, only what is left ------------------------------------


def test_with_nothing_relevant_the_schema_allows_no_citation_and_the_prompt_says_so() -> None:
    context = unknown()
    context.evidence = [ORA_00001]
    context.entity = "GL_CODE_COMBINATIONS"
    context.knowledge = narrow(Knowledge(passages=[F19_CATALOG, F19_FIX]), context.subject())
    assert context.citation_ids == set()
    assert draft_schema(context)["properties"]["citations"]["maxItems"] == 0
    assert not valid(draft_schema(context), {"citations": ["c1"]} | _base())
    sent = "\n".join(m.content for m in build_explain_messages(context, []))
    assert "(none found)" in sent and "nothing about this error" in sent


def test_the_passages_the_model_reads_name_their_runbook_section() -> None:
    context = f04()
    context.knowledge = Knowledge(passages=[RUNBOOK_F22])
    sent = "\n".join(m.content for m in build_explain_messages(context, []))
    assert "F22 LOADERERROR with an unknown cause" in sent


def _base() -> dict[str, Any]:
    return {
        "cause": "It could not be read.",
        "steps": ["Look at the lines."],
        "risks": [],
        "recommended_actions": [],
        "confidence": 0.3,
    }


def explained(**changes: Any) -> dict[str, Any]:
    return (
        _base()
        | {
            "citations": [],
            "timeline": ["It failed."],
            "likely_causes": [{"cause": "A key clashed.", "evidence": ["e1"]}],
        }
        | changes
    )


def test_every_likely_cause_must_point_at_a_line_when_there_are_lines() -> None:
    context = unknown()
    context.evidence = [ORA_00001]
    schema = explain_schema(context)
    assert valid(schema, explained())
    guess = {"cause": "An earlier extraction failed.", "evidence": []}
    assert not valid(schema, explained(likely_causes=[guess]))


def test_with_no_lines_a_likely_cause_may_point_at_none() -> None:
    context = unknown()
    context.evidence = []
    guess = {"cause": "An earlier extraction failed.", "evidence": []}
    assert valid(explain_schema(context), explained(likely_causes=[guess]))


# --- the tools and the gathered context, against PostgreSQL ---------------------------------


def kb_answering(
    session_factory: async_sessionmaker[AsyncSession], *passages: Passage
) -> KnowledgeService:
    """A knowledge base that answers every search with `passages`, as kb always has some."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            body = [
                {
                    "citation_id": p.citation_id,
                    "chunk_id": str(uuid.uuid4()),
                    "document_id": str(uuid.uuid4()),
                    "external_ref": p.ref,
                    "title": p.title,
                    "doc_type": p.kind,
                    "heading_path": p.heading or "",
                    "content": p.content,
                    "score": 0.03,
                }
                for p in passages
            ]
            return httpx.Response(200, json={"passages": body, "stats": {}})
        return httpx.Response(200, json=[])

    client = KnowledgeClient(base_url="http://kb.test", transport=httpx.MockTransport(handler))
    return KnowledgeService(session_factory, client=client, timeout_seconds=1)


async def ora_00001_context(
    session_factory: async_sessionmaker[AsyncSession], service: KnowledgeService
) -> SolutionContext:
    incident_id, _ = await raise_incident(
        session_factory,
        rule="U01",
        entity="GL_CODE_COMBINATIONS",
        summary=ORA_00001,
        diagnostic_pack={
            "evidence": [
                {
                    "time": datetime.now(UTC).isoformat(),
                    "line": ORA_00001,
                    "level": "error",
                    "component": "ritesync-loader",
                }
            ]
        },
    )
    context = await gather_context(session_factory, service, uuid.UUID(incident_id))
    assert context is not None
    return context


async def test_the_gathered_context_leaves_out_what_kb_returned_about_other_faults(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    service = kb_answering(session_factory, F19_CATALOG, F19_FIX, A03)
    context = await ora_00001_context(session_factory, service)
    assert context.knowledge.passages == []
    assert context.citation_ids == set()
    assert context.knowledge.note is not None and "left out" in context.knowledge.note
    assert context.facts()["citation_ids"] == []


async def test_search_knowledge_adds_only_passages_about_the_incident(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    empty = await ora_00001_context(session_factory, kb_answering(session_factory))
    service = kb_answering(session_factory, F19_CATALOG, F20_CATALOG)
    tools = InvestigationTools(session_factory, service)
    answered = await tools.run("search_knowledge", {"query": "unique constraint violated"}, empty)
    # F20's "unique constraint ... duplicate primary keys" is the incident's wording; F19's is not
    assert "catalog:F20" in answered and "F19" not in answered
    assert refs(empty.knowledge.passages) == ["catalog:F20"]
    assert empty.knowledge.passages[0].citation_id == "c1"
    again = await tools.run("search_knowledge", {"query": "unique constraint violated"}, empty)
    assert again.startswith("Nothing new")


async def test_similar_incidents_say_why_each_matched_and_skip_the_ones_that_only_share_the_table(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    context = await ora_00001_context(session_factory, kb_answering(session_factory))
    await raise_incident(
        session_factory,
        rule="F01",
        entity="GL_CODE_COMBINATIONS",
        summary="502 Bad Gateway on one table",
    )
    tools = InvestigationTools(session_factory, kb_answering(session_factory))
    answered = await tools.run("similar_incidents", {"text": ORA_00001}, context)
    assert answered.startswith("No similar past incidents")


async def test_the_client_keeps_a_passages_heading_so_a_runbook_section_names_its_fault() -> None:
    service = kb_answering(None, RUNBOOK_F22)  # type: ignore[arg-type]
    found = await service.client.search(uuid.uuid4(), "LOADERERROR")
    assert [p.heading for p in found] == [
        "RiteSync fault runbook > F22 LOADERERROR with an unknown cause"
    ]
    assert rules_of(found[0]) == {"F22"}
