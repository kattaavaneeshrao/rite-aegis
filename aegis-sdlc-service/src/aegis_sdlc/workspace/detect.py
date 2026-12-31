"""Work out how to install and test a repository: override, then GitHub Actions, then files.

Pure over file contents: the repository is read through `RepoFiles`, and nothing found in a
workflow file is ever executed here. Only lines that match an allow-list of known install and test
forms are taken into the plan; anything else is skipped.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping
from typing import Literal, Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field
from yaml import YAMLError

from aegis_sdlc.core.json_types import JsonValue

type Stack = Literal["python", "node", "maven", "gradle", "go", "custom"]
type ResultFormat = Literal["junit", "go-json", "exit-code"]
type PlanSource = Literal["override", "workflow", "files"]

RESULTS_DIR = "/src/.sdlc-results"
"""Where the runner's commands write their reports, inside the sandbox."""

_JUNIT_GLOBS = {
    "python": [".sdlc-results/junit.xml"],
    "node": [".sdlc-results/junit.xml"],
    "maven": ["target/surefire-reports/*.xml"],
    "gradle": ["build/test-results/test/*.xml"],
}
_GO_GLOBS = [".sdlc-results/go-test.json"]
_GO_COMMAND = f"mkdir -p {RESULTS_DIR} && go test -json ./... > {RESULTS_DIR}/go-test.json"

# the image keys the sandbox allow-list carries, by stack; the nearest requested version is used
_PYTHON = (3.11, 3.12, 3.13)
_NODE = (20.0, 22.0)
_JDK = (17.0, 21.0)
_GO = (1.22, 1.23)
_DEFAULT_PYTHON, _DEFAULT_NODE, _DEFAULT_JDK, _DEFAULT_GO = 3.12, 22.0, 21.0, 1.23

_MAX_FILE_CHARS = 1_000_000
_MAX_WORKFLOWS = 20


class RepoFiles(Protocol):
    """Read-only view of a repository checkout, supplied by the caller."""

    async def read(self, path: str) -> str | None:
        """Return the file's text, or None if it is missing or hidden."""
        ...

    async def list(self, path: str) -> list[str]:
        """Return the entry names in a directory ("" is the root); directories end with "/"."""
        ...


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BuildOverride(_Model):
    """A repository's own build definition, set with `aegis-sdlc repo set-build`."""

    image: str
    install: str | None = None
    test: str
    format: ResultFormat = "exit-code"
    result_globs: list[str] | None = None


class BuildPlan(_Model):
    """How to install and test a repository in the sandbox."""

    stack: Stack
    image_key: str
    install: str | None
    test: str
    result_format: ResultFormat
    result_globs: list[str] = Field(default_factory=list)
    source: PlanSource


class CannotDetect(_Model):
    """Nothing usable was found; `question` goes to the approver."""

    question: str


type Detection = BuildPlan | CannotDetect


async def detect(
    files: RepoFiles, override: BuildOverride | Mapping[str, JsonValue] | None = None
) -> Detection:
    """Choose a build plan for the repository.

    Args:
        files: The checkout to read.
        override: The repository's override, as a model or the dict stored with it.

    Returns:
        The plan from the override, else from GitHub Actions, else from the repository's files; or
        a question when nothing is found or several stacks sit side by side at the root.

    Raises:
        pydantic.ValidationError: The override dict is not a valid override.
    """
    if override is not None:
        return _from_override(
            override if isinstance(override, BuildOverride) else BuildOverride.model_validate(override)
        )
    plan = await _from_workflows(files)
    if plan is not None:
        return plan
    return await _from_files(files)


# ---- override -------------------------------------------------------------------------------


def _from_override(override: BuildOverride) -> BuildPlan:
    stack = _STACK_BY_PREFIX.get(override.image.split("-", 1)[0], "custom")
    globs = override.result_globs
    if globs is None:
        globs = _default_globs(stack, override.format)
    return BuildPlan(
        stack=stack,
        image_key=override.image,
        install=override.install,
        test=override.test,
        result_format=override.format,
        result_globs=globs,
        source="override",
    )


_STACK_BY_PREFIX: dict[str, Stack] = {
    "python": "python",
    "node": "node",
    "maven": "maven",
    "gradle": "gradle",
    "go": "go",
}


