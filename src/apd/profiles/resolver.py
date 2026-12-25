"""Auto entity resolution (EIN exact > normalized legal_name + state -> YELLOW)."""

from __future__ import annotations

import hashlib
import threading
import uuid
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    AlertLevel,
    ApdContractError,
    AuditAction,
    BaseProfile,
    CompanyResolution,
    CompanyResolveAction,
    ErrorCode,
    ResolutionMethod,
    TaskKind,
    TaskStatus,
)
from apd.policy import AccessContext, ActorPrincipal, Permission, require_authorized
from apd.profiles.normalizer import normalize_ein, normalize_legal_name_for_match, normalize_state
from apd.storage.crypto import hmac_digest
from apd.storage.db import session_scope
from apd.storage.models import (
    CompanyModel,
    CompanyProfileVersionModel,
    FillTaskModel,
    TaskModel,
    UploadBatchModel,
)
from apd.storage.repositories import AuditLogRepository


@dataclass(frozen=True)
class CompanyRecord:
    """Stored company identity metadata used for entity resolution."""

    company_id: str
    legal_name: str
    ein: str | None = None
    registration_state: str | None = None
    active_profile_version_id: str | None = None
    latest_version_no: int = 0


@runtime_checkable
class CompanyDirectory(Protocol):
    """Repository port for looking up and creating company entities."""

    def get_by_id(self, company_id: str) -> CompanyRecord | None:
        """Fetch an existing company record by opaque ID."""
        ...

    def find_by_ein(self, normalized_ein: str) -> list[CompanyRecord]:
        """Exact lookup by validated 9-digit EIN (NN-NNNNNNN)."""
        ...

    def find_by_name_state(
        self, normalized_legal_name: str, registration_state: str
    ) -> list[CompanyRecord]:
        """Exact lookup by NFKC-casefolded legal name (with suffix) and 2-letter state."""
        ...

    def create_company(
        self,
        *,
        legal_name: str,
        ein: str | None,
        registration_state: str | None,
    ) -> CompanyRecord:
        """Create and register a new company record."""
        ...


class InMemoryCompanyDirectory:
    """Thread-safe in-memory CompanyDirectory with concurrent creation deduplication."""

    def __init__(self, initial: list[CompanyRecord] | None = None) -> None:
        self._by_id: dict[str, CompanyRecord] = {}
        self._counter = 0
        self._lock = threading.Lock()
        if initial:
            for rec in initial:
                self.add_record(rec)

    def add_record(self, rec: CompanyRecord) -> None:
        """Register or update a company record in memory."""
        norm_ein = normalize_ein(rec.ein).normalized_value if rec.ein else None
        norm_state = (
            normalize_state(rec.registration_state).normalized_value
            if rec.registration_state
            else None
        )
        canonical = CompanyRecord(
            company_id=rec.company_id,
            legal_name=rec.legal_name,
            ein=norm_ein,
            registration_state=norm_state,
            active_profile_version_id=rec.active_profile_version_id,
            latest_version_no=rec.latest_version_no,
        )
        with self._lock:
            self._by_id[canonical.company_id] = canonical

    def get_by_id(self, company_id: str) -> CompanyRecord | None:
        with self._lock:
            return self._by_id.get(company_id)

    def find_by_ein(self, normalized_ein: str) -> list[CompanyRecord]:
        target = normalize_ein(normalized_ein).normalized_value
        if not target:
            return []
        with self._lock:
            return [rec for rec in self._by_id.values() if rec.ein == target]

    def find_by_name_state(
        self, normalized_legal_name: str, registration_state: str
    ) -> list[CompanyRecord]:
        target_name = normalize_legal_name_for_match(normalized_legal_name)
        target_state = normalize_state(registration_state).normalized_value
        if not target_name or not target_state:
            return []
        with self._lock:
            return [
                rec
                for rec in self._by_id.values()
                if normalize_legal_name_for_match(rec.legal_name) == target_name
                and rec.registration_state == target_state
            ]

    def create_company(
        self,
        *,
        legal_name: str,
        ein: str | None,
        registration_state: str | None,
    ) -> CompanyRecord:
        norm_ein = normalize_ein(ein).normalized_value if ein else None
        norm_state = (
            normalize_state(registration_state).normalized_value if registration_state else None
        )
        norm_name = normalize_legal_name_for_match(legal_name)
        with self._lock:
            # Concurrent deduplication: re-use matching record created by racing caller
            if norm_ein:
                for rec in self._by_id.values():
                    if rec.ein == norm_ein:
                        return rec
            elif norm_name and norm_state:
                for rec in self._by_id.values():
                    if (
                        rec.ein is None
                        and rec.registration_state == norm_state
                        and normalize_legal_name_for_match(rec.legal_name) == norm_name
                    ):
                        return rec

            self._counter += 1
            seed = f"{norm_name}|{norm_ein or ''}|{norm_state or ''}"
            digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
            company_id = f"comp-{digest}"
            while company_id in self._by_id:
                self._counter += 1
                company_id = f"comp-{digest}-{self._counter}"
            rec = CompanyRecord(
                company_id=company_id,
                legal_name=legal_name,
                ein=norm_ein,
                registration_state=norm_state,
                latest_version_no=0,
            )
            self._by_id[company_id] = rec
            return rec


