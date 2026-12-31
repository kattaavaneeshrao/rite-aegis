from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aegis_kb.domain import DocFormat, DocStatus, DocType, DocumentRef, RawDocument, Source, SourceKind
from aegis_kb.errors import ConnectorError, ValidationFailed
from aegis_kb.ingest import SyncAborted, SyncCancelled, sync_source
from aegis_kb.sources import FilesystemConnector, build_connector, record_to_raw
from aegis_kb.sources.base import Listing, glob_match
from aegis_kb.sources.git import GitConnector
from tests.unit.conftest import Env

DOC = "# {name}\n\n{name} explains how the extractor retries a failed table after a short wait."


def write(root: Path, rel: str, text: str | None = None) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text if text is not None else DOC.format(name=rel), encoding="utf-8")
    return p


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "kb"
    r.mkdir()
    return r


def fs_source(env: Env, root: Path, **cfg: Any) -> Source:
    env.source.config = {"root": str(root), **cfg}
    return env.source


def connector(env: Env, root: Path, **cfg: Any) -> FilesystemConnector:
    return FilesystemConnector(fs_source(env, root, **cfg), [root.parent])


class Spy:
    """Wraps a connector and counts fetches."""

    def __init__(self, inner: Any) -> None:
        self.inner, self.fetched = inner, []

    async def list_documents(self, cursor: Any) -> Listing:
        return await self.inner.list_documents(cursor)  # type: ignore[no-any-return]

    async def fetch(self, ref: DocumentRef) -> RawDocument:
        self.fetched.append(ref.external_ref)
        return await self.inner.fetch(ref)  # type: ignore[no-any-return]


async def run(env: Env, conn: Any, **kw: Any) -> Any:
    if await env.repo.get_source(env.product, env.source.source_id) is None:
        await env.repo.create_source(env.source)
    return await sync_source(env.pipeline, env.repo, env.settings, env.source, conn, **kw)


# ------------------------------------------------------------------------------- filesystem connector


async def test_filesystem_listing_filters_and_types(env: Env, root: Path) -> None:
    write(root, "a.md")
    write(root, "fusion/b.md")
    write(root, "manuals/c.txt")
    write(root, "drafts/skip.md")
    write(root, "image.png", "binary-ish")  # unsupported: not listed
    write(root, ".git/config", "x")
    c = connector(
        env,
        root,
        exclude=["drafts/**"],
        doc_type_by_glob={"manuals/**": "manual"},
        component_ids_by_glob={"fusion/**": ["fusion-bip"]},
    )
    listing = await c.list_documents(None)
    assert listing.complete and [r.external_ref for r in listing.refs] == [
        "a.md",
        "fusion/b.md",
        "manuals/c.txt",
    ]
    assert all(r.revision and ":" in r.revision for r in listing.refs)
    raws = {r.external_ref: await c.fetch(r) for r in listing.refs}
    assert raws["manuals/c.txt"].doc_type is DocType.MANUAL and raws["a.md"].doc_type is DocType.RUNBOOK
    assert raws["fusion/b.md"].component_ids == ["fusion-bip"] and raws["a.md"].format is DocFormat.MARKDOWN


async def test_filesystem_include_patterns_and_size_limit(env: Env, root: Path) -> None:
    write(root, "a.md")
    write(root, "b.txt")
    write(root, "big.md", "x" * 500)
    c = connector(env, root, include=["**/*.md"], max_file_bytes=300)
    assert [r.external_ref for r in (await c.list_documents(None)).refs] == ["a.md"]


async def test_symlink_escaping_the_root_is_ignored(env: Env, root: Path, tmp_path: Path) -> None:
    secret = tmp_path / "outside.md"
    secret.write_text("# secret\n\ntop secret content here")
    write(root, "ok.md")
    try:
        os.symlink(secret, root / "link.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privileges on this platform")
    refs = (await connector(env, root).list_documents(None)).refs
    assert [r.external_ref for r in refs] == ["ok.md"]
    with pytest.raises(ConnectorError):
        await connector(env, root).fetch(DocumentRef(external_ref="../outside.md"))


def test_root_must_be_inside_an_allowed_directory(env: Env, root: Path, tmp_path: Path) -> None:
    with pytest.raises(ValidationFailed, match="outside the allowed"):
        FilesystemConnector(fs_source(env, root), [tmp_path / "elsewhere"])
    with pytest.raises(ValidationFailed, match="no filesystem roots"):
        FilesystemConnector(fs_source(env, root), [])
    with pytest.raises(ValidationFailed, match="not a directory"):
        FilesystemConnector(fs_source(env, root / "missing"), [root.parent])
    env.source.config = {}
    with pytest.raises(ValidationFailed, match="needs a 'root'"):
        FilesystemConnector(env.source, [root.parent])
    # ../ tricks resolve to the real path before the check
    with pytest.raises(ValidationFailed, match="outside the allowed"):
        FilesystemConnector(fs_source(env, root / ".." / ".."), [root])