def _default_globs(stack: Stack, result_format: ResultFormat) -> list[str]:
    if result_format == "go-json":
        return list(_GO_GLOBS)
    if result_format == "junit":
        return list(_JUNIT_GLOBS.get(stack, [".sdlc-results/junit.xml"]))
    return []


# ---- versions -------------------------------------------------------------------------------

_VERSION = re.compile(r"(\d+)(?:\.(\d+))?")


def _first_version(text: str) -> float | None:
    match = _VERSION.search(text)
    if match is None:
        return None
    # minor / 100 keeps 3.8 below 3.11, which reading "3.8" as a decimal would not
    return int(match.group(1)) + int(match.group(2) or 0) / 100


def _nearest(wanted: float | None, supported: tuple[float, ...], default: float) -> float:
    # a tie goes to the newer version: older runtimes are the ones going out of support
    if wanted is None:
        return default
    return min(supported, key=lambda v: (abs(v - wanted), -v))


def _python_key(spec: str | None) -> str:
    return f"python-{_nearest(_first_version(spec or ''), _PYTHON, _DEFAULT_PYTHON)}"


def _node_key(spec: str | None) -> str:
    return f"node-{int(_nearest(_first_version((spec or '').lstrip('vV')), _NODE, _DEFAULT_NODE))}"


def _jdk(spec: str | None) -> int:
    parts = (spec or "").strip().split(".")
    major = re.match(r"\d+", parts[1] if parts[0] == "1" and len(parts) > 1 else parts[0])  # "1.8" is 8
    return int(_nearest(float(major.group()) if major else None, _JDK, _DEFAULT_JDK))


def _go_key(spec: str | None) -> str:
    return f"go-{_nearest(_first_version(spec or ''), _GO, _DEFAULT_GO)}"


# ---- GitHub Actions -------------------------------------------------------------------------

# Only these shapes are ever taken from a workflow. The argument class has no shell metacharacters
# (; & | $ ` < > ( ) { } \), so a matching line cannot chain, substitute or redirect.
_ARGS = r"(?: [A-Za-z0-9_./=:,@+*'\"\[\]-]+)*"
_INSTALL = re.compile(
    r"(?:"
    rf"(?:python3? -m )?pip3? install{_ARGS}"
    r"|npm (?:ci|install|i)" + _ARGS + r"|yarn(?: install)?(?: --[a-z-]+(?:=[A-Za-z0-9_.-]+)?)*"
    r"|pnpm install" + _ARGS + r"|go mod download"
    r")"
)
_TESTS: dict[Stack, re.Pattern[str]] = {
    "python": re.compile(rf"(?:python3? -m )?pytest{_ARGS}"),
    "node": re.compile(rf"(?:npm (?:run )?test|yarn test|pnpm test){_ARGS}"),
    "maven": re.compile(rf"(?:mvn|\./mvnw){_ARGS} (?:test|verify){_ARGS}"),
    "gradle": re.compile(rf"(?:gradle|\./gradlew){_ARGS} (?:test|check){_ARGS}"),
    "go": re.compile(rf"go test{_ARGS}"),
}
_SETUP_ACTIONS: dict[str, tuple[Stack, str]] = {
    "actions/setup-python": ("python", "python-version"),
    "actions/setup-node": ("node", "node-version"),
    "actions/setup-java": ("maven", "java-version"),
    "actions/setup-go": ("go", "go-version"),
}
_BARE_NODE = re.compile(r"(?:npm (?:run )?test|yarn test|pnpm test)(?: --silent)?")
_EXPRESSION = re.compile(r"\$\{\{\s*matrix\.([A-Za-z0-9_-]+)\s*\}\}")


