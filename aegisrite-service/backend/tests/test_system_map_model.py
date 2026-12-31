"""The System Map's model (story M-01, system-map-design.md): component types and their settings,
safe addresses, the document an Admin saves, when a test counts, and encrypted secrets."""

import json
from typing import Any

import pytest
from cryptography.fernet import Fernet

from app.core.config import settings
from app.integrations.addresses import check_host, check_url
from app.integrations.document import (
    DocumentError,
    MapDocument,
    changes,
    check_component,
    check_document,
    empty_document,
    fingerprint,
    readiness,
)
from app.integrations.secrets import SecretBox, SecretsUnavailableError, hint
from app.integrations.types import TYPES, clean_values, missing

LOKI = {
    "url": "https://loki.example.com:3100",
    "selector": '{job="rite-sync"}',
    "auth": "Bearer token",
}


def document(*components: dict[str, Any], links: list[dict[str, Any]] | None = None) -> MapDocument:
    body = empty_document()
    body["components"] += list(components)
    body["links"] = links or []
    return MapDocument.model_validate(body)


def loki(values: dict[str, Any] | None = None, cid: str = "c-loki") -> dict[str, Any]:
    return {
        "id": cid,
        "type": "loki",
        "name": "Loki (DEV)",
        "x": 900,
        "y": 120,
        "values": values or dict(LOKI),
    }


# --- Types and their settings ---


def test_every_type_describes_itself_for_the_palette() -> None:
    palette = json.loads(json.dumps([t.public() for t in TYPES.values()]))
    keys = {t["key"] for t in palette}
    assert {"loki", "kb", "actions", "teams", "email", "grafana", "ticketing"} <= keys
    assert "llm" not in keys  # models are chosen per agent in the console (story M-05)
    assert {"app", "database", "bus", "sftp", "saas", "aegis"} <= keys
    needs = {t["need"] for t in palette if t["need"]}
    assert needs == {"log", "actions", "notify"}  # kb is Aegis's own, set up in .env


def test_values_are_typed_and_secrets_never_travel_in_them() -> None:
    values, problems = clean_values(
        TYPES["email"],
        {"port": "587", "recipients": "a@rite.digital, b@rite.digital", "security": "TLS"},
    )
    assert values == {
        "port": 587,
        "recipients": ["a@rite.digital", "b@rite.digital"],
        "security": "TLS",
        "min_priority": "High",  # the Email box's default (it tells High and above)
    }
    assert problems == []

    _, refused = clean_values(TYPES["loki"], {"token": "abc", "color": "red", "auth": "Kerberos"})
    assert any("secrets are set on their own" in p for p in refused)
    assert any("color: not a setting" in p for p in refused)
    assert any("Authentication: one of" in p for p in refused)


def test_a_required_setting_counts_only_when_it_is_shown() -> None:
    values, _ = clean_values(TYPES["loki"], {**LOKI, "auth": "Basic"})
    assert missing(TYPES["loki"], values, set()) == ["Username", "Password"]
    values, _ = clean_values(TYPES["loki"], {**LOKI, "auth": "None"})
    assert missing(TYPES["loki"], values, set()) == []


# --- Addresses ---


@pytest.mark.parametrize(
    ("url", "refused_because"),
    [
        ("https://loki.example.com:3100", None),
        ("https://10.0.4.12:3100", None),  # private ranges are fine: Loki is often internal
        ("http://llm-host:8000/v1", None),  # allow-listed in .env (here, by the test)
        ("http://loki.example.com", "only https"),
        ("https://169.254.169.254/latest/meta-data", "that kind of address"),
        ("https://metadata.google.internal/", "cloud metadata"),
        ("https://user:pass@loki.example.com", "credentials"),
        ("https://127.0.0.1:9464/", "loopback"),
        ("ftp://loki.example.com", "https://"),
        # More than the address pasted in: refused here, never sent.
        ('https://loki.example.com:3100 Stream selector: {job="x"}', "only the address"),
        ("https://loki.example.com:31oo", "not a URL"),
    ],
)
def test_a_component_may_only_point_at_safe_addresses(
    url: str, refused_because: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "integration_http_allowed_hosts", "llm-host")
    problem = check_url(url)
    if refused_because is None:
        assert problem is None
    else:
        assert problem is not None and refused_because in problem


def test_hosts_are_checked_like_urls() -> None:
    assert check_host("oracle-ctl.rite.internal") is None
    assert check_host("fe80::1") is not None
    assert check_host("db.example.com/../x") is not None


# --- The document ---


def test_a_new_environment_starts_with_only_aegis() -> None:
    body = empty_document()
    assert [c["type"] for c in body["components"]] == ["aegis"]
    assert check_document(MapDocument.model_validate(body)) == {
        **body,
        "components": body["components"],
    }


