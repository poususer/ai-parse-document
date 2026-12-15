"""Canonical v1.1 enumerations and authoritative constants."""

from __future__ import annotations

from enum import IntEnum, StrEnum


class SensitivityLevel(StrEnum):
    """Document/batch data classification selected at upload time."""

    SENSITIVE = "SENSITIVE"
    NON_SENSITIVE = "NON_SENSITIVE"


class ParseRoute(StrEnum):
    """Parser execution route."""

    LOCAL = "LOCAL"
    EXTERNAL = "EXTERNAL"


class DocumentCategory(StrEnum):
    """10-class pre-extraction document routing categories (AI design §2.1)."""

    IRS_CP575_EIN = "IRS_CP575_EIN"
    ARTICLES_OF_ORG = "ARTICLES_OF_ORG"
    SOS_FILING_APPROVAL = "SOS_FILING_APPROVAL"
    PERSONAL_ID_PASSPORT = "PERSONAL_ID_PASSPORT"
    ADDRESS_VERIFICATION = "ADDRESS_VERIFICATION"
    CLIENT_TEXT_NOTE_PII = "CLIENT_TEXT_NOTE_PII"
    CLIENT_TEXT_CONTACT = "CLIENT_TEXT_CONTACT"
    PERSONAL_ID_DL_BACK = "PERSONAL_ID_DL_BACK"
    VISUAL_EVIDENCE_STREETVIEW = "VISUAL_EVIDENCE_STREETVIEW"
    VISUAL_EVIDENCE_SELFIE = "VISUAL_EVIDENCE_SELFIE"


class AuthorityLevel(IntEnum):
    """Source authority hierarchy (Level 1 highest to Level 4 lowest)."""

    LEVEL_1 = 1
    LEVEL_2 = 2
    LEVEL_3 = 3
    LEVEL_4 = 4


CATEGORY_AUTHORITY: dict[DocumentCategory, AuthorityLevel | None] = {
    DocumentCategory.IRS_CP575_EIN: AuthorityLevel.LEVEL_1,
    DocumentCategory.ARTICLES_OF_ORG: AuthorityLevel.LEVEL_1,
    DocumentCategory.SOS_FILING_APPROVAL: AuthorityLevel.LEVEL_2,
    DocumentCategory.PERSONAL_ID_PASSPORT: AuthorityLevel.LEVEL_2,
    DocumentCategory.ADDRESS_VERIFICATION: AuthorityLevel.LEVEL_3,
    DocumentCategory.CLIENT_TEXT_NOTE_PII: AuthorityLevel.LEVEL_4,
    DocumentCategory.CLIENT_TEXT_CONTACT: AuthorityLevel.LEVEL_4,
    DocumentCategory.PERSONAL_ID_DL_BACK: None,
    DocumentCategory.VISUAL_EVIDENCE_STREETVIEW: None,
    DocumentCategory.VISUAL_EVIDENCE_SELFIE: None,
}

VISUAL_EVIDENCE_CATEGORIES: frozenset[DocumentCategory] = frozenset(
    {
        DocumentCategory.VISUAL_EVIDENCE_STREETVIEW,
        DocumentCategory.VISUAL_EVIDENCE_SELFIE,
    }
)


class PageKind(StrEnum):
    """IR page coordinate representation type."""

    PHYSICAL = "PHYSICAL"
    LOGICAL = "LOGICAL"


class ElementKind(StrEnum):
    """IR page element classification."""

    TITLE = "TITLE"
    TEXT = "TEXT"
    HEADER = "HEADER"
    FOOTER = "FOOTER"
    TABLE = "TABLE"
    IMAGE = "IMAGE"


class MatchMethod(StrEnum):
    """Evidence back-reference match method."""

    EXACT = "EXACT"
    NORMALIZED = "NORMALIZED"
    FUZZY = "FUZZY"
    BBOX = "BBOX"