def _as_mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _as_list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _scalar(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    return str(value)


def _classify(line: str) -> tuple[Literal["install", "test"], Stack | None] | None:
    # secrets and any other expression are never taken, even inside an otherwise known form
    if "${{" in line or "secrets." in line:
        return None
    for stack, pattern in _TESTS.items():
        if pattern.fullmatch(line):
            return "test", stack
    if _INSTALL.fullmatch(line):
        return "install", None
    return None


def _setup_version(step: Mapping[str, object], matrix: Mapping[str, object]) -> tuple[Stack, str] | None:
    uses = _scalar(step.get("uses"))
    if uses is None:
        return None
    entry = _SETUP_ACTIONS.get(uses.split("@", 1)[0])
    if entry is None:
        return None
    stack, key = entry
    raw = _scalar(_as_mapping(step.get("with")).get(key))
    if raw is None:
        return None
    expression = _EXPRESSION.fullmatch(raw.strip())
    if expression is not None:
        values = _as_list(matrix.get(expression.group(1)))
        raw = _scalar(values[0]) if values else None
    return (stack, raw) if raw else None


class _WorkflowFinding(_Model):
    stack: Stack
    test: str
    installs: list[str]
    versions: dict[str, str]


def _scan_job(job: Mapping[str, object]) -> _WorkflowFinding | None:
    matrix = _as_mapping(_as_mapping(job.get("strategy")).get("matrix"))
    installs: list[str] = []
    versions: dict[str, str] = {}
    for step in _as_list(job.get("steps")):
        step_map = _as_mapping(step)
        setup = _setup_version(step_map, matrix)
        if setup is not None:
            versions[setup[0]] = setup[1]
        run = _scalar(step_map.get("run")) or ""
        for raw_line in run.splitlines():
            found = _classify(raw_line.strip())
            if found is None:
                continue
            kind, stack = found
            if kind == "install":
                installs.append(raw_line.strip())
            elif stack is not None:
                return _WorkflowFinding(
                    stack=stack, test=raw_line.strip(), installs=installs, versions=versions
                )
    return None


async def _from_workflows(files: RepoFiles) -> BuildPlan | None:
    names = sorted(n for n in await files.list(".github/workflows") if n.endswith((".yml", ".yaml")))
    for name in names[:_MAX_WORKFLOWS]:
        text = await files.read(f".github/workflows/{name}")
        if text is None or len(text) > _MAX_FILE_CHARS:
            continue
        try:
            document = yaml.safe_load(text)
        except YAMLError:
            continue
        for job in _as_mapping(_as_mapping(document).get("jobs")).values():
            finding = _scan_job(_as_mapping(job))
            if finding is not None:
                return await _plan_from_finding(files, finding)
    return None


def _insert_flags(command: str, flags: tuple[str, ...]) -> str:
    # after the program name, skipping those already present
    program, _, rest = command.partition(" ")
    present = rest.split()
    wanted = [f for f in flags if f not in present]
    return " ".join([program, *wanted, rest]).strip()


def _go_workflow_test(command: str) -> str:
    args = [a for a in command.split()[2:] if a != "-json"]
    if not any(a.startswith(("./", "...")) for a in args):
        args.append("./...")
    return f"mkdir -p {RESULTS_DIR} && go test -json {' '.join(args)} > {RESULTS_DIR}/go-test.json"


async def _plan_from_finding(files: RepoFiles, finding: _WorkflowFinding) -> BuildPlan:
    stack = finding.stack
    version = finding.versions.get(stack)
    install = " && ".join(finding.installs) or None
    test = finding.test
    result_format: ResultFormat = "junit"
    if stack == "python":
        image = _python_key(version or await _python_file_version(files))
        stripped = " ".join(t for t in test.split() if not t.startswith("--junitxml"))
        test = f"{stripped} --junitxml={RESULTS_DIR}/junit.xml"
    elif stack == "node":
        image = _node_key(version or await _node_file_version(files))
        package = await _package_json(files)
        # our reporter flags would clash with arguments the workflow already passes, so only the bare forms get them
        junit = _node_test(test.split()[0], package) if _BARE_NODE.fullmatch(test) else None
        if junit is not None:
            test, result_format = junit[0], "junit"
        else:
            result_format = "exit-code"
    elif stack == "maven":
        image = f"maven-3.9-jdk-{_jdk(version or await _maven_file_version(files))}"
        wrapper = test.startswith("./mvnw")
        install = f"{'./mvnw' if wrapper else 'mvn'} -B -q dependency:go-offline"
        test = _insert_flags(test, ("-B", "-o"))
    elif stack == "gradle":
        image = f"gradle-8-jdk-{_jdk(version or await _gradle_file_version(files))}"
        wrapper = test.startswith("./gradlew")
        install = f"{'./gradlew' if wrapper else 'gradle'} --no-daemon dependencies"
        test = _insert_flags(test, ("--no-daemon", "--offline"))
    else:
        image = _go_key(version or await _go_file_version(files))
        test = _go_workflow_test(test)
        result_format = "go-json"
    return BuildPlan(
        stack=stack,
        image_key=image,
        install=install,
        test=test,
        result_format=result_format,
        result_globs=_default_globs(stack, result_format),
        source="workflow",
    )


# ---- files ----------------------------------------------------------------------------------


async def _python_file_version(files: RepoFiles) -> str | None:
    pinned = await files.read(".python-version")
    if pinned and pinned.strip():
        return pinned.strip().splitlines()[0]
    return _toml_requires_python(await _toml(files, "pyproject.toml"))


async def _toml(files: RepoFiles, path: str) -> Mapping[str, object]:
    text = await files.read(path)
    if text is None or len(text) > _MAX_FILE_CHARS:
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def _toml_requires_python(pyproject: Mapping[str, object]) -> str | None:
    return _scalar(_as_mapping(pyproject.get("project")).get("requires-python"))


async def _package_json(files: RepoFiles) -> Mapping[str, object] | None:
    text = await files.read("package.json")
    if text is None or len(text) > _MAX_FILE_CHARS:
        return None
    try:
        data: object = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, Mapping) else None


