"""Zero-egress parser proxy service enforcing DB sensitivity re-checks, preflight & circuit."""

from __future__ import annotations

import contextlib
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    ObjectStore,
    ParseIR,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
)
from apd.parser_proxy.config import ParserProxySettings
from apd.parser_proxy.vendors import ExternalParserVendor
from apd.parsing.adapter import _preflight_allows_external, _sanitize_external_ir
from apd.parsing.redaction import CredentialCleaner, detect_credentials
from apd.storage import (
    AuditLogRepository,
    RedisCoordinationStore,
    bytes32_to_hex,
    session_scope,
)
from apd.storage.models import DocumentModel, ObjectModel, ParseJobModel, UploadBatchModel


class _LocalCircuitBreaker:
    """In-memory fallback circuit breaker when Redis is not injected."""

    def __init__(
        self,
        *,
        threshold: int = 5,
        window_seconds: int = 60,
        open_seconds: int = 60,
    ) -> None:
        self._threshold = threshold
        self._window = window_seconds
        self._open_seconds = open_seconds
        self._lock = threading.Lock()
        self._failures: deque[float] = deque()
        self._open_until: float = 0.0

    def is_open(self) -> bool:
        with self._lock:
            now = time.monotonic()
            return now < self._open_until

    def record_failure(self) -> None:
        with self._lock:
            now = time.monotonic()
            cutoff = now - self._window
            while self._failures and self._failures[0] < cutoff:
                self._failures.popleft()
            self._failures.append(now)
            if len(self._failures) >= self._threshold:
                self._open_until = now + self._open_seconds

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._open_until = 0.0


