"""The demo setup's admin commands, as far as they can be checked without a database."""

import io

import pytest

from app import cli


async def test_the_people_file_must_be_a_json_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO('{"email": "a@rite.digital"}'))
    with pytest.raises(SystemExit) as refused:
        await cli._seed_people("-", None)
    assert "JSON list" in str(refused.value)

    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    with pytest.raises(SystemExit) as unreadable:
        await cli._seed_people("-", None)
    assert "Could not read" in str(unreadable.value)

    with pytest.raises(SystemExit) as missing:
        await cli._seed_people("does-not-exist.json", None)
    assert "Could not read" in str(missing.value)