async def _node_file_version(files: RepoFiles) -> str | None:
    nvmrc = await files.read(".nvmrc")
    if nvmrc and nvmrc.strip():
        return nvmrc.strip().splitlines()[0]
    package = await _package_json(files)
    return _scalar(_as_mapping(_as_mapping(package).get("engines")).get("node"))


def _node_test(runner: str, package: Mapping[str, object] | None) -> tuple[str, list[str]] | None:
    """Return the JUnit-producing test command for the runner when the repo has a reporter for it."""
    deps = {
        **_as_mapping(_as_mapping(package).get("dependencies")),
        **_as_mapping(_as_mapping(package).get("devDependencies")),
    }
    glob = list(_JUNIT_GLOBS["node"])
    sep = " --" if runner == "npm" else ""
    base = f"{runner} test --silent" if runner == "npm" else f"{runner} test"
    if "jest-junit" in deps:
        # the suite and class name of every test is its file path, so a result maps back to the file it came from
        env = (
            f"JEST_JUNIT_OUTPUT_DIR={RESULTS_DIR} JEST_JUNIT_OUTPUT_NAME=junit.xml "
            "JEST_JUNIT_SUITE_NAME='{filepath}' JEST_JUNIT_CLASSNAME='{filepath}'"
        )
        return f"{env} {base}{sep} --reporters=default --reporters=jest-junit", glob
    if "vitest" in deps:
        return (
            f"{base}{sep} --reporter=default --reporter=junit --outputFile.junit={RESULTS_DIR}/junit.xml",
            glob,
        )
    return None


_MAVEN_JAVA = re.compile(
    r"<(maven\.compiler\.release|maven\.compiler\.source|java\.version)>\s*([0-9.]+)\s*</"
)
_GRADLE_JAVA = re.compile(
    r"(?:JavaVersion\.VERSION_|JavaLanguageVersion\.of\(|sourceCompatibility\s*=\s*['\"]?(?:JavaVersion\.VERSION_)?)([0-9_.]+)"
)
_GO_DIRECTIVE = re.compile(r"^go\s+(\d+\.\d+(?:\.\d+)?)\s*$", re.MULTILINE)


async def _maven_file_version(files: RepoFiles) -> str | None:
    text = await files.read("pom.xml")
    if text is None or len(text) > _MAX_FILE_CHARS:
        return None
    # the version properties are plain text in <properties>; a regex avoids parsing hostile XML
    found = {m.group(1): m.group(2) for m in _MAVEN_JAVA.finditer(text)}
    for key in ("maven.compiler.release", "maven.compiler.source", "java.version"):
        if key in found:
            return found[key]
    return None


async def _gradle_file_version(files: RepoFiles) -> str | None:
    for name in ("build.gradle.kts", "build.gradle"):
        text = await files.read(name)
        if text is not None and len(text) <= _MAX_FILE_CHARS:
            match = _GRADLE_JAVA.search(text)
            if match:
                return match.group(1).replace("_", ".")
    return None


async def _go_file_version(files: RepoFiles) -> str | None:
    text = await files.read("go.mod")
    match = _GO_DIRECTIVE.search(text) if text else None
    return match.group(1) if match else None


