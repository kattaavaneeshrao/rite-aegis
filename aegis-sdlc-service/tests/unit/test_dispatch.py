from __future__ import annotations

import uuid

import pytest
from kombu.exceptions import OperationalError

from aegis_sdlc.tasks import events as event_tasks
from aegis_sdlc.tasks import intake as intake_tasks
from aegis_sdlc.tasks import orchestrator as orchestrator_tasks
from aegis_sdlc.tasks import workspace as workspace_tasks
from aegis_sdlc.tasks.dispatch import CeleryDispatcher


def test_dispatcher_sends_the_named_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(intake_tasks.check_work_item, "delay", lambda arg: sent.append(("check", arg)))
    monkeypatch.setattr(event_tasks.deliver_event, "delay", lambda arg: sent.append(("deliver", arg)))
    item_id = uuid.uuid4()

    CeleryDispatcher().enqueue_intake_check(item_id)
    CeleryDispatcher().enqueue_event_delivery("01EVENT")

    assert sent == [("check", str(item_id)), ("deliver", "01EVENT")]


def test_dispatcher_sends_the_orchestrator_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[object, ...]] = []
    monkeypatch.setattr(orchestrator_tasks.admit_task, "delay", lambda: sent.append(("admit",)))
    monkeypatch.setattr(orchestrator_tasks.run_stage_task, "delay", lambda arg: sent.append(("run", arg)))
    monkeypatch.setattr(
        orchestrator_tasks.signal_task, "delay", lambda item, signal: sent.append(("signal", item, signal))
    )
    run_id, item_id = uuid.uuid4(), uuid.uuid4()

    CeleryDispatcher().enqueue_admit()
    CeleryDispatcher().enqueue_stage_run(run_id)
    CeleryDispatcher().enqueue_signal(item_id, '{"kind":"pr_merged","by":"a"}')

    assert sent == [
        ("admit",),
        ("run", str(run_id)),
        ("signal", str(item_id), '{"kind":"pr_merged","by":"a"}'),
    ]


def test_broker_outage_is_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def down(arg: str) -> None:
        raise OperationalError("broker is down")

    monkeypatch.setattr(event_tasks.deliver_event, "delay", down)

    CeleryDispatcher().enqueue_event_delivery("01EVENT")

    assert "could not enqueue task" in caplog.text


def test_dispatcher_sends_the_workspace_release(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(workspace_tasks.release_workspace_task, "delay", sent.append)
    item_id = uuid.uuid4()

    CeleryDispatcher().enqueue_workspace_release(item_id)

    assert sent == [str(item_id)]
    assert workspace_tasks.release_workspace_task.name == "workspace.release"
