"""Retrieval evaluation (TRD 10.6)."""

from aegis_kb.evaluation.golden import GoldenQuestion, GoldenSet, GoldenSimilar, load_golden
from aegis_kb.evaluation.metrics import hit_at_k, recall_at_k, reciprocal_rank
from aegis_kb.evaluation.runner import EvalReport, Gates, evaluate

__all__ = [
    "EvalReport",
    "Gates",
    "GoldenQuestion",
    "GoldenSet",
    "GoldenSimilar",
    "evaluate",
    "hit_at_k",
    "load_golden",
    "recall_at_k",
    "reciprocal_rank",
]
