"""The knowledge base, as the Detect agent's tools see it (story 18, decision G11)."""

from app.knowledge.service import KnowledgeService
from app.knowledge.types import Knowledge, Passage, PastIncident, PastIncidents

__all__ = ["Knowledge", "KnowledgeService", "PastIncident", "PastIncidents", "Passage"]