class RoleCode(StrEnum):
    """RBAC roles (API design §2.2)."""

    OPERATOR = "OPERATOR"
    REVIEWER = "REVIEWER"
    ADMIN = "ADMIN"


class UserStatus(StrEnum):
    """User account lifecycle status."""

    ACTIVE = "ACTIVE"
    DISABLED = "DISABLED"


class BatchStatus(StrEnum):
    """Upload batch lifecycle status."""

    OPEN = "OPEN"
    SEALED = "SEALED"
    EXPIRED = "EXPIRED"


class DocumentUploadStatus(StrEnum):
    """Document multipart upload status."""

    UPLOADING = "UPLOADING"
    READY = "READY"
    REJECTED = "REJECTED"


class TaskKind(StrEnum):
    """5 asynchronous task kinds (Data design §3.2 & §4.1)."""

    PARSE = "PARSE"
    TEMPLATE_IMPORT = "TEMPLATE_IMPORT"
    FILL = "FILL"
    PARSER_EVAL = "PARSER_EVAL"
    LLM_EVAL = "LLM_EVAL"


class TaskStatus(StrEnum):
    """6 task lifecycle states (Data design §4.1)."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TaskStage(StrEnum):
    """Task execution stages across all 5 task kinds."""

    VALIDATE = "VALIDATE"
    PARSE = "PARSE"
    CLASSIFY = "CLASSIFY"
    INSPECT = "INSPECT"
    EXTRACT = "EXTRACT"
    FUSE = "FUSE"
    MAP = "MAP"
    RENDER = "RENDER"
    VERIFY = "VERIFY"
    STORE = "STORE"
    SCORE = "SCORE"
    REPORT = "REPORT"


TASK_STAGE_SEQUENCE: dict[TaskKind, tuple[TaskStage, ...]] = {
    TaskKind.PARSE: (
        TaskStage.VALIDATE,
        TaskStage.PARSE,
        TaskStage.CLASSIFY,
        TaskStage.STORE,
    ),
    TaskKind.TEMPLATE_IMPORT: (
        TaskStage.VALIDATE,
        TaskStage.INSPECT,
        TaskStage.MAP,
        TaskStage.STORE,
    ),
    TaskKind.FILL: (
        TaskStage.VALIDATE,
        TaskStage.EXTRACT,
        TaskStage.FUSE,
        TaskStage.MAP,
        TaskStage.RENDER,
        TaskStage.VERIFY,
        TaskStage.STORE,
    ),
    TaskKind.PARSER_EVAL: (
        TaskStage.VALIDATE,
        TaskStage.PARSE,
        TaskStage.EXTRACT,
        TaskStage.RENDER,
        TaskStage.SCORE,
        TaskStage.REPORT,
    ),
    TaskKind.LLM_EVAL: (
        TaskStage.VALIDATE,
        TaskStage.EXTRACT,
        TaskStage.MAP,
        TaskStage.SCORE,
        TaskStage.REPORT,
    ),
}


class SseEventType(StrEnum):
    """6 SSE event types (API design §6.1)."""

    STAGE_CHANGED = "stage_changed"
    DOC_PARSED = "doc_parsed"
    FIELD_EXTRACTED = "field_extracted"
    PDF_READY = "pdf_ready"
    EVAL_PROGRESS = "eval_progress"
    ERROR = "error"


class ValueSourceTier(StrEnum):
    """4-tier value provenance classification."""

    DOCUMENT_EXTRACTED = "DOCUMENT_EXTRACTED"
    RULE_DERIVED = "RULE_DERIVED"
    TEMPLATE_DEFAULT = "TEMPLATE_DEFAULT"
    ABSTAIN_NULL = "ABSTAIN_NULL"


class ConfirmationStatus(StrEnum):
    """5 profile field confirmation statuses (Data design §4.2)."""

    AUTO_CONFIRMED = "AUTO_CONFIRMED"
    HUMAN_CONFIRMED = "HUMAN_CONFIRMED"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    CONFLICT = "CONFLICT"
    MISSING = "MISSING"


class AlertLevel(StrEnum):
    """Field/task quality alert levels."""

    GREEN = "GREEN"
    YELLOW = "YELLOW"
    RED = "RED"


class ConflictDecision(StrEnum):
    """Conflict arbitration decision source."""

    MODEL = "MODEL"
    FALLBACK = "FALLBACK"
    HUMAN = "HUMAN"


class ResolutionMethod(StrEnum):
    """Company entity resolution method (Data design §3.3)."""

    PENDING = "PENDING"
    EXPLICIT = "EXPLICIT"
    EIN = "EIN"
    NAME_STATE = "NAME_STATE"
    CREATED = "CREATED"
    REBIND = "REBIND"
    MERGE = "MERGE"


class CompanyResolveAction(StrEnum):
    """Manual company resolution actions."""

    REBIND = "REBIND"
    MERGE = "MERGE"


class FieldScope(StrEnum):
    """Field definition scope."""

    COMPANY = "COMPANY"
    BATCH = "BATCH"
    TASK = "TASK"
    TEMPLATE = "TEMPLATE"


class TemplateMode(StrEnum):
    """PDF form template mode."""

    ACROFORM = "ACROFORM"
    COORDINATE_OVERLAY = "COORDINATE_OVERLAY"


class TemplateStatus(StrEnum):
    """Template version lifecycle status."""

    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    RETIRED = "RETIRED"


class MappingStatus(StrEnum):
    """Template field mapping approval status."""

    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    UNMAPPED = "UNMAPPED"


class RenderStatus(StrEnum):
    """Per-field PDF rendering verification status."""

    VERIFIED = "VERIFIED"
    BLANK = "BLANK"
    FAILED = "FAILED"


class ReviewStatus(StrEnum):
    """Offline feedback review status."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ModelPurpose(StrEnum):
    """Model gateway invocation purpose."""

    CLASSIFY = "CLASSIFY"
    EXTRACT = "EXTRACT"
    MAP = "MAP"
    JUDGE = "JUDGE"


