"""Detection's plans become sandbox requests; Python goes to `--target /deps/site` because the root is read-only."""

from __future__ import annotations

import pytest

from aegis_sdlc.workspace.detect import BuildPlan
from aegis_sdlc.workspace.runplan import run_request

JUNIT = "--junitxml=/src/.sdlc-results/junit.xml"


def plan(
    stack: str = "python",
    install: str | None = None,
    test: str = f"python -m pytest -q {JUNIT}",
    image: str = "python-3.12",
    fmt: str = "junit",
) -> BuildPlan:
    return BuildPlan.model_validate(
        {
            "stack": stack,
            "image_key": image,
            "install": install,
            "test": test,
            "result_format": fmt,
            "result_globs": [".sdlc-results/junit.xml"],
            "source": "files",
        }
    )


def test_python_packages_go_to_the_target_directory_and_are_found_by_pythonpath() -> None:
    request = run_request(plan(install="pip install -r requirements.txt && pip install pytest"), "work", 600)
    assert request.install == (
        "python -m pip install --target /deps/site -r requirements.txt"
        " && python -m pip install --target /deps/site pytest"
    )
    assert request.env == {"PYTHONPATH": "/deps/site:/src"}
    assert request.test == f"python -m pytest -q {JUNIT}"
    assert (request.side, request.image, request.timeout_s) == ("work", "python-3.12", 600)
    assert request.result_globs == [".sdlc-results/junit.xml"]


def test_an_editable_install_becomes_a_plain_one_because_pip_cannot_register_it_in_a_target() -> None:
    request = run_request(plan(install="pip install -e '.[test]'"), "base", 60)
    assert request.install == "python -m pip install --target /deps/site '.[test]'"


@pytest.mark.parametrize(
    "upgrade", ["python -m pip install --upgrade pip", "pip install -U pip", "pip3 install --upgrade pip"]
)
def test_upgrading_pip_itself_is_dropped(upgrade: str) -> None:
    request = run_request(plan(install=f"{upgrade} && pip install pytest"), "work", 60)
    assert request.install == "python -m pip install --target /deps/site pytest"
    assert run_request(plan(install=upgrade), "work", 60).install is None


def test_a_bare_pytest_command_runs_as_a_module() -> None:
    assert run_request(plan(test=f"pytest -q {JUNIT}"), "work", 60).test == f"python -m pytest -q {JUNIT}"
    assert run_request(plan(test="python3 -m pytest"), "work", 60).test == "python -m pytest"


def test_commands_that_are_not_pip_are_kept() -> None:
    request = run_request(plan(install="pip install pytest && make deps"), "work", 60)
    assert request.install == "python -m pip install --target /deps/site pytest && make deps"
    assert run_request(plan(install=None), "work", 60).install is None


def test_node_installs_run_without_package_scripts() -> None:
    node = plan(stack="node", install="npm ci", test="npm test --silent", image="node-22", fmt="exit-code")
    request = run_request(node, "work", 120)
    assert (request.install, request.test, request.env) == (
        "npm ci --ignore-scripts",
        "npm test --silent",
        {},
    )


@pytest.mark.parametrize("side", ["base", "work"])
@pytest.mark.parametrize(
    ("install", "expected"),
    [
        ("npm install", "npm install --ignore-scripts"),
        ("npm i --no-audit", "npm i --no-audit --ignore-scripts"),
        ("yarn install --frozen-lockfile", "yarn install --frozen-lockfile --ignore-scripts"),
        ("yarn", "yarn --ignore-scripts"),
        ("pnpm install --frozen-lockfile", "pnpm install --frozen-lockfile --ignore-scripts"),
        ("npm ci --ignore-scripts", "npm ci --ignore-scripts"),
        ("npm ci && make deps", "npm ci --ignore-scripts && make deps"),
    ],
)
def test_every_node_package_manager_install_disables_scripts(side: str, install: str, expected: str) -> None:
    node = plan(stack="node", install=install, test="npm test", image="node-22", fmt="exit-code")
    assert run_request(node, side, 120).install == expected  # type: ignore[arg-type]


def test_go_builds_its_test_binaries_where_they_can_run() -> None:
    go = plan(
        stack="go",
        install="go mod download",
        test="mkdir -p /src/.sdlc-results && go test -json ./... > /src/.sdlc-results/go-test.json",
        image="go-1.22",
        fmt="go-json",
    )
    request = run_request(go, "work", 120)
    assert request.env == {"GOTMPDIR": "/src/.sdlc-results"}
    assert request.test == go.test
    # a test command that does not make the directory gets it made
    bare = run_request(plan(stack="go", test="go test ./...", image="go-1.22", fmt="go-json"), "work", 120)
    assert bare.test == "mkdir -p /src/.sdlc-results && go test ./..."


def test_maven_gets_a_proxy_for_the_jvm_and_a_warm_up_of_the_test_provider() -> None:
    maven = plan(
        stack="maven",
        install="mvn -B -q dependency:go-offline",
        test="mvn -B -o test",
        image="maven-3.9-jdk-17",
    )
    request = run_request(maven, "work", 600)
    assert request.env == {"JAVA_TOOL_OPTIONS": "-Djansi.tmpdir=/src/.sdlc-results"}
    assert request.test == "mvn -B -o test"
    install = request.install or ""
    # the proxy comes from the container's own environment, not from a hard-coded address
    assert "${HTTPS_PROXY#*://}" in install and '"${p%%:*}" "${p##*:}"' in install
    assert "mvn -s /src/.sdlc-results/settings.xml -B -q dependency:go-offline && {" in install
    assert install.endswith("test -Dmaven.test.failure.ignore=true || true; }")
    wrapper = run_request(
        plan(stack="maven", install="./mvnw -B -q dependency:go-offline", image="maven-3.9-jdk-21"),
        "base",
        60,
    )
    assert "./mvnw -s /src/.sdlc-results/settings.xml -B -q dependency:go-offline" in (wrapper.install or "")


def test_a_maven_install_that_is_not_maven_is_left_alone() -> None:
    custom = plan(stack="maven", install="make deps", test="mvn -B -o test", image="maven-3.9-jdk-17")
    assert run_request(custom, "work", 60).install == "make deps"
    assert (
        run_request(plan(stack="maven", install=None, image="maven-3.9-jdk-17"), "work", 60).install is None
    )
