"""ProfileService implementation producing template-independent static BaseProfile."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Protocol, runtime_checkable

from apd.contracts import (
    DYNAMIC_FIELD_PREFIXES,
    ApdContractError,
    BaseProfile,
    ConfirmationStatus,
    ConflictRecord,
    DocumentCategory,
    DocumentRef,
    ErrorCode,
    IRRef,
    ModelGateway,
    ParseIR,
    ProfileField,
    ProfileRequest,
    SensitivityLevel,
    SourceRef,
    ValueSourceTier,
)
from apd.profiles.calibration import ConfidenceCalibrator
from apd.profiles.extractor import extract_batch_candidates
from apd.profiles.resolver import (
    CompanyDirectory,
    InMemoryCompanyDirectory,
    resolve_company_entity,
)
from apd.profiles.rules import apply_static_rules
from apd.profiles.scoring import fuse_and_arbitrate


@runtime_checkable
class IRLoader(Protocol):
    """Port for resolving an immutable IRRef into a Canonical ParseIR payload."""

    def load_ir(self, ir_ref: IRRef) -> ParseIR:
        """Load the ParseIR corresponding to ir_ref."""
        ...


class InMemoryIRStore:
    """In-memory IRLoader for Wave 1 tests and local pipelines."""

    def __init__(self, items: Mapping[str, ParseIR] | None = None) -> None:
        self._by_key: dict[str, ParseIR] = {}
        if items:
            for key, ir in items.items():
                self._by_key[key] = ir

    def register(self, ir_ref: IRRef, ir: ParseIR) -> None:
        """Register a ParseIR under its artifact_id, ir_object_id, and doc_id."""
        self._by_key[ir_ref.artifact_id] = ir
        self._by_key[ir_ref.ir_object_id] = ir
        self._by_key[ir_ref.doc_id] = ir

    def load_ir(self, ir_ref: IRRef) -> ParseIR:
        for key in (ir_ref.artifact_id, ir_ref.ir_object_id, ir_ref.doc_id):
            if key in self._by_key:
                return self._by_key[key]
        raise ApdContractError(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"ParseIR not found for artifact_id={ir_ref.artifact_id}",
        )


def _resolve_ir_loader(
    loader: IRLoader | Callable[[IRRef], ParseIR] | Mapping[str, ParseIR] | None,
) -> IRLoader:
    if loader is None:
        return InMemoryIRStore()
    if isinstance(loader, IRLoader):
        return loader
    if isinstance(loader, Mapping):
        return InMemoryIRStore(loader)
    loader_fn = loader

    class _FnLoader:
        def load_ir(self, ir_ref: IRRef) -> ParseIR:
            return loader_fn(ir_ref)

    return _FnLoader()


def _compute_input_hash(
    *,
    company_id: str,
    request: ProfileRequest,
    model_revision: str,
) -> str:
    payload = {
        "company_id": company_id,
        "batch_id": request.batch_id,
        "base_profile_version_id": (
            request.base_profile.profile_version_id if request.base_profile is not None else None
        ),
        "ir_refs": sorted(
            [
                {
                    "doc_id": r.doc_id,
                    "parse_task_id": r.parse_task_id,
                    "artifact_id": r.artifact_id,
                    "ir_hash": r.ir_hash,
                    "parser_version": r.parser_version,
                }
                for r in request.ir_refs
            ],
            key=lambda x: (str(x["doc_id"]), str(x["artifact_id"])),
        ),
        "rule_version": request.rules.rule_version,
        "rule_digest": request.rules.digest,
        "as_of_date": request.as_of_date.isoformat(),
        "model_revision": model_revision,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _dedupe_document_refs(
    ir_refs: list[IRRef],
    base_profile: BaseProfile | None,
) -> list[DocumentRef]:
    merged: dict[tuple[str, str, str | None], DocumentRef] = {}
    if base_profile is not None:
        for dref in base_profile.document_refs:
            merged[(dref.doc_id, dref.parse_task_id, dref.artifact_id)] = dref
    for ref in ir_refs:
        dref = DocumentRef(
            doc_id=ref.doc_id,
            parse_task_id=ref.parse_task_id,
            artifact_id=ref.artifact_id,
            failed_pages=ref.failed_pages,
        )
        merged[(dref.doc_id, dref.parse_task_id, dref.artifact_id)] = dref
    return list(merged.values())


def _merge_with_base_fields(
    new_fields: list[ProfileField],
    base_profile: BaseProfile | None,
) -> list[ProfileField]:
    if base_profile is None:
        return list(new_fields)
    by_path: dict[str, ProfileField] = {}
    for bf in base_profile.fields:
        if bf.field_path.startswith(DYNAMIC_FIELD_PREFIXES):
            continue
        if bf.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT:
            continue
        by_path[bf.field_path] = bf
    for nf in new_fields:
        by_path[nf.field_path] = nf
    return [by_path[k] for k in sorted(by_path.keys())]


class DefaultProfileService:
    """Wave 1 ProfileService implementing entity resolution, fusion, and static rules."""

    def __init__(
        self,
        *,
        ir_loader: IRLoader | Callable[[IRRef], ParseIR] | Mapping[str, ParseIR] | None = None,
        company_directory: CompanyDirectory | None = None,
        model_gateway: ModelGateway | None = None,
        source_refs_by_doc_id: Mapping[str, SourceRef] | None = None,
        calibrator: ConfidenceCalibrator | None = None,
    ) -> None:
        self._ir_loader = _resolve_ir_loader(ir_loader)
        self._company_directory: CompanyDirectory = (
            company_directory if company_directory is not None else InMemoryCompanyDirectory()
        )
        self._model_gateway = model_gateway
        self._source_refs_by_doc_id = dict(source_refs_by_doc_id or {})
        self._calibrator = calibrator

    @property
    def company_directory(self) -> CompanyDirectory:
        """Expose configured company directory."""
        return self._company_directory

    def materialize(self, request: ProfileRequest) -> BaseProfile:
        """Materialize static BASE profile fields, provenance, and conflicts."""
        ir_pairs: list[tuple[IRRef, ParseIR]] = []
        source_refs: list[SourceRef] = []
        for ir_ref in request.ir_refs:
            ir = self._ir_loader.load_ir(ir_ref)
            if ir.doc_id != ir_ref.doc_id:
                raise ApdContractError(
                    ErrorCode.PARSE_INVALID_IR,
                    f"Loaded IR doc_id {ir.doc_id!r} does not match IRRef doc_id {ir_ref.doc_id!r}",
                )
            ir_pairs.append((ir_ref, ir))
            if ir_ref.doc_id in self._source_refs_by_doc_id:
                source_refs.append(self._source_refs_by_doc_id[ir_ref.doc_id])
            else:
                source_refs.append(
                    SourceRef(
                        object_id=ir_ref.ir_object_id,
                        version_id="v1",
                        sha256=ir.sha256,
                        media_type=ir.media_type,
                        sensitivity_level=ir_ref.sensitivity_level,
                        doc_id=ir_ref.doc_id,
                        batch_id=request.batch_id,
                        company_id=request.company_id,
                    )
                )

        max_sensitivity = (
            SensitivityLevel.SENSITIVE
            if (
                any(r.sensitivity_level == SensitivityLevel.SENSITIVE for r in request.ir_refs)
                or (
                    request.base_profile is not None
                    and request.base_profile.sensitivity_level == SensitivityLevel.SENSITIVE
                )
            )
            else SensitivityLevel.NON_SENSITIVE
        )
        document_refs = _dedupe_document_refs(request.ir_refs, request.base_profile)

        extraction = extract_batch_candidates(ir_pairs, request.as_of_date)

        # Ensure static-only isolation before fusion
        static_candidates = [
            c
            for c in extraction.candidates
            if not c.field_path.startswith(DYNAMIC_FIELD_PREFIXES)
        ]

        parser_ver = request.ir_refs[0].parser_version if request.ir_refs else "local-cpu@1"
        extracted_fields, all_conflicts, model_revision = fuse_and_arbitrate(
            candidates=static_candidates,
            document_refs=document_refs,
            model_gateway=self._model_gateway,
            sensitivity_level=max_sensitivity,
            source_refs=source_refs,
            task_id=f"fuse-{request.batch_id}",
            calibrator=self._calibrator,
            parser_version=parser_ver,
        )

        merged_fields = _merge_with_base_fields(extracted_fields, request.base_profile)
        field_map = {f.field_path: f for f in merged_fields}

        ein_cands = [c for c in static_candidates if c.field_path == "company.ein"]
        irs_ein_vals = {
            c.normalized_value
            for c in ein_cands
            if c.doc_category == DocumentCategory.IRS_CP575_EIN
        }
        all_ein_vals = {c.normalized_value for c in ein_cands}
        ein_conflicted = (
            len(irs_ein_vals) > 1
            or (not irs_ein_vals and len(all_ein_vals) > 1)
        )

        extracted_ein = (
            str(field_map["company.ein"].normalized_value)
            if "company.ein" in field_map and field_map["company.ein"].normalized_value is not None
            else None
        )
        extracted_name = (
            str(field_map["company.legal_name"].normalized_value)
            if "company.legal_name" in field_map
            and field_map["company.legal_name"].normalized_value is not None
            else None
        )
        extracted_state = (
            str(field_map["company.registration_state"].normalized_value)
            if "company.registration_state" in field_map
            and field_map["company.registration_state"].normalized_value is not None
            else None
        )
        extracted_country = (
            str(field_map["company.registration_country"].normalized_value)
            if "company.registration_country" in field_map
            and field_map["company.registration_country"].normalized_value is not None
            else None
        )

        company_record, resolution = resolve_company_entity(
            directory=self._company_directory,
            explicit_company_id=request.company_id,
            base_profile=request.base_profile,
            extracted_ein=extracted_ein,
            extracted_legal_name=extracted_name,
            extracted_state=extracted_state,
            extracted_country=extracted_country,
            ein_conflicted=ein_conflicted,
        )

        # Apply deterministic static derivation rules against frozen as_of_date
        rule_out = apply_static_rules(
            extracted_fields=merged_fields,
            as_of_date=request.as_of_date,
            rules=request.rules,
        )
        final_map = {
            f.field_path: f
            for f in merged_fields
            if f.field_path not in rule_out.replaced_paths
        }
        for df in rule_out.derived_fields:
            final_map[df.field_path] = df

        final_conflicts: list[ConflictRecord] = list(all_conflicts) + list(rule_out.conflicts)
        if request.base_profile is not None:
            for prev_conflict in request.base_profile.conflicts:
                if prev_conflict.field_path not in {c.field_path for c in final_conflicts}:
                    final_conflicts.append(prev_conflict)

        final_fields = [final_map[k] for k in sorted(final_map.keys())]

        input_hash = _compute_input_hash(
            company_id=company_record.company_id,
            request=request,
            model_revision=model_revision,
        )
        if request.base_profile is not None:
            parent_id = request.base_profile.profile_version_id
            version_no = request.base_profile.version_no + 1
        else:
            parent_id = None
            version_no = max(1, company_record.latest_version_no + 1)

        profile_version_id = f"pv-{input_hash[:16]}"

        # Verify no conflict record accidentally holds unapproved dynamic field path
        for f in final_fields:
            if f.confirmation_status == ConfirmationStatus.CONFLICT and not f.conflicts:
                raise ApdContractError(
                    ErrorCode.SYS_INTERNAL,
                    f"Field {f.field_path} marked CONFLICT without ConflictRecord",
                )

        return BaseProfile(
            company_id=company_record.company_id,
            resolution=resolution,
            profile_version_id=profile_version_id,
            version_no=version_no,
            parent_id=parent_id,
            batch_id=request.batch_id,
            document_refs=document_refs,
            schema_version="profile.v1",
            rule_version=request.rules.rule_version,
            as_of_date=request.as_of_date,
            sensitivity_level=max_sensitivity,
            input_hash=input_hash,
            fields=final_fields,
            conflicts=final_conflicts,
        )
