# Models Package
from app.models.act_link import ActLink
from app.models.action_run import ActionRun
from app.models.agent import Agent, AgentControl, AgentRun, AgentStep
from app.models.ai_feedback import AiFeedback
from app.models.ai_model import AIModel
from app.models.app_setting import AppSetting
from app.models.approval import Approval
from app.models.ask import AskConversation, AskMessage
from app.models.audit import AuditBlock
from app.models.audit_review import AuditFinding, AuditReport, AuditReportItem
from app.models.base import Base
from app.models.catalog import Action, Rule
from app.models.db_sample import DbActivity, DbSample
from app.models.decision import ActionDecision
from app.models.detection import DetectionCandidate, DetectionDecision, DismissalReview
from app.models.email_settings import EmailSettings
from app.models.fault_suggestion import FaultSuggestion
from app.models.feature_flag import FeatureFlag
from app.models.fix_history import FixHistory
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.kb_backfill import KbBackfillMarker
from app.models.killswitch import KillswitchState
from app.models.llm_call import LlmCall
from app.models.log_settings import FreshnessSchedule, LogMapping
from app.models.narrative import HealthCommentary, ShiftReport
from app.models.network import HttpAllowedHost
from app.models.notification import NotificationDelivery
from app.models.oversight import OversightCursor, OversightQueue, OversightReview
from app.models.person import PasswordLink, Person
from app.models.product import Environment, Product
from app.models.product_code_repository import EnvironmentCodeRepository, ProductCodeRepository
from app.models.retention import AuditCheckpoint, RetentionSetting
from app.models.sdlc import SdlcEvent, SdlcWatch, SdlcWorkItem
from app.models.security import SecurityCheck, SecurityFinding, SecurityFindingEvent
from app.models.signal_state import (
    LogTemplate,
    LogTemplateCount,
    SignalBaseline,
    SignalLine,
    SignalSource,
    TableFreshness,
)
from app.models.solution import IncidentSolution, SolutionFeedback, SolutionMessage
from app.models.system_map import (
    ComponentProbe,
    MapDraft,
    MapDraftSecret,
    MapSecret,
    MapVersion,
)
from app.models.verification import FixRecord, IncidentVerification

__all__ = [
    "Base",
    "DbActivity",
    "DbSample",
    "AIModel",
    "KbBackfillMarker",
    "LlmCall",
    "AskConversation",
    "AskMessage",
    "AuditCheckpoint",
    "ActLink",
    "Action",
    "ActionDecision",
    "ActionRun",
    "Agent",
    "AgentControl",
    "AgentRun",
    "AgentStep",
    "Approval",
    "AuditBlock",
    "AuditFinding",
    "AuditReport",
    "AuditReportItem",
    "OversightCursor",
    "OversightQueue",
    "OversightReview",
    "DetectionCandidate",
    "DetectionDecision",
    "DismissalReview",
    "Environment",
    "FeatureFlag",
    "FreshnessSchedule",
    "FixHistory",
    "FixRecord",
    "FaultSuggestion",
    "RetentionSetting",
    "AppSetting",
    "HttpAllowedHost",
    "EmailSettings",
    "NotificationDelivery",
    "Incident",
    "IncidentEvent",
    "IncidentVerification",
    "IncidentSolution",
    "KillswitchState",
    "HealthCommentary",
    "ShiftReport",
    "LogTemplate",
    "LogMapping",
    "LogTemplateCount",
    "MapDraft",
    "MapDraftSecret",
    "MapSecret",
    "MapVersion",
    "ComponentProbe",
    "PasswordLink",
    "Person",
    "Product",
    "ProductCodeRepository",
    "EnvironmentCodeRepository",
    "Rule",
    "SdlcEvent",
    "SdlcWatch",
    "SdlcWorkItem",
    "SecurityCheck",
    "SecurityFinding",
    "SecurityFindingEvent",
    "SignalBaseline",
    "SignalLine",
    "SignalSource",
    "AiFeedback",
    "SolutionFeedback",
    "SolutionMessage",
    "TableFreshness",
]

# Registers the filter that hides soft-deleted applications and environments from every ORM read
# (migration 0072). Imported last, once every model above is mapped.
from app.models import soft_delete  # noqa: E402, F401