class PostgresCompanyDirectory:
    """PostgreSQL `companies` repository with keyed HMAC digests and unique-race dedup."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        hmac_key: bytes | str,
    ) -> None:
        self._session_factory = session_factory
        self._hmac_key = hmac_key

    def _ein_digest(self, ein: str) -> bytes | None:
        norm = normalize_ein(ein).normalized_value
        return hmac_digest(self._hmac_key, norm) if norm else None

    def _name_state_digest(self, legal_name: str, state: str | None) -> bytes | None:
        norm_name = normalize_legal_name_for_match(legal_name)
        norm_state = normalize_state(state).normalized_value if state else None
        if not norm_name or not norm_state:
            return None
        return hmac_digest(self._hmac_key, f"{norm_name}|{norm_state}")

    @staticmethod
    def _to_record(
        row: CompanyModel,
        *,
        ein: str | None = None,
        state: str | None = None,
        latest_version_no: int = 0,
    ) -> CompanyRecord:
        return CompanyRecord(
            company_id=str(row.id),
            legal_name=row.display_name,
            ein=ein,
            registration_state=state,
            active_profile_version_id=(
                str(row.active_profile_version_id) if row.active_profile_version_id else None
            ),
            latest_version_no=latest_version_no,
        )

    def get_by_id(self, company_id: str) -> CompanyRecord | None:
        try:
            comp_uuid = uuid.UUID(company_id)
        except ValueError:
            return None
        with session_scope(self._session_factory) as session:
            row = session.execute(
                sa.select(CompanyModel).where(CompanyModel.id == comp_uuid)
            ).scalar_one_or_none()
            if row is None:
                return None
            max_ver = session.execute(
                sa.select(
                    sa.func.coalesce(sa.func.max(CompanyProfileVersionModel.version_no), 0)
                ).where(CompanyProfileVersionModel.company_id == row.id)
            ).scalar_one()
            return self._to_record(row, latest_version_no=int(max_ver))

    def find_by_ein(self, normalized_ein: str) -> list[CompanyRecord]:
        digest = self._ein_digest(normalized_ein)
        if digest is None:
            return []
        norm = normalize_ein(normalized_ein).normalized_value
        with session_scope(self._session_factory) as session:
            rows = (
                session.execute(sa.select(CompanyModel).where(CompanyModel.ein_digest == digest))
                .scalars()
                .all()
            )
            return [self._to_record(r, ein=norm) for r in rows]

    def find_by_name_state(
        self, normalized_legal_name: str, registration_state: str
    ) -> list[CompanyRecord]:
        digest = self._name_state_digest(normalized_legal_name, registration_state)
        if digest is None:
            return []
        norm_state = normalize_state(registration_state).normalized_value
        with session_scope(self._session_factory) as session:
            rows = (
                session.execute(
                    sa.select(CompanyModel).where(CompanyModel.name_state_digest == digest)
                )
                .scalars()
                .all()
            )
            return [self._to_record(r, state=norm_state) for r in rows]

    def create_company(
        self,
        *,
        legal_name: str,
        ein: str | None,
        registration_state: str | None,
    ) -> CompanyRecord:
        norm_ein = normalize_ein(ein).normalized_value if ein else None
        norm_state = (
            normalize_state(registration_state).normalized_value if registration_state else None
        )
        ein_dig = self._ein_digest(norm_ein) if norm_ein else None
        ns_dig = self._name_state_digest(legal_name, norm_state)

        with session_scope(self._session_factory) as session:
            if ein_dig is not None:
                existing = session.execute(
                    sa.select(CompanyModel).where(CompanyModel.ein_digest == ein_dig)
                ).scalar_one_or_none()
                if existing is not None:
                    return self._to_record(existing, ein=norm_ein, state=norm_state)

            try:
                with session.begin_nested():
                    row = CompanyModel(
                        external_ref=f"auto-{uuid.uuid4().hex[:16]}",
                        display_name=legal_name,
                        ein_digest=ein_dig,
                        name_state_digest=ns_dig,
                        revision=1,
                    )
                    session.add(row)
                    session.flush()
                    return self._to_record(row, ein=norm_ein, state=norm_state)
            except IntegrityError:
                if ein_dig is not None:
                    winner = session.execute(
                        sa.select(CompanyModel).where(CompanyModel.ein_digest == ein_dig)
                    ).scalar_one()
                    return self._to_record(winner, ein=norm_ein, state=norm_state)
                raise


def resolve_batch_company_action(
    session_factory: sessionmaker[Session],
    *,
    batch_id: uuid.UUID,
    action: CompanyResolveAction,
    target_company_id: uuid.UUID,
    expected_binding_revision: int,
    reason: str,
    actor: ActorPrincipal,
    request_id: uuid.UUID | None = None,
) -> dict[str, object]:
    """Execute authorized REBIND or MERGE on a sealed batch with optimistic revision lock."""
    audit_repo = AuditLogRepository()
    req_uuid = request_id or uuid.uuid4()
    actor_uuid = uuid.UUID(actor.user_id)

    with session_scope(session_factory) as session:
        batch = session.execute(
            sa.select(UploadBatchModel)
            .where(UploadBatchModel.id == batch_id)
            .with_for_update()
        ).scalar_one_or_none()
        if batch is None:
            raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

        require_authorized(
            actor,
            AccessContext(
                permission=Permission.COMPANY_RESOLVE,
                company_id=str(target_company_id),
                batch_id=str(batch_id),
                uploaded_by=str(batch.uploaded_by),
            ),
        )
        if batch.company_id is not None:
            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.COMPANY_RESOLVE,
                    company_id=str(batch.company_id),
                    batch_id=str(batch_id),
                    uploaded_by=str(batch.uploaded_by),
                ),
            )

        if batch.status != "SEALED":
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Batch must be SEALED before REBIND or MERGE",
            )
        if batch.binding_revision != expected_binding_revision:
            raise ApdContractError(
                ErrorCode.REQ_VERSION_CONFLICT,
                "Batch binding_revision mismatch",
            )

        inflight = session.execute(
            sa.select(FillTaskModel.task_id)
            .join(TaskModel, TaskModel.id == FillTaskModel.task_id)
            .where(
                FillTaskModel.batch_id == batch_id,
                TaskModel.kind == TaskKind.FILL.value,
                TaskModel.status.in_([TaskStatus.QUEUED.value, TaskStatus.RUNNING.value]),
            )
            .limit(1)
        ).scalar_one_or_none()
        if inflight is not None:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Cannot rebind or merge batch while FILL task is in progress",
            )

        target_company = session.execute(
            sa.select(CompanyModel)
            .where(CompanyModel.id == target_company_id)
            .with_for_update(key_share=True)
        ).scalar_one_or_none()
        if target_company is None:
            raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Target company not found")

        old_company_id = batch.company_id
        if old_company_id is not None and old_company_id != target_company_id:
            old_company = session.execute(
                sa.select(CompanyModel)
                .where(CompanyModel.id == old_company_id)
                .with_for_update(key_share=True)
            ).scalar_one_or_none()
            if old_company is not None and old_company.active_profile_version_id is not None:
                active_ver = session.execute(
                    sa.select(CompanyProfileVersionModel).where(
                        CompanyProfileVersionModel.id == old_company.active_profile_version_id
                    )
                ).scalar_one_or_none()
                if active_ver is not None and active_ver.batch_id == batch_id:
                    fallback_ver = session.execute(
                        sa.select(CompanyProfileVersionModel.id)
                        .where(
                            CompanyProfileVersionModel.company_id == old_company_id,
                            CompanyProfileVersionModel.batch_id != batch_id,
                        )
                        .order_by(CompanyProfileVersionModel.version_no.desc())
                        .limit(1)
                    ).scalar_one_or_none()
                    old_company.active_profile_version_id = fallback_ver
                    old_company.revision += 1

        batch.company_id = target_company_id
        batch.binding_revision += 1
        resolution_method = (
            ResolutionMethod.REBIND
            if action == CompanyResolveAction.REBIND
            else ResolutionMethod.MERGE
        )
        batch.resolution = {"method": resolution_method.value, "alert_level": None}

        audit_repo.append(
            session,
            request_id=req_uuid,
            actor_id=actor_uuid,
            action=AuditAction.COMPANY_RESOLVED.value,
            resource_type="upload_batch",
            resource_id=batch.id,
            company_id=target_company_id,
            sensitivity_level=batch.sensitivity_level,
            decision="ALLOW",
            reason_code=reason,
            context={
                "action": action.value,
                "old_company_id": str(old_company_id) if old_company_id else None,
                "new_company_id": str(target_company_id),
                "binding_revision": batch.binding_revision,
            },
        )
        return {
            "batch_id": str(batch.id),
            "company_id": str(target_company_id),
            "binding_revision": batch.binding_revision,
            "resolution": dict(batch.resolution),
        }


def resolve_company_entity(
    *,
    directory: CompanyDirectory,
    explicit_company_id: str | None,
    base_profile: BaseProfile | None,
    extracted_ein: str | None,
    extracted_legal_name: str | None,
    extracted_state: str | None,
    extracted_country: str | None = None,
    ein_conflicted: bool = False,
) -> tuple[CompanyRecord, CompanyResolution]:
    """Resolve target company entity per AI §4.1 and Data §3.3 invariants."""
    norm_ein = normalize_ein(extracted_ein).normalized_value if extracted_ein else None
    norm_state = normalize_state(extracted_state).normalized_value if extracted_state else None

    if explicit_company_id is not None:
        if base_profile is not None and base_profile.company_id != explicit_company_id:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "base_profile.company_id does not match explicit request.company_id",
            )
        existing = directory.get_by_id(explicit_company_id)
        if existing is not None:
            if existing.ein and norm_ein and not ein_conflicted and existing.ein != norm_ein:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Extracted EIN contradicts explicit company record",
                )
            return existing, CompanyResolution(method=ResolutionMethod.EXPLICIT, alert_level=None)
        record = CompanyRecord(
            company_id=explicit_company_id,
            legal_name=extracted_legal_name or explicit_company_id,
            ein=norm_ein,
            registration_state=norm_state,
            active_profile_version_id=(
                base_profile.profile_version_id if base_profile is not None else None
            ),
            latest_version_no=base_profile.version_no if base_profile is not None else 0,
        )
        return record, CompanyResolution(method=ResolutionMethod.EXPLICIT, alert_level=None)

    # Automatic entity resolution (company_id omitted)
    if ein_conflicted:
        raise ApdContractError(
            ErrorCode.TASK_STATE_CONFLICT,
            "Unresolved conflicting EINs prevent automatic entity resolution",
        )

    if norm_ein:
        ein_matches = directory.find_by_ein(norm_ein)
        if len(ein_matches) == 1:
            matched = ein_matches[0]
            if base_profile is not None and base_profile.company_id != matched.company_id:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "base_profile.company_id does not match EIN-resolved company",
                )
            return matched, CompanyResolution(method=ResolutionMethod.EIN, alert_level=None)
        if len(ein_matches) > 1:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Multiple companies matched EIN during automatic resolution",
            )

    if extracted_legal_name and norm_state:
        norm_name = normalize_legal_name_for_match(extracted_legal_name)
        ns_matches = directory.find_by_name_state(norm_name, norm_state)
        # Never merge companies that carry distinct valid EINs
        eligible = [
            m for m in ns_matches if not (norm_ein and m.ein and m.ein != norm_ein)
        ]
        if len(eligible) == 1:
            matched = eligible[0]
            if base_profile is not None and base_profile.company_id != matched.company_id:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "base_profile.company_id does not match name+state-resolved company",
                )
            return matched, CompanyResolution(
                method=ResolutionMethod.NAME_STATE,
                alert_level=AlertLevel.YELLOW,
            )
        if len(eligible) > 1:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Multiple companies matched normalized legal name and state",
            )

    # Create new company if sufficient identity exists
    has_foreign_country = bool(extracted_country and extracted_country.upper() != "US")
    if extracted_legal_name and (norm_ein or norm_state or has_foreign_country):
        if base_profile is not None:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Cannot create a new company when base_profile is already attached",
            )
        created = directory.create_company(
            legal_name=extracted_legal_name,
            ein=norm_ein,
            registration_state=norm_state,
        )
        return created, CompanyResolution(method=ResolutionMethod.CREATED, alert_level=None)

    raise ApdContractError(
        ErrorCode.TASK_STATE_CONFLICT,
        "Insufficient or ambiguous company identity for automatic resolution",
    )