def test_glob_matching() -> None:
    assert glob_match("a/b/c.md", ["**/*.md"]) and glob_match("c.md", ["**/*.md"])
    assert glob_match("drafts/x/y.md", ["drafts/**"]) and not glob_match("other/x.md", ["drafts/**"])


def test_build_connector_rejects_push_only_kinds(env: Env, root: Path) -> None:
    env.source.kind = SourceKind.FIX_HISTORY
    with pytest.raises(ValidationFailed, match="pushing documents"):
        build_connector(env.source, [root])


# ------------------------------------------------------------------------------- sync behaviour


async def test_first_sync_indexes_second_sync_skips_without_fetching(env: Env, root: Path) -> None:
    for n in ("a.md", "b.md", "sub/c.md"):
        write(root, n)
    spy = Spy(connector(env, root))
    r1 = await run(env, spy)
    assert r1.counters["listed"] == 3 and r1.counters["indexed"] == 3 and r1.counters["chunks"] >= 3
    assert sorted(spy.fetched) == ["a.md", "b.md", "sub/c.md"]
    spy.fetched.clear()
    n = env.embedder.texts_embedded
    r2 = await run(env, spy)
    assert r2.counters["skipped_unchanged"] == 3 and spy.fetched == [] and env.embedder.texts_embedded == n
    src = await env.repo.get_source(env.product, env.source.source_id)
    assert src is not None and src.last_sync_at is not None


async def test_only_changed_files_are_reprocessed_and_vanished_ones_tombstoned(env: Env, root: Path) -> None:
    for n in ("a.md", "b.md", "c.md", "d.md"):
        write(root, n)
    spy = Spy(connector(env, root))
    await run(env, spy)
    spy.fetched.clear()
    write(root, "b.md", "# b\n\nCompletely rewritten text about loaders and targets.")
    os.utime(root / "b.md", (1_900_000_000, 1_900_000_000))  # mtime moves even on coarse clocks
    (root / "d.md").unlink()
    write(root, "e.md")
    r = await run(env, spy)
    assert sorted(spy.fetched) == ["b.md", "e.md"]
    assert r.counters["indexed"] == 2 and r.counters["deleted"] == 1 and r.counters["skipped_unchanged"] == 2
    refs = {p["external_ref"] for p in await env.all_payloads()}
    assert refs == {"a.md", "b.md", "c.md", "e.md"}
    d = await env.repo.documents_by_ref(env.product, env.source.source_id)
    assert "d.md" not in d  # tombstoned documents are not listed


async def test_full_resync_reprocesses_everything(env: Env, root: Path) -> None:
    write(root, "a.md")
    spy = Spy(connector(env, root))
    await run(env, spy)
    spy.fetched.clear()
    r = await run(env, spy, full=True)
    assert spy.fetched == ["a.md"] and r.counters["indexed"] == 1


async def test_empty_listing_never_wipes_the_index(env: Env, root: Path) -> None:
    for n in ("a.md", "b.md"):
        write(root, n)
    await run(env, connector(env, root))
    for f in root.glob("*.md"):
        f.unlink()  # e.g. the volume failed to mount
    with pytest.raises(ConnectorError, match="listed no documents"):
        await run(env, connector(env, root))
    assert await env.store.count() >= 2
    r = await run(env, connector(env, root, allow_mass_delete=True))  # an explicit opt-in per source
    assert r.counters["deleted"] == 2 and await env.store.count() == 0


async def test_majority_vanishing_is_refused_too(env: Env, root: Path) -> None:
    for i in range(12):
        write(root, f"d{i}.md")
    await run(env, connector(env, root))
    for i in range(8):
        (root / f"d{i}.md").unlink()
    with pytest.raises(ConnectorError, match="vanished"):
        await run(env, connector(env, root))
    # a small change is fine
    for i in range(8):
        write(root, f"d{i}.md")
    (root / "d11.md").unlink()
    r = await run(env, connector(env, root))
    assert r.counters["deleted"] == 1


