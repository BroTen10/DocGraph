"""SQLAlchemy ORM 模型。"""

from .audit_log import AuditLog
from .auth_session import AuthSession, AuthToken
from .check_intent import CheckIntent
from .contract import Contract
from .document import Document
from .evidence import (
    CANDIDATE_STATUSES,
    EVIDENCE_APPEND_ONLY_TABLES,
    EVIDENCE_IMMUTABLE_TABLES,
    EVIDENCE_MODELS,
    EVIDENCE_MUTABLE_TABLES,
    EVIDENCE_PROJECTION_COLUMN,
    EVIDENCE_TABLES,
    FACT_STATUSES,
    PAGE_RENDER_KINDS,
    SPAN_KINDS,
    CanonicalFact,
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    ExtractionNeed,
    ExtractionPlan,
    FactCandidate,
    OcrRun,
    TableCell,
    TableRegion,
)
from .execution_plan import (
    COMPILER_VERSION,
    EXECUTION_PLAN_INDEXES,
    EXECUTION_PLAN_INDEX_NAMES,
    PLAN_SCHEMA_VERSION,
    PLAN_STATUSES,
    RuleExecutionPlan,
)
from .graph_projection import (
    PROJECTION_INDEXES,
    PROJECTION_INDEX_NAMES,
    PROJECTION_STATUSES,
    RuleGraphProjection,
)
from .graph_projection_comparison import (
    COMPARE_SCHEMA_VERSION,
    COMPARISON_INDEXES,
    COMPARISON_INDEX_NAMES,
    COMPARISON_STATUSES,
    MAX_STORED_DIFFS,
    GraphProjectionComparison,
)
from .ocr_task import OcrTask
from .ontology_candidate import (
    ONTOLOGY_CANDIDATE_STATUSES,
    ONTOLOGY_CANDIDATE_TABLE,
    ONTOLOGY_CANDIDATE_KINDS,
    ONTOLOGY_SOURCE_KINDS,
    OntologyCandidate,
)
from .review_result import ReviewResult
from .review_task import ReviewTask
from .rule import Rule
from .rule_import_run import RuleImportRun
from .rule_parse_skill import RuleParseSkill
from .rule_set import RuleSet
from .rule_snapshot import RuleSnapshot
from .document_type import DocumentType
from .field_binding import FieldBinding
from .llm_correction import LlmCorrection
from .refactor_metric_event import RefactorMetricEvent
from .rule_lifecycle import (
    RULE_LIFECYCLE_MODELS,
    RULE_LIFECYCLE_TABLES,
    CandidateRuleRevision,
    FindingResolution,
    RuleCompilationRun,
    RuleCompilationStage,
    RuleFinding,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleIdentity,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
    RuleSourceArtifact,
)
from .identity import (
    Tenant,
    TenantInvitation,
    TenantMembership,
    TenantRegistrationRequest,
    UserAccount,
)
from .system_setting import SystemSetting

__all__ = [
    "AuditLog",
    "AuthSession",
    "AuthToken",
    "CANDIDATE_STATUSES",
    "COMPARE_SCHEMA_VERSION",
    "COMPARISON_INDEXES",
    "COMPARISON_INDEX_NAMES",
    "COMPARISON_STATUSES",
    "COMPILER_VERSION",
    "CanonicalFact",
    "CandidateRuleRevision",
    "CheckIntent",
    "Contract",
    "Document",
    "DocumentPage",
    "DocumentRevision",
    "DocumentType",
    "EVIDENCE_APPEND_ONLY_TABLES",
    "EVIDENCE_IMMUTABLE_TABLES",
    "EVIDENCE_MODELS",
    "EVIDENCE_MUTABLE_TABLES",
    "EVIDENCE_PROJECTION_COLUMN",
    "EVIDENCE_TABLES",
    "EXECUTION_PLAN_INDEXES",
    "EXECUTION_PLAN_INDEX_NAMES",
    "EvidenceSpan",
    "ExtractionNeed",
    "ExtractionPlan",
    "FACT_STATUSES",
    "FactCandidate",
    "FieldBinding",
    "FindingResolution",
    "GraphProjectionComparison",
    "LlmCorrection",
    "MAX_STORED_DIFFS",
    "ONTOLOGY_CANDIDATE_KINDS",
    "ONTOLOGY_CANDIDATE_STATUSES",
    "ONTOLOGY_CANDIDATE_TABLE",
    "ONTOLOGY_SOURCE_KINDS",
    "OcrRun",
    "OcrTask",
    "OntologyCandidate",
    "PAGE_RENDER_KINDS",
    "PLAN_SCHEMA_VERSION",
    "PLAN_STATUSES",
    "PROJECTION_INDEXES",
    "PROJECTION_INDEX_NAMES",
    "PROJECTION_STATUSES",
    "RULE_LIFECYCLE_MODELS",
    "RULE_LIFECYCLE_TABLES",
    "RefactorMetricEvent",
    "ReviewResult",
    "ReviewTask",
    "Rule",
    "RuleCompilationRun",
    "RuleCompilationStage",
    "RuleExecutionPlan",
    "RuleFinding",
    "RuleGraphProjection",
    "RuleGroupRevision",
    "RuleGroupRevisionItem",
    "RuleIdentity",
    "RuleImportRun",
    "RuleParseSkill",
    "RuleRevision",
    "RuleSet",
    "RuleSetVersion",
    "RuleSetVersionItem",
    "RuleSnapshot",
    "RuleSourceArtifact",
    "SPAN_KINDS",
    "SystemSetting",
    "TableCell",
    "TableRegion",
    "Tenant",
    "TenantInvitation",
    "TenantMembership",
    "TenantRegistrationRequest",
    "UserAccount",
]
