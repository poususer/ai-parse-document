"""PDF form filling and independent appearance/pixel verification."""

from apd.pdf.engine import LocalPdfEngine, derive_fill_task_status
from apd.pdf.preview import (
    DEFAULT_PREVIEW_DPI,
    MAX_PREVIEW_DPI,
    MIN_PREVIEW_DPI,
    SUPPORTED_PREVIEW_FORMATS,
    PreviewInspectionResult,
    PreviewPageMeta,
    PreviewRenderMode,
    RenderedPreviewPage,
    burn_preview_watermark,
    inspect_preview_metadata,
    render_preview_page,
    validate_preview_params,
)

__all__ = [
    "DEFAULT_PREVIEW_DPI",
    "MAX_PREVIEW_DPI",
    "MIN_PREVIEW_DPI",
    "SUPPORTED_PREVIEW_FORMATS",
    "LocalPdfEngine",
    "PreviewInspectionResult",
    "PreviewPageMeta",
    "PreviewRenderMode",
    "RenderedPreviewPage",
    "burn_preview_watermark",
    "derive_fill_task_status",
    "inspect_preview_metadata",
    "render_preview_page",
    "validate_preview_params",
]