def _try_parse_uuid(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


class ParserProxyService:
    """Enforces zero-egress for SENSITIVE inputs, DB provenance verification, and cleaning."""

    PROVIDER_NAME = "external_parser"

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] | None,
        object_store: ObjectStore,
        vendor: ExternalParserVendor,
        settings: ParserProxySettings | None = None,
        redis_store: RedisCoordinationStore | None = None,
        cleaner: CredentialCleaner | None = None,
        audit_repo: AuditLogRepository | None = None,
        require_db_verification: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._object_store = object_store
        self._vendor = vendor
        self._settings = settings or ParserProxySettings()
        self._redis_store = redis_store
        self._cleaner = cleaner or CredentialCleaner()
        self._audit_repo = audit_repo or AuditLogRepository()
        self._require_db_verification = require_db_verification
        self._inflight_semaphore = threading.BoundedSemaphore(self._settings.max_inflight)
        self._local_circuit = _LocalCircuitBreaker(
            threshold=self._settings.circuit_failure_threshold,
            window_seconds=self._settings.circuit_window_seconds,
            open_seconds=self._settings.circuit_open_seconds,
        )

    def _audit(
        self,
        *,
        request_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        action: str,
        resource_type: str,
        resource_id: uuid.UUID | None,
        company_id: uuid.UUID | None,
        sensitivity_level: str | None,
        decision: str,
        reason_code: str | None,
        context: dict[str, Any] | None = None,
    ) -> None:
        if self._session_factory is None:
            return
        try:
            with session_scope(self._session_factory) as session:
                self._audit_repo.append(
                    session,
                    request_id=request_id,
                    actor_id=actor_id,
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    company_id=company_id,
                    sensitivity_level=sensitivity_level,
                    decision=decision,
                    reason_code=reason_code,
                    context=context or {},
                )
        except Exception:
            # Never fail a denial path if audit fails, though DB unreachability blocks egress.
            pass

    def _is_circuit_open(self) -> bool:
        if self._redis_store is not None:
            with contextlib.suppress(Exception):
                return self._redis_store.is_circuit_open(self.PROVIDER_NAME)
        return self._local_circuit.is_open()

    def _record_upstream_failure(self) -> None:
        if self._redis_store is not None:
            with contextlib.suppress(Exception):
                self._redis_store.record_circuit_failure(
                    self.PROVIDER_NAME,
                    threshold=self._settings.circuit_failure_threshold,
                    window_seconds=self._settings.circuit_window_seconds,
                    open_seconds=self._settings.circuit_open_seconds,
                )
        self._local_circuit.record_failure()

    def _reset_circuit(self) -> None:
        if self._redis_store is not None:
            with contextlib.suppress(Exception):
                self._redis_store.reset_circuit(self.PROVIDER_NAME)
        self._local_circuit.reset()

    def _verify_db_provenance(
        self,
        request: ParseRequest,
        *,
        req_uuid: uuid.UUID,
        actor_uuid: uuid.UUID | None,
    ) -> tuple[uuid.UUID | None, uuid.UUID | None]:
        """Re-read DB batch, document, object, and optional parse_job to enforce zero egress."""
        if self._session_factory is None:
            if self._require_db_verification:
                raise ApdContractError(
                    ErrorCode.SYS_UNAVAILABLE,
                    "Database unavailable; external parser egress halted",
                )
            return _try_parse_uuid(request.source_ref.company_id), _try_parse_uuid(request.doc_id)

        doc_uuid = _try_parse_uuid(request.doc_id)
        obj_uuid = _try_parse_uuid(request.source_ref.object_id)
        if doc_uuid is None or obj_uuid is None:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Missing or invalid document/object provenance IDs for external egress",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )

        try:
            with session_scope(self._session_factory) as session:
                doc = session.get(DocumentModel, doc_uuid)
                obj = session.get(ObjectModel, obj_uuid)
                if doc is None or obj is None or doc.object_id != obj.id:
                    self._audit_repo.append(
                        session,
                        request_id=req_uuid,
                        actor_id=actor_uuid,
                        action=AuditAction.POLICY_EGRESS_DENIED.value,
                        resource_type="DOCUMENT",
                        resource_id=doc_uuid,
                        decision="DENIED",
                        reason_code=ErrorCode.POLICY_EGRESS_DENIED.value,
                        context={"doc_id": request.doc_id, "reason": "PROVENANCE_NOT_FOUND"},
                    )
                    raise ApdContractError(
                        ErrorCode.POLICY_EGRESS_DENIED,
                        "Document or object provenance missing; external egress denied",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.DOCUMENT,
                                ref_id=request.doc_id,
                                code=ErrorCode.POLICY_EGRESS_DENIED,
                                retryable=False,
                            )
                        ],
                    )

                batch = session.get(UploadBatchModel, doc.batch_id)
                if batch is None:
                    raise ApdContractError(
                        ErrorCode.POLICY_EGRESS_DENIED,
                        "Upload batch provenance missing; external egress denied",
                    )

                # Hard block if DB marks either batch or object SENSITIVE (no downgrade).
                if (
                    batch.sensitivity_level != SensitivityLevel.NON_SENSITIVE.value
                    or obj.sensitivity_level != SensitivityLevel.NON_SENSITIVE.value
                ):
                    self._audit_repo.append(
                        session,
                        request_id=req_uuid,
                        actor_id=actor_uuid,
                        action=AuditAction.ROUTE_DENIED.value,
                        resource_type="DOCUMENT",
                        resource_id=doc.id,
                        company_id=batch.company_id,
                        sensitivity_level=SensitivityLevel.SENSITIVE.value,
                        decision="DENIED",
                        reason_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                        context={"doc_id": request.doc_id, "route": request.route.value},
                    )
                    raise ApdContractError(
                        ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                        "SENSITIVE document is strictly forbidden from external parser egress",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.DOCUMENT,
                                ref_id=request.doc_id,
                                code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                                retryable=False,
                            )
                        ],
                    )

                db_doc_sha = bytes32_to_hex(doc.sha256)
                db_obj_sha = bytes32_to_hex(obj.sha256)
                if (
                    db_doc_sha != request.source_ref.sha256
                    or db_obj_sha != request.source_ref.sha256
                    or obj.version_id != request.source_ref.version_id
                ):
                    self._audit_repo.append(
                        session,
                        request_id=req_uuid,
                        actor_id=actor_uuid,
                        action=AuditAction.POLICY_EGRESS_DENIED.value,
                        resource_type="DOCUMENT",
                        resource_id=doc.id,
                        company_id=batch.company_id,
                        sensitivity_level=batch.sensitivity_level,
                        decision="DENIED",
                        reason_code=ErrorCode.POLICY_EGRESS_DENIED.value,
                        context={"doc_id": request.doc_id, "reason": "HASH_OR_VERSION_MISMATCH"},
                    )
                    raise ApdContractError(
                        ErrorCode.POLICY_EGRESS_DENIED,
                        "Object hash or version mismatch; external egress denied",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.DOCUMENT,
                                ref_id=request.doc_id,
                                code=ErrorCode.POLICY_EGRESS_DENIED,
                                retryable=False,
                            )
                        ],
                    )

                if request.task_id is not None:
                    task_uuid = _try_parse_uuid(request.task_id)
                    if task_uuid is None:
                        raise ApdContractError(
                            ErrorCode.POLICY_EGRESS_DENIED,
                            "Invalid task_id binding for external parser egress",
                        )
                    job = session.execute(
                        sa.select(ParseJobModel).where(ParseJobModel.task_id == task_uuid)
                    ).scalar_one_or_none()
                    if (
                        job is None
                        or job.doc_id != doc.id
                        or job.route != ParseRoute.EXTERNAL.value
                    ):
                        raise ApdContractError(
                            ErrorCode.POLICY_EGRESS_DENIED,
                            "Task binding mismatch for external parser egress",
                        )

                return batch.company_id, doc.id
        except ApdContractError:
            raise
        except Exception as exc:
            raise ApdContractError(
                ErrorCode.SYS_UNAVAILABLE,
                f"Database verification unavailable: {type(exc).__name__}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.SYS_UNAVAILABLE,
                        retryable=True,
                    )
                ],
            ) from exc

    def parse(
        self,
        request: ParseRequest,
        *,
        actor_id: str | None = None,
        request_id: str | None = None,
    ) -> ParseIR:
        """Validate sensitivity/provenance, preflight credentials, invoke vendor, and clean IR."""
        req_uuid = _try_parse_uuid(request_id) or uuid.uuid4()
        actor_uuid = _try_parse_uuid(actor_id)

        if request.route != ParseRoute.EXTERNAL:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "ParserProxyService only handles ParseRoute.EXTERNAL",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.REQ_INVALID,
                        retryable=False,
                    )
                ],
            )

        if request.source_ref.sensitivity_level != SensitivityLevel.NON_SENSITIVE:
            self._audit(
                request_id=req_uuid,
                actor_id=actor_uuid,
                action=AuditAction.ROUTE_DENIED.value,
                resource_type="DOCUMENT",
                resource_id=_try_parse_uuid(request.doc_id),
                company_id=_try_parse_uuid(request.source_ref.company_id),
                sensitivity_level=request.source_ref.sensitivity_level.value,
                decision="DENIED",
                reason_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                context={"doc_id": request.doc_id, "route": request.route.value},
            )
            raise ApdContractError(
                ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                "SENSITIVE input is forbidden from external parsing proxy",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                        retryable=False,
                    )
                ],
            )

        company_uuid, doc_uuid = self._verify_db_provenance(
            request,
            req_uuid=req_uuid,
            actor_uuid=actor_uuid,
        )

        if request.deadline is not None:
            now = datetime.now(UTC) if request.deadline.tzinfo is not None else datetime.now()
            if now > request.deadline:
                raise ApdContractError(
                    ErrorCode.UPSTREAM_TIMEOUT,
                    "External parse deadline already expired",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=request.doc_id,
                            code=ErrorCode.UPSTREAM_TIMEOUT,
                            retryable=True,
                        )
                    ],
                )

        if self._is_circuit_open():
            raise ApdContractError(
                ErrorCode.UPSTREAM_CIRCUIT_OPEN,
                "External parser circuit breaker is open",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id=self.PROVIDER_NAME,
                        code=ErrorCode.UPSTREAM_CIRCUIT_OPEN,
                        retryable=True,
                    )
                ],
            )

        raw_bytes = self._object_store.open_version(request.source_ref)

        preflight_ok = _preflight_allows_external(raw_bytes, request.source_ref.media_type)
        if (
            not preflight_ok
            and self._settings.allow_opaque_image_egress
            and request.source_ref.media_type in {"image/png", "image/jpeg", "image/jpg"}
        ):
            preflight_ok = True

        if not preflight_ok:
            self._audit(
                request_id=req_uuid,
                actor_id=actor_uuid,
                action=AuditAction.POLICY_EGRESS_DENIED.value,
                resource_type="DOCUMENT",
                resource_id=doc_uuid,
                company_id=company_uuid,
                sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
                decision="DENIED",
                reason_code=ErrorCode.POLICY_EGRESS_DENIED.value,
                context={"doc_id": request.doc_id, "reason": "PREFLIGHT_CREDENTIAL_OR_OPAQUE"},
            )
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "External parsing blocked by local credential preflight check",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )

        acquired = self._inflight_semaphore.acquire(timeout=0.5)
        if not acquired:
            raise ApdContractError(
                ErrorCode.SYS_OVERLOADED,
                "External parser proxy concurrency limit reached",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id=self.PROVIDER_NAME,
                        code=ErrorCode.SYS_OVERLOADED,
                        retryable=True,
                        retry_after_seconds=1,
                    )
                ],
            )

        try:
            try:
                ext_ir = self._vendor.parse_document(raw_bytes, request)
            except ApdContractError as exc:
                if exc.code in {
                    ErrorCode.UPSTREAM_RATE_LIMITED,
                    ErrorCode.UPSTREAM_TIMEOUT,
                    ErrorCode.UPSTREAM_INVALID_RESPONSE,
                }:
                    self._record_upstream_failure()
                raise
            self._reset_circuit()
        finally:
            self._inflight_semaphore.release()

        if ext_ir.doc_id != request.doc_id or ext_ir.sha256 != request.source_ref.sha256:
            raise ApdContractError(
                ErrorCode.UPSTREAM_INVALID_RESPONSE,
                "External parser returned mismatched doc_id or sha256",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id=self.PROVIDER_NAME,
                        code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
                        retryable=False,
                    )
                ],
            )

        cleaned_ir = _sanitize_external_ir(ext_ir, self._cleaner)
        if detect_credentials(cleaned_ir.model_dump_json()) > 0:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Residual credentials detected after external IR sanitization",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )

        for evt in cleaned_ir.redaction_events:
            self._audit(
                request_id=req_uuid,
                actor_id=actor_uuid,
                action=evt.action.value,
                resource_type="DOCUMENT",
                resource_id=doc_uuid,
                company_id=company_uuid,
                sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
                decision="REDACTED",
                reason_code=evt.rule_version,
                context={
                    "doc_id": evt.doc_id,
                    "redaction_count": evt.redaction_count,
                    "page": evt.page,
                    "target": evt.target,
                },
            )

        self._audit(
            request_id=req_uuid,
            actor_id=actor_uuid,
            action="EXTERNAL_PARSE_EXECUTED",
            resource_type="DOCUMENT",
            resource_id=doc_uuid,
            company_id=company_uuid,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
            decision="ALLOWED",
            reason_code=None,
            context={
                "doc_id": request.doc_id,
                "parser_version": cleaned_ir.parser_version,
                "page_count": cleaned_ir.page_count,
                "duration_ms": cleaned_ir.duration_ms,
                "cost": str(cleaned_ir.cost),
            },
        )
        return cleaned_ir
