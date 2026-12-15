"""ParserAdapter implementation, in-memory ObjectStore, and package expander stub."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from apd.contracts import (
    VISUAL_EVIDENCE_CATEGORIES,
    ApdContractError,
    AuditAction,
    ChildRef,
    CredentialRedactionEvent,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    ExpandLimits,
    IRFailedPage,
    IRPage,
    IRTable,
    ObjectStore,
    ParseIR,
    ParserAdapter,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
    SourceRef,
)
from apd.parsing.common import ImagePreClassifier, OcrBackend, build_table_html
from apd.parsing.image_parser import SpecializedDecoder, parse_image_bytes
from apd.parsing.office_parser import parse_docx_bytes, parse_xlsx_bytes
from apd.parsing.pdf_parser import parse_pdf_bytes
from apd.parsing.redaction import (
    CredentialCleaner,
    CredentialIsolationError,
    detect_credentials,
)
from apd.parsing.txt_parser import ParsedDocumentBody, parse_txt_bytes

AuditHook = Callable[[dict[str, Any]], None]


class InMemoryObjectStore:
    """In-memory ObjectStore implementation verifying SHA-256 digests and sizes."""

    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], tuple[SourceRef, bytes]] = {}

    def put_verified(
        self,
        ref: SourceRef,
        data: bytes,
        *,
        expected_sha256: str | None = None,
    ) -> SourceRef:
        """Store object bytes after verifying length and SHA-256 digest."""
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != ref.sha256:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Object SHA-256 does not match SourceRef",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )
        if expected_sha256 is not None and actual_sha != expected_sha256.strip().lower():
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Object SHA-256 does not match expected digest",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )
        if ref.size_bytes is not None and len(data) != ref.size_bytes:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Object byte length does not match SourceRef.size_bytes",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )
        self._objects[(ref.object_id, ref.version_id)] = (ref, data)
        return ref

    def open_version(self, ref: SourceRef) -> bytes:
        """Read verified bytes for a pinned SourceRef version."""
        entry = self._objects.get((ref.object_id, ref.version_id))
        if entry is None:
            raise ApdContractError(
                ErrorCode.RESOURCE_NOT_FOUND,
                "Source object version not found",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.RESOURCE_NOT_FOUND,
                        retryable=False,
                    )
                ],
            )
        _, data = entry
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != ref.sha256:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Stored object failed SHA-256 integrity verification",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )
        return data

    def delete_unreferenced(self, candidates: list[SourceRef]) -> dict[str, Any]:
        """Remove candidate object versions and return summary."""
        deleted = 0
        for ref in candidates:
            if self._objects.pop((ref.object_id, ref.version_id), None) is not None:
                deleted += 1
        return {"deleted_count": deleted, "requested_count": len(candidates)}


class UnsupportedPackageExpander:
    """Wave 1 PackageExpander placeholder rejecting archive/email containers."""

    def expand(
        self,
        source_ref: SourceRef,
        kind: str,
        limits: ExpandLimits,
    ) -> list[ChildRef]:
        """Reject archive/email container expansion with UPLOAD_FORMAT in Wave 1."""
        raise ApdContractError(
            ErrorCode.UPLOAD_FORMAT,
            f"Container expansion for {kind!r} is not supported in Wave 1",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=source_ref.doc_id or source_ref.object_id,
                    code=ErrorCode.UPLOAD_FORMAT,
                    retryable=False,
                )
            ],
        )


def _is_deadline_expired(deadline: datetime | None) -> bool:
    if deadline is None:
        return False
    now = datetime.now(UTC) if deadline.tzinfo is not None else datetime.now()
    return now > deadline


def _preflight_allows_external(raw_bytes: bytes, media_type: str) -> bool:
    """Return True only when raw bytes can be verified free of credentials locally."""
    if media_type == "text/plain":
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            return False
        return detect_credentials(text) == 0
    if media_type == "application/pdf":
        import pymupdf

        open_pdf: Any = pymupdf.open
        doc: Any = None
        try:
            doc = open_pdf(stream=raw_bytes, filetype="pdf")
            for page_idx in range(int(doc.page_count)):
                page_obj: Any = doc.load_page(page_idx)
                if detect_credentials(str(page_obj.get_text("text"))) > 0:
                    return False
            return True
        except Exception:
            return False
        finally:
            if doc is not None:
                doc.close()
    if media_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        import io

        import docx

        try:
            doc_obj = docx.Document(io.BytesIO(raw_bytes))
            for para in doc_obj.paragraphs:
                if detect_credentials(para.text) > 0:
                    return False
            for tbl in doc_obj.tables:
                for row in tbl.rows:
                    for cell in row.cells:
                        if detect_credentials(cell.text) > 0:
                            return False
            return True
        except Exception:
            return False
    if media_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
        import io

        import openpyxl  # type: ignore[import-untyped]

        wb: Any = None
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=False, read_only=True)
            for name in wb.sheetnames:
                ws = wb[name]
                for row in ws.iter_rows(values_only=True):
                    for cell_val in row:
                        if cell_val is not None and detect_credentials(str(cell_val)) > 0:
                            return False
            return True
        except Exception:
            return False
        finally:
            if wb is not None:
                wb.close()
    # Images or opaque binaries cannot exclude embedded credentials without OCR.
    return False


def _sanitize_external_ir(ir: ParseIR, cleaner: CredentialCleaner) -> ParseIR:
    """Apply mandatory local regex cleaning to any IR returned by an external adapter."""
    redaction_events = list(ir.redaction_events)
    cleaned_pages: list[IRPage] = []
    failed_pages = list(ir.failed_pages)
    visual_pages: set[int] = set()
    for cls_item in ir.classifications:
        if cls_item.category in VISUAL_EVIDENCE_CATEGORIES:
            visual_pages.update(cls_item.pages)

    for page_obj in ir.pages:
        if page_obj.page in visual_pages:
            cleaned_pages.append(page_obj)
            continue
        try:
            text_hits = 0
            new_elements = []
            for elem in page_obj.elements:
                res = cleaner.clean_text(elem.text)
                text_hits += res.redaction_count
                new_elements.append(elem.model_copy(update={"text": res.cleaned_text}))

            table_hits = 0
            new_tables: list[IRTable] = []
            for tbl in page_obj.tables:
                new_cells = []
                for cell in tbl.cells:
                    res = cleaner.clean_text(cell.text)
                    table_hits += res.redaction_count
                    new_cells.append(cell.model_copy(update={"text": res.cleaned_text}))
                new_tables.append(
                    tbl.model_copy(
                        update={"cells": new_cells, "html": build_table_html(new_cells)}
                    )
                )

            md_res = cleaner.clean_text(page_obj.markdown)
            if text_hits > 0 or (md_res.redaction_count > 0 and text_hits == 0):
                redaction_events.append(
                    cleaner.build_event(
                        doc_id=ir.doc_id,
                        redaction_count=max(text_hits, md_res.redaction_count),
                        page=page_obj.page,
                        target="TEXT",
                    )
                )
            if table_hits > 0:
                redaction_events.append(
                    cleaner.build_event(
                        doc_id=ir.doc_id,
                        redaction_count=table_hits,
                        page=page_obj.page,
                        target="TABLE",
                    )
                )
            cleaned_pages.append(
                page_obj.model_copy(
                    update={
                        "markdown": md_res.cleaned_text,
                        "elements": new_elements,
                        "tables": new_tables,
                    }
                )
            )
        except CredentialIsolationError:
            failed_pages.append(
                IRFailedPage(
                    page=page_obj.page,
                    error_code=ErrorCode.PARSE_PAGE_FAILED,
                )
            )
            continue

    return ParseIR(
        schema_version="ir.v1",
        doc_id=ir.doc_id,
        sha256=ir.sha256,
        media_type=ir.media_type,
        page_count=ir.page_count,
        language=ir.language,
        parser_version=ir.parser_version,
        route=ir.route,
        pages=cleaned_pages,
        failed_pages=failed_pages,
        classifications=ir.classifications,
        redaction_events=redaction_events,
        duration_ms=ir.duration_ms,
        peak_rss_bytes=ir.peak_rss_bytes,
        cost=ir.cost,
        currency=ir.currency,
    )


class LocalParserAdapter:
    """Wave 1 ParserAdapter implementing local native parsing, routing, and redaction."""

    def __init__(
        self,
        object_store: ObjectStore,
        *,
        ocr_backend: OcrBackend | None = None,
        image_pre_classifier: ImagePreClassifier | None = None,
        specialized_decoder: SpecializedDecoder | None = None,
        external_adapter: ParserAdapter | None = None,
        cleaner: CredentialCleaner | None = None,
        audit_hook: AuditHook | None = None,
        allow_external_fallback: bool = True,
    ) -> None:
        self._object_store = object_store
        self._ocr_backend = ocr_backend
        self._image_pre_classifier = image_pre_classifier
        self._specialized_decoder = specialized_decoder
        self._external_adapter = external_adapter
        self._cleaner = cleaner or CredentialCleaner()
        self._audit_hook = audit_hook
        self._allow_external_fallback = allow_external_fallback

    def _emit_audit(self, payload: dict[str, Any]) -> None:
        if self._audit_hook is not None:
            self._audit_hook(payload)

    def _emit_redaction_audits(
        self,
        events: list[CredentialRedactionEvent],
        sensitivity_level: SensitivityLevel,
    ) -> None:
        for evt in events:
            self._emit_audit(
                {
                    "action": evt.action.value,
                    "doc_id": evt.doc_id,
                    "rule_version": evt.rule_version,
                    "redaction_count": evt.redaction_count,
                    "page": evt.page,
                    "target": evt.target,
                    "sensitivity_level": sensitivity_level.value,
                }
            )

    def parse(self, request: ParseRequest) -> ParseIR:
        """Parse a document into cleaned ir.v1 while enforcing sensitivity routing."""
        t0 = time.perf_counter()

        if request.source_ref.doc_id is not None and request.source_ref.doc_id != request.doc_id:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "ParseRequest.doc_id does not match SourceRef.doc_id",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.REQ_INVALID,
                        retryable=False,
                    )
                ],
            )

        # Hard block: SENSITIVE documents must NEVER use EXTERNAL parse route.
        if (
            request.source_ref.sensitivity_level == SensitivityLevel.SENSITIVE
            and request.route == ParseRoute.EXTERNAL
        ):
            self._emit_audit(
                {
                    "action": AuditAction.ROUTE_DENIED.value,
                    "doc_id": request.doc_id,
                    "task_id": request.task_id,
                    "sensitivity_level": request.source_ref.sensitivity_level.value,
                    "requested_route": request.route.value,
                    "decision": "DENIED",
                    "reason_code": ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                }
            )
            raise ApdContractError(
                ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                "SENSITIVE input is forbidden from external parsing route",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                        retryable=False,
                    )
                ],
            )

        if _is_deadline_expired(request.deadline):
            raise ApdContractError(
                ErrorCode.UPSTREAM_TIMEOUT,
                "ParseRequest deadline already expired",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.UPSTREAM_TIMEOUT,
                        retryable=True,
                    )
                ],
            )

        raw_bytes = self._object_store.open_version(request.source_ref)
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != request.source_ref.sha256:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Loaded document bytes failed SHA-256 verification",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )

        media_type = request.source_ref.media_type

        if (
            request.route == ParseRoute.EXTERNAL
            and request.source_ref.sensitivity_level == SensitivityLevel.NON_SENSITIVE
            and self._external_adapter is not None
            and _preflight_allows_external(raw_bytes, media_type)
        ):
            try:
                ext_ir = self._external_adapter.parse(request)
                cleaned_ir = _sanitize_external_ir(ext_ir, self._cleaner)
                self._emit_redaction_audits(
                    cleaned_ir.redaction_events, request.source_ref.sensitivity_level
                )
                return cleaned_ir
            except ApdContractError as exc:
                if exc.code == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE:
                    raise
                if not self._allow_external_fallback:
                    raise
                # Business track: fall back to local deterministic parsing on upstream failure.
                self._emit_audit(
                    {
                        "action": "EXTERNAL_FALLBACK_TO_LOCAL",
                        "doc_id": request.doc_id,
                        "task_id": request.task_id,
                        "reason_code": exc.code.value,
                        "parser_version": request.parser_version,
                    }
                )

        body: ParsedDocumentBody
        if media_type == "text/plain":
            body = parse_txt_bytes(raw_bytes, request, cleaner=self._cleaner)
        elif media_type == "application/pdf":
            body = parse_pdf_bytes(
                raw_bytes,
                request,
                cleaner=self._cleaner,
                ocr_backend=self._ocr_backend,
                image_pre_classifier=self._image_pre_classifier,
                specialized_decoder=self._specialized_decoder,
            )
        elif media_type in {"image/png", "image/jpeg", "image/jpg"}:
            body = parse_image_bytes(
                raw_bytes,
                request,
                cleaner=self._cleaner,
                ocr_backend=self._ocr_backend,
                image_pre_classifier=self._image_pre_classifier,
                specialized_decoder=self._specialized_decoder,
            )
        elif (
            media_type
            == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ):
            body = parse_docx_bytes(raw_bytes, request, cleaner=self._cleaner)
        elif (
            media_type
            == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ):
            body = parse_xlsx_bytes(raw_bytes, request, cleaner=self._cleaner)
        else:
            raise ApdContractError(
                ErrorCode.UPLOAD_FORMAT,
                f"Unsupported media_type for parser: {media_type!r}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.UPLOAD_FORMAT,
                        retryable=False,
                    )
                ],
            )

        self._emit_redaction_audits(
            body.redaction_events, request.source_ref.sensitivity_level
        )

        total_duration_ms = max(0, int((time.perf_counter() - t0) * 1000))
        return ParseIR(
            schema_version="ir.v1",
            doc_id=request.doc_id,
            sha256=request.source_ref.sha256,
            media_type=media_type,
            page_count=body.page_count,
            language=body.language,
            parser_version=request.parser_version,
            route=ParseRoute.LOCAL,
            pages=body.pages,
            failed_pages=body.failed_pages,
            classifications=body.classifications,
            redaction_events=body.redaction_events,
            duration_ms=total_duration_ms,
            peak_rss_bytes=None,
            cost=Decimal("0.000000"),
            currency="USD",
        )