async def test_a_failing_document_does_not_stop_the_others(env: Env, root: Path) -> None:
    write(root, "good1.md")
    write(root, "good2.md")
    (root / "broken.pdf").write_bytes(b"%PDF-1.4 nonsense")
    r = await run(env, connector(env, root))
    assert r.counters["indexed"] == 2 and r.counters["dead"] == 1
    assert any(f.startswith("broken.pdf:") for f in r.failures)
    r2 = await run(env, connector(env, root))
    assert r2.counters["skipped_unchanged"] == 3  # dead documents are not retried until they change


async def test_unreadable_file_is_noted_as_failed_not_fatal(env: Env, root: Path) -> None:
    write(root, "ok.md")
    write(root, "gone.md")

    class Flaky(Spy):
        async def fetch(self, ref: DocumentRef) -> RawDocument:
            if ref.external_ref == "gone.md":
                raise ConnectorError("permission denied")
            return await super().fetch(ref)

    r = await run(env, Flaky(connector(env, root)))
    assert (
        r.counters["indexed"] == 1
        and r.counters["failed"] == 1
        and "gone.md: permission denied" in r.failures[0]
    )


async def test_file_deleted_between_listing_and_fetch_is_counted_as_vanished(env: Env, root: Path) -> None:
    write(root, "a.md")
    c = connector(env, root)
    listing = await c.list_documents(None)
    (root / "a.md").unlink()

    class Stale(Spy):
        async def list_documents(self, cursor: Any) -> Listing:
            return listing

    r = await run(env, Stale(c))
    assert r.counters["vanished"] == 1 and r.counters["indexed"] == 0


async def test_listing_failure_aborts_the_sync(env: Env, root: Path) -> None:
    class Down(Spy):
        async def list_documents(self, cursor: Any) -> Listing:
            raise ConnectorError("mount is gone")

    with pytest.raises(SyncAborted, match="listing failed"):
        await run(env, Down(connector(env, root)))


async def test_embedding_outage_aborts_instead_of_failing_every_document(env: Env, root: Path) -> None:
    for i in range(30):
        write(root, f"d{i:02d}.md")
    env.embedder.fail = True
    with pytest.raises(SyncAborted, match="failing"):
        await run(env, connector(env, root))
    recs = await env.repo.documents_by_ref(env.product, env.source.source_id)
    assert 3 <= len(recs) < 30 and all(
        r.attempts == 0 for r in recs.values()
    )  # stopped early, nobody burnt retries
    env.embedder.fail = False
    r = await run(env, connector(env, root))
    assert (
        r.counters["indexed"] + r.counters["skipped_unchanged"] >= 27
    )  # recovers; nothing is permanently failed
    assert not any(
        d.status is DocStatus.DEAD
        for d in (await env.repo.documents_by_ref(env.product, env.source.source_id)).values()
    )


async def test_cancellation_through_the_heartbeat_stops_the_sync(env: Env, root: Path) -> None:
    for i in range(40):
        write(root, f"d{i:02d}.md")
    beats: list[dict[str, int]] = []

    async def heartbeat(c: dict[str, int]) -> bool:
        beats.append(c)
        return False  # the run was cancelled

    with pytest.raises(SyncCancelled):
        await run(env, connector(env, root), heartbeat=heartbeat)
    assert len(beats) == 1
    assert (await env.repo.get_source(env.product, env.source.source_id)).cursor is None  # type: ignore[union-attr]


async def test_concurrent_syncs_of_one_source_do_not_overlap(env: Env, root: Path) -> None:
    for i in range(6):
        write(root, f"d{i}.md")
    gate = asyncio.Event()

    class Slow(Spy):
        async def fetch(self, ref: DocumentRef) -> RawDocument:
            await gate.wait()
            return await super().fetch(ref)

    first = asyncio.create_task(run(env, Slow(connector(env, root))))
    await asyncio.sleep(0.05)
    second = await run(env, connector(env, root))
    assert second.skipped_locked and not second.counters
    gate.set()
    done = await first
    assert done.counters["indexed"] == 6


async def test_documents_waiting_for_an_acl_are_picked_up_without_a_file_change(env: Env, root: Path) -> None:
    write(root, "a.md")
    env.source.default_acl_groups = []
    r = await run(env, connector(env, root))
    assert r.counters["quarantined"] == 1 and await env.store.count() == 0
    env.source.default_acl_groups = ["ops"]
    r = await run(env, connector(env, root))
    assert r.counters["indexed"] == 1 and await env.store.count() >= 1


