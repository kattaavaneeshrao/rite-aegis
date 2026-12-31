"""Runs INSIDE the sdlc-worker container (copied there by real_aegis.py): the SDLC service's own knowledge-base client
searches the real Aegis through the Public API gateway, the way the Pre QA agent's kb_search tool does.
Prints one JSON line: {"<app_id>": {"hits": n, "ids": [...]} | {"error": "..."}}.
"""
import asyncio
import json
import sys

from aegis_sdlc.integrations.aegis.knowledge_base import KnowledgeBaseClient
from aegis_sdlc.core.config import get_settings
from aegis_sdlc.security.keys import LocalKeySigner

settings = get_settings()
signer = LocalKeySigner.from_file(settings.signing_key_file, settings.signing_key_id, settings.app_env)


async def main() -> None:
    kb = KnowledgeBaseClient(
        base_url=settings.aegis_base_url, signer=signer, service_id=settings.service_id, audience=settings.aegis_audience
    )
    out: dict[str, object] = {}
    for app_id in sys.argv[1:] or ["acme/shop-totals"]:
        try:
            found = await kb.search("cart total drops the last item", app_id=app_id, error_signature="range(len(items) - 1)")
            out[app_id] = {"hits": len(found), "ids": [e.id for e in found][:3]}
        except Exception as exc:  # noqa: BLE001
            out[app_id] = {"error": str(exc)}
    print(json.dumps(out))


asyncio.run(main())
