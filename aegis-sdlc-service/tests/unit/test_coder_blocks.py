"""SEARCH/REPLACE parsing and matching: malformed blocks are refused with a message, matches are exact and unique."""

from __future__ import annotations

import pytest

from aegis_sdlc.agents.coder.blocks import EditBlockError, locate, parse_blocks

GOOD = "src/app.py\n<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE\n"


def test_parses_one_block() -> None:
    [block] = parse_blocks(GOOD)
    assert (block.path, block.search, block.replace) == ("src/app.py", "old\n", "new\n")


def test_fence_and_decoration_around_name_are_removed() -> None:
    reply = "```python\n**`src/app.py`**:\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n```\n"
    assert parse_blocks(reply)[0].path == "src/app.py"


def test_second_block_reuses_previous_file() -> None:
    reply = GOOD + "<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n"
    blocks = parse_blocks(reply)
    assert [b.path for b in blocks] == ["src/app.py", "src/app.py"]


def test_crlf_reply() -> None:
    assert parse_blocks(GOOD.replace("\n", "\r\n"))[0].search == "old\n"


def test_empty_search_means_create() -> None:
    reply = "new.py\n<<<<<<< SEARCH\n=======\nx = 1\n>>>>>>> REPLACE\n"
    assert parse_blocks(reply)[0].search == ""


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ("no blocks here", "no SEARCH/REPLACE block"),
        ("<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n", "no file path"),
        ("f.py\n<<<<<<< SEARCH\na\n", "before its ======="),
        ("f.py\n<<<<<<< SEARCH\na\n=======\nb\n", "before its >>>>>>> REPLACE"),
        ("f.py\n<<<<<<< SEARCH\na\n>>>>>>> REPLACE\n", "expected a ======="),
        ("f.py\n<<<<<<< SEARCH\na\n<<<<<<< SEARCH\n", "expected a ======="),
        ("f.py\n<<<<<<< SEARCH\na\n=======\nb\n=======\n", "expected a >>>>>>> REPLACE"),
    ],
)
def test_malformed_blocks_are_refused(reply: str, message: str) -> None:
    with pytest.raises(EditBlockError, match=message):
        parse_blocks(reply)


def test_exact_match_reports_span() -> None:
    found = locate("a\nb\nc\n", "b\n", "B\n")
    assert (found.start, found.end, found.old, found.new) == (1, 2, "b\n", "B\n")


def test_trailing_whitespace_is_tolerated() -> None:
    found = locate("a  \nb\n", "a\n", "A\n")
    assert found.old == "a  \n"


def test_blank_edge_lines_are_tolerated() -> None:
    found = locate("x\nb\ny\n", "\nb\n\n", "\nB\n\n")
    assert (found.old, found.new) == ("b\n", "B\n")


def test_missing_indentation_is_added_to_replacement() -> None:
    found = locate("def f():\n    return 1\n", "return 1\n", "return 2\nx = 3\n")
    assert found.old == "    return 1\n"
    assert found.new == "    return 2\n    x = 3\n"


def test_ambiguous_match_is_refused() -> None:
    with pytest.raises(EditBlockError, match="matches 2 places"):
        locate("a\nb\na\n", "a\n", "z\n")


def test_no_match_suggests_similar_lines() -> None:
    with pytest.raises(EditBlockError, match="Did you mean"):
        locate("def add(a, b):\n    return a + b\n", "def add(a, c):\n    return a + c\n", "x\n")


def test_no_match_without_similar_lines() -> None:
    with pytest.raises(EditBlockError) as exc:
        locate("hello\n", "zzzzzzzzzzzz\n", "x\n")
    assert "Did you mean" not in str(exc.value)


def test_empty_search_is_refused() -> None:
    with pytest.raises(EditBlockError, match="empty"):
        locate("a\n", "\n", "b\n")