async def test_changing_the_pipeline_reindexes_via_the_cheap_skip_check(env: Env, root: Path) -> None:
    write(root, "a.md")
    await run(env, connector(env, root))
    env.pipeline = env.rebuild(chunk_max_tokens=700)  # new fingerprint
    r = await run(env, connector(env, root))
    assert r.counters["indexed"] == 1 and r.counters["skipped_unchanged"] == 0


async def test_record_to_raw_wraps_pushed_records() -> None:
    raw = record_to_raw("fix", {"fix_id": "FIX-1", "component": "loader", "entity_id": "T1"})
    assert (
        raw.external_ref == "fix:FIX-1"
        and raw.format is DocFormat.FIX_RECORD
        and raw.component_ids == ["loader"]
    )
    with pytest.raises(ValidationFailed):
        record_to_raw("nope", {})
    with pytest.raises(ValidationFailed):
        record_to_raw("fix", {"title": "no id"})


# ------------------------------------------------------------------------------- git connector


def git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


@pytest.fixture
def repo_dir(tmp_path: Path) -> Path:
    r = tmp_path / "svc"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    write(
        r,
        "loader/run.py",
        "def requeue(table):\n    return table\n\nclass Loader:\n    def go(self):\n        return 1\n",
    )
    write(r, "README.md", "# Service\n\nThe loader service consumes load messages from Kafka.")
    write(r, "node_modules/x.js", "function a(){}")
    write(r, "data.bin", "binary")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


def git_source(env: Env, repo_dir: Path, **cfg: Any) -> Source:
    env.source.kind = SourceKind.GIT
    env.source.config = {"repo": str(repo_dir), **cfg}
    return env.source


async def test_git_sync_indexes_code_by_symbol_and_tracks_commits(env: Env, repo_dir: Path) -> None:
    conn = GitConnector(
        git_source(
            env,
            repo_dir,
            url_template="https://git.example/-/blob/{commit}/{path}",
            component_ids_by_glob={"loader/**": ["loader"]},
        ),
        [repo_dir.parent],
    )
    r = await run(env, conn)
    assert r.counters["indexed"] == 2  # run.py + README.md; node_modules and .bin are excluded
    payloads = {p["heading_path"]: p for p in await env.all_payloads()}
    assert "loader/run.py::requeue" in payloads and "loader/run.py::Loader" in payloads
    p = payloads["loader/run.py::requeue"]
    commit = git(repo_dir, "rev-parse", "HEAD")
    assert p["doc_type"] == "code" and p["component_ids"] == ["loader"] and p["version"] == commit[:12]
    assert p["url"] == f"https://git.example/-/blob/{commit}/loader/run.py"
    readme = next(p for p in await env.all_payloads() if p["external_ref"] == "README.md")
    assert readme["doc_type"] == "manual"

    spy = Spy(GitConnector(git_source(env, repo_dir), [repo_dir.parent]))
    r = await run(env, spy)
    assert (
        spy.fetched == [] and r.counters["skipped_unchanged"] == 2
    )  # blob shas unchanged: nothing is even read

    write(repo_dir, "loader/run.py", "def requeue(table, n=3):\n    return table * n\n")
    write(repo_dir, "loader/new.py", "def fresh():\n    return 1\n")
    git(repo_dir, "rm", "-q", "README.md")
    git(repo_dir, "add", "-A")
    git(repo_dir, "commit", "-q", "-m", "change")
    spy = Spy(GitConnector(git_source(env, repo_dir), [repo_dir.parent]))
    r = await run(env, spy)
    assert sorted(spy.fetched) == ["loader/new.py", "loader/run.py"]
    assert r.counters["indexed"] == 2 and r.counters["deleted"] == 1
    sigs = {p["extra"].get("signature") for p in await env.all_payloads()}
    assert "def requeue(table, n=3):" in sigs and "def requeue(table):" not in sigs
    assert not any(p["external_ref"] == "README.md" for p in await env.all_payloads())


async def test_git_connector_validates_config(env: Env, repo_dir: Path, tmp_path: Path) -> None:
    with pytest.raises(ValidationFailed, match="invalid branch"):
        GitConnector(git_source(env, repo_dir, branch="--upload-pack=evil"), [repo_dir.parent])
    with pytest.raises(ValidationFailed, match="outside the allowed"):
        GitConnector(git_source(env, repo_dir), [tmp_path / "other"])
    env.source.config = {}
    with pytest.raises(ValidationFailed, match="needs a 'repo'"):
        GitConnector(env.source, [repo_dir.parent])
    bad = GitConnector(git_source(env, repo_dir, branch="no-such-branch"), [repo_dir.parent])
    with pytest.raises(ConnectorError, match="git rev-parse failed"):
        await bad.list_documents(None)
