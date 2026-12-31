"""One module for the live SDLC run: `sub` has a planted bug and no test covers it yet."""


def add(a: int, b: int) -> int:
    return a + b


def sub(a: int, b: int) -> int:
    return a + b


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))
