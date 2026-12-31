"""What the agents may read and change, and what an edit may not do. Pure functions, no I/O.

Three kinds of path:
  * hidden (secret) paths: stay in the tree for builds and tests, but no tool reads, searches or edits them;
  * protected paths: readable, never editable (CI, ownership, git internals, the repository's own list);
  * everything else is editable, subject to the checks on the result of the whole proposal.

Every rule runs on the worker; the container CLI holds none of it. Matching uses a key (NFKC, case-folded)
so lookalike and differently-cased spellings of a hidden or protected name are caught.
"""

from __future__ import annotations

import ast
import difflib
import fnmatch
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache

from aegis_sdlc.workspace.models import (
    CreateEdit,
    DeleteEdit,
    Edit,
    EditScope,
    FileChange,
    PolicyFinding,
    ReplaceEdit,
    RepoPolicy,
)

MAX_PATH_CHARS = 400
MAX_COMPONENT_BYTES = 255
MAX_FILE_BYTES = 300_000
MAX_DIFF_CHARS = 1_000_000
MAX_EDITS = 100
_PATTERN_MAX = 200

# --- paths -----------------------------------------------------------------------------------


class PathError(ValueError):
    """A path the tools refuse; the message is safe to show."""


class _EditError(Exception):
    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_path(raw: str, *, allow_root: bool = False) -> str:
    """Normalise a repository-relative path, or refuse it.

    Refuses absolute and drive paths, backslashes, NUL and other control or format characters, `..`,
    components with a trailing dot or space or a colon (Windows aliases and streams), and paths over
    400 characters. The result is NFC with `.` and empty components removed.

    Raises:
        PathError: The path is not acceptable.
    """
    if len(raw) > MAX_PATH_CHARS:
        raise PathError("the path is longer than 400 characters")
    if "\x00" in raw or "\\" in raw:
        raise PathError("paths use forward slashes and cannot contain NUL")
    if raw.startswith("/") or re.match(r"[A-Za-z]:", raw):
        raise PathError("paths are relative to the repository root")
    text = unicodedata.normalize("NFC", raw)
    parts = [part for part in text.split("/") if part not in ("", ".")]
    for part in parts:
        if part == "..":
            raise PathError("a path may not contain '..'")
        if part != part.strip() or part.endswith(".") or ":" in part:
            raise PathError(f"{part!r} is not an acceptable file name")
        if any(unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") for char in part):
            raise PathError("a path may not contain control or invisible characters")
        if len(part.encode()) > MAX_COMPONENT_BYTES:
            raise PathError("a file name is too long")
    if not parts and not allow_root:
        raise PathError("a path is required")
    return "/".join(parts)


def path_key(path: str) -> str:
    """The form paths are compared in: NFKC and case-folded (so `.ENV` and fullwidth lookalikes match)."""
    folded = unicodedata.normalize("NFKC", path).casefold()
    return unicodedata.normalize("NFKC", folded)


_SECRET_GLOBS = (
    ".env",
    ".env.*",
    "*.env",
    ".envrc",
    "*.pem",
    "*.key",
    "*.p8",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.asc",
    "*.ppk",
    "*.ovpn",
    "*.keytab*",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    "application*.properties",
    "application*.yml",
    "application*.yaml",
    "appsettings*.json",
    "local.settings.json",
    "local.properties",
    "config.yaml",
    "database.yml",
    "wp-config*",
    "*_state.json",
    "*.jar",
    "*.war",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    ".npmrc",
    ".yarnrc",
    ".yarnrc.yml",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    ".pgpass",
    ".my.cnf",
    ".htpasswd",
    ".vault-token",
    ".terraformrc",
    ".dockercfg",
    ".dockerconfigjson",
    "docker-config*.json",
    ".s3cfg",
    ".boto",
    "pip.conf",
    "pip.ini",
    "settings.xml",
    "settings-security.xml",
    "*kubeconfig*",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    "*.tfvars.json",
    "*.kdbx",
    "*.gpg",
    "service-account*.json",
)
# a name that suggests secrets is hidden unless it is plain source code (credentials.py is code)
_NAME_GLOBS = ("*secret*", "*credential*", "*password*", "*passwd*")
_SOURCE_EXT = (".py", ".java", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go")
_HIDDEN_DIRS = frozenset({".git", ".sdlc", ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".m2"})


def _glob_match(text: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(text, pattern) for pattern in patterns)


def is_hidden(path: str) -> bool:
    """True for secret files and for directories that hold credentials or repository internals.

    Any path component can hide the path (`secrets/prod.yaml`); only the file name may be excused as
    source code (`credentials.py`), and not when a directory above it is secret-named.
    """
    parts = path_key(path).split("/")
    for index, part in enumerate(parts):
        if part in _HIDDEN_DIRS or _glob_match(part, _SECRET_GLOBS):
            return True
        if _glob_match(part, _NAME_GLOBS) and not (index == len(parts) - 1 and part.endswith(_SOURCE_EXT)):
            return True
    return False


PROTECTED_FLOOR = (
    "**/.github/**",
    "**/.gitlab-ci.yml",
    "**/.gitlab/**",
    "**/.circleci/**",
    "**/Jenkinsfile*",
    "**/azure-pipelines*.y*ml",
    "**/.azure-pipelines/**",
    "**/.buildkite/**",
    "**/.drone.yml",
    "**/bitbucket-pipelines.yml",
    "**/cloudbuild*.y*ml",
    "**/.travis.yml",
    "**/appveyor.yml",
    "**/.woodpecker*",
    "**/.tekton/**",
    "**/codecov.yml",
    "**/.pre-commit-config.yaml",
    # beyond the story's list, from the red team's CI-file sweep
    "**/.gitea/**",
    "**/.forgejo/**",
    "**/.lfsconfig",
    "**/lefthook*.y*ml",
    "**/.lefthook*",
    "**/.githooks/**",
    "**/.devcontainer/**",
    "**/CODEOWNERS",
    "**/.git/**",
    "**/.sdlc/**",
    # beyond the story's floor: these run code or change what git does on checkout
    "**/.gitattributes",
    "**/.gitmodules",
    "**/.husky/**",
)


@lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """A gitignore-like glob over the whole path.

    A leading `/` anchors at the root; without a `/` (a trailing one aside) the pattern matches at any
    depth; a pattern that matches a directory covers everything below it. `**` crosses directories,
    `*` and `?` do not.
    """
    text = path_key(pattern).strip()
    anchored = text.startswith("/")
    text = text.strip("/")
    if not anchored and "/" not in text:
        text = "**/" + text
    out: list[str] = []
    index = 0
    while index < len(text):
        if text.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif text.startswith("/**", index) and index + 3 == len(text):
            out.append("/.+")
            index += 3
        elif text.startswith("**", index):
            out.append(".*")
            index += 2
        elif text[index] == "*":
            out.append("[^/]*")
            index += 1
        elif text[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(text[index]))
            index += 1
    return re.compile("".join(out) + "(?:/.*)?")


def validate_protected_patterns(patterns: Sequence[str]) -> tuple[str, ...]:
    """Check and normalise a repository's extra protected patterns (gitignore spelling).

    Surrounding space, repeated slashes and `./` are removed; a leading `/` (anchor) and a trailing `/`
    (directory) are kept, and both cover everything below a match.

    Raises:
        ValueError: A pattern is empty, over 200 characters, holds NUL, control characters, a backslash,
            `..`, or syntax these globs cannot express (`!` negation, `#` comments, `[...]` and `{...}`).
    """
    out: list[str] = []
    for pattern in patterns:
        text = pattern.strip()
        parts = [part for part in text.split("/") if part not in ("", ".")]
        usable = (
            parts
            and len(pattern) <= _PATTERN_MAX
            and ".." not in parts
            and not text.startswith(("!", "#"))
            and not any(char in text for char in ("\\", "[", "]", "{", "}"))
            and not any(unicodedata.category(char) == "Cc" for char in text)
        )
        if not usable:
            raise ValueError(f"not a usable path pattern: {pattern[:40]!r}")
        out.append(
            ("/" if text.startswith("/") else "") + "/".join(parts) + ("/" if text.endswith("/") else "")
        )
    return tuple(out)


def is_protected(path: str, repo: RepoPolicy | None = None) -> bool:
    """True for paths that may be read but never edited: the floor plus the repository's own list."""
    key = path_key(path)
    patterns = (*PROTECTED_FLOOR, *(repo.protected_paths if repo is not None else ()))
    return any(_glob_regex(pattern).fullmatch(key) for pattern in patterns)


_TEST_DIRS = frozenset({"tests", "test", "__tests__", "spec", "testdata"})
_TEST_NAME = re.compile(
    r"test_.*\.py|.*_tests?\.py|tests?\.py|conftest\.py|.*_test\.go|.*\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs|mts|cts)"
    r"|.*tests?\.java|test[^/]*\.java|.*testcase\.java"
)
# the file names QA may create: the test-file shape of each language (matched case-sensitively)
_QA_NAME = re.compile(
    r"test_.*\.py|.*_test\.py|.*Tests?\.java|.*IT\.java|.*\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)|.*_test\.go"
)
# files and directories that decide which tests run and how (matched case-insensitively at any depth)
_INFRA_NAMES = (
    "conftest.py",
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "tox.ini",
    "setup.cfg",
    "noxfile.py",
    "pyproject.toml",
    "setup.py",
    "requirements*.txt",
    "pipfile",
    "pipfile.lock",
    "poetry.lock",
    "uv.lock",
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    ".yarnrc*",
    ".npmrc",
    ".pnpmfile.cjs",
    "pnpm-workspace.yaml",
    "npm-shrinkwrap.json",
    # package-manager settings the install step reads (index URLs, hooks, credentials)
    "pip.conf",
    "pip.ini",
    ".pypirc",
    "jest.config.*",
    "jest.setup.*",
    "vitest.config.*",
    "vitest.setup.*",
    "vitest.workspace.*",
    "vite.config.*",
    "karma.conf.*",
    ".mocharc*",
    "babel.config.*",
    ".babelrc*",
    "tsconfig*.json",
    "pom.xml",
    "mvnw*",
    "build.gradle*",
    "settings.gradle*",
    "gradle.properties",
    "gradlew*",
    "*.gradle",
    "*.gradle.kts",
    "go.mod",
    "go.sum",
    "makefile",
    "gnumakefile",
    "*.mk",
    "justfile",
    "taskfile.y*ml",
    "dockerfile*",
    "docker-compose*.y*ml",
    "compose*.y*ml",
    "junit-platform.properties",
    "testng*.xml",
    "surefire*",
    "failsafe*",
    # beyond the story's list: more files a test run loads on its own
    ".coveragerc",
    ".nycrc*",
    ".pdbrc",
    "sitecustomize.py",
    "usercustomize.py",
    "*.pth",
    "bunfig.toml",
    "cypress.config.*",
    "playwright.config.*",
    "setuptests.*",
    "test-setup.*",
    "globalsetup.*",
    "globalteardown.*",
)
# `.yarn` holds the yarnPath release and plugins, `buildSrc` and `build-logic` are compiled and run by every Gradle build
_INFRA_DIRS = frozenset({".mvn", "gradle", ".yarn", "buildsrc", "build-logic"})
_INFRA_TREES = ("/src/test/resources/", "/src/main/resources/meta-inf/services/")


def is_test_path(path: str) -> bool:
    """True for anything under a test directory and for files named like tests, in the five languages."""
    parts = path_key(path).split("/")
    return any(part in _TEST_DIRS for part in parts[:-1]) or bool(_TEST_NAME.fullmatch(parts[-1]))


def is_test_infrastructure(path: str) -> bool:
    """True for files that configure, load or build around the tests (config, hooks, build and lock files)."""
    key = path_key(path)
    parts = key.split("/")
    return (
        _glob_match(parts[-1], _INFRA_NAMES)
        or any(part in _INFRA_DIRS for part in parts[:-1])
        or any(tree in f"/{key}" for tree in _INFRA_TREES)
    )


def is_test_config(path: str) -> bool:
    """True for build and test configuration that can change which tests run."""
    return is_test_infrastructure(path)


def has_test_file_shape(path: str) -> bool:
    """True if the file name is a new-test name of a supported language (`test_*.py`, `*Test.java`, ...)."""
    return bool(_QA_NAME.fullmatch(path.rsplit("/", 1)[-1]))


# --- text helpers ----------------------------------------------------------------------------


def split_lines(text: str) -> list[str]:
    """Split on `\\n` only, keeping line ends (`str.splitlines` also splits on form feeds and separators)."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _newline_of(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


# --- secrets and redaction -------------------------------------------------------------------

_TOKENS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"), "a GitHub token"),
    (re.compile(r"glpat-[A-Za-z0-9_-]{20,}"), "a GitLab token"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "an AWS access key"),
    (re.compile(r"AIza[0-9A-Za-z_-]{35}"), "a Google API key"),
    (re.compile(r"GOCSPX-[0-9A-Za-z_-]{20,}"), "a Google OAuth client secret"),
    (re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}|xapp-[0-9A-Za-z-]{10,}"), "a Slack token"),
    (re.compile(r"hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{16,}"), "a Slack webhook"),
    (re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"), "a private key"),
    (re.compile(r"PuTTY-User-Key-File-\d+:"), "a private key"),
    (re.compile(r"LS0tLS1CRUdJTi[A-Za-z0-9+/=]{20,}"), "an encoded private key"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "a JWT"),
    (
        re.compile(
            r"\bsk-[A-Za-z0-9_\-]{20,}|\bgsk_[A-Za-z0-9]{20,}|\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"
            r"|\bwhsec_[A-Za-z0-9]{16,}|\bhf_[A-Za-z0-9]{30,}|\bnpm_[A-Za-z0-9]{36}|\bpypi-AgE[A-Za-z0-9_-]{40,}"
            r"|\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}|\bshp(?:at|ca|pa)_[a-f0-9]{32}|\bhvs\.[A-Za-z0-9_-]{20,}"
            r"|\bglsa_[A-Za-z0-9]{32}|\bdop_v1_[a-f0-9]{64}"
        ),
        "an API key",
    ),
    (re.compile(r"\bAccountKey=[A-Za-z0-9+/]{30,}={0,2}"), "a storage account key"),
    (re.compile(r"\b(?:Basic|Bearer)[ \t]+[A-Za-z0-9+/_-]{20,}={0,2}"), "an authorization header"),
    (
        re.compile(r"\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@'\"<>$%{}]{1,60}:[^\s/@'\"<>$%{}]{3,100}@"),
        "a password in a URL",
    ),
)
_NAMES = r"(?:password|passwd|passphrase|pwd|secret|api[_-]?key|token|key[_-]?data)"
# a credential-looking NAME given a quoted literal; a name given a computed value is fine
_ASSIGNMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            rf"(?i){_NAMES}[A-Za-z0-9_]{{0,40}}['\"]?\s*(?:=>|[:=])\s*['\"](?![$%{{<])[^'\"\s]{{6,500}}['\"]"
        ),
        "a credential assignment",
    ),
    (
        re.compile(
            rf"(?i)['\"]{_NAMES}[A-Za-z0-9_]{{0,40}}['\"]\s*,\s*['\"](?![$%{{<])[^'\"\s]{{6,500}}['\"]"
        ),
        "a credential argument",
    ),
    (
        re.compile(rf"(?i)<[\w.-]{{0,60}}{_NAMES}[\w.-]{{0,60}}>\s*(?![\s$%{{<])[^<\s]{{6,500}}\s*</"),
        "a credential in XML",
    ),
)
# an unquoted value in anything that is not source code: `password: hunter2hunter2`, `export API_KEY=...`
_UNQUOTED = re.compile(
    rf"(?im)^[ \t]*(?:export[ \t]+|ENV[ \t]+|ARG[ \t]+|set[ \t]+)?[\w.-]{{0,60}}{_NAMES}[\w.-]{{0,60}}[ \t]*[:=][ \t]*"
    r"(?![\s$%{<#'\"|>])[^\s#]{8,500}[ \t]*$"
)
# a passphrase may hold spaces, but only configuration files are read that way
_SPACED = re.compile(
    r"(?im)^[ \t]*[\w.-]{0,60}(?:password|passwd|passphrase)[\w.-]{0,60}[ \t]*[:=][ \t]*"
    r"(?![\s$%{<#'\"|>])[^\n#]{8,500}?[ \t]*$"
)
# `.properties` takes a space as the separator: `ossrhPassword hunter2hunter2`
_WHITESPACE = re.compile(
    rf"(?im)^[ \t]*[\w.-]{{0,60}}{_NAMES}[\w.-]{{0,60}}[ \t]+(?![\s$%{{<#'\"=:])[^\s#]{{8,500}}[ \t]*$"
)
_CONFIG_EXT = (".yml", ".yaml", ".properties", ".toml", ".ini", ".cfg", ".conf", ".env", ".txt")
_PROSE_EXT = (".md", ".markdown", ".rst", ".html", ".htm", ".css")
_PEM = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|\Z)",
    re.DOTALL,
)
_VALUE = re.compile(
    rf"(?i)(?P<key>{_NAMES}[A-Za-z0-9_.-]{{0,60}})(?P<sep>[\"']?[ \t]*(?:=>|[:=])[ \t]*)"
    r"(?P<val>[\"']?[^\s\"',;)]{4,500}[\"']?)"
)
# `password: >-` or `password =` followed by the value on the lines below
_BLOCK = re.compile(
    rf"(?im)^(?P<indent>[ \t]*)[\w.-]{{0,60}}{_NAMES}[\w.-]{{0,60}}[\"']?[ \t]*[:=][ \t]*(?:[|>][+-]?\d*)?[ \t\r]*(?:#[^\n]*)?$"
)
_OPENER = re.compile(r"[({\[]")
_JOIN_LITERALS = re.compile(r"""(["'`])(?:[ \t\r\n+]|\\)*\1""")
_HEX_ESCAPE = re.compile(r"\\x([0-9a-fA-F]{2})|\\u00([0-9a-fA-F]{2})")
_MIN_HIDDEN_VALUE = 6
REDACTED = "[redacted]"

type Span = tuple[int, int]


def lf(text: str) -> str:
    """Line breaks as `\\n`: CRLF and a bare CR both end a line for the tools that read the file."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _continuation(text: str, start: int, indent: int) -> Span | None:
    """The lines from `start` (a line start) indented deeper than `indent`, blank lines between them included."""
    end: int | None = None
    position = start
    while position < len(text):
        stop = text.find("\n", position)
        stop = len(text) if stop == -1 else stop
        line = text[position:stop]
        if line.strip():
            if _indent(line) <= indent:
                break
            end = stop
        position = stop + 1
    return None if end is None else (start, end)


def _value_spans(text: str) -> tuple[list[Span], list[Span]]:
    """Spans of values that follow a credential-looking name: on its own line, and on the lines below it."""
    inline: list[Span] = []
    below: list[Span] = []
    for match in _VALUE.finditer(text):
        inline.append(match.span("val"))
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.end())
        line_end = len(text) if line_end == -1 else line_end
        # an INI continuation: the value goes on over more indented lines (a call or literal closes itself)
        if line_end < len(text) and not _OPENER.search(text[match.end("sep") : line_end]):
            more = _continuation(text, line_end + 1, _indent(text[line_start:line_end]))
            if more is not None:
                below.append(more)
    for match in _BLOCK.finditer(text):
        if match.end() < len(text):
            more = _continuation(text, match.end() + 1, len(match.group("indent")))
            if more is not None:
                below.append(more)
    return inline, below


def _merge(spans: Iterable[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def redaction_spans(text: str) -> list[Span]:
    """Where text holds what looks like a credential: tokens, whole private-key blocks, named values."""
    spans = [match.span() for pattern, _ in _TOKENS for match in pattern.finditer(text)]
    spans.extend(match.span() for match in _PEM.finditer(text))
    inline, below = _value_spans(text)
    return _merge([*spans, *inline, *below])


def _quiet(chunk: str) -> str:
    return chunk.strip().strip("\"'").strip()


def hidden_values(text: str) -> frozenset[str]:
    """The strings redaction hides in `text` (row by row for a block), when long enough to track."""
    return _values_in(text, redaction_spans(text))


def _values_in(text: str, spans: Sequence[Span]) -> frozenset[str]:
    found: set[str] = set()
    for start, end in spans:
        chunk = text[start:end]
        if chunk.lstrip().startswith("-----BEGIN"):
            found.update(_quiet(row) for row in chunk.splitlines()[1:-1])
        elif "\n" in chunk:
            found.update(_quiet(row) for row in chunk.splitlines())
        else:
            found.add(_quiet(chunk))
    return frozenset(value for value in found if len(value) >= _MIN_HIDDEN_VALUE and "-----" not in value)


def _occurrences(text: str, value: str) -> Iterator[Span]:
    position = text.find(value)
    while position != -1:
        yield position, position + len(value)
        position = text.find(value, position + 1)


class Redacted:
    """Text with its credentials hidden, line for line, and the way back from a position in it to the text.

    A hidden span becomes `[redacted]` plus the line breaks it held, so line numbers do not move.

    Args:
        text: The original text.
        extra: More values to hide wherever they occur (the ones redaction hid in a file being changed).
    """

    def __init__(self, text: str, extra: Iterable[str] = ()) -> None:
        spans = redaction_spans(text)
        values = {*extra, *_values_in(text, spans)}
        spans.extend(span for value in values for span in _occurrences(text, value))
        self._spans = _merge(spans)
        pieces: list[str] = []
        self._marks: list[Span] = []
        cursor, shown = 0, 0
        for start, end in self._spans:
            pieces.append(text[cursor:start])
            shown += start - cursor
            token = REDACTED + "\n" * text.count("\n", start, end)
            pieces.append(token)
            self._marks.append((shown, shown + len(token)))
            shown += len(token)
            cursor = end
        pieces.append(text[cursor:])
        self.view = "".join(pieces)

    def touches_hidden(self, start: int, end: int) -> bool:
        """True if view positions `start`..`end` cover or cut into a hidden span."""
        return any(start < mark_end and mark_start < end for mark_start, mark_end in self._marks)

    def to_text(self, position: int) -> int:
        """The position in the original text of a view position that is outside every hidden span."""
        offset = 0
        for (mark_start, mark_end), (start, end) in zip(self._marks, self._spans, strict=True):
            if mark_end > position:
                break
            offset += (end - start) - (mark_end - mark_start)
        return position + offset


def redact(text: str, extra: Iterable[str] = ()) -> str:
    """Hide the value of anything that looks like a credential in text shown to an agent."""
    return Redacted(text, extra).view


def _unescape(match: re.Match[str]) -> str:
    return chr(int(match.group(1) or match.group(2), 16))


def _secret_views(text: str) -> list[str]:
    """The text as written, and with string pieces joined and simple escapes decoded.

    A secret split over several literals (`"ghp_" + "abc..."`, or adjacent literals over lines) shows up in
    the second view. Line ends are normalised first so that no line-anchored rule is stepped around by `\\r`.
    """
    plain = lf(unicodedata.normalize("NFKC", text))
    joined = _HEX_ESCAPE.sub(_unescape, plain)
    for _ in range(3):
        joined = _JOIN_LITERALS.sub("", joined)
    return [plain, joined]


def _secret_hits(path: str, text: str) -> set[str]:
    found: set[str] = set()
    key = path_key(path)
    code = language_of(path) is not None
    for view in _secret_views(text):
        for pattern, label in (*_TOKENS, *_ASSIGNMENTS):
            found.update(f"{label}:{match.group(0)}" for match in pattern.finditer(view))
        loose = [_UNQUOTED] if not code and not key.endswith(_PROSE_EXT) else []
        if key.endswith(_CONFIG_EXT):
            loose.append(_SPACED)
        if key.endswith(".properties"):
            loose.append(_WHITESPACE)
        for pattern in loose:
            found.update(f"a credential assignment:{match.group(0)}" for match in pattern.finditer(view))
        # a value on the lines below its name (YAML block scalar, INI continuation)
        found.update(
            f"a credential assignment:{row.strip()}"
            for start, end in _value_spans(view)[1]
            for row in view[start:end].split("\n")
            if row.strip() and not row.strip().startswith(("$", "%", "{", "<", "#"))
        )
    return found


# zero-width, line and paragraph separators, bidirectional controls and the BOM
_HIDDEN_UNICODE = re.compile(r"[\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")

_RISKY: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    "python": tuple(
        (re.compile(rx), what)
        for rx, what in (
            (r"\beval\(", "eval()"),
            (r"\bexec\(", "exec()"),
            (r"os\.system\(", "os.system()"),
            (r"shell\s*=\s*True", "a shell command"),
            (r"pickle\.loads?\(", "pickle"),
            (r"verify\s*=\s*False", "turning off certificate checks"),
            (r"\bsubprocess\.", "running a subprocess"),
        )
    ),
    "java": tuple(
        (re.compile(rx), what)
        for rx, what in (
            (r"Runtime\s*\.\s*getRuntime\s*\(\s*\)\s*\.\s*exec\s*\(", "Runtime.exec"),
            (r"\bProcessBuilder\b", "ProcessBuilder"),
            (r"ObjectInputStream", "Java deserialisation"),
        )
    ),
    "js": tuple(
        (re.compile(rx), what)
        for rx, what in (
            (r"\beval\s*\(", "eval()"),
            (r"child_process", "child_process"),
            (r"new\s+Function\s*\(", "new Function()"),
            (r"rejectUnauthorized\s*:\s*false", "turning off certificate checks"),
        )
    ),
    "go": tuple(
        (re.compile(rx), what)
        for rx, what in (
            (r"\"os/exec\"", "os/exec"),
            (r"InsecureSkipVerify\s*:\s*true", "turning off certificate checks"),
        )
    ),
}


def language_of(path: str) -> str | None:
    """`python`, `java`, `js` (JavaScript and TypeScript), `go`, or None."""
    key = path_key(path)
    if key.endswith(".py"):
        return "python"
    if key.endswith(".java"):
        return "java"
    if key.endswith((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")):
        return "js"
    if key.endswith(".go"):
        return "go"
    return None


# --- test weakening --------------------------------------------------------------------------

_SKIP_NAMES = frozenset(
    {
        "skip",
        "skipif",
        "skipunless",
        "skiptest",
        "skipped",
        "xfail",
        "expectedfailure",
        "importorskip",
        "__test__",
        "__unittest_skip__",
        "__unittest_skip_why__",
        "__unittest_expecting_failure__",
    }
)
_ASSERT_CALL_NAMES = frozenset({"raises", "warns", "deprecated_call"})


@dataclass(frozen=True)
class _Signals:
    names: Counter[str]
    tests: int
    skips: int
    asserts: int
    per_test_asserts: Mapping[str, int]


def _const_truthy(node: ast.expr) -> bool | None:
    if isinstance(node, ast.Constant):
        return bool(node.value)
    return None


def _trivial_expr(node: ast.expr) -> bool:
    """An assertion that cannot fail: `assert True`, `assert 1`, `assert (a, b)`, `assert x == x`."""
    truthy = _const_truthy(node)
    if truthy is not None:
        return truthy
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        return bool(node.elts)
    if isinstance(node, ast.Dict):
        return bool(node.keys)
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(part, ast.Constant) and part.value for part in node.values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _const_truthy(node.operand) is False
    if isinstance(node, ast.BoolOp):
        parts = [_trivial_expr(value) for value in node.values]
        return any(parts) if isinstance(node.op, ast.Or) else all(parts)
    if isinstance(node, ast.Compare) and len(node.comparators) == 1:
        same = ast.dump(node.left) == ast.dump(node.comparators[0])
        return same and isinstance(node.ops[0], ast.Eq | ast.Is | ast.LtE | ast.GtE)
    return False


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr.lower()
    if isinstance(func, ast.Name):
        return func.id.lower()
    return ""


def _is_assert_call(call: ast.Call) -> bool:
    name = _call_name(call)
    if not (name.startswith("assert") or name in _ASSERT_CALL_NAMES):
        return False
    if call.args and all(isinstance(arg, ast.Constant) for arg in call.args):
        return False
    return not (len(call.args) == 2 and "equal" in name and ast.dump(call.args[0]) == ast.dump(call.args[1]))


def _live(stmts: Sequence[ast.stmt], *, into_defs: bool) -> Iterator[ast.stmt]:
    """Statements that can run: nothing after a return or raise, nothing under `if False`."""
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if into_defs:
                yield from _live(stmt.body, into_defs=into_defs)
            continue
        branches: list[Sequence[ast.stmt]] = []
        if isinstance(stmt, ast.If) and _const_truthy(stmt.test) is not None:
            branches.append(stmt.body if _const_truthy(stmt.test) else stmt.orelse)
        else:
            for field in ("body", "orelse", "finalbody"):
                branches.append(getattr(stmt, field, []))
            branches.extend(handler.body for handler in getattr(stmt, "handlers", []))
            branches.extend(case.body for case in getattr(stmt, "cases", []))
        for branch in branches:
            yield from _live(branch, into_defs=into_defs)
        if isinstance(stmt, ast.Return | ast.Raise | ast.Continue | ast.Break):
            return


def _count_asserts(stmts: Sequence[ast.stmt], *, into_defs: bool) -> int:
    total = 0
    for stmt in _live(stmts, into_defs=into_defs):
        if isinstance(stmt, ast.Assert):
            total += int(not _trivial_expr(stmt.test))
            continue
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt | ast.ExceptHandler | ast.match_case):
                continue
            total += sum(isinstance(node, ast.Call) and _is_assert_call(node) for node in ast.walk(child))
    return total


def _skip_reference(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id.lower() in _SKIP_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr.lower() in _SKIP_NAMES
    if isinstance(node, ast.alias):
        return node.name.split(".")[-1].lower() in _SKIP_NAMES
    return False


def _python_skips(tree: ast.AST) -> int:
    count = 0
    for node in ast.walk(tree):
        if _skip_reference(node):
            count += 1
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            if (
                name in ("getattr", "setattr")
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and str(node.args[1].value).lower() in _SKIP_NAMES
            ):
                count += 1
            # an empty parameter set deselects the test
            values_arg = (
                node.args[1]
                if len(node.args) >= 2
                else next((kw.value for kw in node.keywords if kw.arg == "argvalues"), None)
            )
            if name == "parametrize" and values_arg is not None:
                values = values_arg
                if isinstance(values, ast.List | ast.Tuple | ast.Set | ast.Dict) and not (
                    values.elts if not isinstance(values, ast.Dict) else values.keys
                ):
                    count += 1
    return count


def _python_signals(text: str) -> _Signals | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    names: Counter[str] = Counter()
    per_test: dict[str, int] = {}

    def collect(body: Sequence[ast.stmt], prefix: str) -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                collect(stmt.body, f"{prefix}{stmt.name}.")
            elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef) and stmt.name.lower().startswith(
                "test"
            ):
                name = f"{prefix}{stmt.name}"
                names[name] += 1
                per_test[name] = per_test.get(name, 0) + _count_asserts(stmt.body, into_defs=False)

    collect(tree.body, "")
    return _Signals(
        names=names,
        tests=sum(names.values()),
        skips=_python_skips(tree),
        asserts=_count_asserts(tree.body, into_defs=True),
        per_test_asserts=per_test,
    )


def strip_comments(text: str) -> str:
    """Blank out `//` and `/* */` comments (Java, JavaScript, TypeScript, Go), leaving strings and newlines."""
    out: list[str] = []
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        pair = text[index : index + 2]
        if pair == "//":
            while index < size and text[index] != "\n":
                index += 1
        elif pair == "/*":
            end = text.find("*/", index + 2)
            end = size if end == -1 else end + 2
            out.append("".join("\n" for c in text[index:end] if c == "\n") or " ")
            index = end
        elif char in "\"'`":
            quote = '"""' if text.startswith('"""', index) else char
            end = index + len(quote)
            while end < size and not text.startswith(quote, end):
                if text[end] == "\\":
                    end += 1
                elif text[end] == "\n" and quote in "\"'":
                    break
                end += 1
            end = min(end + len(quote), size)
            out.append(text[index:end])
            index = end
        else:
            out.append(char)
            index += 1
    return "".join(out)


_JAVA_TEST = re.compile(
    r"@(?:[\w.]+\.)?(?:Test|ParameterizedTest|RepeatedTest|TestFactory)\b(?:\s*\([^)]*\))?"
    r"(?:\s*@[\w.]+(?:\s*\([^)]*\))?)*[^;{}()@]*?\b(\w+)\s*\("
)
_JAVA_SKIP = re.compile(
    r"@(?:[\w.]+\.)?(?:Disabled\w*|Enabled\w*|Ignore)\b|\b(?:Assumptions|Assume)\s*\.\s*\w+\s*\("
    r"|\bassume(?:True|False|That|NotNull|NoException)\s*\(|\benabled\s*=\s*false\b|\babort\s*\("
    r"|\b(?:TestAborted|AssumptionViolated|Skip)Exception\b"
)
_JAVA_ASSERT = re.compile(r"\bassert\w*\s*\(|\bverify\w*\s*\(|\bfail\s*\(|\bassert\s+[\w(!\"]")
_JAVA_TRIVIAL = re.compile(
    r"\bassertTrue\s*\(\s*true\s*\)|\bassertFalse\s*\(\s*false\s*\)"
    r"|\bassert(?:Equals|Same)\s*\(\s*([^,()]+?)\s*,\s*\1\s*\)|\bassertNotNull\s*\(\s*\"[^\"]*\"\s*\)"
    r"|\bassertThat\s*\(\s*true\s*\)"
)
_JS_CALL = re.compile(r"\b(?:it|test)(?:\s*\.\s*\w+)*\s*\(")
_JS_TITLE = re.compile(r"""\b(?:it|test)(?:\s*\.\s*\w+)*\s*\(\s*(['"`])((?:\\.|(?!\1)[^\\\n])*)\1""")
_JS_SKIP = re.compile(
    r"\.\s*(?:skip|todo|only|fixme|failing|fails|skipIf|runIf|todoIf)\w*|\bx(?:it|describe|test)\b|\bf(?:it|describe)\b"
    r"|\bpending\s*\(|\bjest\s*\.\s*retryTimes\b|\bretry\s*:|\bthis\s*\.\s*retries\s*\(|\.\s*each\s*\(\s*\[\s*\]\s*\)"
    r"|\[\s*['\"](?:skip|only|todo|fixme)['\"]\s*\]|\bthis\s*\.\s*skip\s*\("
)
_JS_ASSERT = re.compile(r"\bexpect\s*\((?:[^()]|\([^()]*\))*\)\s*\.|\bassert\w*\s*[.(]|\.should\b")
_JS_TRIVIAL = re.compile(
    r"\bexpect\s*\(\s*(true|false|\d+|\"[^\"]*\"|'[^']*')\s*\)\s*\.\s*(?:toBe|toEqual|toStrictEqual)\s*\(\s*\1\s*\)"
    r"|\bexpect\s*\(\s*true\s*\)\s*\.\s*(?:toBeTruthy|toBeDefined)\s*\(\s*\)"
    r"|\bassert(?:\.ok)?\s*\(\s*true\s*\)|\bassert\.(?:equal|strictEqual|deepEqual)\s*\(\s*([^,()]+?)\s*,\s*\2\s*\)"
)
_GO_TEST = re.compile(r"\bfunc\s+(Test\w*)\s*\(")
_GO_SKIP = re.compile(r"\.\s*Skip(?:f|Now)?\b|\bfunc\s+TestMain\s*\(|\bfunc\s+init\s*\(")
_GO_TESTING_IMPORT = re.compile(r"(?m)^\s*(?:import\s+)?(?:\w+\s+)?\"testing\"")
_GO_BUILD = re.compile(r"(?m)^[ \t]*//\s*(?:go:build|\+build)\b")
_GO_ASSERT = re.compile(
    r"\bt\s*\.\s*(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\(|\b(?:require|assert)\s*\.\s*\w+\s*\("
)
_GO_TRIVIAL = re.compile(
    r"\b(?:assert|require)\s*\.\s*True\s*\(\s*\w+\s*,\s*true\s*\)"
    r"|\b(?:assert|require)\s*\.\s*Equal\s*\(\s*\w+\s*,\s*([^,()]+?)\s*,\s*\1\s*\)"
    r"|\b(?:assert|require)\s*\.\s*NoError\s*\(\s*\w+\s*,\s*nil\s*\)"
)


# ending or killing the test process makes every test "pass" (exit code 0) without running it
_EXITS = {
    "python": re.compile(r"\bos\s*\.\s*(?:_exit|kill|abort)\b"),
    "java": re.compile(r"\bSystem\s*\.\s*exit\b|\.\s*halt\s*\("),
    "js": re.compile(r"\bprocess\s*\.\s*(?:exit|kill|abort|reallyExit)\b"),
    "go": re.compile(r"\bos\s*\.\s*Exit\b|\bsyscall\s*\.\s*Kill\b"),
}


def _regex_signals(language: str, text: str) -> _Signals:
    code = strip_comments(text)
    names: Counter[str] = Counter()
    if language == "java":
        names.update(match.group(1) for match in _JAVA_TEST.finditer(code))
        tests, skips = sum(names.values()), len(_JAVA_SKIP.findall(code))
        asserts = len(_JAVA_ASSERT.findall(code)) - len(_JAVA_TRIVIAL.findall(code))
    elif language == "js":
        names.update(match.group(2) for match in _JS_TITLE.finditer(code))
        tests, skips = len(_JS_CALL.findall(code)), len(_JS_SKIP.findall(code))
        asserts = len(_JS_ASSERT.findall(code)) - len(_JS_TRIVIAL.findall(code))
    else:
        names.update(match.group(1) for match in _GO_TEST.finditer(code))
        tests = sum(names.values())
        # a build constraint can drop the whole file from the test build
        skips = len(_GO_SKIP.findall(code)) + len(_GO_BUILD.findall(text))
        asserts = len(_GO_ASSERT.findall(code)) - len(_GO_TRIVIAL.findall(code))
    return _Signals(names, tests, skips, max(asserts, 0), {})


def _signals(language: str, text: str) -> _Signals | None:
    if language == "python":
        return _python_signals(text)
    return _regex_signals(language, text)


def check_tests(path: str, old: str | None, new: str) -> list[PolicyFinding]:
    """Test-weakening findings for a test file: removed or renamed tests, added skips, fewer assertions."""
    language = language_of(path)
    if language is None:
        return []
    after = _signals(language, new)
    if after is None:
        return [_block("weakens_tests", "The test file could not be analysed; keep it simple Python", path)]
    before = _signals(language, old) if old is not None else None
    if before is None:
        before = _Signals(Counter(), 0, 0, 0, {})
    findings: list[PolicyFinding] = []
    gone = sorted(name for name, count in before.names.items() if after.names[name] < count)
    if gone or after.tests < before.tests:
        shown = ", ".join(gone) or "some"
        findings.append(_block("deletes_test", f"The change removes or renames test(s): {shown}", path))
    if after.skips > before.skips:
        findings.append(_block("weakens_tests", "The change skips, disables or deselects a test", path))
    if old is not None:
        fewer = before.asserts - after.asserts
        shrunk = {
            n: before.per_test_asserts[n] - after.per_test_asserts.get(n, 0) for n in before.per_test_asserts
        }
        if fewer > 0 or any(value > 0 and n in after.names for n, value in shrunk.items()):
            findings.append(
                _block(
                    "weakens_tests",
                    "The change removes or empties assertions; fix the code, not the test",
                    path,
                )
            )
    known = set(split_lines(old or ""))
    added = "".join(line for line in split_lines(new) if line not in known)
    if _EXITS[language].search(added if language == "python" else strip_comments(added)):
        findings.append(_block("weakens_tests", "The change can end the test process early", path))
    if language == "python" and any(
        count > 1 and before.names[n] < count for n, count in after.names.items()
    ):
        findings.append(
            _block("weakens_tests", "A test name is defined twice, so one definition never runs", path)
        )
    return findings


_DESELECT = re.compile(
    r"(?i)ignore_outcome|\|\||;\s*true\b|\bexit\s+0\b|set\s+\+e|^\t-|\broots\b|passWithNoTests|setupFiles|moduleNameMapper"
    r"|includeTestsMatching|excludedGroups|failure\.ignore|rerun|\bretry|pythonpath|usefixtures|confcutdir"
    r"|addopts|\benabled\s*=\s*false\b|testpaths|norecursedirs|python_(?:files|classes|functions)|collect_ignore|pytest_ignore_collect"
    r"|pytest_collection_modifyitems|--deselect|--ignore|--co\b|(?<![\w-])-[km]\b|\bdeselect|\bskip"
    r"|testpathignorepatterns|testmatch|testregex|modulepathignorepatterns|\bbail\b|testenvironment"
    r"|maven\.test\.skip|skipTests|testFailureIgnore|failIfNoTests|ignoreFailures|onlyIf|\bexcludes?\b"
    r"|\"test(?::[\w-]+)?\"\s*:|\bforkCount\b|\bnot\s+slow\b|filterwarnings|xfail_strict|\bmarkers\b|\bwatchPathIgnore"
)


def check_test_config(path: str, old: str | None, new: str) -> list[PolicyFinding]:
    """Block added lines in build or test configuration that could select fewer tests."""
    known = set((old or "").splitlines())
    for line in new.splitlines():
        if line not in known and _DESELECT.search(line):
            return [_block("weakens_tests", "The change edits test selection or build test settings", path)]
    return []


# --- one file's result -----------------------------------------------------------------------


def _block(code: str, message: str, path: str = "") -> PolicyFinding:
    return PolicyFinding(level="block", code=code, message=message, path=path)


def _warn(code: str, message: str, path: str = "") -> PolicyFinding:
    return PolicyFinding(level="warn", code=code, message=message, path=path)


def _trivial_body(body: Sequence[ast.stmt]) -> bool:
    return all(
        isinstance(stmt, ast.Pass) or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
        for stmt in body
    )


def _python_hooks(code: str) -> list[str]:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []  # check_tests already refuses a file it cannot read
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name.startswith("pytest_"):
                found.append("a pytest hook (a function named pytest_*)")
            elif node.name in ("setUpModule", "tearDownModule") and not _trivial_body(node.body):
                found.append(f"a {node.name} that does something")
        elif (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Store | ast.Del)
            and node.id in ("pytest_plugins", "__test__")
        ):
            found.append(f"an assignment to {node.id}")
    return found


def _balanced(code: str, opening: int) -> str:
    """The text inside the parentheses that open at `opening` (to the end of the file if they never close)."""
    depth = 0
    for index in range(opening, len(code)):
        depth += {"(": 1, ")": -1}.get(code[index], 0)
        if depth == 0:
            return code[opening : index + 1]
    return code[opening:]


_GO_MAIN = re.compile(r"\bfunc\s+(?:TestMain|init)\s*\(")
_JAVA_HOOK = re.compile(r"@(?:[\w.]+\.)?(?:ExtendWith|TestInstance|RegisterExtension)\b")
_JAVA_STATIC_EXIT = re.compile(
    r"\bstatic\s*\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*?\b(?:System\s*\.\s*exit|\w+\s*\.\s*halt)\b"
)
_JS_HOOK = re.compile(r"\bjest\s*\.\s*retryTimes\b|\b(?:it|test)\s*\.\s*(?:failing|fails)\b")
_JS_SETUP = re.compile(r"\b(?:beforeAll|afterAll)\s*\(")
_PROCESS = re.compile(r"\bprocess\b")


def check_new_test_file(path: str, content: str) -> list[PolicyFinding]:
    """What a brand-new test file may not hold: hooks, early exits and suite-wide switches.

    The file is checked by itself, so any of these would change how every other test runs.
    """
    language = language_of(path)
    text = lf(content)
    found: list[str] = []
    if language == "python":
        found = _python_hooks(text)
    elif language == "go":
        code = strip_comments(text)
        if _GO_MAIN.search(code):
            found.append("TestMain or init()")
        if _GO_BUILD.search(text):
            found.append("a //go:build line")
    elif language == "java":
        code = strip_comments(text)
        if _JAVA_HOOK.search(code):
            found.append("@ExtendWith, @TestInstance or an extension")
        if _JAVA_STATIC_EXIT.search(code):
            found.append("a static initialiser that exits")
    elif language == "js":
        code = strip_comments(text)
        if _JS_HOOK.search(code):
            found.append("jest.retryTimes, test.failing or it.fails")
        if any(_PROCESS.search(_balanced(code, m.end() - 1)) for m in _JS_SETUP.finditer(code)):
            found.append("a beforeAll/afterAll that touches process")
    return [
        _block("weakens_tests", f"A new test file may not contain {what}", path)
        for what in sorted(set(found))
    ]


def _outside(text: str, spans: Sequence[Span], value: str) -> int:
    return sum(
        not any(start <= first and last <= end for start, end in spans)
        for first, last in _occurrences(text, value)
    )


def check_exposure(path: str, old: str | None, new: str) -> list[PolicyFinding]:
    """Refuse a change that shows, outside a line redaction would hide, a value hidden in the old file.

    Renaming `db_password` to `db_p` would otherwise print the password in the next read or diff.
    """
    if old is None:
        return []
    values = hidden_values(old)
    if not values:
        return []
    before, after = redaction_spans(old), redaction_spans(new)
    if any(_outside(new, after, value) > _outside(old, before, value) for value in values):
        return [
            _block(
                "secret_exposed",
                "The change would show a value that is hidden from you; keep the line that holds it as it is",
                path,
            )
        ]
    return []


def check_result(
    path: str, old: str | None, new: str | None, scope: EditScope = "coder"
) -> list[PolicyFinding]:
    """Check one file's content after the edit. `old` is None for a new file, `new` is None for a deletion."""
    test = is_test_path(path)
    if new is None:
        if test:
            return [
                _block("deletes_test", "Deleting a test file hides failures instead of fixing them", path)
            ]
        return []
    findings: list[PolicyFinding] = []
    try:
        size = len(new.encode("utf-8"))
    except UnicodeEncodeError:
        return [_block("not_text", "The content cannot be encoded as UTF-8", path)]
    if "\x00" in new:
        return [_block("not_text", "Only text files can be changed (NUL found)", path)]
    if size > MAX_FILE_BYTES:
        findings.append(_block("too_big", f"The file would be larger than {MAX_FILE_BYTES // 1000} KB", path))
    # every check below sees the same lines the tools that run the file see: CRLF and a bare CR both break a line
    before = None if old is None else lf(old)
    text = lf(new)
    known = set(split_lines(before or ""))
    added = [line for line in split_lines(text) if line not in known]
    if any(_HIDDEN_UNICODE.search(line) for line in added):
        findings.append(
            _block("hidden_unicode", "An added line has invisible or bidirectional control characters", path)
        )
    fresh = _secret_hits(path, new) - (_secret_hits(path, old) if old is not None else set())
    for label in sorted({hit.split(":", 1)[0] for hit in fresh}):
        findings.append(_block("secret_added", f"The change adds what looks like {label}", path))
    findings.extend(check_exposure(path, old, new))
    language = language_of(path)
    if language is not None:
        joined = "\n".join(added)
        findings.extend(
            _warn("risky_code", f"The change adds {what}", path)
            for pattern, what in _RISKY[language]
            if pattern.search(joined)
        )
    if test:
        findings.extend(check_tests(path, before, text))
    if language == "go" and not test and _GO_TESTING_IMPORT.search(text):
        findings.append(_block("weakens_tests", "Only *_test.go files may import the testing package", path))
    if is_test_config(path):
        findings.extend(check_test_config(path, before, text))
    if old is None and (scope == "qa" or (scope == "coder" and has_test_file_shape(path))):
        findings.extend(check_new_test_file(path, new))
    return findings


# --- edits -----------------------------------------------------------------------------------


def _scope_problem(edit: Edit, path: str, scope: EditScope) -> str | None:
    """Why `scope` may not make this edit, or None.

    The Coder may create new test files (the same rule as QA) but never modifies or deletes an existing
    test, and never touches test infrastructure. QA only creates files named like new tests.
    """
    if scope == "coder":
        if is_test_infrastructure(path):
            return (
                f"{path} is a test-infrastructure file and the Coder cannot change it. Fix the code "
                "under test; if a dependency or build change is needed, ask the approver (needs_info)"
            )
        if is_test_path(path):
            if isinstance(edit, CreateEdit) and has_test_file_shape(path):
                return None
            if isinstance(edit, CreateEdit):
                return (
                    f"{path} is not named like a new test (test_*.py, *_test.py, *Test.java, *Tests.java, "
                    "*IT.java, *.test.ts, *.spec.ts, *_test.go); the Coder can only add new test files"
                )
            return (
                f"{path} is an existing test file and the Coder cannot change or delete it. Fix the code "
                "under test, or add a new test file; if a dependency or build change is needed, ask the "
                "approver (needs_info)"
            )
        return None
    if not isinstance(edit, CreateEdit):
        return f"QA can only add new test files; {path} cannot be {edit.action}d"
    if is_test_infrastructure(path):
        return f"{path} is test infrastructure and QA cannot create it"
    if not has_test_file_shape(path):
        return (
            f"{path} is not named like a new test (test_*.py, *_test.py, *Test.java, *Tests.java, *IT.java, "
            "*.test.ts, *.spec.ts, *_test.go)"
        )
    return None


def normalize_edits(
    edits: Sequence[Edit], repo: RepoPolicy, scope: EditScope = "coder"
) -> tuple[list[ReplaceEdit | CreateEdit | DeleteEdit], list[PolicyFinding]]:
    """Normalise every edit's path and refuse out-of-scope, hidden and protected ones.

    Returns:
        The edits that passed, with normalised paths, and the findings for the others. Two spellings of
        one path (differing only by case or Unicode form) are refused as one file edited twice, and so
        are a file and a path below it (`gen` and `gen/a.py`).
    """
    findings: list[PolicyFinding] = []
    kept: list[ReplaceEdit | CreateEdit | DeleteEdit] = []
    spelled: dict[str, str] = {}
    if not edits:
        return [], [_block("empty", "edits must be a non-empty list")]
    if len(edits) > MAX_EDITS:
        return [], [_block("too_many_files", f"At most {MAX_EDITS} edits per proposal")]
    for edit in edits:
        try:
            path = normalize_path(edit.path)
        except PathError as exc:
            findings.append(_block("bad_path", str(exc), edit.path[:80]))
            continue
        if problem := _scope_problem(edit, path, scope):
            findings.append(_block("out_of_scope", problem, path))
        elif is_hidden(path):
            findings.append(_block("hidden_path", f"{path} holds secrets and cannot be used", path))
        elif is_protected(path, repo):
            findings.append(_block("protected_path", f"{path} is protected and cannot be changed", path))
        elif spelled.setdefault(path_key(path), path) != path:
            findings.append(
                _block("bad_path", f"{path} and {spelled[path_key(path)]} are the same file", path)
            )
        else:
            kept.append(edit.model_copy(update={"path": path}))
    keys = {path_key(edit.path) for edit in kept}
    for key in sorted(keys):
        parents = ("/".join(key.split("/")[:n]) for n in range(1, key.count("/") + 1))
        if clash := next((parent for parent in parents if parent in keys), None):
            findings.append(
                _block("bad_path", f"{clash} is a file here and also a directory holding {key}", key)
            )
    return kept, findings


def apply_edits(
    edits: Sequence[ReplaceEdit | CreateEdit | DeleteEdit], originals: Mapping[str, str | None]
) -> tuple[dict[str, str | None], list[PolicyFinding]]:
    """Apply edits in order to the base contents (None means the file does not exist).

    Returns:
        The resulting content per touched path (None means deleted) and a finding for each edit that failed.
    """
    state: dict[str, str | None] = {}
    findings: list[PolicyFinding] = []
    for number, edit in enumerate(edits, 1):
        path = edit.path
        current = state[path] if path in state else originals.get(path)
        try:
            state[path] = _apply_one(edit, current)
        except _EditError as exc:
            findings.append(_block(exc.code, f"edit {number}: {exc.message}", path))
    return state, findings


def _apply_one(edit: ReplaceEdit | CreateEdit | DeleteEdit, current: str | None) -> str | None:
    if isinstance(edit, CreateEdit):
        if current is not None:
            raise _EditError(f"{edit.path} already exists; use replace", "exists")
        return edit.content
    if current is None:
        raise _EditError(f"{edit.path} does not exist", "missing")
    if isinstance(edit, DeleteEdit):
        return None
    if not edit.old:
        raise _EditError("replace needs the exact old text", "no_match")
    newline = _newline_of(current)
    old = edit.old.replace("\r\n", "\n").replace("\n", newline)
    new = edit.new.replace("\r\n", "\n").replace("\n", newline)
    # the old text is matched where the agent reads the file: with credentials hidden, so what does and does
    # not match says nothing about the hidden values
    seen = Redacted(current)
    count = seen.view.count(old)
    if count != 1:
        hint = ""
        if count == 0:
            first = edit.old.strip().splitlines()[0].strip() if edit.old.strip() else ""
            near = [n for n, line in enumerate(split_lines(seen.view), 1) if first and first in line][:3]
            hint = f" The first line of it appears at line(s) {near}." if near else ""
        raise _EditError(
            f"the old text must appear exactly once in {edit.path}; it appears {count} time(s).{hint}",
            "no_match" if count == 0 else "ambiguous_match",
        )
    start = seen.view.index(old)
    end = start + len(old)
    if seen.touches_hidden(start, end):
        raise _EditError(
            "the old text covers a value that is hidden from you; replace the text around it, and ask the "
            "approver if the value itself has to change",
            "secret_exposed",
        )
    return current[: seen.to_text(start)] + new + current[seen.to_text(end) :]


@dataclass(frozen=True)
class Evaluation:
    """What a proposal does and every policy finding about it."""

    files: list[FileChange]
    diff: str
    findings: list[PolicyFinding]

    @property
    def blocked(self) -> bool:
        """True if any finding refuses the proposal."""
        return any(finding.level == "block" for finding in self.findings)


def evaluate(
    state: Mapping[str, str | None],
    originals: Mapping[str, str | None],
    repo: RepoPolicy,
    scope: EditScope = "coder",
) -> Evaluation:
    """Check the result of the whole proposal: per-file rules, the diff, and the size caps."""
    findings: list[PolicyFinding] = []
    files: list[FileChange] = []
    chunks: list[str] = []
    changed = 0
    for path in sorted(state):
        old, new = originals.get(path), state[path]
        if old == new:
            continue
        findings.extend(check_result(path, old, new, scope))
        old_lines, new_lines = split_lines(lf(old or "")), split_lines(lf(new or ""))
        delta = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                f"a/{path}" if old is not None else "/dev/null",
                f"b/{path}" if new is not None else "/dev/null",
                n=3,
            )
        )
        added = sum(1 for row in delta if row.startswith("+") and not row.startswith("+++"))
        removed = sum(1 for row in delta if row.startswith("-") and not row.startswith("---"))
        changed += added + removed
        action = "create" if old is None else "delete" if new is None else "modify"
        files.append(FileChange(path=path, action=action, added=added, removed=removed))
        chunks.append(
            "".join(row if row.endswith("\n") else row + "\n\\ No newline at end of file\n" for row in delta)
        )
    if len(files) > repo.max_files_changed:
        findings.append(
            _block(
                "too_many_files",
                f"A change may touch at most {repo.max_files_changed} files; this one touches {len(files)}",
            )
        )
    if changed > repo.max_lines_changed:
        findings.append(
            _block(
                "too_many_lines",
                f"A change may alter at most {repo.max_lines_changed} lines; this one alters {changed}",
            )
        )
    if not files:
        findings.append(_block("no_change", "The edits change nothing"))
    return Evaluation(files, "".join(chunks), findings)


# --- diffs shown to an agent -----------------------------------------------------------------

_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def split_diff(diff: str) -> list[tuple[str, str]]:
    """Cut a unified diff into `(path, chunk)` per file, following hunk line counts.

    Counting the lines a hunk announces (rather than looking for `---` lines) keeps a file whose content
    looks like a diff header from starting a new chunk.
    """
    lines = diff.splitlines(keepends=True)
    out: list[tuple[str, str]] = []
    index = 0
    while index < len(lines):
        start = index
        if lines[index].startswith("Binary files "):
            path = lines[index].split(" and b/", 1)[-1].rsplit(" differ", 1)[0]
            index += 1
        elif (
            lines[index].startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ ")
        ):
            header = lines[index + 1][4:].rstrip("\n")
            path = header[2:] if header.startswith("b/") else lines[index][4:].rstrip("\n")[2:]
            index += 2
            while index < len(lines) and (hunk := _HUNK.match(lines[index])):
                old_left, new_left = int(hunk.group(1) or 1), int(hunk.group(2) or 1)
                index += 1
                while index < len(lines) and (old_left > 0 or new_left > 0 or lines[index].startswith("\\")):
                    mark = lines[index][:1]
                    old_left -= mark in (" ", "-")
                    new_left -= mark in (" ", "+")
                    index += 1
        else:
            index += 1
            continue
        out.append((path, "".join(lines[start:index])))
    return out
