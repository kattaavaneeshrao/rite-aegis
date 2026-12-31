"""Run the offline scanner tools and export findings without source snippets or secret values."""

import argparse
import hashlib
import json
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

ASSETS = Path("/opt/scanner")
TRIVY_CACHE = ASSETS / "trivy"
SKIP = (".git", ".sdlc-results", "node_modules", ".venv", "__pycache__")
MAX_FINDINGS = 400
MAX_REPORT_BYTES = 32 * 1024 * 1024
MAX_DB_AGE = timedelta(days=2)
SEVERITY = {
    "CRITICAL": "blocker",
    "HIGH": "major",
    "MEDIUM": "minor",
    "LOW": "info",
    "UNKNOWN": "info",
    "ERROR": "major",
    "WARNING": "minor",
    "INFO": "info",
}
ORDER = {"blocker": 0, "major": 1, "minor": 2, "info": 3}


def read_report(command, root, output):
    # Do not relay scanner stderr or stdout. Both can contain repository data.
    subprocess.run(  # noqa: S603 trusted executable and fixed options, no shell
        command,
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=180,
    )
    if output.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError("scan output exceeds the report limit")
    return json.loads(output.read_text(encoding="utf-8"))


def finding(scanner, rule, severity, target, line, message, identity, root):
    path = Path(target)
    if path.is_absolute():
        path = path.relative_to(root)
    if ".." in path.parts or not re.fullmatch(r"[\w./:+-]{1,200}", rule):
        raise ValueError("invalid finding location or rule")
    path = path.as_posix()
    fingerprint = json.dumps([scanner, rule, path, identity], ensure_ascii=True)
    return {
        "scanner": scanner,
        "rule": rule,
        "severity": SEVERITY.get(severity, "info"),
        "path": path[:1000],
        "line": line,
        "message": message[:500],
        "fp": hashlib.sha256(fingerprint.encode()).hexdigest(),
    }


def source_location(root, target, start, end):
    path = (root / target).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("invalid source location")
    with path.open("rb") as source:
        # Use only the matched lines for identity. The report exports the hash only.
        return b"".join(islice(source, start - 1, end)).decode("utf-8", errors="replace").strip()


def semgrep(root, output):
    command = [
        "semgrep",
        "scan",
        "--config",
        str(ASSETS / "rules.yaml"),
        "--metrics=off",
        "--disable-version-check",
        "--disable-nosem",
        "--no-git-ignore",
        "--x-ignore-semgrepignore-files",
        "--no-rewrite-rule-ids",
        "--strict",
        "--jobs",
        "2",
    ]
    for directory in SKIP:
        command.extend(("--exclude", directory))
    report = read_report([*command, "--json", "--output", str(output), str(root)], root, output)
    if report["errors"]:
        raise ValueError("Semgrep reported scan errors")
    return [
        finding(
            "semgrep",
            entry["check_id"],
            entry["extra"]["severity"],
            entry["path"],
            entry["start"]["line"],
            entry["extra"]["message"],
            source_location(root, entry["path"], entry["start"]["line"], entry["end"]["line"]),
            root,
        )
        for entry in report["results"]
    ]


