"""The comparison logic of examples/verify_against_loki.py, which people rely on to trust the connector."""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

NS = 1_000_000_000


def load_script() -> ModuleType:
    script = Path(__file__).resolve().parent.parent / "examples" / "verify_against_loki.py"
    spec = importlib.util.spec_from_file_location("verify_against_loki", script)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = load_script()


def line(ts: int, text: str = "x", **labels: str) -> tuple[str, int, str]:
    return verify.stream_key(labels or {"app": "demo"}), ts, text


class TestCompare:
    def test_identical_views_pass(self) -> None:
        truth = [line(10 * NS, "a"), line(11 * NS, "b")]
        delivered = [("id-a", truth[0]), ("id-b", truth[1])]
        result = verify.compare(truth, delivered, lower=0, upper=100 * NS)
        assert (result["truth"], result["delivered"]) == (2, 2)
        assert result["missing"] == [] == result["invented"] == result["repeated_ids"]

    def test_a_missing_line_is_reported(self) -> None:
        truth = [line(10 * NS, "a"), line(11 * NS, "b")]
        result = verify.compare(truth, [("id-a", truth[0])], lower=0, upper=100 * NS)
        assert result["missing"] == [truth[1]]

    def test_a_line_not_in_loki_is_reported_as_invented(self) -> None:
        truth = [line(10 * NS, "a")]
        extra = line(12 * NS, "ghost")
        result = verify.compare(truth, [("id-a", truth[0]), ("id-g", extra)], lower=0, upper=100 * NS)
        assert result["invented"] == [extra]

    def test_a_repeated_event_id_is_reported(self) -> None:
        truth = [line(10 * NS, "a")]
        result = verify.compare(truth, [("id-a", truth[0]), ("id-a", truth[0])], lower=0, upper=100 * NS)
        assert result["repeated_ids"] == ["id-a"]

    def test_only_the_compared_window_counts(self) -> None:
        before, inside, after = line(1 * NS, "b"), line(50 * NS, "i"), line(99 * NS, "a")
        result = verify.compare([before, inside, after], [("i", inside)], lower=10 * NS, upper=60 * NS)
        assert result["truth"] == 1
        assert result["missing"] == []

    def test_the_same_text_on_different_streams_is_two_lines(self) -> None:
        one, two = line(10 * NS, "same", app="a"), line(10 * NS, "same", app="b")
        result = verify.compare([one, two], [("1", one)], lower=0, upper=100 * NS)
        assert result["missing"] == [two]


class TestHelpers:
    @pytest.mark.parametrize(
        ("text", "seconds"), [("500ms", 0.5), ("30s", 30.0), ("15m", 900.0), ("2h", 7200.0)]
    )
    def test_durations(self, text: str, seconds: float) -> None:
        assert verify.duration_seconds(text) == pytest.approx(seconds)

    def test_a_bad_duration_is_refused(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            verify.duration_seconds("soon")

    def test_stream_keys_do_not_depend_on_label_order(self) -> None:
        assert verify.stream_key({"a": "1", "b": "2"}) == verify.stream_key({"b": "2", "a": "1"})

    def test_when_formats_utc_with_milliseconds(self) -> None:
        assert verify.when(1_760_000_000 * NS + 123_000_000) == "2025-10-09 08:53:20.123Z"
