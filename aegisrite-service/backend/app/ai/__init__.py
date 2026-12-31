"""The LLM gateway: the one way Aegis calls a model (story 09, decision G13)."""

from app.ai.gateway import Completion, LLMGateway, Message, StreamUnavailable, Unavailable

__all__ = ["Completion", "LLMGateway", "Message", "StreamUnavailable", "Unavailable"]
