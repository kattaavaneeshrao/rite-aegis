"""Provider cases for the embedder and reranker contract suites. Importing this package imports every sibling
module, and each one registers its cases; add a provider by adding a module here."""

from __future__ import annotations

import importlib
import pkgutil

from tests.contract.cases.base import EMBEDDER_CASES, RERANKER_CASES, EmbedderCase, MockServer, RerankerCase

for _m in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
    if _m.name != "base":
        importlib.import_module(f"{__name__}.{_m.name}")

__all__ = ["EMBEDDER_CASES", "RERANKER_CASES", "EmbedderCase", "MockServer", "RerankerCase"]
