from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aegis_connector import (
    ConfigError,
    Connector,
    EventFactory,
    FileCursorStore,
    JsonlSink,
    MemoryCursorStore,
    MemorySink,
    StdoutSink,
    registry,
)
from aegis_connector.testing import StaticLogConnector

from .support import IDENTITY


def some_events(count: int) -> list[Any]:
    factory = EventFactory(IDENTITY)
    moment = datetime(2026, 10, 12, tzinfo=UTC)
    return [factory.log(time=moment, key=str(i), message=f"m{i}") for i in range(count)]


class TestMemoryCursorStore:
    async def test_round_trip_and_isolation_between_instances(self) -> None:
        store = MemoryCursorStore()
        assert await store.load("a") is None
        await store.save("a", "10")
        await store.save("b", "20")
        assert (await store.load("a"), await store.load("b")) == ("10", "20")


class TestFileCursorStore:
    async def test_round_trip(self, tmp_path: Path) -> None:
        store = FileCursorStore(tmp_path)
        assert await store.load("demo") is None
        await store.save("demo", '{"ts": 5}')
        assert await FileCursorStore(tmp_path).load("demo") == '{"ts": 5}'

    async def test_creates_the_directory(self, tmp_path: Path) -> None:
        store = FileCursorStore(tmp_path / "deep" / "state")
        await store.save("demo", "1")
        assert await store.load("demo") == "1"

    async def test_overwrites_and_leaves_no_temporary_file(self, tmp_path: Path) -> None:
        store = FileCursorStore(tmp_path)
        await store.save("demo", "1")
        await store.save("demo", "2")
        assert await store.load("demo") == "2"
        names = await asyncio.to_thread(lambda: sorted(p.name for p in tmp_path.iterdir()))
        assert names == ["demo.cursor.json"]

    async def test_a_corrupt_file_is_a_config_error_with_a_hint(self, tmp_path: Path) -> None:
        (tmp_path / "demo.cursor.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(ConfigError) as caught:
            await FileCursorStore(tmp_path).load("demo")
        assert caught.value.hint is not None

    @pytest.mark.parametrize("content", ["[]", '{"other": 1}', '{"cursor": 5}'])
    async def test_a_file_without_a_string_cursor_is_a_config_error(
        self, tmp_path: Path, content: str
    ) -> None:
        (tmp_path / "demo.cursor.json").write_text(content, encoding="utf-8")
        with pytest.raises(ConfigError, match="no cursor"):
            await FileCursorStore(tmp_path).load("demo")

    @pytest.mark.parametrize("instance_id", ["../escape", "a/b", "", ".hidden", "a b"])
    async def test_an_unsafe_instance_id_is_refused(self, tmp_path: Path, instance_id: str) -> None:
        with pytest.raises(ConfigError, match="file name"):
            await FileCursorStore(tmp_path).save(instance_id, "1")


class TestSinks:
    async def test_memory_sink_keeps_events_in_order(self) -> None:
        sink = MemorySink()
        events = some_events(3)
        await sink.publish(events[:2])
        await sink.publish(events[2:])
        assert sink.events == events
        await sink.aclose()

    async def test_jsonl_sink_appends_one_json_object_per_line(self, tmp_path: Path) -> None:
        path = tmp_path / "out" / "events.jsonl"
        sink = JsonlSink(path)
        events = some_events(3)
        await sink.publish(events[:2])
        await sink.publish(events[2:])
        written = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert [doc["id"] for doc in written] == [event.id for event in events]
        await sink.aclose()

    async def test_stdout_sink_writes_json_lines(self, capsys: pytest.CaptureFixture[str]) -> None:
        events = some_events(2)
        sink = StdoutSink()
        await sink.publish(events)
        out = capsys.readouterr().out.splitlines()
        assert [json.loads(line)["id"] for line in out] == [event.id for event in events]
        await sink.aclose()


class FakeEntryPoint:
    def __init__(self, name: str, target: object) -> None:
        self.name = name
        self._target = target

    def load(self) -> object:
        return self._target


def patch_entry_points(monkeypatch: pytest.MonkeyPatch, points: Iterable[FakeEntryPoint]) -> None:
    listed = list(points)

    def fake(group: str, name: str | None = None) -> list[FakeEntryPoint]:
        assert group == registry.ENTRY_POINT_GROUP
        return [p for p in listed if name is None or p.name == name]

    monkeypatch.setattr(registry, "entry_points", fake)


class TestRegistry:
    def test_a_registered_type_loads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_entry_points(monkeypatch, [])
        registry.register("static-log", StaticLogConnector)
        try:
            assert registry.load("static-log") is StaticLogConnector
            assert "static-log" in registry.available()
        finally:
            registry.unregister("static-log")
        assert "static-log" not in registry.available()

    def test_an_entry_point_loads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_entry_points(monkeypatch, [FakeEntryPoint("static-log", StaticLogConnector)])
        assert registry.load("static-log") is StaticLogConnector
        assert registry.available() == ["static-log"]

    def test_an_entry_point_that_is_not_a_connector_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_entry_points(monkeypatch, [FakeEntryPoint("odd", dict)])
        with pytest.raises(ConfigError, match="not a Connector subclass"):
            registry.load("odd")

    def test_an_unknown_type_lists_what_is_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_entry_points(monkeypatch, [FakeEntryPoint("static-log", StaticLogConnector)])
        with pytest.raises(ConfigError) as caught:
            registry.load("loki-tail")
        assert "loki-tail" in caught.value.message
        assert caught.value.hint is not None
        assert "static-log" in caught.value.hint

    def test_the_message_is_clear_when_nothing_is_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_entry_points(monkeypatch, [])
        with pytest.raises(ConfigError) as caught:
            registry.load("anything")
        assert caught.value.hint is not None
        assert "none installed" in caught.value.hint

    def test_registered_connectors_are_connectors(self) -> None:
        assert issubclass(StaticLogConnector, Connector)
