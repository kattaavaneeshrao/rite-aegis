"""The knowledge-base answer is read as Aegis sends it, nulls included."""

import json

from aegis_sdlc.integrations.aegis.knowledge_base import _parse


def test_an_entry_with_null_cause_and_fix_is_read() -> None:
    # found by the e2e run against the real Aegis: a runbook hit has no cause or fix, and Aegis sends them as null
    body = {
        "success": True,
        "data": {
            "results": [
                {
                    "id": "fix:INC-1#Fix",
                    "title": "Total drops the last item",
                    "summary": "s",
                    "cause": None,
                    "fix": None,
                    "pr_url": None,
                    "score": 0.7,
                }
            ]
        },
    }
    (entry,) = _parse(json.dumps(body).encode())
    assert (entry.id, entry.cause, entry.fix, entry.pr_url, entry.score) == (
        "fix:INC-1#Fix",
        "",
        "",
        None,
        0.7,
    )


def test_a_bare_results_list_is_still_read() -> None:
    (entry,) = _parse(
        json.dumps(
            {"results": [{"id": "a", "title": "t", "summary": "s", "cause": "c", "fix": "f", "score": 1}]}
        ).encode()
    )
    assert (entry.cause, entry.fix) == ("c", "f")
