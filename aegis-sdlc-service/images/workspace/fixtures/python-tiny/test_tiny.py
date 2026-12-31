from tiny import add, clamp, sub


def test_add() -> None:
    assert add(1, 2) == 3


def test_sub() -> None:
    assert sub(5, 3) == 2


def test_clamp_inside() -> None:
    assert clamp(5, 0, 10) == 5


def test_clamp_outside() -> None:
    assert clamp(-1, 0, 10) == 0
    assert clamp(11, 0, 10) == 10
