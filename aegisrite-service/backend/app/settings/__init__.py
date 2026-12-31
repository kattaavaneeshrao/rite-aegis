"""Product connections and models, read from the database (decision G17; stories M-04, M-05).

    from app.integrations.sources import load_sources
    from app.ai.models import model_gateways

    for source in (await load_sources(session_factory, box)).all_sources(): ...
    llm = await model_gateways().for_agent("detect")

Log sources come from each environment's saved System Map; models are set up by an Admin in the
console and linked to agents. Neither is read from .env.
"""

from app.settings.model import ModelConfig
from app.settings.sources import LokiSource, SettingsError, SourceSettings

__all__ = [
    "LokiSource",
    "ModelConfig",
    "SettingsError",
    "SourceSettings",
]
