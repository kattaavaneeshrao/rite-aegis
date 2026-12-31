"""Pre QA: scripted model turns, the tool set (app tool only with an app URL) and the knowledge-base client."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aegis_sdlc.agents.pre_qa import stage as pre_qa
from aegis_sdlc.agents.pre_qa.stage import PreQaFinish, PreQaStage
from aegis_sdlc.ai.work_context import WorkContext
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.aegis import knowledge_base as kb_module
from aegis_sdlc.integrations.aegis.knowledge_base import (
    SEARCH_PATH,
    UNAVAILABLE,
    KnowledgeBaseClient,
    KnowledgeBaseError,
    knowledge_base_tool,
)
from aegis_sdlc.integrations.app_http import AppProfile
from aegis_sdlc.pipeline import stage_audit as audit_module
from aegis_sdlc.pipeline.base import StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import Failed, NotReproduced, Reproduced, StageOutcome
from aegis_sdlc.prompts import load_prompt
from aegis_sdlc.security.jws import body_hash
from aegis_sdlc.security.keys import LocalKeySigner
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient
from tests.planqa_helpers import TREE, LoopCall, ScriptedLoop

SIGNER = LocalKeySigner(Ed25519PrivateKey.generate(), "k1")
APP_URL = "https://app.example.test"
SECRET = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/0",
        signing_key_file=tmp_path / "k.pem",
        app_env="test",
        aegis_base_url="http://aegis.test",
    )


def _ctx() -> StageContext:
    item = WorkItemSnapshot(
        id=uuid.uuid4(),
        client_id="aegis",
        incident_id="INC-1",
        diagnosis_id="DIAG-1",
        plan_id="PLAN-1",
        repo_full_name="acme/shop",
        base_branch="main",
        acceptance_check="total includes the last item",
        reproducible=None,
        branch_name=None,
        pr_number=None,
        pr_url=None,
    )
    return StageContext(stage=Stage.PRE_QA, stage_run_id=uuid.uuid4(), attempt=1, round=1, work_item=item)


@pytest.fixture
def sandbox() -> Iterator[FakeSandboxClient]:
    fake = FakeSandboxClient()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture(autouse=True)
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stage's step-log rows and workspace bookkeeping need a database; these tests do not."""

    async def record(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(audit_module, "record", record)
    monkeypatch.setattr(pre_qa, "log_prompt", record)
    monkeypatch.setattr(pre_qa, "ensure_workspace", record)


def _app_ok(request: httpx.Request) -> httpx.Response:
    # the app is up (its front page and health check answer) but the cart endpoint fails
    if request.url.path in ("/", "/health", "/healthz"):
        return httpx.Response(200, text="ok")
    return httpx.Response(500, headers={"content-type": "text/plain"}, text="boom")


class _Rig:
    def __init__(self, sandbox: FakeSandboxClient, tmp_path: Path) -> None:
        self.sandbox = sandbox
        self.settings = _settings(tmp_path)
        self.app_requests: list[httpx.Request] = []
        self.kb_requests: list[httpx.Request] = []

    def tools(self, work_item_id: uuid.UUID) -> WorkspaceTools:
        return WorkspaceTools(self.sandbox, work_item_id, RepoPolicy())

    def app_http(self) -> httpx.AsyncClient:
        def handle(request: httpx.Request) -> httpx.Response:
            self.app_requests.append(request)
            return _app_ok(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    async def run(
        self,
        *scripts: Any,
        profile: AppProfile | None,
        kb: KnowledgeBaseClient | None = None,
        context: object | None = None,
    ) -> tuple[StageOutcome, ScriptedLoop]:
        async def profile_source(ctx: StageContext) -> AppProfile | None:
            return profile

        loop = ScriptedLoop(*scripts)
        stage = PreQaStage(
            loop,
            self.sandbox,
            None,  # type: ignore[arg-type]
            self.tools,
            self.settings,
            context,  # type: ignore[arg-type]
            profile_source,
            kb,
            self.app_http,
        )
        ctx = _ctx()
        self.sandbox_id = ctx.work_item.id
        await self.sandbox.create_workspace(ctx.work_item.id)
        self.sandbox.seed(ctx.work_item.id, TREE)
        return await stage.run(ctx), loop


@pytest.fixture
def rig(sandbox: FakeSandboxClient, tmp_path: Path) -> _Rig:
    return _Rig(sandbox, tmp_path)


def _profile() -> AppProfile:
    return AppProfile(url=APP_URL, version_url=None, write_allowed=False, auth_env=None)


def _finish(**update: object) -> PreQaFinish:
    data: dict[str, object] = {
        "outcome": "reproduced",
        "cause": "code",
        "summary": "checkout drops the last item",
        "steps": ["GET /cart/1/total", "compare with the item prices"],
        "evidence": "GET /cart/1/total returned 90, the items add up to 100",
        "error_signature": "WrongTotal:shop.total.compute_total",
        "acceptance_criteria": [
            {"text": "GET /cart/1/total returns 100", "read_only_checkable": True},
            {"text": "the order e-mail shows 100", "read_only_checkable": False},
        ],
    }
    return PreQaFinish.model_validate({**data, **update})


async def test_code_verdict_carries_steps_evidence_signature_and_criteria(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        assert (await call.use("app_request", method="GET", path="/cart/1/total")).text.startswith(
            "status: 500"
        )
        assert (await call.use("view", path="shop/total.py")).text.startswith("[shop/total.py")
        assert await call.finish(_finish()) is None

    outcome, loop = await rig.run(script, profile=_profile())

    assert isinstance(outcome, Reproduced) and outcome.cause == "code"
    assert outcome.steps == ["GET /cart/1/total", "compare with the item prices"]
    assert outcome.error_signature == "WrongTotal:shop.total.compute_total"
    assert (outcome.acceptance_criteria[0].text, outcome.acceptance_criteria[0].read_only_checkable) == (
        "GET /cart/1/total returns 100",
        True,
    )
    assert loop.calls[0].stage is Stage.PRE_QA
    assert set(loop.calls[0].tools) == {"list_files", "view", "search", "app_request", "kb_search"}
    assert {r.url.host for r in rig.app_requests} == {"app.example.test"}
    assert [r.url.path for r in rig.app_requests] == [
        "/",
        "/cart/1/total",
    ]  # the probe, then the model's request
    assert outcome.reproduced_on == "deployed"


async def test_environment_verdict_needs_and_keeps_the_suggested_fix(rig: _Rig) -> None:
    with pytest.raises(ValueError, match="suggested_fix"):
        _finish(cause="environment")

    async def good(call: LoopCall) -> None:
        finish = _finish(cause="environment", suggested_fix="rotate the payment API key in the app settings")
        assert await call.finish(finish) is None

    outcome, _ = await rig.run(good, profile=_profile())

    assert isinstance(outcome, Reproduced) and outcome.cause == "environment"
    assert outcome.suggested_fix == "rotate the payment API key in the app settings"


async def test_secrets_in_the_verdict_are_redacted(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        assert await call.finish(_finish(evidence=f"the header was Bearer {SECRET}")) is None

    outcome, _ = await rig.run(script, profile=_profile())

    assert isinstance(outcome, Reproduced)
    assert SECRET not in outcome.evidence


async def test_not_reproduced_keeps_what_was_tried(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        finish = PreQaFinish(outcome="not_reproduced", reason="GET /cart/1/total returned the right 100")
        assert await call.finish(finish) is None

    outcome, _ = await rig.run(script, profile=_profile())

    assert outcome == NotReproduced(reason="GET /cart/1/total returned the right 100")


async def test_a_run_that_never_finishes_fails_on_budget(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        return None

    outcome, _ = await rig.run(script, profile=_profile())

    assert outcome == Failed(reason="pre_qa_budget_exhausted")


async def test_no_app_url_means_no_app_tool_and_the_prompt_says_so(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        assert "app_request" not in call.tools
        assert "kb_search" in call.tools
        assert (await call.use("kb_search", query="wrong total")).text == UNAVAILABLE
        assert await call.finish(_finish(cause="code")) is None

    outcome, loop = await rig.run(script, profile=None)

    assert isinstance(outcome, Reproduced)
    joined = loop.calls[0].prompts.task + "".join(b.text for b in loop.calls[0].prompts.context)
    assert "no app URL" in joined
    assert "rely on the code and the logs" in joined
    assert rig.app_requests == []


async def test_incident_text_goes_in_as_a_data_block(rig: _Rig) -> None:
    class Source:
        async def fetch(self, item: WorkItemSnapshot) -> WorkContext:
            return WorkContext(incident=f"INC-1: totals wrong {SECRET}", evidence=["500 at /cart"])

    async def script(call: LoopCall) -> None:
        assert await call.finish(_finish()) is None

    _, loop = await rig.run(script, profile=_profile(), context=Source())

    blocks = {b.label: b.text for b in loop.calls[0].prompts.context}
    assert "totals wrong" in blocks["incident"] and SECRET not in blocks["incident"]
    assert blocks["evidence-1"] == "500 at /cart"


def test_the_finish_rejects_a_reproduction_without_evidence_or_criteria() -> None:
    with pytest.raises(ValueError, match="evidence"):
        _finish(evidence=None)
    with pytest.raises(ValueError, match="acceptance_criteria"):
        _finish(acceptance_criteria=[])
    with pytest.raises(ValueError, match="needs a reason"):
        PreQaFinish(outcome="not_reproduced")


def test_the_prompt_loads_with_its_contract() -> None:
    prompt = load_prompt("pre_qa", "v1")
    assert prompt.label == "pre_qa.v1"
    assert "environment" in prompt.text and "read_only_checkable" in prompt.text


# --- knowledge base client ---


def _kb(handler: Any) -> KnowledgeBaseClient:
    return KnowledgeBaseClient(
        base_url="http://aegis.test/",
        signer=SIGNER,
        service_id="aegis-sdlc",
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _claims(token: str) -> dict[str, Any]:
    segment = token.split(".")[1]
    claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    return claims


RESULT = {
    "id": "kb-1",
    "title": "Payment key expired",
    "summary": "checkout 502 after key rotation",
    "cause": "expired key",
    "fix": "rotate the key",
    "pr_url": None,
    "score": 0.91,
}


async def test_kb_request_shape_and_signature() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"results": [RESULT]})

    entries = await _kb(handler).search(
        "wrong total", app_id="acme/shop", error_signature="WrongTotal", top_k=3
    )

    (request,) = seen
    assert request.method == "POST"
    assert request.url.path == SEARCH_PATH == "/api/v1/sdlc/knowledge-base/search"
    assert json.loads(request.content) == {
        "query": "wrong total",
        "top_k": 3,
        "app_id": "acme/shop",
        "error_signature": "WrongTotal",
    }
    claims = _claims(request.headers["authorization"].removeprefix("Bearer "))
    assert claims["iss"] == "aegis-sdlc" and claims["aud"] == "aegis"
    assert claims["bh"] == body_hash(request.content)
    assert [e.id for e in entries] == ["kb-1"]


async def test_kb_accepts_the_enveloped_answer_and_omits_unset_fields() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"success": True, "data": {"results": [RESULT]}})

    entries = await _kb(handler).search("q")

    assert json.loads(seen[0].content) == {"query": "q", "top_k": 5}
    assert entries[0].score == pytest.approx(0.91)


async def test_kb_tool_formats_results_redacted() -> None:
    leaky = {**RESULT, "fix": f"set the key to {SECRET}"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [leaky]})

    tool = knowledge_base_tool(_kb(handler), app_id="acme/shop")
    result = await tool.handler(tool.args.model_validate({"query": "payment"}))

    assert "Payment key expired" in result.text and "set the key to" in result.text
    assert SECRET not in result.text
    assert not result.error


@pytest.mark.parametrize("status", [400, 404, 500, 503])
async def test_kb_error_status_is_text_not_an_exception(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"success": False})

    client = _kb(handler)
    with pytest.raises(KnowledgeBaseError):
        await client.search("q")
    tool = knowledge_base_tool(client)
    assert (await tool.handler(tool.args.model_validate({"query": "q"}))).text == UNAVAILABLE


async def test_kb_network_error_and_garbage_are_text_not_an_exception() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    def garbage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    for handler in (down, garbage):
        tool = knowledge_base_tool(_kb(handler))
        assert (await tool.handler(tool.args.model_validate({"query": "q"}))).text == UNAVAILABLE


def test_the_module_exposes_the_documented_path() -> None:
    assert kb_module.SEARCH_PATH.endswith("/knowledge-base/search")