@pytest.mark.parametrize(
    ("make", "says"),
    [
        (lambda: MapDocument.model_validate({"components": [], "links": []}), "exactly one Aegis"),
        (lambda: document({**loki(), "type": "radar"}), "unknown component type"),
        (lambda: document({**loki(), "id": "aegis"}), "unique"),
        (
            lambda: document(
                {"id": "c-kb1", "type": "kb", "name": "KB 1", "x": 1, "y": 1, "values": {}},
                {"id": "c-kb2", "type": "kb", "name": "KB 2", "x": 2, "y": 2, "values": {}},
            ),
            "at most one Knowledge base",
        ),
        (
            lambda: document(
                loki(), links=[{"id": "l-1", "a": "c-loki", "b": "c-gone", "label": "x"}]
            ),
            "isn't on the map",
        ),
        (
            lambda: document(
                loki(), links=[{"id": "l-1", "a": "c-loki", "b": "c-loki", "label": "x"}]
            ),
            "itself",
        ),
        (
            lambda: document(
                loki(),
                links=[
                    {"id": "l-1", "a": "c-loki", "b": "aegis", "label": "x"},
                    {"id": "l-2", "a": "aegis", "b": "c-loki", "label": "y"},
                ],
            ),
            "already connected",
        ),
    ],
)
def test_a_broken_document_is_refused_with_every_problem(make: Any, says: str) -> None:
    with pytest.raises(DocumentError) as refused:
        check_document(make())
    assert any(says in p for p in refused.value.problems)


# --- When a test counts, and what stops a save ---


def test_a_new_connection_must_pass_its_test_and_any_edit_needs_a_new_one() -> None:
    component = check_document(document(loki()))["components"][1]
    secrets = {"token": "draft:2026-10-18T10:00"}

    untested = check_component(
        component, saved=None, secrets=secrets, secrets_changed=True, test=None
    )
    assert untested.changed and untested.blockers == ["Loki (DEV): test the connection"]

    passed = {"ok": True, "fingerprint": fingerprint(component, secrets)}
    assert (
        check_component(
            component, saved=None, secrets=secrets, secrets_changed=True, test=passed
        ).blockers
        == []
    )

    replaced = {"token": "draft:2026-10-18T10:05"}  # the token was replaced after the test
    assert not check_component(
        component, saved=None, secrets=replaced, secrets_changed=True, test=passed
    ).test_counts


def test_an_unchanged_component_needs_no_new_test_and_a_box_without_an_address_none_at_all() -> (
    None
):
    component = check_document(document(loki()))["components"][1]
    secrets = {"token": "live:2026-10-01"}
    same = check_component(
        component, saved=component, secrets=secrets, secrets_changed=False, test=None
    )
    assert (same.changed, same.blockers) == (False, [])

    database = {
        "id": "c-db",
        "type": "database",
        "name": "Control DB",
        "x": 1,
        "y": 1,
        "values": {"engine": "Oracle"},
    }
    assert (
        check_component(database, saved=None, secrets={}, secrets_changed=False, test=None).blockers
        == []
    )


def test_missing_settings_and_unsafe_addresses_stop_a_save() -> None:
    component = check_document(document(loki({**LOKI, "url": "http://loki.example.com"})))[
        "components"
    ][1]
    check = check_component(component, saved=None, secrets={}, secrets_changed=False, test=None)
    assert check.missing == ["Bearer token"]
    assert any("only https" in b for b in check.blockers)


def test_readiness_names_what_gives_each_need() -> None:
    body = check_document(document(loki()))
    ready = {r["need"]: r["given_by"] for r in readiness(body)}
    assert ready == {"log": ["Loki (DEV)"], "actions": [], "notify": []}


def test_changes_are_said_in_words_for_the_save_dialog_and_the_ledger() -> None:
    before = check_document(document(loki()))
    after = check_document(
        document(
            {**loki(), "x": 950, "values": {**LOKI, "selector": '{job="rs"}'}},
            links=[{"id": "l-1", "a": "c-loki", "b": "aegis", "label": "Reads the logs"}],
        )
    )
    assert changes(before, after) == [
        "Loki (DEV): selector changed",
        "Loki (DEV): moved",
        "connection 'Reads the logs': added",
    ]
    assert changes(None, before) == ["Aegis: added", "Loki (DEV): added"]


# --- Secrets ---


def test_secrets_are_sealed_and_only_their_end_is_ever_shown() -> None:
    box = SecretBox(Fernet.generate_key())
    sealed = box.seal("glsa_supersecret_token_7c2e")
    assert "supersecret" not in sealed
    assert box.open(sealed) == "glsa_supersecret_token_7c2e"
    assert hint("glsa_supersecret_token_7c2e") == "7c2e"
    assert hint("short") == "t"
    with pytest.raises(SecretsUnavailableError):
        SecretBox(Fernet.generate_key()).open(sealed)  # another installation's key
    with pytest.raises(SecretsUnavailableError):
        SecretBox(b"not a key")
