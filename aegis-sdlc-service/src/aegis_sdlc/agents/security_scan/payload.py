# ruff: noqa
# mypy: ignore-errors
"""The scanner program that runs inside the sandbox's run container (standard library only).

The worker never imports this module: it reads the file, compresses it and ships it as the run's
command (see `scanners.runner`), because the run container has no network and no way to receive a
file. It walks `/src`, applies the secret, static-analysis, dependency and licence rules and writes
`/src/.sdlc-results/scan.json`. Rules are written for this service from the public formats of the
tokens and the usual risky calls; no third-party rule text is copied. Keep this file small: the
whole compressed program must fit the 10,000 character command limit of a run.
"""

import ast
import hashlib
import json
import math
import os
import re
import sys

ROOT = "/src"
OUT = "/src/.sdlc-results/scan.json"
SKIP = {".git", "node_modules", "__pycache__", ".sdlc-results", ".venv", "venv", "target", "build", "dist"}
MAX_BYTES, MAX_FILES, MAX_FINDINGS = 400_000, 6000, 400
SRC = (".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".java", ".go")
F = []
N = [0, False]


def add(scanner, rule, sev, path, line, msg, text=""):
    if len(F) >= MAX_FINDINGS:
        N[1] = True
        return
    fp = hashlib.sha1(f"{rule}|{path}|{text.strip()}".encode()).hexdigest()[:16]
    F.append(
        {
            "scanner": scanner,
            "rule": rule,
            "severity": sev,
            "path": path,
            "line": line,
            "message": msg,
            "fp": fp,
        }
    )


TOK = [
    ("aws-access-key", "blocker", r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA)[0-9A-Z]{16}\b"),
    ("github-token", "blocker", r"\bgh[pousr]_[A-Za-z0-9]{36,255}\b|\bgithub_pat_[A-Za-z0-9_]{60,}"),
    ("slack-token", "blocker", r"\bxox[abprso]-[A-Za-z0-9-]{10,}"),
    ("slack-webhook", "blocker", r"hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{20,}"),
    ("stripe-key", "blocker", r"\b[rs]k_live_[0-9A-Za-z]{20,}"),
    ("stripe-test-key", "major", r"\b[rs]k_test_[0-9A-Za-z]{20,}"),
    ("npm-token", "blocker", r"\bnpm_[A-Za-z0-9]{36}\b"),
    ("pypi-token", "blocker", r"\bpypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,}"),
    ("huggingface-token", "blocker", r"\bhf_[A-Za-z0-9]{34,}\b"),
    ("google-api-key", "blocker", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ("google-oauth-secret", "blocker", r"\bGOCSPX-[A-Za-z0-9_-]{24,}"),
    ("google-oauth-token", "blocker", r"\bya29\.[0-9A-Za-z_-]{30,}"),
    ("sendgrid-key", "blocker", r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"),
    ("llm-api-key", "blocker", r"\bsk-(?:ant-|proj-)[A-Za-z0-9_-]{30,}"),
    ("azure-account-key", "blocker", r"AccountKey=[A-Za-z0-9+/]{60,}={0,2}"),
    (
        "private-key",
        "blocker",
        r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----",
    ),
    ("jwt", "major", r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ("url-credentials", "major", r"[a-z][a-z0-9+.-]*://[^/\s:@'\"]{1,64}:[^/\s:@'\"]{4,}@[^/\s'\"]+"),
]
TOK = [(r, s, re.compile(p)) for r, s, p in TOK]
ASSIGN = re.compile(
    r"""(?i)(?:password|passwd|secret|api[_-]?key|access[_-]?key|token|credential)[\w.-]*["']?\s*[:=]\s*["']([^"'\s]{8,})["']"""
)
PLACE = re.compile(
    r"(?i)example|changeme|placeholder|dummy|sample|your[_-]|xxxx|<.*>|\$\{|\{\{|%\(|os\.environ|getenv|process\.env|test|fake|redacted|\*\*\*\*"
)


def entropy(s):
    return -sum(s.count(c) / len(s) * math.log2(s.count(c) / len(s)) for c in set(s))


def mask(v):
    return v[:4] + "..." if len(v) > 8 else "..."


def secrets(path, lines):
    for i, ln in enumerate(lines, 1):
        if len(ln) > 2000:
            ln = ln[:2000]
        hit = False
        for rule, sev, rx in TOK:
            m = rx.search(ln)
            if m:
                hit = True
                add("secrets", rule, sev, path, i, f"{rule} found ({mask(m.group(0))}); value not shown", ln)
        if hit:
            continue
        m = ASSIGN.search(ln)
        if m and not PLACE.search(ln) and entropy(m.group(1)) >= 3.3:
            add(
                "secrets",
                "generic-credential",
                "major",
                path,
                i,
                f"hard-coded credential-like value ({mask(m.group(1))})",
                ln,
            )


def dotted(n):
    if isinstance(n, ast.Attribute):
        return dotted(n.value) + "." + n.attr
    return n.id if isinstance(n, ast.Name) else ""


def kw(call, name):
    return next((k.value for k in call.keywords if k.arg == name), None)


def isconst(n, val):
    return isinstance(n, ast.Constant) and n.value is val


def dyn(n):
    return isinstance(n, (ast.JoinedStr, ast.BinOp)) or (
        isinstance(n, ast.Call) and dotted(n.func).endswith(".format")
    )


def py_sast(path, text, lines):
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        name, ln = dotted(n.func), n.lineno
        src = lines[ln - 1] if ln <= len(lines) else ""

        def hit(rule, sev, msg):
            add("sast", rule, sev, path, ln, msg, src)

        if name in ("eval", "exec"):
            hit("py.eval", "major", f"{name}() runs arbitrary code")
        elif name in ("os.system", "os.popen", "commands.getoutput"):
            hit("py.shell", "major", f"{name}() runs a shell command")
        elif name.startswith("subprocess.") and isconst(kw(n, "shell"), True):
            hit("py.shell", "major", "subprocess with shell=True")
        elif name in ("pickle.load", "pickle.loads", "marshal.loads", "shelve.open", "dill.loads"):
            hit("py.deserialize", "major", f"{name}() on untrusted data runs code")
        elif name == "yaml.load" and kw(n, "Loader") is None:
            hit("py.yaml-load", "major", "yaml.load without a safe Loader")
        elif name in ("hashlib.md5", "hashlib.sha1"):
            hit("py.weak-hash", "minor", f"{name} is a weak hash")
        elif name == "tempfile.mktemp":
            hit("py.mktemp", "minor", "tempfile.mktemp is racy")
        elif name.endswith("_create_unverified_context") or isconst(kw(n, "verify"), False):
            hit("py.tls-off", "major", "certificate verification is turned off")
        elif name.endswith(".run") and name.startswith("app") and isconst(kw(n, "debug"), True):
            hit("py.debug", "minor", "debug server enabled")
        elif name.endswith((".execute", ".executemany")) and n.args and dyn(n.args[0]):
            hit("py.sql-format", "major", "SQL built by string formatting; use parameters")


RX = {
    ".js": [
        (r"\beval\s*\(", "major", "js.eval", "eval() runs arbitrary code"),
        (r"new\s+Function\s*\(", "major", "js.eval", "new Function() runs arbitrary code"),
        (
            r"child_process[\s\S]{0,40}\bexec(?:Sync)?\s*\(|\bexec(?:Sync)?\s*\(\s*[`'\"].*\$\{",
            "major",
            "js.shell",
            "shell command from a string",
        ),
        (r"\.innerHTML\s*=|document\.write\s*\(|dangerouslySetInnerHTML", "minor", "js.xss", "raw HTML sink"),
        (r"rejectUnauthorized\s*:\s*false", "major", "js.tls-off", "certificate verification is turned off"),
        (r"createHash\(\s*['\"](?:md5|sha1)['\"]", "minor", "js.weak-hash", "weak hash"),
    ],
    ".java": [
        (
            r"Runtime\s*\.\s*getRuntime\s*\(\s*\)\s*\.\s*exec\s*\(",
            "major",
            "java.exec",
            "Runtime.exec runs a command",
        ),
        (r"\bObjectInputStream\b", "major", "java.deserialize", "Java deserialisation"),
        (r"MessageDigest\.getInstance\(\s*\"(?:MD5|SHA-?1)\"", "minor", "java.weak-hash", "weak hash"),
        (
            r"createStatement\(\)[\s\S]{0,200}execute\w*\([^)]*\+",
            "major",
            "java.sql-concat",
            "SQL built by concatenation",
        ),
        (
            r"TrustAllCerts|ALLOW_ALL_HOSTNAME_VERIFIER|X509TrustManager\s*\(\s*\)",
            "major",
            "java.tls-off",
            "certificate verification is turned off",
        ),
    ],
    ".go": [
        (
            r"exec\.Command\(\s*\"(?:sh|bash)\"\s*,\s*\"-c\"",
            "major",
            "go.shell",
            "shell command from a string",
        ),
        (r"InsecureSkipVerify\s*:\s*true", "major", "go.tls-off", "certificate verification is turned off"),
        (r"\"crypto/(?:md5|sha1)\"", "minor", "go.weak-hash", "weak hash"),
        (r"(?:Query|Exec)\([^)]*(?:Sprintf|\+)", "major", "go.sql-format", "SQL built by formatting"),
    ],
}
RX[".jsx"] = RX[".mjs"] = RX[".cjs"] = RX[".ts"] = RX[".tsx"] = RX[".js"]
RX = {k: [(re.compile(p), s, r, m) for p, s, r, m in v] for k, v in RX.items()}


def rx_sast(path, ext, lines):
    for i, ln in enumerate(lines, 1):
        for rx, sev, rule, msg in RX.get(ext, ()):
            if rx.search(ln[:2000]):
                add("sast", rule, sev, path, i, msg, ln)


COPYLEFT = re.compile(
    r"(?i)GNU\s+(?:Affero\s+|Lesser\s+)?General\s+Public\s+License|SPDX-License-Identifier:\s*[^\n]*\b(?:A?GPL|LGPL)-|\bSSPL\b|Server Side Public License"
)


def deps(path, text, lines):
    base = os.path.basename(path)

    def d(rule, sev, i, msg, key):
        add("dependencies", rule, sev, path, i, msg, key)

    if re.fullmatch(r"requirements[\w.-]*\.txt|constraints\.txt", base):
        for i, ln in enumerate(lines, 1):
            s = ln.split(" #")[0].strip()
            if not s or s.startswith("#"):
                continue
            if re.match(r"--(?:extra-)?index-url|--trusted-host|--find-links|-i\s", s):
                d("dep.index", "major", i, "a package index or host is set in the manifest", s)
            elif re.search(r"git\+|https?://|@\s*file:|\bfile:", s):
                d("dep.url", "major", i, "dependency taken from a URL or VCS, not an index", s)
            elif not s.startswith("-"):
                name = re.split(r"[=<>!~\[;\s]", s)[0].lower()
                d("dep.added", "info", i, f"dependency {name}", name)
                if "==" not in s:
                    d("dep.unpinned", "minor", i, f"{name} is not pinned to one version", s)
    elif base == "package.json":
        try:
            pj = json.loads(text)
        except ValueError:
            return
        if not isinstance(pj, dict):
            return
        for sect in ("dependencies", "devDependencies", "optionalDependencies"):
            for name, ver in (pj.get(sect) or {}).items():
                v = str(ver)
                d("dep.added", "info", 0, f"dependency {name}", name)
                if re.match(r"(?:git|https?|file|github):|^[\w.-]+/[\w.-]+$|^\*$|^latest$", v):
                    d(
                        "dep.url",
                        "major",
                        0,
                        f"{name} resolves to {v[:40]!r}, not a fixed registry version",
                        f"{name}={v}",
                    )
        for hook in ("preinstall", "install", "postinstall"):
            if hook in (pj.get("scripts") or {}):
                d(
                    "dep.install-script",
                    "major",
                    0,
                    f"package.json runs a {hook} script",
                    f"{hook}={pj['scripts'][hook]}",
                )
    elif base == "pom.xml":
        for i, ln in enumerate(lines, 1):
            if re.search(r"<version>\s*(?:LATEST|RELEASE|[^<]*-SNAPSHOT)\s*</version>", ln):
                d("dep.floating", "minor", i, "floating or snapshot version", ln)
            if re.search(r"<url>\s*http://", ln):
                d("dep.index", "major", i, "plain http repository", ln)
            m = re.search(r"<artifactId>([^<]+)</artifactId>", ln)
            if m:
                d("dep.added", "info", i, f"artifact {m.group(1)}", m.group(1))
    elif base == "go.mod":
        for i, ln in enumerate(lines, 1):
            s = ln.strip()
            if s.startswith("replace ") and re.search(r"=>\s*(?:\.|/|https?:)", s):
                d("dep.replace", "major", i, "replace directive points at a path or URL", s)
            m = re.match(r"(?:require\s+)?([\w.-]+\.[\w./-]+)\s+v[\w.+-]+", s)
            if m:
                d("dep.added", "info", i, f"module {m.group(1)}", m.group(1))
    elif base == "pyproject.toml":
        for i, ln in enumerate(lines, 1):
            if re.search(r"""["'][\w.\[\]-]+\s*@\s*(?:git\+|https?://|file:)""", ln):
                d("dep.url", "major", i, "dependency taken from a URL or VCS, not an index", ln)


def main():
    seen = 0
    for dp, dn, fn in os.walk(ROOT):
        dn[:] = sorted(x for x in dn if x not in SKIP)
        for name in sorted(fn):
            full = os.path.join(dp, name)
            rel = os.path.relpath(full, ROOT).replace(os.sep, "/")
            seen += 1
            if seen > MAX_FILES:
                N[1] = True
                break
            try:
                if os.path.islink(full) or os.path.getsize(full) > MAX_BYTES:
                    continue
                with open(full, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            if b"\0" in raw[:2048]:
                continue
            text = raw.decode("utf-8", "replace")
            lines = text.split("\n")
            N[0] += 1
            secrets(rel, lines)
            ext = os.path.splitext(name)[1].lower()
            if ext == ".py":
                py_sast(rel, text, lines)
            elif ext in RX:
                rx_sast(rel, ext, lines)
            if ext in SRC and COPYLEFT.search(text[:4000]):
                add(
                    "licences",
                    "licence.copyleft",
                    "major",
                    rel,
                    1,
                    "file carries a copyleft licence header",
                    "copyleft",
                )
            deps(rel, text, lines)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    if os.path.islink(os.path.dirname(OUT)):
        sys.exit("scan output directory is a symlink")
    with open(OUT, "x", encoding="utf-8") as fh:
        json.dump({"version": 1, "files": N[0], "truncated": N[1], "findings": F}, fh)
    print(f"scan done: {N[0]} files, {len(F)} findings")


main()
sys.exit(0)
