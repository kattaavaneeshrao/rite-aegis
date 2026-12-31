"""Retrieval: query rewriting, hybrid search with fusion and reranking, similar-incident matching."""

from aegis_kb.retrieval.fusion import reciprocal_rank_fusion
from aegis_kb.retrieval.retriever import Retriever
from aegis_kb.retrieval.rewrite import ProductVocabulary, QueryRewriter, load_vocabulary
from aegis_kb.retrieval.similar import SimilarIncidentMatcher

__all__ = [
    "ProductVocabulary",
    "QueryRewriter",
    "Retriever",
    "SimilarIncidentMatcher",
    "load_vocabulary",
    "reciprocal_rank_fusion",
]
