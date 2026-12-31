"""Sparse (keyword) encoder: BM25-style term weights hashed into a sparse vector.

Qdrant stores the term-frequency component and applies IDF itself (``Modifier.IDF``), so the
dot product of a query vector (weight 1 per term) with a document vector is BM25 with no
vocabulary to build, persist or migrate. This is the keyword half of hybrid search and the
counterpart of PostgreSQL full-text (``ts_rank_cd``) in the TRD's pgvector design.

Tokenisation is built for operations text, where identifiers are the signal:

* ``ORA-12899`` and ``AP_INVOICES_ALL`` are indexed whole *and* as their parts;
* camelCase and snake_case split (``BIPSessionToken`` -> ``bip``, ``session``, ``token``);
* alphabetic parts are stemmed (English), digits kept, a short stop list removed.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from functools import lru_cache

import snowballstemmer

SPARSE_VERSION = "s1"  # bump when tokenisation changes; part of the pipeline fingerprint

_IDENT = re.compile(r"[A-Za-z0-9]+(?:[-_.:/][A-Za-z0-9]+)*")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_SEPARATORS = re.compile(r"[-_.:/]")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "from",
        "has",
        "have",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "not",
        "no",
        "can",
        "may",
        "we",
        "you",
        "your",
        "our",
    ]
)
_K1 = 1.2
_B = 0.75
_AVG_DOC_TOKENS = 120.0  # fixed: collection statistics are unknown at encode time


@lru_cache(maxsize=1)
def _stemmer() -> snowballstemmer.stemmer:
    return snowballstemmer.stemmer("english")


@lru_cache(maxsize=65_536)
def _stem(word: str) -> str:
    return str(_stemmer().stemWord(word))


def term_index(term: str) -> int:
    """Stable 32-bit index for a term (collisions over a realistic vocabulary are negligible)."""
    return int.from_bytes(hashlib.blake2b(term.encode("utf-8"), digest_size=4).digest(), "big")


def tokenize(text: str) -> list[str]:
    terms: list[str] = []
    for m in _IDENT.finditer(text):
        raw = m.group(0)
        parts = [p for p in _SEPARATORS.split(raw) if p]
        if len(parts) > 1:
            terms.append(raw.lower())  # the whole identifier, e.g. ora-12899
        for part in parts:
            pieces = _CAMEL.findall(part) or [part]
            if len(pieces) > 1:
                terms.append(part.lower())  # BIPSessionToken itself, as well as its words
            for piece in pieces:
                p = piece.lower()
                if p in _STOP or (len(p) < 2 and not p.isdigit()):
                    continue
                terms.append(p if p.isdigit() else _stem(p))
    return terms


def encode_document(text: str) -> tuple[list[int], list[float]]:
    """(indices, values) with BM25 term-frequency saturation; Qdrant multiplies by IDF."""
    terms = tokenize(text)
    if not terms:
        return [], []
    tf = Counter(terms)
    norm = 1 - _B + _B * (len(terms) / _AVG_DOC_TOKENS)
    by_index: dict[int, float] = {}
    for term, count in tf.items():
        w = count * (_K1 + 1) / (count + _K1 * norm)
        idx = term_index(term)
        by_index[idx] = max(by_index.get(idx, 0.0), round(w, 4))
    items = sorted(by_index.items())
    return [i for i, _ in items], [v for _, v in items]


def encode_query(text: str) -> tuple[list[int], list[float]]:
    indices = sorted({term_index(t) for t in tokenize(text)})
    return indices, [1.0] * len(indices)


def bm25_idf(n_docs: int, doc_freq: int) -> float:
    """Reference IDF used by the in-memory store (Qdrant computes its own)."""
    return math.log(1 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