class MaskingMode(StrEnum):
    """Model gateway PII masking mode."""

    NONE = "NONE"
    PII_MASKED = "PII_MASKED"


class KnowledgeKind(StrEnum):
    """Lightweight RAG knowledge entry kind."""

    RULE = "RULE"
    MAPPING = "MAPPING"


class EvalDatasetKind(StrEnum):
    """Evaluation dataset kind."""

    TEST = "TEST"
    GOLDEN = "GOLDEN"
    SHADOW = "SHADOW"


class EvalDatasetStatus(StrEnum):
    """Evaluation dataset freeze status."""

    DRAFT = "DRAFT"
    FROZEN = "FROZEN"


class EvalSplit(StrEnum):
    """Evaluation sample split."""

    TRAIN = "TRAIN"
    CALIBRATION = "CALIBRATION"
    HOLDOUT = "HOLDOUT"
    LIVE = "LIVE"


class ParserEvalMode(StrEnum):
    """Parser evaluation run mode."""

    BENCHMARK = "BENCHMARK"
    SHADOW = "SHADOW"


class LlmEvalMode(StrEnum):
    """LLM evaluation run mode."""

    REGRESSION = "REGRESSION"
    ONLINE = "ONLINE"


class GateMode(StrEnum):
    """Quality gate enforcement mode."""

    REPORT_ONLY = "REPORT_ONLY"
    ENFORCE = "ENFORCE"


class GateStatus(StrEnum):
    """Quality gate outcome status."""

    PENDING = "PENDING"
    PASS = "PASS"
    FAIL = "FAIL"
    INSUFFICIENT = "INSUFFICIENT"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class ErrorScope(StrEnum):
    """Error item target scope (API design §7)."""

    REQUEST = "REQUEST"
    BATCH = "BATCH"
    DOCUMENT = "DOCUMENT"
    PAGE = "PAGE"
    FIELD = "FIELD"
    TASK = "TASK"
    SAMPLE = "SAMPLE"
    PROVIDER = "PROVIDER"


