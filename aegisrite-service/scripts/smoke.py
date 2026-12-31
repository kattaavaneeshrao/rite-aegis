"""Live smoke test of a running stack, through the public REST API only.

    docker compose -f docker/kb/docker-compose.yml --env-file docker/kb/.env up -d --build
    docker compose -f docker/kb/docker-compose.yml --env-file docker/kb/.env exec api \\
        aegis-kb load-pack /packs/ritesync --product-id <uuid>
    uv run --project services/kb python scripts/smoke.py --product-id <uuid> --secret <AEGIS_KB_JWT_SECRET>

Checks readiness, authentication, search quality on a few RiteSync questions (including one that must
be refused), cross-product isolation, upload + redaction, and timings. Exits non-zero on any failure.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid

import httpx
import jwt


def token(
    secret: str, product: str, *, scopes: str = "kb.admin", groups: str = "aegis-ops"
) -> dict[str, str]:
    claims = {
        "sub": "smoke",
        "iss": "aegis-api",
        "aud": "aegis-kb",
        "exp": int(time.time()) + 600,
        "product_ids": [product],
        "groups": groups.split(","),
        "max_sensitivity": 2,
        "scopes": scopes,
    }
    return {"Authorization": f"Bearer {jwt.encode(claims, secret, algorithm='HS256')}"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8010")
    ap.add_argument("--product-id", required=True)
    ap.add_argument("--secret", required=True)
    args = ap.parse_args()
    pid, failures = args.product_id, []
    h = token(args.secret, pid)
    base = f"{args.url}/api/v1/products/{pid}"

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}{('  ' + detail) if detail else ''}")
        if not ok:
            failures.append(name)

    with httpx.Client(timeout=120) as c:
        r = c.get(f"{args.url}/readyz")
        check(
            "ready: all dependencies up",
            r.status_code == 200 and r.json()["status"] == "ready",
            str(r.json()),
        )
        check("unauthenticated request refused", c.get(f"{base}/knowledge/stats").status_code == 401)
        stats = c.get(f"{base}/knowledge/stats", headers=h).json()
        check("pack is loaded", stats["documents"].get("indexed", 0) > 50, str(stats))

        cases = [
            ("Fusion BI Publisher gave a 502 for one table's extract. What should we do?", "F01"),
            ("The SFTP staging filesystem is at 80 percent. What may we purge?", "F16"),
            ("ORA-12899 value too large for column after the source schema changed", "F23"),
            ("Kafka consumer lag keeps growing and does not come down", "F13"),
        ]
        for question, fault in cases:
            t = time.monotonic()
            res = c.post(f"{base}/knowledge/search", headers=h, json={"query": question, "top_k": 5}).json()
            ms = (time.monotonic() - t) * 1000
            refs = [p["external_ref"] for p in res["passages"]]
            check(
                f"search finds {fault}",
                f"catalog:{fault}" in refs[:3],
                f"{ms:.0f} ms, top={refs[:3]}, degraded={res['stats']['degraded']}",
            )
        res = c.post(
            f"{base}/knowledge/search", headers=h, json={"query": "how do I bake sourdough bread"}
        ).json()
        check("unrelated question is refused", res["insufficient_evidence"] and not res["passages"])

        other = str(uuid.uuid4())
        check(
            "another product's token sees nothing",
            c.get(
                f"{args.url}/api/v1/products/{pid}/knowledge/stats", headers=token(args.secret, other)
            ).status_code
            == 403,
        )
        check(
            "a user without the group finds nothing",
            not c.post(
                f"{base}/knowledge/search",
                headers=token(args.secret, pid, scopes="kb.read", groups="nobody"),
                json={"query": "502 bad gateway", "include_low_relevance": True},
            ).json()["passages"],
        )

        # unique content per run: re-uploading identical bytes is (correctly) reported as "unchanged"
        body = (
            f"# Smoke note {uuid.uuid4().hex[:8]}\n\nConnect with password=hunter2xyz as jane.doe@example.com "
            "to restart ZooKeeper before Kafka."
        ).encode()
        up = c.post(
            f"{base}/knowledge/documents",
            headers={**h, "Idempotency-Key": uuid.uuid4().hex},
            files={"file": ("smoke.md", body, "text/markdown")},
            data={"acl_groups": "aegis-ops"},
        )
        check("upload indexed", up.status_code == 201 and up.json()["outcome"] == "indexed", up.text[:120])
        res = c.post(
            f"{base}/knowledge/search",
            headers=h,
            json={
                "query": "restart ZooKeeper before Kafka password",
                "include_low_relevance": True,
                "top_k": 10,
            },
        ).json()
        text = " ".join(p["content"] for p in res["passages"])
        check(
            "secrets and emails are redacted in the index",
            "hunter2xyz" not in text and "jane.doe" not in text and "REDACTED" in text,
        )

        m = c.get(f"{args.url}/metrics").text
        check("metrics exposed", "aegis_kb_ingest_documents_total" in m and "aegis_kb_search_seconds" in m)

    print("\nsmoke test " + ("FAILED: " + ", ".join(failures) if failures else "passed"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