async def _python_plan(files: RepoFiles, names: set[str]) -> BuildPlan | None:
    requirements = sorted(n for n in names if n.startswith("requirements") and n.endswith(".txt"))
    has_pyproject = "pyproject.toml" in names
    if not (has_pyproject or "setup.py" in names or requirements):
        return None
    pyproject = await _toml(files, "pyproject.toml") if has_pyproject else {}
    steps: list[str] = []
    if "project" in pyproject or "setup.py" in names:
        extras = _as_mapping(_as_mapping(pyproject.get("project")).get("optional-dependencies"))
        extra = next((e for e in ("test", "dev") if e in extras), None)
        steps.append(f"pip install -e '.[{extra}]'" if extra else "pip install -e .")
        if extra is None:
            steps.append("pip install pytest")
    elif requirements:
        steps.extend(f"pip install -r {r}" for r in requirements)
        steps.append("pip install pytest")
    else:
        steps.append("pip install pytest")
    return BuildPlan(
        stack="python",
        image_key=_python_key(await _python_file_version(files)),
        install=" && ".join(steps),
        test=f"python -m pytest -q --junitxml={RESULTS_DIR}/junit.xml",
        result_format="junit",
        result_globs=_default_globs("python", "junit"),
        source="files",
    )


async def _node_plan(files: RepoFiles, names: set[str]) -> BuildPlan | None:
    if "package.json" not in names:
        return None
    package = await _package_json(files)
    if "test" not in _as_mapping(_as_mapping(package).get("scripts")):
        return None
    if "yarn.lock" in names:
        runner, install = "yarn", "yarn install --frozen-lockfile"
    elif "pnpm-lock.yaml" in names:
        runner, install = "pnpm", "pnpm install --frozen-lockfile"
    else:
        runner = "npm"
        install = "npm ci" if names & {"package-lock.json", "npm-shrinkwrap.json"} else "npm install"
    junit = _node_test(runner, package)
    return BuildPlan(
        stack="node",
        image_key=_node_key(await _node_file_version(files)),
        install=install,
        test=junit[0] if junit else (f"{runner} test --silent" if runner == "npm" else f"{runner} test"),
        result_format="junit" if junit else "exit-code",
        result_globs=junit[1] if junit else [],
        source="files",
    )


async def _maven_plan(files: RepoFiles, names: set[str]) -> BuildPlan | None:
    if "pom.xml" not in names:
        return None
    return BuildPlan(
        stack="maven",
        image_key=f"maven-3.9-jdk-{_jdk(await _maven_file_version(files))}",
        install="mvn -B -q dependency:go-offline",
        test="mvn -B -o test",
        result_format="junit",
        result_globs=_default_globs("maven", "junit"),
        source="files",
    )


async def _gradle_plan(files: RepoFiles, names: set[str]) -> BuildPlan | None:
    if not names & {"build.gradle", "build.gradle.kts"}:
        return None
    return BuildPlan(
        stack="gradle",
        image_key=f"gradle-8-jdk-{_jdk(await _gradle_file_version(files))}",
        install="gradle --no-daemon dependencies",
        test="gradle --no-daemon --offline test",
        result_format="junit",
        result_globs=_default_globs("gradle", "junit"),
        source="files",
    )


async def _go_plan(files: RepoFiles, names: set[str]) -> BuildPlan | None:
    if "go.mod" not in names:
        return None
    return BuildPlan(
        stack="go",
        image_key=_go_key(await _go_file_version(files)),
        install="go mod download",
        test=_GO_COMMAND,
        result_format="go-json",
        result_globs=_default_globs("go", "go-json"),
        source="files",
    )


async def _from_files(files: RepoFiles) -> Detection:
    names = {n for n in await files.list("") if not n.endswith("/")}
    candidates = [
        plan
        for plan in (
            await _python_plan(files, names),
            await _node_plan(files, names),
            await _maven_plan(files, names),
            await _gradle_plan(files, names),
            await _go_plan(files, names),
        )
        if plan is not None
    ]
    ask = "Which image key, install command and test command should be used? Answer with all three."
    if not candidates:
        return CannotDetect(
            question=f"No build files were found at the repository root, so how to test it is unknown. {ask}"
        )
    if len(candidates) > 1:
        found = ", ".join(sorted(p.stack for p in candidates))
        return CannotDetect(question=f"Several stacks were found at the repository root ({found}). {ask}")
    return candidates[0]
