"""The console's JSON API (local testing only, no sign-in). See the package docstring for how to remove it."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import sqlalchemy as sa
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from aegis_sdlc.console import views
from aegis_sdlc.core.config import Settings, get_settings
from aegis_sdlc.core.database import create_engine, create_session_factory
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts
from aegis_sdlc.models.tables import Control, StepLogRow, WorkItem
from aegis_sdlc.services import client_actions
from aegis_sdlc.services import control as control_service
from aegis_sdlc.services.client_actions import ActionResult
from aegis_sdlc.tasks.dispatch import CeleryDispatcher, TaskDispatcher

logger = logging.getLogger(__name__)

OPERATOR = "console"


class _Body(BaseModel):
    model_config = ConfigDict(extra="ignore")


class CancelBody(_Body):
    reason: str = "cancelled from the console"


class AnswerBody(_Body):
    question_id: uuid.UUID
    answer: str


class ChangesBody(_Body):
    comments: str | list[str]


class EnvironmentBody(_Body):
    note: str = "resolved from the console"


class RevertBody(_Body):
    reason: str = "reverted from the console"


class StopBody(_Body):
    stopped: bool
    reason: str = ""


class MergeBody(_Body):
    item_id: uuid.UUID


def _error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": message})


def create_console_app(settings: Settings | None = None, dispatcher: TaskDispatcher | None = None) -> FastAPI:
    """Build the console API.

    Args:
        settings: Settings to use; defaults to the environment's.
        dispatcher: Where background work is enqueued after an action; defaults to Celery. Tests pass a recorder.
    """
    settings = settings or get_settings()
    engine = create_engine(settings)
    factory: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    the_dispatcher = dispatcher or CeleryDispatcher()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await engine.dispose()

    app = FastAPI(title="Aegis SDLC console (local only)", lifespan=lifespan)
    app.state.settings = settings
    app.state.session_factory = factory
    app.state.engine = engine

    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        return _error(exc.status_code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        return _error(422, f"invalid request ({fields})")

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error(exc.status_code, str(exc.detail))

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.error("console error", exc_info=exc)
        return _error(500, f"{type(exc).__name__}: {exc}")

    def demo_urls() -> tuple[str, str] | None:
        if settings.console_demo_aegis_url and settings.console_demo_github_url:
            return settings.console_demo_aegis_url.rstrip("/"), settings.console_demo_github_url.rstrip("/")
        return None

    async def stop_state(session: AsyncSession) -> tuple[bool, str | None]:
        row = await session.scalar(sa.select(Control).where(Control.key == "global"))
        return (bool(row.stopped), row.reason) if row is not None else (False, None)

    async def need_item(session: AsyncSession, item_id: uuid.UUID) -> WorkItem:
        item = await session.get(WorkItem, item_id)
        if item is None:
            raise AppError(status_code=404, code="not_found", message="Work item not found")
        return item

    async def respond(session: AsyncSession, result: ActionResult) -> dict[str, Any]:
        await session.commit()
        result.effects.dispatch(the_dispatcher)
        await session.refresh(result.item)
        return {"ok": True, "item": await views.item_json(session, result.item)}

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        async with factory() as session:
            stopped, _reason = await stop_state(session)
        return {"ok": True, "demo": demo_urls() is not None, "stopped": stopped}

    @app.get("/api/items")
    async def list_items(limit: int = Query(50, ge=1, le=200)) -> list[dict[str, Any]]:
        async with factory() as session:
            return await views.list_items(session, limit)

    @app.get("/api/items/{item_id}")
    async def item_detail(item_id: uuid.UUID) -> dict[str, Any]:
        async with factory() as session:
            return await views.item_detail(session, await need_item(session, item_id))

    @app.get("/api/items/{item_id}/steps")
    async def steps(
        item_id: uuid.UUID, after: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=2000)
    ) -> list[dict[str, Any]]:
        async with factory() as session:
            await need_item(session, item_id)
            rows = await session.scalars(
                sa.select(StepLogRow)
                .where(StepLogRow.work_item_id == item_id, StepLogRow.id > after)
                .order_by(StepLogRow.id)
                .limit(limit)
            )
            return [views.step_json(row) for row in rows]

    @app.post("/api/items/{item_id}/cancel")
    async def cancel(item_id: uuid.UUID, body: CancelBody) -> dict[str, Any]:
        async with factory() as session:
            item = await need_item(session, item_id)
            result = await client_actions.cancel(
                session,
                client_id=item.client_id,
                work_item_id=item_id,
                by=OPERATOR,
                reason=body.reason,
                settings=settings,
            )
            return await respond(session, result)

    @app.post("/api/items/{item_id}/answer")
    async def answer(item_id: uuid.UUID, body: AnswerBody) -> dict[str, Any]:
        async with factory() as session:
            item = await need_item(session, item_id)
            result = await client_actions.answer_question(
                session,
                client_id=item.client_id,
                work_item_id=item_id,
                question_id=body.question_id,
                answer=body.answer,
                answered_by=OPERATOR,
                settings=settings,
            )
            return await respond(session, result)

    @app.post("/api/items/{item_id}/changes-requested")
    async def changes_requested(item_id: uuid.UUID, body: ChangesBody) -> dict[str, Any]:
        comments = [body.comments] if isinstance(body.comments, str) else body.comments
        async with factory() as session:
            item = await need_item(session, item_id)
            result = await client_actions.request_changes(
                session,
                client_id=item.client_id,
                work_item_id=item_id,
                by=OPERATOR,
                comments=comments,
                settings=settings,
            )
            return await respond(session, result)

    @app.post("/api/items/{item_id}/environment-resolved")
    async def environment_resolved(item_id: uuid.UUID, body: EnvironmentBody) -> dict[str, Any]:
        async with factory() as session:
            item = await need_item(session, item_id)
            result = await client_actions.environment_resolved(
                session,
                client_id=item.client_id,
                work_item_id=item_id,
                by=OPERATOR,
                note=body.note,
                settings=settings,
            )
            return await respond(session, result)

    @app.post("/api/items/{item_id}/revert")
    async def revert(request: Request, item_id: uuid.UUID, body: RevertBody) -> dict[str, Any]:
        # the code hosts are built here (or set on app.state by a test), as the main API does
        shared: CodeHosts | None = getattr(request.app.state, "code_hosts", None)
        hosts = shared or CodeHosts.from_settings(settings)
        try:
            async with factory() as session:
                item = await need_item(session, item_id)
                result = await client_actions.revert_merge(
                    session,
                    client_id=item.client_id,
                    work_item_id=item_id,
                    by=OPERATOR,
                    reason=body.reason,
                    hosts=hosts,
                )
                return await respond(session, result)
        finally:
            if shared is None:
                await hosts.aclose()

    @app.get("/api/control")
    async def get_control() -> dict[str, Any]:
        async with factory() as session:
            stopped, reason = await stop_state(session)
        return {"stopped": stopped, "reason": reason}

    @app.post("/api/control/stop")
    async def set_control(body: StopBody) -> dict[str, Any]:
        await control_service.set_global_stop(
            factory,
            stopped=body.stopped,
            by=OPERATOR,
            reason=body.reason or ("stopped from the console" if body.stopped else None),
            dispatcher=the_dispatcher,
        )
        async with factory() as session:
            stopped, reason = await stop_state(session)
        return {"stopped": stopped, "reason": reason}

    async def call_demo(
        method: str, url: str, payload: dict[str, Any], wait: float, what: str
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=wait) as client:
                response = await client.request(method, url, json=payload)
        except httpx.HTTPError as exc:
            raise AppError(status_code=502, code="demo_unreachable", message=f"{what}: {exc}") from exc
        if response.status_code >= 400:
            raise AppError(
                status_code=502,
                code="demo_failed",
                message=f"{what} answered {response.status_code}: {response.text[:300]}",
            )
        try:
            body = response.json()
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}

    @app.post("/api/demo/submit")
    async def demo_submit() -> Any:
        urls = demo_urls()
        if urls is None:
            return _error(404, "demo not configured")
        body = await call_demo("POST", f"{urls[0]}/_aegis/submit", {}, 130.0, "fake Aegis")
        data = body.get("data")
        item_id = data.get("id") if isinstance(data, dict) else None
        return {"ok": True, "id": item_id}

    @app.post("/api/demo/merge")
    async def demo_merge(body: MergeBody) -> Any:
        urls = demo_urls()
        if urls is None:
            return _error(404, "demo not configured")
        async with factory() as session:
            item = await need_item(session, body.item_id)
        if item.pr_number is None:
            return _error(409, "the work item has no pull request yet")
        payload = {
            "owner": settings.console_demo_owner,
            "repo": settings.console_demo_repo,
            "number": item.pr_number,
            "by": OPERATOR,
        }
        result = await call_demo("POST", f"{urls[1]}/_admin/merge", payload, 30.0, "mock GitHub")
        return {"ok": True, "result": result}

    return app
