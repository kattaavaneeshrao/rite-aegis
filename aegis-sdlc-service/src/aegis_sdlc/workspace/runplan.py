"""Turn a detected `BuildPlan` into the request sandboxd runs.

The sandbox containers have a read-only root filesystem, so Python packages cannot go to
site-packages: they are installed with `--target /deps/site` (writable while installing, read-only
while testing) and found again through `PYTHONPATH`. Go builds its test binaries under `/src` too,
because `/tmp` is mounted `noexec` in the test container. Node, Maven and Gradle keep their plans as
detected (Node only gains `--ignore-scripts`, see below): they write to `/src` or to the cache locations the sandbox presets. Maven needs help
twice: the JVM ignores the `HTTPS_PROXY` of the install container, so the install step writes a
`settings.xml` with that proxy, and `dependency:go-offline` does not fetch the surefire test
provider, so a best-effort test run in the install step fetches it for the offline test step.
"""

from __future__ import annotations

import re
from typing import Literal

from aegis_sdlc.sandbox.models import RunRequest
from aegis_sdlc.workspace.detect import RESULTS_DIR, BuildPlan

SITE = "/deps/site"
_PYTHON_ENV = {"PYTHONPATH": f"{SITE}:/src"}
_PIP = re.compile(r"(?:python3? -m )?pip3? install(?P<args>(?: .+)?)")
_PYTEST = re.compile(r"^(?:python3? -m )?pytest(?=\s|$)")
# pip cannot register an editable install in a --target directory, so the project is installed as a copy
_EDITABLE = re.compile(r"(?<!\S)(?:-e|--editable)\s+")
_MAVEN_SETTINGS = f"{RESULTS_DIR}/settings.xml"
# the proxy is read from the install container's own environment, so no address is hard-coded here
_MAVEN_PROXY_SETTINGS = (
    f"mkdir -p {RESULTS_DIR}; p=${{HTTPS_PROXY#*://}}; "
    "printf '<settings><proxies><proxy><id>deps</id><active>true</active><protocol>https</protocol>"
    "<host>%s</host><port>%s</port></proxy></proxies></settings>' "
    f'"${{p%%:*}}" "${{p##*:}}" > {_MAVEN_SETTINGS}'
)
_MAVEN_PROGRAMS = ("mvn", "./mvnw")
# The install step has registry access and runs on the changed tree, whose package.json lifecycle scripts (preinstall,
# install, postinstall, prepare) and those of a dependency would otherwise run there. The tests do not need them.
_NODE_INSTALL = re.compile(r"(?:npm (?:ci|install|i)|yarn(?: install)?|pnpm install)(?=\s|$)")
_UPGRADE_FLAGS = frozenset({"--upgrade", "-U", "--quiet", "-q", "--disable-pip-version-check"})


def _pip_install(match: re.Match[str]) -> str | None:
    args = _EDITABLE.sub("", match.group("args")).strip()
    # upgrading pip itself would only fill the target directory with a second pip
    if {t for t in args.split() if t != "pip"} <= _UPGRADE_FLAGS and "pip" in args.split():
        return None
    return f"python -m pip install --target {SITE} {args}".strip()


def _python_install(install: str) -> str | None:
    parts: list[str] = []
    for command in install.split(" && "):
        match = _PIP.fullmatch(command.strip())
        if match is None:
            parts.append(command.strip())
            continue
        rewritten = _pip_install(match)
        if rewritten is not None:
            parts.append(rewritten)
    return " && ".join(parts) or None


def _node_install(install: str) -> str:
    """Every npm, yarn or pnpm install of the command runs with the package scripts off."""
    commands = [command.strip() for command in install.split(" && ")]
    return " && ".join(
        f"{command} --ignore-scripts"
        if _NODE_INSTALL.match(command) and "--ignore-scripts" not in command.split()
        else command
        for command in commands
    )


def _maven_install(install: str) -> str:
    program, _, rest = install.partition(" ")
    if program not in _MAVEN_PROGRAMS:
        return install
    warm = f"{program} -B -q -s {_MAVEN_SETTINGS} test -Dmaven.test.failure.ignore=true"
    return f"{_MAVEN_PROXY_SETTINGS}; {program} -s {_MAVEN_SETTINGS} {rest} && {{ {warm} || true; }}"


def run_request(plan: BuildPlan, side: Literal["base", "work"], timeout_s: int) -> RunRequest:
    """Build the sandbox request that installs and tests one side of the workspace.

    Args:
        plan: The detected or overridden plan.
        side: Which tree to snapshot.
        timeout_s: The limit for each of the install and the test step.
    """
    install, test, env = plan.install, plan.test, dict[str, str]()
    if plan.stack == "python":
        install = None if install is None else _python_install(install)
        test = _PYTEST.sub("python -m pytest", test, count=1)
        env = dict(_PYTHON_ENV)
    elif plan.stack == "node":
        install = None if install is None else _node_install(install)
    elif plan.stack == "maven":
        install = None if install is None else _maven_install(install)
        # jansi unpacks a native library into /tmp, which is mounted noexec
        env = {"JAVA_TOOL_OPTIONS": f"-Djansi.tmpdir={RESULTS_DIR}"}
    elif plan.stack == "go":
        # the directory must exist before `go test` makes its build directory in it
        test = f"mkdir -p {RESULTS_DIR} && {test}" if f"mkdir -p {RESULTS_DIR}" not in test else test
        env = {"GOTMPDIR": RESULTS_DIR}
    return RunRequest(
        side=side,
        image=plan.image_key,
        install=install,
        test=test,
        env=env,
        timeout_s=timeout_s,
        result_globs=list(plan.result_globs),
    )