def trivy(root, output):
    command = [
        "trivy",
        "fs",
        "--config",
        str(ASSETS / "trivy.yaml"),
        "--cache-dir",
        str(TRIVY_CACHE),
        "--cache-backend",
        "memory",
        "--scanners",
        "vuln,secret,misconfig,license",
        "--license-full",
        "--offline-scan",
        "--skip-db-update",
        "--skip-java-db-update",
        "--skip-check-update",
        "--skip-version-check",
        "--disable-telemetry",
        "--ignorefile",
        "/dev/null",
        "--secret-config=",
        "--exit-code",
        "0",
        "--parallel",
        "2",
    ]
    for directory in SKIP:
        command.extend(("--skip-dirs", directory))
    report = read_report([*command, "--format", "json", "--output", str(output), str(root)], root, output)
    if report["SchemaVersion"] != 2:
        raise ValueError("unsupported Trivy report schema")
    findings = []
    for result in report.get("Results") or []:
        target = result["Target"]
        for entry in result.get("Vulnerabilities") or []:
            rule = entry["VulnerabilityID"]
            package = entry["PkgName"]
            version = entry["InstalledVersion"]
            fixed = entry.get("FixedVersion")
            message = f"{rule} affects {package} {version}" + (f". Fixed in {fixed}." if fixed else ".")
            findings.append(
                finding("trivy", rule, entry["Severity"], target, 0, message, [package, version], root)
            )
        for entry in result.get("Secrets") or []:
            rule = entry["RuleID"]
            start = entry["StartLine"]
            identity = source_location(root, target, start, entry.get("EndLine") or start)
            findings.append(
                finding(
                    "trivy",
                    rule,
                    entry["Severity"],
                    target,
                    start,
                    "Potential secret detected. Review the location without sharing the value.",
                    identity,
                    root,
                )
            )
        for entry in result.get("Misconfigurations") or []:
            if entry.get("Status", "FAIL") != "FAIL":
                continue
            cause = entry.get("CauseMetadata") or {}
            rule = entry["ID"]
            start = cause.get("StartLine") or 0
            # Resource identifiers are useful when a file contains repeated infrastructure blocks.
            identity = cause.get("Resource") or entry.get("Type", "")
            findings.append(
                finding(
                    "trivy",
                    rule,
                    entry["Severity"],
                    target,
                    start,
                    f"Review the configuration against Trivy check {rule}.",
                    identity,
                    root,
                )
            )
        for entry in result.get("Licenses") or []:
            license_name = entry["Name"]
            package = entry.get("PkgName") or ""
            license_path = entry.get("FilePath") or target
            findings.append(
                finding(
                    "trivy",
                    "license",
                    entry["Severity"],
                    license_path,
                    0,
                    f"Review license {license_name} {package}".rstrip(),
                    [license_name, package],
                    root,
                )
            )
    return findings


def trivy_databases_current():
    for directory in ("db", "java-db"):
        metadata = json.loads((TRIVY_CACHE / directory / "metadata.json").read_text(encoding="utf-8"))
        updated = datetime.fromisoformat(metadata["UpdatedAt"])
        # Java index releases can be less frequent than the CVE database. Validate its presence
        # and date, and use the vulnerability database timestamp to determine freshness.
        if directory == "db" and datetime.now(UTC) - updated > MAX_DB_AGE:
            return False
    return True


def scan_tools(root, scratch):
    findings = []
    statuses = {}
    for scan in (semgrep, trivy):
        name = scan.__name__
        try:
            results = scan(root, scratch / f"{name}.json")
            status = "ok"
            if name == "trivy" and not trivy_databases_current():
                status = "stale"
            if len(results) > MAX_FINDINGS and status == "ok":
                status = "truncated"
            results.sort(key=lambda item: (ORDER[item["severity"]], item["path"], item["line"], item["rule"]))
            findings.extend(results[:MAX_FINDINGS])
            statuses[name] = status
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
            statuses[name] = "error"
    return findings, statuses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--merge", action="store_true", help="Append to the sandbox scan report")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    with TemporaryDirectory(prefix="aegis-scan-") as scratch:
        findings, statuses = scan_tools(root, Path(scratch))
    for name, status in statuses.items():
        counts = Counter(finding["severity"] for finding in findings if finding["scanner"] == name)
        counts_text = ", ".join(f"{level}={counts[level]}" for level in ORDER)
        print(f"{name}: {status}, {counts_text}")
    if args.merge:
        output = root / ".sdlc-results" / "scan.json"
        report = json.loads(output.read_text(encoding="utf-8"))
        report["findings"].extend(findings)
        report["tools"] = statuses
        report["truncated"] |= "truncated" in statuses.values()
        output.write_text(json.dumps(report), encoding="utf-8")
        return 0
    for item in sorted(findings, key=lambda item: ORDER[item["severity"]])[:20]:
        print(
            f"{item['scanner']} {item['severity']} {item['rule']} {json.dumps(item['path'])}:{item['line']}"
        )
    return int(any(status in {"error", "stale"} for status in statuses.values()))


if __name__ == "__main__":
    raise SystemExit(main())
