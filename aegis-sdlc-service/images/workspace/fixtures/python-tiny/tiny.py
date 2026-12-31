"""One module for the sandbox's end-to-end test."""


def add(a: int, b: int) -> int:
    return a + b


def sub(a: int, b: int) -> int:
    return a - b


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))
