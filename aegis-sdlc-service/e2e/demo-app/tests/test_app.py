"""The existing suite. It passes on the current code: nothing here covers the order total."""

from app import parse_items, total


def test_parse_items_reads_numbers() -> None:
    assert parse_items("1,2,3") == [1, 2, 3]


def test_parse_items_ignores_blanks() -> None:
    assert parse_items("1,,2, ") == [1, 2]


def test_total_of_nothing_is_zero() -> None:
    assert total([]) == 0
