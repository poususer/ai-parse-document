"""Template inspection, semantic /TU alignment, Wave 2 API §4.1 service, and FillPlan projection."""

from apd.templates.registry import LocalTemplateRegistry
from apd.templates.router import create_templates_router
from apd.templates.runner import (
    TemplateImportRunner,
    ensure_field_definition,
    infer_field_scope,
    load_template_schema_from_db,
)
from apd.templates.schemas import (
    ALLOWED_TRANSFORMS,
    PatchTemplateFieldRequest,
    PatchTemplateFieldResponse,
    PublishTemplateRequest,
    PublishTemplateResponse,
    TemplateCorrectionRequest,
    TemplateCorrectionResponse,
    TemplateDetailResponse,
    TemplateFieldItem,
    TemplateImportResponse,
    TemplateListItem,
    is_known_canonical_path,
    validate_template_mapping_payload,
)
from apd.templates.semantics import SemanticMatchResult, match_tu_semantics
from apd.templates.service import TemplateService, TemplateServiceResult
from apd.templates.store import InMemoryObjectStore
from apd.templates.transforms import apply_transform, format_date_iso, format_ein

__all__ = [
    "ALLOWED_TRANSFORMS",
    "InMemoryObjectStore",
    "LocalTemplateRegistry",
    "PatchTemplateFieldRequest",
    "PatchTemplateFieldResponse",
    "PublishTemplateRequest",
    "PublishTemplateResponse",
    "SemanticMatchResult",
    "TemplateCorrectionRequest",
    "TemplateCorrectionResponse",
    "TemplateDetailResponse",
    "TemplateFieldItem",
    "TemplateImportResponse",
    "TemplateImportRunner",
    "TemplateListItem",
    "TemplateService",
    "TemplateServiceResult",
    "apply_transform",
    "create_templates_router",
    "ensure_field_definition",
    "format_date_iso",
    "format_ein",
    "infer_field_scope",
    "is_known_canonical_path",
    "load_template_schema_from_db",
    "match_tu_semantics",
    "validate_template_mapping_payload",
]
