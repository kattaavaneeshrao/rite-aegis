"""Check the model an agent is linked to (in the console, story M-05) with one small call.

    python -m app.ai check [--agent detection|solution]     (make llm-check)

Prints the outcome, model, attempts, latency and tokens, never the prompt. Exits 1 when the
model is unavailable, so it can gate a deployment.
"""

import argparse
import asyncio
import json
import sys
from typing import Any

from app.ai.gateway import Message, Unavailable
from app.ai.models import MODEL_AGENTS, model_gateways
from app.prompts import render

CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok"]},
        "sum": {"type": "integer"},
    },
    "required": ["status", "sum"],
    "additionalProperties": False,
}


async def check(agent: str) -> int:
    llm = await model_gateways().for_agent(agent)
    result = await llm.complete_structured(
        "gateway.check",
        [
            Message.system(render("gateway/check_system")),
            Message.user(render("gateway/check_user")),
        ],
        CHECK_SCHEMA,
        timeout=llm.config.timeout_seconds,
    )
    report: dict[str, Any] = {
        "agent": agent,
        "model": llm.config.name,
        "provider": llm.provider.name,
    }
    if isinstance(result, Unavailable):
        report |= {"outcome": "unavailable", "reason": result.reason, "detail": result.detail}
    else:
        report |= {
            "outcome": "ok" if result.attempts == 1 else "repaired",
            "model": result.model,
            "answer": result.value,
            "attempts": result.attempts,
            "latency_ms": result.latency_ms,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
        }
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 1 if isinstance(result, Unavailable) else 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.ai")
    parser.add_argument("command", choices=["check"])
    parser.add_argument("--agent", choices=MODEL_AGENTS, default=MODEL_AGENTS[0])
    args = parser.parse_args()
    sys.exit(asyncio.run(check(args.agent)))


if __name__ == "__main__":
    main()
