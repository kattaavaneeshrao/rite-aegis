"""Deterministic, dependency-free token estimator.

TEI truncates over-long inputs on its own, so chunk sizing only needs to be a *safe upper-ish
estimate* of what the embedding model's tokenizer produces. Alphabetic runs count one token per
~5 characters (subword splitting of identifiers), digit runs one per ~3, every other symbol one.
It over-counts ordinary English slightly, which keeps real chunks safely under the model limit.
"""

from __future__ import annotations

import math
import re
from typing import Protocol

_RUN = re.compile(r"[^\W\d_]+|\d+|[^\s\w]|_")


class TokenCounter(Protocol):
    def count(self, text: str) -> int: ...


class ApproxTokenCounter:
    def count(self, text: str) -> int:
        total = 0
        for m in _RUN.finditer(text):
            s = m.group(0)
            if s.isdigit():
                total += math.ceil(len(s) / 3)
            elif s.isalpha():
                total += max(1, math.ceil(len(s) / 5))
            else:
                total += 1
        return total


DEFAULT_COUNTER: TokenCounter = ApproxTokenCounter()
