"""Asks the decision gate (`aegis.execution.decide` in OPA) about a proposed action.

Every failure holds (TRD P2, 18.4): a timeout, a connection error, an error status, an
undefined result or an answer that doesn't match the contract all return HOLD with reason
`policy_unavailable`, so nothing ever runs because the gate couldn't be asked.
"""

import logging
import time

import httpx
from pydantic import ValidationError

from app.core.config import settings
from app.core.metrics import GATE_FAILURES, GATE_LATENCY
from app.schemas.gate import Decision, DecisionInput

logger = logging.getLogger(__name__)

DECIDE_PATH = "/v1/data/aegis/execution/decide"
POLICY_UNAVAILABLE = "policy_unavailable"


def hold(reason: str) -> Decision:
    """A HOLD decided by Aegis itself, without the gate (check 0)."""
    return Decision(outcome="HOLD", check=0, reason=reason)


class DecisionGate:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout_seconds: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url or settings.opa_url
        self.timeout_seconds = timeout_seconds or settings.opa_timeout_ms / 1000
        self._transport = transport

    async def decide(self, gate_input: DecisionInput) -> Decision:
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url, timeout=self.timeout_seconds, transport=self._transport
            ) as client:
                response = await client.post(
                    DECIDE_PATH, json={"input": gate_input.model_dump(mode="json")}
                )
            response.raise_for_status()
            body = response.json()
            result = body.get("result") if isinstance(body, dict) else None
            if result is None:
                return self._fail("undefined_result", "the gate returned no result")
            return Decision.model_validate(result)
        except httpx.TimeoutException:
            return self._fail("timeout", "the gate did not answer in time")
        except httpx.HTTPError as exc:
            return self._fail("http_error", f"the gate could not be reached: {exc}")
        except ValidationError as exc:
            return self._fail("invalid_output", f"the gate's answer broke the contract: {exc}")
        except ValueError as exc:
            return self._fail("invalid_output", f"the gate's answer was not JSON: {exc}")
        finally:
            GATE_LATENCY.observe(time.perf_counter() - started)

    @staticmethod
    def _fail(metric_reason: str, message: str) -> Decision:
        GATE_FAILURES.labels(reason=metric_reason).inc()
        logger.warning("Decision gate failed closed (%s): %s", metric_reason, message)
        return hold(POLICY_UNAVAILABLE)
