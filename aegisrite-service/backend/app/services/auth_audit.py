"""Writes sign-ins, sign-outs and access denials to the audit ledger (BR-AUTH-08).

Each event is written in its own transaction, apart from the request it belongs to, so a
denied request is still recorded.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor

logger = logging.getLogger(__name__)

# Who a denied request came from when it carried no usable identity.
ANONYMOUS = AuditActor(name="anonymous", type="user")


class AuthAuditor:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def signed_in(self, actor: AuditActor, *, role: str) -> None:
        await self._write("AUTH_SIGN_IN", actor, {"role": role}, reason=f"Signed in as {role}")

    async def signed_out(self, actor: AuditActor) -> None:
        await self._write("AUTH_SIGN_OUT", actor, {}, reason="Signed out")

    async def stepped_up(self, actor: AuditActor) -> None:
        await self._write("AUTH_STEP_UP", actor, {}, reason="Confirmed their identity again")

    async def session_expired(self, actor: AuditActor) -> None:
        """Best effort, like denials: the request is refused either way."""
        try:
            await self._write("AUTH_SESSION_EXPIRED", actor, {}, reason="Session expired")
        except Exception:
            logger.exception("Could not write a session expiry to the audit ledger")

    async def access_denied(self, actor: AuditActor, *, path: str, code: str) -> None:
        """Best effort: a ledger problem must not turn a 401 or 403 into a 500."""
        try:
            payload = {"path": path, "code": code}
            await self._write("AUTH_ACCESS_DENIED", actor, payload, reason=code)
        except Exception:
            logger.exception("Could not write an access denial to the audit ledger")

    async def _write(
        self, event_type: str, actor: AuditActor, payload: dict[str, str], *, reason: str
    ) -> None:
        async with self.session_factory() as session:
            await AuditRepository(session).append_block(
                event_type,
                payload,
                actor=actor,
                target_type="auth",
                target_id=actor.name,
                reason=reason,
            )
            await session.commit()
