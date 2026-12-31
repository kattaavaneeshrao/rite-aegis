"""The provider registry: how a name in the environment becomes an embedder, reranker, vector store ...

Covers resolution (built-ins, entry points, plugins, dotted paths), the start-up checks (unknown name, dev-only
part in production, missing optional dependency), how build_services uses the registry, `EMBED_DIM=0`, and the
`providers` and `doctor` commands."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from aegis_kb import providers
from aegis_kb.cli import app
from aegis_kb.config import Settings, get_settings
from aegis_kb.doctor import render, run_doctor
from aegis_kb.embedding import FakeEmbedder
from aegis_kb.embedding.batching import BatchingEmbedder
from aegis_kb.errors import ProviderError
from aegis_kb.providers import registry
from aegis_kb.services import build_services
from aegis_kb.vectorstore import MemoryVectorStore

runner = CliRunner()

LOCAL = {
    "env": "local",
    "vector_backend": "memory",
    "metadata_backend": "memory",
    "embed_backend": "fake",
    "embed_dim": 64,
    "auth_disabled": True,
}


def settings(**kw: Any) -> Settings:
    return Settings(**{**LOCAL, **kw})  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    """A test may register providers; none of them may outlive it."""
    before = dict(registry._added)
    yield
    registry._added.clear()
    registry._added.update(before)


# ------------------------------------------------------------------------------------------ resolution


def test_every_kind_lists_its_built_in_providers() -> None:
    assert {"tei", "openai", "ollama", "cohere", "local", "fake"} <= set(providers.names("embedder"))
    assert {"tei", "cohere", "jina", "voyage", "http", "local", "fake", "none"} <= set(
        providers.names("reranker")
    )
    assert {"qdrant", "pgvector", "memory"} <= set(providers.names("vector_store"))
    assert {"local", "s3", "memory"} <= set(providers.names("object_store"))
    assert {"pg", "memory"} <= set(providers.names("metadata_repo"))


def test_names_are_case_insensitive_and_trimmed() -> None:
    assert providers.get("embedder", "  TEI ").name == "tei"


def test_an_unknown_name_lists_the_valid_ones_and_the_variable_to_set() -> None:
    with pytest.raises(ProviderError) as e:
        providers.get("vector_store", "milvus")
    msg = e.value.detail
    assert "milvus" in msg and "qdrant" in msg and "pgvector" in msg and "AEGIS_KB_VECTOR_BACKEND" in msg
    assert e.value.extra["available"] == providers.names("vector_store")


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(ProviderError):
        providers.register("widget", "x", lambda s, c: None, summary="x")  # type: ignore[arg-type]


def test_every_built_in_target_imports_or_says_what_is_missing() -> None:
    """A typo in builtin.py must fail here, not in someone's deployment. Providers whose modules are written by
    other tasks are skipped only if their module does not exist yet."""
    for kind in providers.KINDS:
        for p in providers.providers(kind):
            try:
                factory = p.load()
            except ProviderError as exc:
                pytest.fail(f"{kind}/{p.name}: {exc.detail}")
            assert callable(factory)


def test_a_plugin_registers_with_the_decorator_and_is_selected_by_name() -> None:
    @providers.provider("embedder", "my-embedder", summary="a plugin", settings=("EMBED_URL",))
    def make(settings: Settings, ctx: providers.BuildContext) -> FakeEmbedder:
        return FakeEmbedder(dim=8, model="plugin-model")

    prov = providers.get("embedder", "My-Embedder")
    assert not prov.builtin and prov.summary == "a plugin"
    assert prov.load() is make


def test_registering_a_name_twice_is_an_error_unless_it_is_a_replacement() -> None:
    providers.register("embedder", "dup", lambda s, c: None, summary="one")
    with pytest.raises(ProviderError, match="already registered"):
        providers.register("embedder", "dup", lambda s, c: None, summary="two")
    providers.register("embedder", "dup", lambda s, c: None, summary="two", replace=True)
    assert providers.get("embedder", "dup").summary == "two"


def test_a_built_in_cannot_be_shadowed_by_accident() -> None:
    with pytest.raises(ProviderError, match="already registered"):
        providers.register("vector_store", "qdrant", lambda s, c: None, summary="mine")


def test_a_dotted_path_needs_no_registration() -> None:
    prov = providers.get("embedder", "aegis_kb.embedding.fake:FakeEmbedder")
    assert prov.name == "aegis_kb.embedding.fake:FakeEmbedder" and not prov.builtin
    with pytest.raises(ProviderError, match="from_settings"):
        prov.load()  # a class without from_settings is refused with the reason


def test_a_dotted_path_to_a_missing_module_says_so() -> None:
    with pytest.raises(ProviderError, match="cannot import"):
        providers.get("embedder", "no_such_package.mod:Thing").load()


def test_entry_points_are_discovered(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = importlib.metadata.EntryPoint(
        name="acme", value="aegis_kb.providers.factories:no_reranker", group="aegis_kb.rerankers"
    )
    real = importlib.metadata.entry_points

    def fake(**kw: Any) -> Any:
        return [ep] if kw.get("group") == "aegis_kb.rerankers" else real(**kw)

    monkeypatch.setattr(importlib.metadata, "entry_points", fake)
    monkeypatch.setattr(registry, "_entry_points_loaded", False)
    monkeypatch.setattr(registry, "_entry_points", {})
    assert "acme" in providers.names("reranker")
    assert providers.get("reranker", "acme").load() is providers.get("reranker", "none").load()


def test_plugin_modules_are_imported_once_and_register_themselves(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = types.ModuleType("acme_kb_plugin")
    calls: list[int] = []

    def register_all() -> None:
        calls.append(1)
        providers.register("vector_store", "acme-store", lambda s, c: MemoryVectorStore(), summary="acme")

    register_all.__name__ = "x"
    monkeypatch.setitem(sys.modules, "acme_kb_plugin", mod)
    monkeypatch.setattr(mod, "__getattr__", lambda name: None, raising=False)
    # importing the module is what registers: emulate that with an import hook
    registry._plugins_loaded.discard("acme_kb_plugin")
    monkeypatch.setattr(registry.importlib, "import_module", lambda name: register_all() or mod)
    providers.load_plugins(["acme_kb_plugin", "acme_kb_plugin"])
    providers.load_plugins(["acme_kb_plugin"])
    assert calls == [1] and "acme-store" in providers.names("vector_store")


def test_a_plugin_module_that_cannot_be_imported_names_the_variable() -> None:
    with pytest.raises(ProviderError, match="PLUGINS"):
        providers.load_plugins(["definitely_not_a_module_xyz"])


# ----------------------------------------------------------------------------------------- settings


def test_settings_reject_an_unknown_backend_with_the_valid_names() -> None:
    with pytest.raises(ValidationError, match=r"unknown vector store 'milvus'.*qdrant"):
        settings(vector_backend="milvus")


def test_dev_only_parts_are_refused_outside_local_and_dev() -> None:
    for kw in ({"vector_backend": "memory"}, {"embed_backend": "fake"}, {"metadata_backend": "memory"}):
        with pytest.raises(ValidationError, match="local/dev only"):
            Settings(**{**LOCAL, "env": "prod", "jwt_secret": "x" * 32, "auth_disabled": False, **kw})  # type: ignore[arg-type]


def test_the_dimension_defaults_to_ask_the_model_except_for_tei() -> None:
    assert (
        settings(embed_backend="fake").embed_dim == 64
    )  # the helper sets it; "fake" keeps an explicit value
    assert (
        Settings(
            env="local",
            vector_backend="memory",
            metadata_backend="memory",
            auth_disabled=True,
            embed_backend="openai",
        ).embed_dim
        == 0
    )  # type: ignore[arg-type]
    assert (
        Settings(
            env="local",
            vector_backend="memory",
            metadata_backend="memory",
            auth_disabled=True,
            embed_backend="tei",
        ).embed_dim
        == 1024
    )  # type: ignore[arg-type]
    explicit = Settings(
        env="local",
        vector_backend="memory",
        metadata_backend="memory",
        auth_disabled=True,
        embed_backend="openai",
        embed_dim=1536,
    )  # type: ignore[arg-type]
    assert explicit.embed_dim == 1536  # an explicit value is never replaced


def test_rerank_enabled_needs_a_real_reranker() -> None:
    with pytest.raises(ValidationError, match="RERANK_BACKEND is none"):
        settings(rerank_enabled=True, rerank_backend="none")


def test_plugins_setting_accepts_a_comma_separated_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(providers, "load_plugins", lambda mods: None)
    monkeypatch.setenv("AEGIS_KB_PLUGINS", "a.b, c.d ,")
    assert Settings(**LOCAL).plugins == ["a.b", "c.d"]  # type: ignore[arg-type]


def test_json_options_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AEGIS_KB_EMBED_OPTIONS", '{"dimensions": 512}')
    monkeypatch.setenv("AEGIS_KB_EMBED_API_KEY", "sk-secret")
    s = Settings(**LOCAL)  # type: ignore[arg-type]
    assert s.embed_options == {"dimensions": 512}
    assert "sk-secret" not in s.model_dump_json()  # secrets are masked in dumps


def test_validation_messages_use_the_configured_prefix() -> None:
    code = "from aegis_kb.config import Settings; Settings(env='prod')"
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("AEGIS_KB_", "KB_"))},
        "KB_ENV_PREFIX": "MYAPP_KB_",
    }
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert (
        out.returncode != 0
        and "MYAPP_KB_JWT_SECRET is required" in out.stderr
        and "AEGIS_KB_" not in out.stderr
    )


def test_the_env_prefix_can_be_changed_for_another_application() -> None:
    code = "from aegis_kb.config import Settings; s = Settings(); print(s.env, s.embed_dim)"
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("AEGIS_KB_", "KB_"))},
        "KB_ENV_PREFIX": "MYAPP_KB_",
        "MYAPP_KB_ENV": "prod",  # prod needs a secret, and the message must name the variable with this prefix
        "MYAPP_KB_EMBED_DIM": "384",
        "MYAPP_KB_JWT_SECRET": "s" * 32,
        "MYAPP_KB_METADATA_BACKEND": "pg",
        "MYAPP_KB_VECTOR_BACKEND": "qdrant",
        "MYAPP_KB_EMBED_BACKEND": "tei",
        "AEGIS_KB_EMBED_DIM": "1",  # ignored: the prefix says which variables belong to this application
    }
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["prod", "384"]


# ----------------------------------------------------------------------------------------- build


async def test_build_services_uses_the_registry_and_a_plugin_vector_store() -> None:
    built: list[str] = []

    @providers.provider("vector_store", "spy-store", summary="memory store that records its creation")
    def make(s: Settings, ctx: providers.BuildContext) -> MemoryVectorStore:
        built.append("store")
        return MemoryVectorStore()

    svc = await build_services(settings(vector_backend="spy-store"))
    assert built == ["store"] and isinstance(svc.store, MemoryVectorStore)
    await svc.aclose()


async def test_a_dotted_path_provider_works_end_to_end() -> None:
    svc = await build_services(settings(vector_backend="tests.unit.test_providers:store_from_settings"))
    assert isinstance(svc.store, MemoryVectorStore)
    await svc.aclose()


def store_from_settings(settings: Settings, ctx: providers.BuildContext) -> MemoryVectorStore:
    return MemoryVectorStore()


async def test_a_failure_while_building_closes_what_was_already_built() -> None:
    closed: list[str] = []

    @providers.provider("embedder", "closing-embedder", summary="records its close")
    def make(s: Settings, ctx: providers.BuildContext) -> FakeEmbedder:
        async def close() -> None:
            closed.append("embedder")

        ctx.on_close(close)
        return FakeEmbedder(dim=64)

    @providers.provider("vector_store", "broken-store", summary="fails to build")
    def broken(s: Settings, ctx: providers.BuildContext) -> Any:
        raise ProviderError("set AEGIS_KB_PGVECTOR_URL")

    with pytest.raises(ProviderError, match="PGVECTOR_URL"):
        await build_services(settings(embed_backend="closing-embedder", vector_backend="broken-store"))
    assert closed == ["embedder"]


async def test_dimension_zero_asks_the_model_and_every_part_uses_the_answer() -> None:
    svc = await build_services(settings(embed_dim=0))
    assert svc.settings.embed_dim == 64 and svc.embedder.dim == 64
    await svc.aclose()


class _LearningEmbedder(BatchingEmbedder):
    """A network-style embedder that only learns its size from the first answer."""

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        return self._finish([[1.0, 2.0, 2.0] for _ in batch], len(batch))


async def test_a_batching_embedder_with_dimension_zero_is_learned_before_the_store_is_built() -> None:
    providers.register(
        "embedder",
        "learner",
        lambda s, c: _LearningEmbedder(model="m", version=1, dim=s.embed_dim),
        summary="learns dim",
    )
    svc = await build_services(settings(embed_backend="learner", embed_dim=0))
    assert svc.settings.embed_dim == 3 and svc.embedder.dim == 3
    await svc.aclose()


async def test_an_explicit_dimension_that_disagrees_with_the_model_is_caught_at_start() -> None:
    providers.register("embedder", "wide", lambda s, c: FakeEmbedder(dim=32), summary="32 dimensions")
    with pytest.raises(ProviderError, match=r"EMBED_DIM is 64 but .* 32-dimensional"):
        await build_services(settings(embed_backend="wide", embed_dim=64))


async def test_the_reranker_is_only_built_when_enabled() -> None:
    built: list[str] = []
    providers.register("reranker", "spy", lambda s, c: built.append("r") or None, summary="spy")
    svc = await build_services(settings(rerank_backend="spy", rerank_enabled=False))
    assert built == [] and svc.reranker is None
    svc = await build_services(settings(rerank_backend="spy", rerank_enabled=True))
    assert built == ["r"]


async def test_a_provider_missing_its_optional_package_says_how_to_install_it() -> None:
    providers.register(
        "embedder",
        "needs-extra",
        lambda s, c: FakeEmbedder(),
        summary="x",
        requires=("definitely_not_installed_pkg",),
        extra="local",
    )
    with pytest.raises(ProviderError, match=r"definitely_not_installed_pkg.*aegis-kb\[local\]"):
        await providers.build("embedder", "needs-extra", settings(), providers.BuildContext())


# ----------------------------------------------------------------------------------------- doctor


async def test_doctor_passes_on_the_in_memory_stack() -> None:
    checks = await run_doctor(settings(rerank_enabled=True, rerank_backend="fake", object_backend="memory"))
    by = {c.part: c for c in checks}
    assert not any(c.failed for c in checks), render(checks)
    assert by["embedder"].status == "ok" and "64 dimensions" in by["embedder"].detail
    assert by["reranker"].status == "ok" and by["vector_store"].status == "ok"


async def test_doctor_skips_the_reranker_when_it_is_off() -> None:
    checks = await run_doctor(settings(object_backend="memory"))
    assert {c.part: c.status for c in checks}["reranker"] == "skip"


async def test_doctor_reports_a_dimension_mismatch_and_still_checks_the_rest() -> None:
    providers.register("embedder", "wide", lambda s, c: FakeEmbedder(dim=32), summary="32 dimensions")
    checks = await run_doctor(settings(embed_backend="wide", embed_dim=64, object_backend="memory"))
    by = {c.part: c for c in checks}
    assert (
        by["embedder"].failed
        and "produces 32-dimensional vectors but EMBED_DIM is 64" in by["embedder"].detail
    )
    assert by["vector_store"].status == "ok" and by["metadata_repo"].status == "ok"


async def test_doctor_names_the_part_that_cannot_be_built() -> None:
    def broken(s: Settings, ctx: providers.BuildContext) -> Any:
        raise ProviderError("set AEGIS_KB_PGVECTOR_URL")

    providers.register("vector_store", "broken", broken, summary="x")
    checks = await run_doctor(settings(vector_backend="broken", object_backend="memory"))
    failed = [c for c in checks if c.failed]
    assert [c.part for c in failed] == ["vector_store"] and "PGVECTOR_URL" in failed[0].detail


async def test_doctor_warns_when_related_text_does_not_score_higher() -> None:
    class Constant:
        model, version, dim = "const", 1, 4

        async def embed(self, texts: list[str], **kw: Any) -> list[list[float]]:
            return [[0.5, 0.5, 0.5, 0.5] for _ in texts]

        async def embed_query(self, q: str) -> list[float]:
            return [0.5] * 4

    providers.register("embedder", "const", lambda s, c: Constant(), summary="same vector for everything")
    checks = await run_doctor(settings(embed_backend="const", embed_dim=4, object_backend="memory"))
    emb = next(c for c in checks if c.part == "embedder")
    assert emb.status == "warn" and "wrong model" in emb.detail


# ----------------------------------------------------------------------------------------- cli


@pytest.fixture
def memory_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for k, v in {
        "ENV": "local",
        "VECTOR_BACKEND": "memory",
        "METADATA_BACKEND": "memory",
        "OBJECT_BACKEND": "memory",
        "EMBED_BACKEND": "fake",
        "EMBED_DIM": "64",
        "AUTH_DISABLED": "true",
    }.items():
        monkeypatch.setenv(f"AEGIS_KB_{k}", v)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_providers_command_marks_the_selected_ones(memory_env: None) -> None:
    out = runner.invoke(app, ["providers", "--kind", "embedder"])
    assert out.exit_code == 0, out.output
    lines = out.output.splitlines()
    assert any(line.startswith(" * fake") for line in lines)
    assert (
        any(line.lstrip().startswith("openai") for line in lines) and "AEGIS_KB_EMBED_API_KEY" in out.output
    )


def test_providers_command_as_json(memory_env: None) -> None:
    rows = json.loads(runner.invoke(app, ["providers", "--json"]).output)
    selected = {(r["kind"], r["name"]) for r in rows if r["selected"]}
    assert selected == {
        ("embedder", "fake"),
        ("reranker", "tei"),
        ("vector_store", "memory"),
        ("object_store", "memory"),
        ("metadata_repo", "memory"),
    }
    local = next(r for r in rows if (r["kind"], r["name"]) == ("embedder", "local"))
    assert local["install"] == "pip install 'aegis-kb[local]'" and local["installed"] is False


def test_providers_command_rejects_an_unknown_kind(memory_env: None) -> None:
    assert runner.invoke(app, ["providers", "--kind", "widget"]).exit_code != 0


def test_providers_command_still_lists_when_the_environment_is_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AEGIS_KB_VECTOR_BACKEND", "milvus")
    get_settings.cache_clear()
    out = runner.invoke(app, ["providers", "--kind", "vector_store"])
    assert out.exit_code == 0 and "pgvector" in out.output


def test_doctor_command_exit_code_follows_the_checks(
    memory_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok = runner.invoke(app, ["doctor"])
    assert ok.exit_code == 0 and "embedder" in ok.output and "FAIL" not in ok.output
    monkeypatch.setenv(
        "AEGIS_KB_EMBED_DIM", "32"
    )  # the fake embedder follows EMBED_DIM, so force a mismatch instead
    providers.register("embedder", "wide2", lambda s, c: FakeEmbedder(dim=16), summary="16")
    monkeypatch.setenv("AEGIS_KB_EMBED_BACKEND", "wide2")
    get_settings.cache_clear()
    bad = runner.invoke(app, ["doctor"])
    assert bad.exit_code == 1 and "FAIL" in bad.output


def test_settings_check_shows_the_selected_providers(memory_env: None) -> None:
    data = json.loads(runner.invoke(app, ["settings-check"]).output)
    assert data["providers"]["vector_store"] == "memory" and "embed_api_key" in data