class AuditAction(StrEnum):
    """Core audit log action identifiers."""

    CREDENTIAL_REDACTED = "CREDENTIAL_REDACTED"
    AUTH_LOGIN = "AUTH_LOGIN"
    AUTH_REFRESH = "AUTH_REFRESH"
    AUTH_LOGOUT = "AUTH_LOGOUT"
    ROLE_GRANTED = "ROLE_GRANTED"
    ROLE_REVOKED = "ROLE_REVOKED"
    BATCH_CREATED = "BATCH_CREATED"
    BATCH_SEALED = "BATCH_SEALED"
    COMPANY_RESOLVED = "COMPANY_RESOLVED"
    ROUTE_DENIED = "ROUTE_DENIED"
    POLICY_EGRESS_DENIED = "POLICY_EGRESS_DENIED"
    PROFILE_READ = "PROFILE_READ"
    PROFILE_CORRECTED = "PROFILE_CORRECTED"
    TEMPLATE_PUBLISHED = "TEMPLATE_PUBLISHED"
    EVAL_FROZEN = "EVAL_FROZEN"
    EVAL_EXECUTED = "EVAL_EXECUTED"
    GATE_EVALUATED = "GATE_EVALUATED"
    TASK_CANCELLED = "TASK_CANCELLED"
    DOWNLOAD_ISSUED = "DOWNLOAD_ISSUED"
    DOWNLOAD_ACCESSED = "DOWNLOAD_ACCESSED"
    PREVIEW_PAGE_VIEW = "PREVIEW_PAGE_VIEW"
    PDF_DOWNLOAD_EXPORT = "PDF_DOWNLOAD_EXPORT"
    FEEDBACK_REVIEWED = "FEEDBACK_REVIEWED"
    FEEDBACK_EXPORTED = "FEEDBACK_EXPORTED"
    SHADOW_SAMPLED = "SHADOW_SAMPLED"
    JUDGE_EVALUATED = "JUDGE_EVALUATED"
    CUTOVER_APPROVED = "CUTOVER_APPROVED"
    VERSION_ROLLED_BACK = "VERSION_ROLLED_BACK"


class JudgeDeductionDimension(StrEnum):
    """4 rubric scoring dimensions for Wave 3 LLM-as-a-Judge (AI design §7.1)."""

    FAITHFULNESS = "faithfulness"
    COVERAGE = "coverage"
    CONFLICT_HANDLING = "conflict_handling"
    CLARITY = "clarity"


class CoverageStrategy(StrEnum):
    """Comparable evaluation layer coverage strategies (AI design §7.1)."""

    RULE_ONLY = "RULE_ONLY"
    RULE_AND_GOLDEN = "RULE_AND_GOLDEN"
    FULL_THREE_LAYER = "FULL_THREE_LAYER"


class FeedbackTargetKind(StrEnum):
    """Human correction target kind matching `human_corrections` XOR constraint."""

    PROFILE_FIELD = "PROFILE_FIELD"
    TEMPLATE_FIELD = "TEMPLATE_FIELD"


class FeedbackArtifactKind(StrEnum):
    """Offline feedback export artifact kinds (never auto-published)."""

    RULE_DRAFT = "RULE_DRAFT"
    GOLDEN_SAMPLE_DRAFT = "GOLDEN_SAMPLE_DRAFT"
    SFT_LORA_JSONL = "SFT_LORA_JSONL"


class CutoverAction(StrEnum):
    """Quality-gated deployment cutover/rollback actions."""

    PROMOTE = "PROMOTE"
    ROLLBACK = "ROLLBACK"


class RollbackTrigger(StrEnum):
    """Reason source triggering a rollback to a previously approved version."""

    DRIFT = "DRIFT"
    GATE_FAIL = "GATE_FAIL"
    MANUAL_ADMIN = "MANUAL_ADMIN"
