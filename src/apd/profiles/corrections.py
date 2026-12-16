"""Evidence-backed human profile correction and dependent-rule recomputation (API §4.3)."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

import sqlalchemy as sa
from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    DYNAMIC_FIELD_PREFIXES,
    VISUAL_EVIDENCE_CATEGORIES,
    AlertLevel,
    ApdContractError,
    AuditAction,
    BaseProfile,
    ConfirmationStatus,
    ConflictDecision,
    ConflictRecord,
    ContractModel,
    ErrorCode,
    EvidenceRef,
    FieldProvenance,
    FieldScope,
    MatchMethod,
    OpaqueId,
    ParseIR,
    ProfileField,
    RuleSnapshot,
    ValueSourceTier,
)
from apd.policy import (
    AccessContext,
    ActorPrincipal,
    Permission,
    require_authorized,
    scan_credentials,
)
from apd.profiles.normalizer import (
    normalize_country,
    normalize_date_str,
    normalize_ein,
    normalize_email,
    normalize_entity_type,
    normalize_legal_name,
    normalize_person_name,
    normalize_phone,
    normalize_state,
    normalize_whitespace,
    normalize_zip,
)
from apd.profiles.rules import apply_static_rules
from apd.profiles.service import IRLoader
from apd.storage.crypto import hex_to_bytes32
from apd.storage.db import session_scope
from apd.storage.models import (
    CompanyModel,
    CompanyProfileFieldModel,
    CompanyProfileVersionModel,
    FieldDefinitionModel,
    FieldEvidenceModel,
    HumanCorrectionModel,
    ParseArtifactModel,
)
from apd.storage.repositories import AuditLogRepository
from apd.templates.schemas import is_known_canonical_path

_CORRECTABLE_STATUSES: frozenset[ConfirmationStatus] = frozenset(
    {
        ConfirmationStatus.LOW_CONFIDENCE,
        ConfirmationStatus.CONFLICT,
        ConfirmationStatus.MISSING,
    }
)


class ProfileCorrectionRequest(ContractModel):
    """Input payload for correcting an exceptional/conflicted/missing BaseProfile field."""

    base_profile_version_id: OpaqueId
    field_path: str | None = None
    standard_path: str | None = None
    profile_field_id: OpaqueId | None = None
    new_value: Any
    reason: str = Field(min_length=1)
    evidence: list[EvidenceRef] = Field(min_length=1)
    expected_company_revision: int | None = None


class ProfileCorrectionResult(ContractModel):
    """Result of an evidence-verified correction producing a new immutable BaseProfile."""

    correction_id: OpaqueId
    company_id: OpaqueId
    old_profile_version_id: OpaqueId
    new_profile: BaseProfile
    changed_paths: list[str]
    old_value: Any | None = None
    new_value: Any


def _normalize_corrected_value(field_path: str, raw_val: Any) -> Any:
    if raw_val is None:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Corrected value cannot be null; supply grounded value or leave MISSING",
        )
    text = normalize_whitespace(str(raw_val))
    if not text:
        raise ApdContractError(ErrorCode.REQ_INVALID, "Corrected value cannot be empty")
    if scan_credentials(text).has_credentials:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "Credential pattern forbidden in profile correction value",
        )

    if field_path == "company.ein":
        res = normalize_ein(text)
        if not res.valid or res.normalized_value is None:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Corrected EIN must be 9 ASCII digits")
        return res.normalized_value
    if field_path == "company.legal_name":
        res = normalize_legal_name(text)
        if not res.valid or res.normalized_value is None:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid legal_name")
        return res.normalized_value
    if field_path == "company.entity_type":
        res = normalize_entity_type(text)
        return res.normalized_value or text
    if field_path == "company.registration_country" or field_path.endswith(".country"):
        res = normalize_country(text)
        if not res.valid or res.normalized_value is None:
            raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid country code: {text!r}")
        return res.normalized_value
    if field_path == "company.registration_state" or field_path.endswith(".state"):
        res = normalize_state(text)
        if not res.valid or res.normalized_value is None:
            raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid US state code: {text!r}")
        return res.normalized_value
    if field_path.endswith(".zip"):
        res = normalize_zip(text)
        if not res.valid or res.normalized_value is None:
            raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid ZIP code: {text!r}")
        return res.normalized_value
    if field_path in {"company.formation_date"} or field_path.endswith(
        (".birth_date", ".id_expiry_date")
    ):
        res = normalize_date_str(text)
        if not res.valid or res.normalized_value is None:
            raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid/ambiguous date: {text!r}")
        return res.normalized_value
    if field_path == "contact.email":
        res = normalize_email(text)
        if not res.valid or res.normalized_value is None:
            raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid email: {text!r}")
        return res.normalized_value
    if field_path == "contact.phone":
        res = normalize_phone(text)
        if not res.valid or res.normalized_value is None:
            raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid phone: {text!r}")
        return res.normalized_value
    if field_path.startswith("people.") and field_path.endswith(".name"):
        res = normalize_person_name(text)
        return res.normalized_value or text
    return text


def _verify_correction_evidence(
    *,
    evidence: list[EvidenceRef],
    base_profile: BaseProfile,
    ir_loader: IRLoader,
) -> list[EvidenceRef]:
    if not evidence:
        raise ApdContractError(
            ErrorCode.FIELD_EVIDENCE_INVALID,
            "Human correction requires at least one grounded document evidence item",
        )

    doc_refs_by_id = {d.doc_id: d for d in base_profile.document_refs}
    ir_cache: dict[str, ParseIR] = {}
    enriched: list[EvidenceRef] = []

    for ev in evidence:
        if ev.evidence_snippet and scan_credentials(ev.evidence_snippet).has_credentials:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Credential pattern forbidden in correction evidence",
            )
        doc_ref = doc_refs_by_id.get(ev.doc_id)
        if doc_ref is None:
            raise ApdContractError(
                ErrorCode.FIELD_EVIDENCE_INVALID,
                f"Evidence doc_id {ev.doc_id!r} does not belong to base profile document_refs",
            )
        if ev.artifact_id is not None and doc_ref.artifact_id != ev.artifact_id:
            raise ApdContractError(
                ErrorCode.FIELD_EVIDENCE_INVALID,
                f"Evidence artifact_id {ev.artifact_id!r} mismatches profile document artifact",
            )
        if ev.page in set(doc_ref.failed_pages):
            raise ApdContractError(
                ErrorCode.FIELD_EVIDENCE_INVALID,
                f"Evidence references failed page {ev.page} of document {ev.doc_id}",
            )

        if ev.doc_id not in ir_cache:
            if doc_ref.artifact_id is None:
                raise ApdContractError(
                    ErrorCode.FIELD_EVIDENCE_INVALID,
                    f"Document {ev.doc_id} has no parsed IR artifact",
                )
            from apd.contracts import IRRef, ParseRoute

            synth_ref = IRRef(
                doc_id=doc_ref.doc_id,
                parse_task_id=doc_ref.parse_task_id,
                artifact_id=doc_ref.artifact_id,
                ir_object_id=doc_ref.artifact_id,
                ir_hash="0" * 64,
                parser_version="local-cpu@1",
                route=ParseRoute.LOCAL,
                sensitivity_level=base_profile.sensitivity_level,
                failed_pages=doc_ref.failed_pages,
            )
            ir_cache[ev.doc_id] = ir_loader.load_ir(synth_ref)

        ir = ir_cache[ev.doc_id]
        visual_pages = {
            p
            for cls in ir.classifications
            if cls.category in VISUAL_EVIDENCE_CATEGORIES
            for p in cls.pages
        }
        if ev.page in visual_pages:
            raise ApdContractError(
                ErrorCode.FIELD_EVIDENCE_INVALID,
                f"Visual evidence page {ev.page} cannot support profile field corrections",
            )
        page_obj = next((p for p in ir.pages if p.page == ev.page), None)
        if page_obj is None:
            raise ApdContractError(
                ErrorCode.FIELD_EVIDENCE_INVALID,
                f"Evidence page {ev.page} does not exist in IR for doc_id={ev.doc_id}",
            )
        if ev.evidence_snippet:
            needle = normalize_whitespace(ev.evidence_snippet).casefold()
            haystack_parts = [page_obj.markdown] + [el.text for el in page_obj.elements]
            haystack = normalize_whitespace("\n".join(haystack_parts)).casefold()
            if needle not in haystack:
                raise ApdContractError(
                    ErrorCode.FIELD_EVIDENCE_INVALID,
                    f"Evidence snippet not found in IR page {ev.page} of {ev.doc_id}",
                )
        enriched.append(
            ev.model_copy(
                update={
                    "artifact_id": ev.artifact_id or doc_ref.artifact_id,
                    "match_method": ev.match_method or MatchMethod.EXACT,
                }
            )
        )
    return enriched


class ProfileCorrectionService:
    """Applies evidence-verified human corrections and recomputes dependent rules."""

    def __init__(
        self,
        *,
        ir_loader: IRLoader,
        session_factory: sessionmaker[Session] | None = None,
    ) -> None:
        self._ir_loader = ir_loader
        self._session_factory = session_factory
        self._audit_repo = AuditLogRepository()

    def apply_correction(
        self,
        *,
        base_profile: BaseProfile,
        request: ProfileCorrectionRequest,
        rules: RuleSnapshot,
        actor: ActorPrincipal | None = None,
        request_id: uuid.UUID | None = None,
    ) -> ProfileCorrectionResult:
        """Validate evidence, produce HUMAN_CONFIRMED field, recompute rules, and emit new BASE."""
        if actor is not None:
            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.PROFILE_CORRECT,
                    company_id=base_profile.company_id,
                    sensitivity_level=base_profile.sensitivity_level,
                    resource_id=base_profile.profile_version_id,
                ),
            )

        if request.base_profile_version_id != base_profile.profile_version_id:
            raise ApdContractError(
                ErrorCode.REQ_VERSION_CONFLICT,
                "base_profile_version_id does not match current base profile version",
            )

        if scan_credentials(request.reason).has_credentials:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Credential pattern forbidden in correction reason",
            )

        if (
            request.field_path is not None
            and request.standard_path is not None
            and request.field_path != request.standard_path
        ):
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "field_path and standard_path must match when both are provided",
            )
        requested_path = request.standard_path or request.field_path

        target_field: ProfileField | None = None
        for f in base_profile.fields:
            if request.profile_field_id and f.profile_field_id == request.profile_field_id:
                target_field = f
                break
            if requested_path and f.field_path == requested_path:
                target_field = f
                break

        if target_field is None:
            if request.profile_field_id is not None or requested_path is None:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Target profile field not found in base_profile",
                )
            if requested_path.startswith(DYNAMIC_FIELD_PREFIXES) or not is_known_canonical_path(
                requested_path, schema_version=base_profile.schema_version
            ):
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    f"Unsupported or dynamic standard_path for profile correction: "
                    f"{requested_path!r}",
                )
            verified_evidence = _verify_correction_evidence(
                evidence=request.evidence,
                base_profile=base_profile,
                ir_loader=self._ir_loader,
            )
            normalized_new = _normalize_corrected_value(requested_path, request.new_value)
            target_path = requested_path
            old_value: Any | None = None
            updated_conflicts: list[ConflictRecord] = []
            corrected_field = ProfileField(
                profile_field_id=None,
                field_path=target_path,
                person_id=None,
                raw_value=request.new_value,
                normalized_value=normalized_new,
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
                confirmation_status=ConfirmationStatus.HUMAN_CONFIRMED,
                evidence=verified_evidence,
                provenance=FieldProvenance(
                    normalization_trace=[f"human_supplemented:{target_path}"]
                ),
                conflicts=[],
                reason=request.reason,
            )
            pre_rule_fields = [*base_profile.fields, corrected_field]
        else:
            is_correctable = (
                target_field.confirmation_status in _CORRECTABLE_STATUSES
                or target_field.alert_level in {AlertLevel.YELLOW, AlertLevel.RED}
            )
            if not is_correctable:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Field {target_field.field_path} is "
                    f"{target_field.confirmation_status.value} with alert "
                    f"{target_field.alert_level.value}; only exceptions can be corrected",
                )

            verified_evidence = _verify_correction_evidence(
                evidence=request.evidence,
                base_profile=base_profile,
                ir_loader=self._ir_loader,
            )
            normalized_new = _normalize_corrected_value(target_field.field_path, request.new_value)
            target_path = target_field.field_path
            old_value = target_field.normalized_value

            # Preserve conflict trail and append HUMAN resolution decision if field had conflicts
            updated_conflicts = list(target_field.conflicts)
            if updated_conflicts:
                last_conflict = updated_conflicts[-1]
                updated_conflicts[-1] = ConflictRecord(
                    field_path=last_conflict.field_path,
                    decision=ConflictDecision.HUMAN,
                    reason=request.reason,
                    selected_value=str(normalized_new),
                    candidates=last_conflict.candidates,
                )
                new_alert = AlertLevel.YELLOW
            else:
                new_alert = AlertLevel.GREEN

            # Human correction preserves non-zero confidence scores (MISSING fields get 0.95)
            corrected_score = (
                0.95
                if target_field.confirmation_status == ConfirmationStatus.MISSING
                else target_field.confidence_score
            )
            corrected_field = ProfileField(
                profile_field_id=target_field.profile_field_id,
                field_path=target_path,
                person_id=target_field.person_id,
                raw_value=request.new_value,
                normalized_value=normalized_new,
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=corrected_score,
                alert_level=new_alert,
                confirmation_status=ConfirmationStatus.HUMAN_CONFIRMED,
                evidence=verified_evidence,
                provenance=target_field.provenance.model_copy(
                    update={
                        "normalization_trace": [
                            *target_field.provenance.normalization_trace,
                            f"human_corrected:{target_path}",
                        ]
                    }
                ),
                conflicts=updated_conflicts,
                reason=request.reason,
            )
            pre_rule_fields = [
                corrected_field if f.field_path == target_path else f
                for f in base_profile.fields
            ]

        old_by_path = {f.field_path: f for f in base_profile.fields}
        rule_out = apply_static_rules(
            extracted_fields=pre_rule_fields,
            as_of_date=base_profile.as_of_date,
            rules=rules,
        )

        final_map = {
            f.field_path: f
            for f in pre_rule_fields
            if f.field_path not in rule_out.replaced_paths
        }
        for df in rule_out.derived_fields:
            final_map[df.field_path] = df

        new_fields = [final_map[k] for k in sorted(final_map.keys())]
        changed_paths: list[str] = []
        for nf in new_fields:
            prev = old_by_path.get(nf.field_path)
            if (
                prev is None
                or prev.normalized_value != nf.normalized_value
                or prev.confirmation_status != nf.confirmation_status
                or prev.value_source_tier != nf.value_source_tier
                or prev.alert_level != nf.alert_level
            ):
                changed_paths.append(nf.field_path)

        # Update top-level conflicts cleanly
        new_conflicts: list[ConflictRecord] = []
        for c in base_profile.conflicts:
            if c.field_path == target_path and updated_conflicts:
                new_conflicts.append(updated_conflicts[-1])
            elif c.field_path not in rule_out.replaced_paths:
                new_conflicts.append(c)
        for rc in rule_out.conflicts:
            if rc.field_path not in {nc.field_path for nc in new_conflicts}:
                new_conflicts.append(rc)

        correction_id = f"corr-{uuid.uuid4().hex[:12]}"
        digest_src = json.dumps(
            {
                "parent_id": base_profile.profile_version_id,
                "field_path": target_path,
                "normalized_new": normalized_new,
                "reason": request.reason,
                "rule_version": rules.rule_version,
                "correction_id": correction_id,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        new_input_hash = hashlib.sha256(digest_src).hexdigest()
        new_version_id = f"pv-{new_input_hash[:16]}"

        new_profile = BaseProfile(
            company_id=base_profile.company_id,
            resolution=base_profile.resolution,
            profile_version_id=new_version_id,
            version_no=base_profile.version_no + 1,
            parent_id=base_profile.profile_version_id,
            batch_id=base_profile.batch_id,
            document_refs=list(base_profile.document_refs),
            schema_version=base_profile.schema_version,
            rule_version=rules.rule_version,
            as_of_date=base_profile.as_of_date,
            sensitivity_level=base_profile.sensitivity_level,
            input_hash=new_input_hash,
            fields=new_fields,
            conflicts=new_conflicts,
        )

        if self._session_factory is not None:
            self._persist_correction_tx(
                base_profile=base_profile,
                new_profile=new_profile,
                target_path=target_path,
                old_value=old_value,
                corrected_field=corrected_field,
                request=request,
                actor=actor,
                request_id=request_id or uuid.uuid4(),
            )

        return ProfileCorrectionResult(
            correction_id=correction_id,
            company_id=base_profile.company_id,
            old_profile_version_id=base_profile.profile_version_id,
            new_profile=new_profile,
            changed_paths=changed_paths,
            old_value=old_value,
            new_value=normalized_new,
        )

    def _persist_correction_tx(
        self,
        *,
        base_profile: BaseProfile,
        new_profile: BaseProfile,
        target_path: str,
        old_value: Any | None,
        corrected_field: ProfileField,
        request: ProfileCorrectionRequest,
        actor: ActorPrincipal | None,
        request_id: uuid.UUID,
    ) -> None:
        assert self._session_factory is not None
        try:
            company_uuid = uuid.UUID(base_profile.company_id)
            parent_uuid = uuid.UUID(base_profile.profile_version_id)
            actor_uuid = uuid.UUID(actor.user_id) if actor else None
        except ValueError:
            return

        with session_scope(self._session_factory) as session:
            company_row = session.execute(
                sa.select(CompanyModel)
                .where(CompanyModel.id == company_uuid)
                .with_for_update(key_share=True)
            ).scalar_one_or_none()
            if company_row is None:
                return
            if (
                request.expected_company_revision is not None
                and company_row.revision != request.expected_company_revision
            ):
                raise ApdContractError(
                    ErrorCode.REQ_VERSION_CONFLICT,
                    "Company If-Match revision conflict during profile correction",
                )
            parent_row = session.execute(
                sa.select(CompanyProfileVersionModel).where(
                    CompanyProfileVersionModel.id == parent_uuid
                )
            ).scalar_one_or_none()
            if parent_row is None or actor_uuid is None:
                return

            new_ver_row = CompanyProfileVersionModel(
                company_id=company_uuid,
                version_no=new_profile.version_no,
                parent_id=parent_uuid,
                batch_id=parent_row.batch_id,
                document_refs=[d.model_dump() for d in new_profile.document_refs],
                schema_version=new_profile.schema_version,
                rule_version=new_profile.rule_version,
                as_of_date=new_profile.as_of_date,
                sensitivity_level=new_profile.sensitivity_level.value,
                input_hash=hex_to_bytes32(new_profile.input_hash or "0" * 64),
                created_by=actor_uuid,
            )
            session.add(new_ver_row)
            session.flush()

            old_target_row = session.execute(
                sa.select(CompanyProfileFieldModel).where(
                    CompanyProfileFieldModel.profile_version_id == parent_uuid,
                    CompanyProfileFieldModel.field_path == target_path,
                )
            ).scalar_one_or_none()
            new_target_row: CompanyProfileFieldModel | None = None

            for f in new_profile.fields:
                defn = session.execute(
                    sa.select(FieldDefinitionModel).where(
                        FieldDefinitionModel.schema_version == new_profile.schema_version,
                        FieldDefinitionModel.field_path == f.field_path,
                    )
                ).scalar_one_or_none()
                if defn is None:
                    defn = FieldDefinitionModel(
                        schema_version=new_profile.schema_version,
                        field_path=f.field_path,
                        value_type="string",
                        scope=FieldScope.COMPANY.value,
                        constraints={},
                    )
                    session.add(defn)
                    session.flush()

                field_row = CompanyProfileFieldModel(
                    profile_version_id=new_ver_row.id,
                    definition_id=defn.id,
                    field_path=f.field_path,
                    raw_value=f.raw_value,
                    normalized_value=f.normalized_value,
                    value_source_tier=f.value_source_tier.value,
                    confidence_score=f.confidence_score,
                    alert_level=f.alert_level.value,
                    confirmation_status=f.confirmation_status.value,
                    provenance=f.provenance.model_dump(mode="json"),
                    conflicts=[c.model_dump(mode="json") for c in f.conflicts],
                    reason=f.reason,
                )
                session.add(field_row)
                session.flush()
                if f.field_path == target_path:
                    new_target_row = field_row

                for ev in f.evidence:
                    if ev.artifact_id is None:
                        continue
                    try:
                        art_uuid = uuid.UUID(ev.artifact_id)
                        doc_uuid = uuid.UUID(ev.doc_id)
                    except ValueError:
                        continue
                    art_exists = session.execute(
                        sa.select(ParseArtifactModel.id).where(ParseArtifactModel.id == art_uuid)
                    ).scalar_one_or_none()
                    if art_exists is None:
                        continue
                    session.add(
                        FieldEvidenceModel(
                            profile_field_id=field_row.id,
                            artifact_id=art_uuid,
                            doc_id=doc_uuid,
                            page=ev.page,
                            element_id=ev.element_id,
                            evidence_snippet=ev.evidence_snippet,
                            bbox=list(ev.bbox) if ev.bbox else None,
                            match_method=(ev.match_method or MatchMethod.EXACT).value,
                        )
                    )

            corr_field_row = old_target_row or new_target_row
            if corr_field_row is not None:
                session.add(
                    HumanCorrectionModel(
                        actor_id=actor_uuid,
                        profile_field_id=corr_field_row.id,
                        old_value=old_value,
                        new_value=corrected_field.normalized_value,
                        evidence=[ev.model_dump(mode="json") for ev in request.evidence],
                        reason=request.reason,
                        result_version_id=new_ver_row.id,
                        review_status="PENDING",
                    )
                )

            company_row.active_profile_version_id = new_ver_row.id
            company_row.revision += 1

            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=actor_uuid,
                action=AuditAction.PROFILE_CORRECTED.value,
                resource_type="company_profile_version",
                resource_id=new_ver_row.id,
                company_id=company_uuid,
                sensitivity_level=new_profile.sensitivity_level.value,
                decision="ALLOW",
                context={
                    "old_version_id": base_profile.profile_version_id,
                    "new_version_no": new_profile.version_no,
                    "field_path": target_path,
                },
            )


__all__ = [
    "ProfileCorrectionRequest",
    "ProfileCorrectionResult",
    "ProfileCorrectionService",
]
