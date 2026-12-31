"""Input rules: caller environment, repository URLs and refs, tools, run requests, image keys."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from aegis_sdlc.core.errors import AppError
from aegis_sdlc.sandbox.images import run_image, validate_images
from aegis_sdlc.sandbox.models import (
    ExecRequest,
    FetchRequest,
    FixtureSource,
    GitSource,
    RunRequest,
    validate_caller_env,
)


def _run(**overrides: object) -> RunRequest:
    fields: dict[str, object] = {"side": "work", "image": "python", "test": "pytest", "timeout_s": 60}
    return RunRequest.model_validate({**fields, **overrides})


@pytest.mark.parametrize(
    "key",
    [
        "GITHUB_TOKEN", "NPM_TOKEN", "MY_SECRET", "DB_PASSWORD", "API_KEY", "SSH_KEY_PATH",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "PIP_CACHE_DIR", "GOMODCACHE",
        "HOME", "MAVEN_OPTS", "GRADLE_USER_HOME", "GOPATH",
        "lowercase", "1LEADING_DIGIT", "HAS-DASH", "", "A" * 65,
    ],
)  # fmt: skip
def test_env_filter_rejects(key: str) -> None:
    with pytest.raises(ValueError, match=r"environment key"):
        validate_caller_env({key: "x"})


def test_env_filter_accepts_ordinary_names() -> None:
    env = {"PYTHONPATH": "/src", "CI_FLAG": "1", "TZ": "UTC"}
    assert validate_caller_env(env) == env


def test_env_filter_limits() -> None:
    with pytest.raises(ValueError, match="at most 20"):
        validate_caller_env({f"V{i}": "x" for i in range(21)})
    with pytest.raises(ValueError, match="too long"):
        validate_caller_env({"V": "x" * 1025})
    with pytest.raises(ValueError, match="too long"):
        validate_caller_env({"V": "a\x00b"})
    assert len(validate_caller_env({f"V{i}": "x" for i in range(20)})) == 20


@pytest.mark.parametrize(
    "url",
    ["https://github.com/acme/shop", "https://github.com/acme/shop.git", "https://github.com/a-b/c_d.e"],
)
def test_git_urls_accepted(url: str) -> None:
    assert GitSource(url=url, ref="main").url == url


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/acme/shop",
        "http://github.com/acme/shop",
        "https://user:pw@github.com/acme/shop",
        "https://github.com@evil.test/acme/shop",
        "https://github.com/acme/../shop",
        "https://github.com/acme",
        "https://github.com/acme/shop/extra",
        "https://github.com/acme/shop?x=1",
        "https://github.com.evil.test/acme/shop",
        "git@github.com:acme/shop.git",
        "file:///etc/passwd",
        "https://github.com/acme/shop ",
    ],
)
def test_git_urls_rejected(url: str) -> None:
    with pytest.raises(ValidationError):
        GitSource(url=url, ref="main")


@pytest.mark.parametrize("ref", ["main", "release/1.2", "v1.0.0", "a" * 40, "refs/heads/fix-1"])
def test_git_refs_accepted(ref: str) -> None:
    assert GitSource(url="https://github.com/a/b", ref=ref).ref == ref


@pytest.mark.parametrize("ref", ["", "-delete", "--upload-pack=x", "a..b", "a b", "x;y", "ends/", "$(id)"])
def test_git_refs_rejected(ref: str) -> None:
    with pytest.raises(ValidationError):
        GitSource(url="https://github.com/a/b", ref=ref)


def test_token_is_not_shown_in_repr() -> None:
    source = GitSource(url="https://github.com/a/b", ref="main", token="s3cret")
    assert "s3cret" not in repr(source)


def test_fetch_request_selects_the_source_by_kind() -> None:
    git = FetchRequest.model_validate(
        {"source": {"kind": "git", "url": "https://github.com/a/b", "ref": "m"}}
    )
    fixture = FetchRequest.model_validate({"source": {"kind": "fixture", "name": "python-tiny"}})
    assert isinstance(git.source, GitSource)
    assert isinstance(fixture.source, FixtureSource)


@pytest.mark.parametrize("name", ["", "Py", "a_b", "../x", "a/b", "a.tar"])
def test_fixture_names_rejected(name: str) -> None:
    with pytest.raises(ValidationError):
        FixtureSource(name=name)


@pytest.mark.parametrize(
    "bad",
    [
        {"tool": "rm"},
        {"tool": "ping", "timeout_s": 0},
        {"tool": "ping", "timeout_s": 121},
        {"tool": "ping", "args": ["a\x00"]},
    ],
)
def test_exec_request_rejected(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ExecRequest.model_validate(bad)


def test_exec_request_defaults() -> None:
    request = ExecRequest(tool="ping")
    assert (request.timeout_s, request.args, request.stdin) == (60, [], None)


@pytest.mark.parametrize(
    "bad",
    [
        {"timeout_s": 9},
        {"side": "head"},
        {"test": ""},
        {"test": "a\x00"},
        {"install": "a\x00"},
        {"image": "Not A Key"},
        {"env": {"API_TOKEN": "x"}},
        {"result_globs": ["/etc/passwd"]},
        {"result_globs": ["../x"]},
        {"result_globs": ["a/../../x"]},
        {"result_globs": ["x"] * 11},
    ],
)
def test_run_request_rejected(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _run(**bad)


def test_run_request_accepts_a_normal_request() -> None:
    request = _run(result_globs=["**/junit*.xml"], install="pip install x", env={"TZ": "UTC"})
    assert request.result_globs == ["**/junit*.xml"]


def test_image_allow_list() -> None:
    images = validate_images(
        {"workspace": "w:1", "python": "python:3.12-slim", "node": "node@sha256:" + "a" * 64}
    )
    assert run_image(images, "python") == "python:3.12-slim"
    for key in ("unknown", "workspace"):
        with pytest.raises(AppError) as exc:
            run_image(images, key)
        assert exc.value.status_code == 422
        assert exc.value.code == "unknown_image"


@pytest.mark.parametrize(
    "images",
    [
        {"python": "python:3.12"},
        {"workspace": "w"},
        {"workspace": "w:latest"},
        {"workspace": "w:1", "Bad Key": "x:1"},
        {"workspace": "w:1", "p": "has space:1"},
        {"workspace": "registry:5000/w"},
    ],
)
def test_image_map_rejected(images: dict[str, str]) -> None:
    with pytest.raises(ValueError, match=r"image|pinned"):
        validate_images(images)


def test_registry_port_is_not_mistaken_for_a_tag() -> None:
    assert validate_images({"workspace": "registry:5000/w:1"})["workspace"] == "registry:5000/w:1"
