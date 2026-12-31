"""`aegis_ws.py` on a temporary tree: every subcommand, symlink refusal and atomic writes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

import aegis_ws

SCRIPT = Path(aegis_ws.__file__)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for side in ("base", "work"):
        tree = tmp_path / side
        (tree / "src").mkdir(parents=True)
        (tree / "src" / "a.py").write_text("one\ntwo\nthree\n")
        (tree / "README.md").write_text("hello\r\nworld\r\n")
        (tree / ".git").mkdir()
        (tree / ".git" / "HEAD").write_text("ref")
        (tree / "node_modules").mkdir()
        (tree / "node_modules" / "x.js").write_text("one")
    return tmp_path


def call(root: Path, *argv: str, stdin: str = "") -> dict[str, object]:
    code, out, err = aegis_ws.run(list(argv), stdin, root)
    assert code == 0, err
    result: dict[str, object] = json.loads(out)
    return result


def refused(root: Path, *argv: str, stdin: str = "") -> str:
    code, out, err = aegis_ws.run(list(argv), stdin, root)
    assert (code, out) == (1, "")
    code_name: str = json.loads(err)["code"]
    return code_name


def test_tree_lists_files_and_dirs_and_skips_noise_and_links(root: Path) -> None:
    (root / "work" / "link").symlink_to("/etc")
    (root / "work" / "flink").symlink_to(root / "work" / "README.md")
    out = call(root, "tree", "--depth=3")
    assert out["entries"] == [
        {"path": "README.md", "type": "file", "size": 14},
        {"path": "src", "type": "dir", "size": 0},
        {"path": "src/a.py", "type": "file", "size": 14},
    ]
    shallow = call(root, "tree", "--depth=1")
    assert [e["path"] for e in shallow["entries"]] == ["README.md", "src"]  # type: ignore[attr-defined]
    sub = call(root, "tree", "--path=src")
    assert [e["path"] for e in sub["entries"]] == ["src/a.py"]  # type: ignore[attr-defined]
    base = call(root, "tree", "--side=base", "--limit=1")
    assert base["truncated"] is True


def test_tree_refusals(root: Path) -> None:
    assert refused(root, "tree", "--path=../x") == "bad_path"
    assert refused(root, "tree", "--path=nope") == "not_found"
    assert refused(root, "tree", "--path=README.md") == "not_found"
    assert refused(root, "tree", "--depth=0") == "bad_args"
    (root / "work" / "link").symlink_to("/etc")
    assert refused(root, "tree", "--path=link") == "symlink"


def test_read_slices_lines_and_keeps_crlf(root: Path) -> None:
    whole = call(root, "read", "--path=src/a.py")
    assert whole == {
        "path": "src/a.py",
        "start": 1,
        "end": 3,
        "total_lines": 3,
        "content": "one\ntwo\nthree\n",
        "truncated": False,
    }
    part = call(root, "read", "--path=src/a.py", "--start=2", "--end=2")
    assert (part["content"], part["start"], part["end"]) == ("two\n", 2, 2)
    assert call(root, "read", "--path=README.md")["content"] == "hello\r\nworld\r\n"
    assert call(root, "read", "--path=src/a.py", "--start=9")["content"] == ""
    capped = call(root, "read", "--path=src/a.py", "--max-bytes=5")
    assert (capped["content"], capped["truncated"]) == ("one\n", True)
    (root / "base" / "src" / "a.py").write_text("base\n")
    assert call(root, "read", "--path=src/a.py", "--side=base")["content"] == "base\n"


def test_read_refusals(root: Path) -> None:
    work = root / "work"
    (work / "bin").write_bytes(b"a\x00b")
    (work / "latin").write_bytes(b"caf\xe9")
    (work / "big").write_bytes(b"x" * (aegis_ws.MAX_READ_FILE + 1))
    (work / "fifo").symlink_to("/dev/null")
    os.link(work / "README.md", work / "hard")
    outside = root / "secret.txt"
    outside.write_text("top secret")
    (work / "out").symlink_to(outside)
    (work / "dirlink").symlink_to(work / "src")
    assert refused(root, "read", "--path=missing") == "not_found"
    assert refused(root, "read", "--path=src") == "is_dir"
    assert refused(root, "read", "--path=bin") == "not_text"
    assert refused(root, "read", "--path=latin") == "not_text"
    assert refused(root, "read", "--path=big") == "too_big"
    assert refused(root, "read", "--path=out") == "symlink"
    assert refused(root, "read", "--path=fifo") == "symlink"
    assert refused(root, "read", "--path=dirlink/a.py") == "symlink"
    assert refused(root, "read", "--path=hard") == "not_file"
    assert refused(root, "read", "--path=../secret.txt") == "bad_path"
    assert refused(root, "read", "--path=/etc/passwd") == "bad_path"
    assert refused(root, "read", "--path=a\\b") == "bad_path"
    assert refused(root, "read", "--path=a\x00b") == "bad_path"
    assert refused(root, "read", "--path=" + "x" * 401) == "bad_path"
    assert refused(root, "read", "--path=") == "bad_path"
    assert refused(root, "read", "--path=src/a.py", "--start=0") == "bad_args"
    assert refused(root, "read") == "bad_args"
    assert refused(root, "read", "--path=src/a.py", "--bogus") == "bad_args"


def test_a_tree_that_is_itself_a_link_is_refused(root: Path, tmp_path: Path) -> None:
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "f").write_text("x")
    swapped = tmp_path / "swapped"
    (swapped / "base").mkdir(parents=True)
    (swapped / "work").symlink_to(other)
    assert refused(swapped, "read", "--path=f") == "symlink"
    assert refused(swapped, "tree") == "symlink"
    assert refused(tmp_path / "nowhere", "tree") == "not_found"


def test_grep_regex_fixed_glob_limit_and_restriction(root: Path) -> None:
    work = root / "work"
    (work / "src" / "b.js").write_text("one + two\nONE\n")
    (work / "bin").write_bytes(b"one\x00")
    (work / "out").symlink_to(root / "base" / "README.md")
    found = call(root, "grep", "--pattern=^tw")
    assert found["hits"] == [{"path": "src/a.py", "line": 2, "text": "two"}]
    both = call(root, "grep", "--pattern=one", "--ignore-case")
    assert isinstance(both["hits"], list)
    assert [(h["path"], h["line"]) for h in both["hits"]] == [
        ("src/a.py", 1),
        ("src/b.js", 1),
        ("src/b.js", 2),
    ]
    assert call(root, "grep", "--pattern=one + ", "--fixed")["hits"] == [
        {"path": "src/b.js", "line": 1, "text": "one + two"}
    ]
    assert [h["path"] for h in call(root, "grep", "--pattern=one", "--glob=*.js")["hits"]] == ["src/b.js"]  # type: ignore[attr-defined]
    assert [h["path"] for h in call(root, "grep", "--pattern=one", "--glob=src/a.*")["hits"]] == ["src/a.py"]  # type: ignore[attr-defined]
    limited = call(root, "grep", "--pattern=o", "--limit=1")
    assert (len(limited["hits"]), limited["truncated"]) == (1, True)  # type: ignore[arg-type]
    only = call(
        root, "grep", "--pattern=one", stdin=json.dumps({"paths": ["src/b.js", "../x", "out", "nope", "src"]})
    )
    assert [h["path"] for h in only["hits"]] == ["src/b.js"]  # type: ignore[attr-defined]
    assert call(root, "grep", "--pattern=one", "--side=base")["hits"] != []


def test_grep_refusals(root: Path) -> None:
    assert refused(root, "grep", "--pattern=(") == "bad_args"
    assert refused(root, "grep", "--pattern=" + "a" * 501) == "bad_args"
    assert refused(root, "grep", "--pattern=a", "--limit=0") == "bad_args"
    assert refused(root, "grep", "--pattern=a", stdin="nope") == "bad_args"
    assert refused(root, "grep", "--pattern=a", stdin='{"paths": 1}') == "bad_args"
    assert refused(root, "grep", "--pattern=a", stdin='{"paths": [1]}') == "bad_args"


def test_stat(root: Path) -> None:
    (root / "work" / "link").symlink_to("/etc")
    assert call(root, "stat", "--path=src/a.py") == {"path": "src/a.py", "type": "file", "size": 14}
    assert call(root, "stat", "--path=src")["type"] == "dir"
    assert call(root, "stat", "--path=nope")["type"] == "missing"
    assert call(root, "stat", "--path=link")["type"] == "symlink"
    assert call(root, "stat", "--path=src/a.py", "--side=base")["type"] == "file"
    assert refused(root, "stat", "--path=link/x") == "symlink"
    assert refused(root, "stat", "--path=nope/x") == "not_found"
    assert refused(root, "stat", "--path=src/a.py/x") == "not_found"
    (root / "work" / "fifo").symlink_to(root / "work" / "src" / "a.py")
    os.mkfifo(root / "work" / "pipe")
    assert call(root, "stat", "--path=pipe")["type"] == "other"


def test_write_set_writes_creates_deletes_and_prunes(root: Path) -> None:
    work = root / "work"
    (work / "src" / "a.py").chmod(0o755)
    stdin = json.dumps({"files": {"src/a.py": "changed\n", "new/deep/f.txt": "made\r\n", "README.md": None}})
    out = call(root, "write-set", stdin=stdin)
    assert (work / "src" / "a.py").read_text() == "changed\n"
    assert (work / "src" / "a.py").stat().st_mode & 0o777 == 0o755
    assert (work / "new" / "deep" / "f.txt").read_bytes() == b"made\r\n"
    assert (work / "new" / "deep" / "f.txt").stat().st_mode & 0o777 == 0o644
    assert not (work / "README.md").exists()
    assert out["deleted"] == ["README.md"]
    assert (root / "base" / "README.md").exists()
    assert sorted(p.name for p in root.iterdir()) == ["base", "work"]

    call(root, "write-set", stdin=json.dumps({"files": {"new/deep/f.txt": None}}))
    assert not (work / "new").exists()


def test_write_set_from_base_starts_from_a_fresh_copy(root: Path) -> None:
    work = root / "work"
    (work / "src" / "a.py").write_text("stale edit\n")
    (work / "leftover.txt").write_text("x")
    call(root, "write-set", "--from-base", stdin=json.dumps({"files": {"src/b.py": "b\n"}}))
    assert (work / "src" / "a.py").read_text() == "one\ntwo\nthree\n"
    assert (work / "src" / "b.py").read_text() == "b\n"
    assert not (work / "leftover.txt").exists()
    # a path that is a file in base cannot get a directory under --from-base, and nothing changes
    (work / "marker").write_text("keep")
    assert (
        refused(root, "write-set", "--from-base", stdin=json.dumps({"files": {"src/a.py/x": "x"}}))
        == "symlink"
    )
    assert (work / "marker").read_text() == "keep"


def test_write_set_validates_everything_before_writing_anything(root: Path) -> None:
    work = root / "work"
    (work / "link").symlink_to(root / "base" / "README.md")
    bad = json.dumps({"files": {"src/ok.py": "x", "link": "y"}})
    assert refused(root, "write-set", stdin=bad) == "symlink"
    assert not (work / "src" / "ok.py").exists()
    assert sorted(p.name for p in root.iterdir()) == ["base", "work"]
    # a delete of something that is not there fails the whole set
    missing = json.dumps({"files": {"src/ok.py": "x", "nope.txt": None}})
    assert refused(root, "write-set", stdin=missing) == "not_found"
    assert not (work / "src" / "ok.py").exists()


@pytest.mark.parametrize(
    ("files", "code"),
    [
        ({"../x": "a"}, "bad_path"),
        ({"/abs": "a"}, "bad_path"),
        ({"a\\b": "a"}, "bad_path"),
        ({"": "a"}, "bad_path"),
        ({".git/config": "a"}, "bad_path"),
        ({"sub/.GIT/config": "a"}, "bad_path"),
        ({"a.txt": "nul\x00"}, "not_text"),
        ({"a.txt": 5}, "bad_args"),
        ({}, "bad_args"),
    ],
)
def test_write_set_refusals(root: Path, files: dict[str, object], code: str) -> None:
    assert refused(root, "write-set", stdin=json.dumps({"files": files})) == code
    assert refused(root, "write-set", stdin="[]") == "bad_args"
    assert refused(root, "write-set", stdin="nope") == "bad_args"


def test_write_set_refuses_links_in_parents_and_targets_and_directories(root: Path) -> None:
    work = root / "work"
    outside = root.parent / (root.name + "-outside")
    outside.mkdir()
    (work / "escape").symlink_to(outside)
    (work / "file_link").symlink_to(work / "README.md")
    assert refused(root, "write-set", stdin=json.dumps({"files": {"escape/x.txt": "a"}})) == "symlink"
    assert refused(root, "write-set", stdin=json.dumps({"files": {"file_link": "a"}})) == "symlink"
    assert refused(root, "write-set", stdin=json.dumps({"files": {"file_link": None}})) == "symlink"
    assert refused(root, "write-set", stdin=json.dumps({"files": {"src": "a"}})) == "not_file"
    assert refused(root, "write-set", stdin=json.dumps({"files": {"README.md/x": "a"}})) == "symlink"
    assert list(outside.iterdir()) == []
    assert (
        refused(root, "write-set", stdin=json.dumps({"files": {"a.txt": "1", "./a.txt": "2"}})) == "bad_path"
    )


def test_write_set_replaces_a_file_by_renaming_not_in_place(root: Path) -> None:
    target = root / "work" / "src" / "a.py"
    held = target.open("rb")
    call(root, "write-set", stdin=json.dumps({"files": {"src/a.py": "new\n"}}))
    assert held.read() == b"one\ntwo\nthree\n"
    held.close()
    assert target.read_text() == "new\n"


def test_reset_restores_base(root: Path) -> None:
    work = root / "work"
    (work / "src" / "a.py").write_text("edited")
    (work / "extra.txt").write_text("x")
    (root / "base" / "ln").symlink_to("README.md")
    (root / "work.old").mkdir()
    assert call(root, "reset") == {"reset": True}
    assert (work / "src" / "a.py").read_text() == "one\ntwo\nthree\n"
    assert not (work / "extra.txt").exists()
    assert (work / "ln").is_symlink()
    assert sorted(p.name for p in root.iterdir()) == ["base", "work"]
    assert refused(root, "reset", "now") == "bad_args"
    (root / "work").rename(root / "gone")
    call(root, "reset")
    assert (root / "work" / "README.md").exists()


def test_reset_needs_a_base(tmp_path: Path) -> None:
    assert refused(tmp_path, "reset") == "not_found"


def test_diff_reports_creates_modifies_deletes_and_binary(root: Path) -> None:
    assert call(root, "diff") == {"files": [], "diff": "", "truncated": False}
    work = root / "work"
    (work / "src" / "a.py").write_text("one\nTWO\nthree")
    (work / "new.txt").write_text("fresh\n")
    (work / "README.md").unlink()
    (work / "blob.bin").write_bytes(b"\x00\x01")
    (root / "base" / "blob.bin").write_bytes(b"\x00\x02")
    (work / "link").symlink_to("/etc")
    out = call(root, "diff")
    files = {f["path"]: f for f in out["files"]}  # type: ignore[attr-defined]
    assert files["src/a.py"] == {"path": "src/a.py", "action": "modify", "added": 2, "removed": 2}
    assert files["new.txt"]["action"] == "create"
    assert files["README.md"]["action"] == "delete"
    assert files["blob.bin"]["action"] == "modify"
    assert "link" not in files
    text = str(out["diff"])
    assert "--- a/src/a.py\n+++ b/src/a.py\n" in text
    assert "-two\n-three\n+TWO\n+three\n" in text
    assert "\\ No newline at end of file" in text
    assert "--- /dev/null\n+++ b/new.txt" in text
    assert "Binary files a/blob.bin and b/blob.bin differ" in text


def test_diff_is_cut_at_its_cap(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aegis_ws, "MAX_DIFF_CHARS", 10)
    (root / "work" / "new.txt").write_text("a long enough line\n" * 3)
    out = call(root, "diff")
    assert (out["diff"], out["truncated"]) == ("", True)
    assert len(out["files"]) == 1  # type: ignore[arg-type]


def test_ping_version_usage_and_io_errors(root: Path, tmp_path: Path) -> None:
    assert aegis_ws.run(["ping"], "", root) == (0, "pong\n", "")
    assert aegis_ws.run(["version", "x"], "", root) == (0, f"aegis-ws {aegis_ws.VERSION}\n", "")
    code, _, err = aegis_ws.run([], "", root)
    assert code == 2
    assert "tree" in err
    unreadable = tmp_path / "ro"
    (unreadable / "base").mkdir(parents=True)
    (unreadable / "work").mkdir()
    (unreadable / "work" / "f").write_text("x")
    (unreadable / "work").chmod(0o000)
    try:
        if os.geteuid() != 0:
            assert refused(unreadable, "tree") == "io_error"
    finally:
        (unreadable / "work").chmod(0o755)


def test_script_runs_as_a_process_on_a_temp_tree(root: Path) -> None:
    env = {**os.environ, "AEGIS_WS_ROOT": str(root)}
    done = subprocess.run(  # noqa: S603 our own script
        [sys.executable, str(SCRIPT), "write-set"],
        input=json.dumps({"files": {"x.txt": "from stdin\n"}}),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert (done.returncode, json.loads(done.stdout)) == (0, {"written": ["x.txt"], "deleted": []})
    assert (root / "work" / "x.txt").read_text() == "from stdin\n"
    bad = subprocess.run(  # noqa: S603 our own script
        [sys.executable, str(SCRIPT), "read", "--path=../base/README.md"],
        input="",
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert bad.returncode == 1
    assert json.loads(bad.stderr)["code"] == "bad_path"


def test_write_set_refuses_a_file_that_is_also_a_directory_and_writes_nothing(root: Path) -> None:
    for files in (
        {"gen": "x", "gen/a.py": "y"},
        {"gen/a.py": "y", "gen": "x"},
        {"a/b": "1", "a/b/c/d.py": "2"},
    ):
        assert refused(root, "write-set", "--from-base", stdin=json.dumps({"files": files})) == "bad_path"
        assert not (root / "work" / "gen").exists()
        assert not (root / "work" / "a").exists()
    assert (root / "work" / "src" / "a.py").read_text() == "one\ntwo\nthree\n"


def test_write_set_leaves_base_in_place_when_it_fails_part_way(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "work" / "src" / "a.py").write_text("edited before")
    real = aegis_ws._ensure_plain_parents
    calls: list[int] = []

    def fail_on_second(work: Path, parts: Sequence[str]) -> None:
        calls.append(1)
        if len(calls) == 2:
            raise aegis_ws.ToolError("symlink", "a parent of that path is a link")
        real(work, parts)

    monkeypatch.setattr(aegis_ws, "_ensure_plain_parents", fail_on_second)
    files = {"first.txt": "1", "second.txt": "2"}
    assert refused(root, "write-set", "--from-base", stdin=json.dumps({"files": files})) == "symlink"
    assert not (root / "work" / "first.txt").exists()
    assert (root / "work" / "src" / "a.py").read_text() == "one\ntwo\nthree\n"
