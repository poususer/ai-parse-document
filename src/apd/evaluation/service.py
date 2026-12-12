"""LocalEvaluationService implementing EvaluationService.verify and EvaluationService.run."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Sequence
from decimal import Decimal

from apd.contracts import (
    AlertLevel,
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvalCoverage,
    EvalDatasetStatus,
    EvalReport,
    EvalRequest,
    FieldQualityResult,
    FillFieldPlan,
    FillPlan,
    GateMode,
    GateStatus,
    IRRef,
    LlmEvalItem,
    LlmEvalMode,
    ParseIR,
    ParserEvalItem,
    ParserEvalMode,
    QualityCheckItem,
    RenderFieldResult,
    RenderResult,
    RenderStatus,
    ResolutionMethod,
    SensitivityLevel,
    SourceRef,
    TaskContext,
    TaskKind,
    TaskQuality,
    TaskStatus,
    ValueSourceTier,
)
from apd.evaluation.checks import (
    compute_task_trust_score,
    max_alert,
    parse_iso_date,
    verify_aba_routing_check_digit,
    verify_cbp_importer_number,
    verify_ein_format,
    verify_email_format,
    verify_expiry_date,
    verify_luhn_check_digit,
    verify_mrz_check_digit,
    verify_mrz_td3_line2,
    verify_ssn_format,
    verify_zip_format,
)
from apd.evaluation.dataset import EvalSampleSpec, FrozenEvalDataset
from apd.evaluation.metrics import (
    LlmSampleOutcome,
    ParserSampleOutcome,
    aggregate_llm_metrics,
    aggregate_parser_metrics,
)
from apd.policy import enforce_eval_judge_egress, scan_credentials

ParserRunnerFn = Callable[[EvalSampleSpec, str, EvalRequest], ParserSampleOutcome]
LlmRunnerFn = Callable[[EvalSampleSpec | None, str, EvalRequest], LlmSampleOutcome]

_KEY_NUMBER_PATHS: frozenset[str] = frozenset(
    {
        "company.ein",
        "importer.cbp_number",
        "company.registration_number",
    }
)


def _normalize_whitespace(value: str) -> str:
    return " ".join(value.strip().split()).casefold()


def _resolve_field_paths(
    field_plan: FillFieldPlan,
    render_field: RenderFieldResult | None,
) -> list[str]:
    paths = [inp.field_path for inp in field_plan.inputs]
    for inp in field_plan.provenance.inputs:
        if inp.field_path not in paths:
            paths.append(inp.field_path)
    if render_field is not None:
        for inp in render_field.inputs:
            if inp.field_path not in paths:
                paths.append(inp.field_path)
        for inp in render_field.provenance.inputs:
            if inp.field_path not in paths:
                paths.append(inp.field_path)
    return paths


def _check_ir_snippet_match(ir_doc: ParseIR, page_num: int, snippet: str) -> bool:
    for page in ir_doc.pages:
        if page.page != page_num:
            continue
        norm_snippet = _normalize_whitespace(snippet)
        if not norm_snippet:
            return True
        if norm_snippet in _normalize_whitespace(page.markdown):
            return True
        for elem in page.elements:
            if norm_snippet in _normalize_whitespace(elem.text):
                return True
        for table in page.tables:
            for cell in table.cells:
                if norm_snippet in _normalize_whitespace(cell.text):
                    return True
        return False
    return False


def _is_external_parser(parser_version: str, external_parsers: set[str]) -> bool:
    if parser_version in external_parsers:
        return True
    lowered = parser_version.lower()
    return "external" in lowered or "api" in lowered


class LocalEvaluationService:
    """Wave 1 deterministic EvaluationService (verify + dual eval REPORT_ONLY)."""

    def __init__(
        self,
        *,
        datasets: dict[str, FrozenEvalDataset] | None = None,
        ir_by_doc_id: dict[str, ParseIR] | None = None,
        parser_runner: ParserRunnerFn | None = None,
        llm_runner: LlmRunnerFn | None = None,
        external_parser_versions: set[str] | None = None,
        allow_external_judge: bool = False,
        task_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._datasets = datasets or {}
        self._ir_by_doc_id = ir_by_doc_id or {}
        self._parser_runner = parser_runner
        self._llm_runner = llm_runner
        self._external_parser_versions = external_parser_versions or set()
        self._allow_external_judge = allow_external_judge
        self._task_id_factory = task_id_factory or (lambda: f"eval-{secrets.token_hex(8)}")

    def verify(
        self,
        fill_plan: FillPlan,
        render_result: RenderResult,
        task_context: TaskContext,
        ir_refs: list[IRRef],
    ) -> TaskQuality:
        """Run zero-model deterministic quality checks on a FILL task."""
        task_checks: list[QualityCheckItem] = []
        errors: list[ErrorItem] = []
        missing_required: list[str] = []
        uncovered_documents: list[str] = []

        ir_ref_by_doc = {ref.doc_id: ref for ref in ir_refs}
        for ref in ir_refs:
            if ref.failed_pages:
                uncovered_documents.append(ref.doc_id)
                task_checks.append(
                    QualityCheckItem(
                        check_name="ir_page_coverage",
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id,
                        alert_level=AlertLevel.YELLOW,
                        passed=False,
                        code=ErrorCode.PARSE_PAGE_FAILED,
                        reason=f"FAILED_PAGES_COUNT={len(ref.failed_pages)}",
                    )
                )
            ir_doc = self._ir_by_doc_id.get(ref.doc_id)
            if ir_doc is not None:
                for page in ir_doc.pages:
                    if scan_credentials(page.markdown).has_credentials or any(
                        scan_credentials(e.text).has_credentials for e in page.elements
                    ):
                        task_checks.append(
                            QualityCheckItem(
                                check_name="ir_credential_clean",
                                scope=ErrorScope.DOCUMENT,
                                ref_id=ref.doc_id,
                                alert_level=AlertLevel.RED,
                                passed=False,
                                code=ErrorCode.POLICY_EGRESS_DENIED,
                                reason="CREDENTIAL_FOUND_IN_IR",
                            )
                        )
                        errors.append(
                            ErrorItem(
                                scope=ErrorScope.DOCUMENT,
                                ref_id=ref.doc_id,
                                code=ErrorCode.POLICY_EGRESS_DENIED,
                                retryable=False,
                                page=page.page,
                            )
                        )

        if task_context.resolution.method == ResolutionMethod.NAME_STATE:
            task_checks.append(
                QualityCheckItem(
                    check_name="company_resolution",
                    scope=ErrorScope.TASK,
                    ref_id=fill_plan.company_id,
                    alert_level=AlertLevel.YELLOW,
                    passed=True,
                    reason="NAME_STATE_RESOLUTION_REQUIRES_REVIEW",
                )
            )
        elif task_context.resolution.method == ResolutionMethod.PENDING:
            task_checks.append(
                QualityCheckItem(
                    check_name="company_resolution",
                    scope=ErrorScope.TASK,
                    ref_id=fill_plan.company_id,
                    alert_level=AlertLevel.RED,
                    passed=False,
                    code=ErrorCode.TASK_STATE_CONFLICT,
                    reason="COMPANY_RESOLUTION_PENDING",
                )
            )

        render_by_field = {rf.field_id: rf for rf in render_result.field_results}
        field_qualities: list[FieldQualityResult] = []
        scored_field_ids: set[str] = set()

        for fp in fill_plan.fields:
            rf = render_by_field.get(fp.field_id)
            f_checks: list[QualityCheckItem] = []
            f_reasons: list[str] = []
            if fp.reason:
                f_reasons.append(fp.reason)

            field_paths = _resolve_field_paths(fp, rf)
            primary_path = field_paths[0] if field_paths else None

            if fp.required or fp.output_value is not None:
                scored_field_ids.add(fp.field_id)

            # 1. Render integrity check
            render_failed = (
                rf is None
                or rf.render_status == RenderStatus.FAILED
                or not rf.glyph_coverage_ok
                or rf.clipped
                or (rf.output_value is not None and not rf.ap_present)
            )
            if render_failed:
                f_checks.append(
                    QualityCheckItem(
                        check_name="render_integrity",
                        scope=ErrorScope.FIELD,
                        ref_id=fp.field_id,
                        field_path=primary_path,
                        alert_level=AlertLevel.RED,
                        passed=False,
                        code=ErrorCode.PDF_VERIFY_FAILED,
                        reason="PDF_RENDER_VERIFICATION_FAILED",
                    )
                )
                f_reasons.append("PDF_RENDER_VERIFICATION_FAILED")

            # 2. Required missing check
            is_blank = (
                fp.value_source_tier == ValueSourceTier.ABSTAIN_NULL
                or fp.output_value is None
                or (rf is not None and rf.render_status == RenderStatus.BLANK)
            )
            if fp.required and is_blank:
                missing_required.append(fp.field_id)
                f_checks.append(
                    QualityCheckItem(
                        check_name="required_field_present",
                        scope=ErrorScope.FIELD,
                        ref_id=fp.field_id,
                        field_path=primary_path,
                        alert_level=AlertLevel.YELLOW,
                        passed=False,
                        code=ErrorCode.FIELD_REQUIRED_MISSING,
                        reason="REQUIRED_FIELD_MISSING",
                    )
                )
                f_reasons.append("REQUIRED_FIELD_MISSING")
                errors.append(
                    ErrorItem(
                        scope=ErrorScope.FIELD,
                        ref_id=fp.field_id,
                        code=ErrorCode.FIELD_REQUIRED_MISSING,
                        retryable=False,
                        field_path=primary_path,
                    )
                )

            # 3. Credential clean check on output_value
            has_cred = (
                fp.output_value is not None and scan_credentials(fp.output_value).has_credentials
            ) or (
                rf is not None
                and rf.output_value is not None
                and scan_credentials(rf.output_value).has_credentials
            )
            if has_cred:
                f_checks.append(
                    QualityCheckItem(
                        check_name="credential_clean",
                        scope=ErrorScope.FIELD,
                        ref_id=fp.field_id,
                        field_path=primary_path,
                        alert_level=AlertLevel.RED,
                        passed=False,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        reason="CREDENTIAL_DETECTED_IN_FIELD_VALUE",
                    )
                )
                f_reasons.append("CREDENTIAL_DETECTED_IN_FIELD_VALUE")
                errors.append(
                    ErrorItem(
                        scope=ErrorScope.FIELD,
                        ref_id=fp.field_id,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                        field_path=primary_path,
                    )
                )

            # 4. Evidence grounding check for DOCUMENT_EXTRACTED
            if fp.value_source_tier == ValueSourceTier.DOCUMENT_EXTRACTED:
                evidences = list(fp.evidence)
                if not evidences:
                    for path in field_paths:
                        ctx_entry = task_context.application.get(path) or task_context.ad_hoc.get(
                            path
                        )
                        if ctx_entry is not None and ctx_entry.evidence:
                            evidences.extend(ctx_entry.evidence)
                if not evidences:
                    f_checks.append(
                        QualityCheckItem(
                            check_name="evidence_grounding",
                            scope=ErrorScope.FIELD,
                            ref_id=fp.field_id,
                            field_path=primary_path,
                            alert_level=AlertLevel.RED,
                            passed=False,
                            code=ErrorCode.FIELD_EVIDENCE_INVALID,
                            reason="MISSING_EVIDENCE_FOR_DOCUMENT_EXTRACTED",
                        )
                    )
                    f_reasons.append("MISSING_EVIDENCE_FOR_DOCUMENT_EXTRACTED")
                else:
                    for ev in evidences:
                        matched_ref = ir_ref_by_doc.get(ev.doc_id)
                        if ir_ref_by_doc and matched_ref is None:
                            f_checks.append(
                                QualityCheckItem(
                                    check_name="evidence_grounding",
                                    scope=ErrorScope.FIELD,
                                    ref_id=fp.field_id,
                                    field_path=primary_path,
                                    alert_level=AlertLevel.RED,
                                    passed=False,
                                    code=ErrorCode.FIELD_EVIDENCE_INVALID,
                                    reason="EVIDENCE_DOC_NOT_IN_IR_REFS",
                                )
                            )
                            f_reasons.append("EVIDENCE_DOC_NOT_IN_IR_REFS")
                            break
                        if matched_ref is not None and ev.page in matched_ref.failed_pages:
                            f_checks.append(
                                QualityCheckItem(
                                    check_name="evidence_grounding",
                                    scope=ErrorScope.FIELD,
                                    ref_id=fp.field_id,
                                    field_path=primary_path,
                                    alert_level=AlertLevel.RED,
                                    passed=False,
                                    code=ErrorCode.FIELD_EVIDENCE_INVALID,
                                    reason="EVIDENCE_CITES_FAILED_PAGE",
                                )
                            )
                            f_reasons.append("EVIDENCE_CITES_FAILED_PAGE")
                            break
                        ir_doc = self._ir_by_doc_id.get(ev.doc_id)
                        if (
                            ir_doc is not None
                            and ev.evidence_snippet is not None
                            and not _check_ir_snippet_match(
                                ir_doc, ev.page, ev.evidence_snippet
                            )
                        ):
                            f_checks.append(
                                QualityCheckItem(
                                    check_name="evidence_grounding",
                                    scope=ErrorScope.FIELD,
                                    ref_id=fp.field_id,
                                    field_path=primary_path,
                                    alert_level=AlertLevel.RED,
                                    passed=False,
                                    code=ErrorCode.FIELD_EVIDENCE_INVALID,
                                    reason="EVIDENCE_SNIPPET_NOT_IN_IR",
                                )
                            )
                            f_reasons.append("EVIDENCE_SNIPPET_NOT_IN_IR")
                            break

            # 5. Deterministic format, check-digit, and certificate expiry checks
            if fp.output_value is not None:
                val = fp.output_value.strip()
                self._run_value_deterministic_checks(
                    field_id=fp.field_id,
                    field_paths=field_paths,
                    value=val,
                    fill_plan=fill_plan,
                    field_plan=fp,
                    checks_out=f_checks,
                    reasons_out=f_reasons,
                )

            # 6. Conflict, low confidence, and template default alerts
            if fp.conflicts:
                f_checks.append(
                    QualityCheckItem(
                        check_name="conflict_present",
                        scope=ErrorScope.FIELD,
                        ref_id=fp.field_id,
                        field_path=primary_path,
                        alert_level=AlertLevel.YELLOW,
                        passed=True,
                        reason="CONFLICT_REQUIRES_VISIBILITY",
                    )
                )
            if fp.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT:
                f_checks.append(
                    QualityCheckItem(
                        check_name="template_default_applied",
                        scope=ErrorScope.FIELD,
                        ref_id=fp.field_id,
                        field_path=primary_path,
                        alert_level=AlertLevel.YELLOW,
                        passed=True,
                        reason="TEMPLATE_DEFAULT_USED",
                    )
                )
            elif fp.value_source_tier in (
                ValueSourceTier.DOCUMENT_EXTRACTED,
                ValueSourceTier.RULE_DERIVED,
            ):
                is_key_num = any(
                    p in _KEY_NUMBER_PATHS or p.endswith((".ssn", ".passport_number"))
                    for p in field_paths
                )
                threshold = 0.90 if is_key_num else 0.80
                if fp.confidence_score < threshold:
                    f_checks.append(
                        QualityCheckItem(
                            check_name="confidence_threshold",
                            scope=ErrorScope.FIELD,
                            ref_id=fp.field_id,
                            field_path=primary_path,
                            alert_level=AlertLevel.YELLOW,
                            passed=False,
                            reason="BELOW_CONFIRMATION_THRESHOLD",
                        )
                    )

            # Combine alert levels (take most severe)
            level_candidates = [fp.alert_level, *(c.alert_level for c in f_checks)]
            if rf is not None:
                level_candidates.append(rf.alert_level)
            effective_alert = max_alert(*level_candidates)

            # Recomputable field trust contribution
            if (
                effective_alert == AlertLevel.RED
                or fp.value_source_tier
                in (ValueSourceTier.TEMPLATE_DEFAULT, ValueSourceTier.ABSTAIN_NULL)
            ):
                effective_conf = 0.0
            else:
                effective_conf = round(fp.confidence_score, 5)

            for chk in f_checks:
                if (
                    chk.code is not None
                    and not chk.passed
                    and chk.code != ErrorCode.FIELD_REQUIRED_MISSING
                ):
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.FIELD,
                            ref_id=fp.field_id,
                            code=chk.code,
                            retryable=False,
                            field_path=primary_path,
                        )
                    )

            field_qualities.append(
                FieldQualityResult(
                    field_id=fp.field_id,
                    confidence_score=effective_conf,
                    alert_level=effective_alert,
                    checks=f_checks,
                    reasons=list(dict.fromkeys(f_reasons)),
                )
            )
            task_checks.extend(f_checks)

        has_red_alerts = any(
            fq.alert_level == AlertLevel.RED for fq in field_qualities
        ) or any(chk.alert_level == AlertLevel.RED for chk in task_checks)

        task_trust_score = compute_task_trust_score(field_qualities, scored_field_ids)

        return TaskQuality(
            task_trust_score=task_trust_score,
            has_red_alerts=has_red_alerts,
            field_qualities=field_qualities,
            checks=task_checks,
            missing_required=missing_required,
            uncovered_documents=uncovered_documents,
            errors=errors,
        )

    def _run_value_deterministic_checks(
        self,
        *,
        field_id: str,
        field_paths: Sequence[str],
        value: str,
        fill_plan: FillPlan,
        field_plan: FillFieldPlan,
        checks_out: list[QualityCheckItem],
        reasons_out: list[str],
    ) -> None:
        primary_path = field_paths[0] if field_paths else None

        for path in field_paths:
            # Expiry date check (passport, driver license, certificate)
            if path.endswith(("expiry_date", "expiration_date", "passport_expiry", "id_expiry")):
                ok, reason = verify_expiry_date(value, fill_plan.as_of_date)
                checks_out.append(
                    QualityCheckItem(
                        check_name="document_expiry",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=reason,
                    )
                )
                if not ok and reason:
                    reasons_out.append(reason)

            # ICAO 9303 MRZ check digits
            elif path.endswith(("mrz", "mrz_line2", "passport_mrz")) or (
                field_plan.provenance.algorithm == "mrz_td3"
            ):
                if len(value.strip()) == 44:
                    ok = verify_mrz_td3_line2(value)
                elif ":" in value:
                    data_part, digit_part = value.rsplit(":", 1)
                    ok = verify_mrz_check_digit(data_part, digit_part)
                else:
                    ok = False
                checks_out.append(
                    QualityCheckItem(
                        check_name="mrz_check_digit",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "MRZ_CHECK_DIGIT_FAILED",
                    )
                )
                if not ok:
                    reasons_out.append("MRZ_CHECK_DIGIT_FAILED")

            # ABA routing check digit
            elif path.endswith(("aba_routing", "routing_number")):
                ok = verify_aba_routing_check_digit(value)
                checks_out.append(
                    QualityCheckItem(
                        check_name="aba_routing_check_digit",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "CHECK_DIGIT_FAILED",
                    )
                )
                if not ok:
                    reasons_out.append("CHECK_DIGIT_FAILED")

            # Generic Luhn check digit
            elif path.endswith("_luhn") or field_plan.provenance.algorithm == "luhn":
                ok = verify_luhn_check_digit(value)
                checks_out.append(
                    QualityCheckItem(
                        check_name="luhn_check_digit",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "CHECK_DIGIT_FAILED",
                    )
                )
                if not ok:
                    reasons_out.append("CHECK_DIGIT_FAILED")

            elif path == "company.ein":
                ok = verify_ein_format(value)
                checks_out.append(
                    QualityCheckItem(
                        check_name="ein_format",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "INVALID_EIN_FORMAT",
                    )
                )
                if not ok:
                    reasons_out.append("INVALID_EIN_FORMAT")

            elif path == "importer.cbp_number":
                ok = verify_cbp_importer_number(value)
                checks_out.append(
                    QualityCheckItem(
                        check_name="cbp_number_format",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "INVALID_CBP_NUMBER_FORMAT",
                    )
                )
                if not ok:
                    reasons_out.append("INVALID_CBP_NUMBER_FORMAT")

            elif path.endswith(".ssn"):
                ok = verify_ssn_format(value)
                checks_out.append(
                    QualityCheckItem(
                        check_name="ssn_format",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "INVALID_SSN_FORMAT",
                    )
                )
                if not ok:
                    reasons_out.append("INVALID_SSN_FORMAT")

            elif path.endswith((".zip", ".postal_code")):
                ok = verify_zip_format(value)
                checks_out.append(
                    QualityCheckItem(
                        check_name="zip_format",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "INVALID_ZIP_FORMAT",
                    )
                )
                if not ok:
                    reasons_out.append("INVALID_ZIP_FORMAT")

            elif path.endswith(".email"):
                ok = verify_email_format(value)
                checks_out.append(
                    QualityCheckItem(
                        check_name="email_format",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "INVALID_EMAIL_FORMAT",
                    )
                )
                if not ok:
                    reasons_out.append("INVALID_EMAIL_FORMAT")

            elif path in ("company.formation_date",) or path.endswith((".dob", ".date_of_birth")):
                parsed = parse_iso_date(value)
                ok = parsed is not None and parsed <= fill_plan.as_of_date
                checks_out.append(
                    QualityCheckItem(
                        check_name="historical_date",
                        scope=ErrorScope.FIELD,
                        ref_id=field_id,
                        field_path=path,
                        alert_level=AlertLevel.GREEN if ok else AlertLevel.RED,
                        passed=ok,
                        code=None if ok else ErrorCode.FIELD_EVIDENCE_INVALID,
                        reason=None if ok else "INVALID_OR_FUTURE_DATE",
                    )
                )
                if not ok:
                    reasons_out.append("INVALID_OR_FUTURE_DATE")

        if not field_paths and primary_path is None:
            return

    def run(self, request: EvalRequest) -> EvalReport:
        """Execute PARSER_EVAL or LLM_EVAL in Wave 1 REPORT_ONLY mode."""
        task_id = self._task_id_factory()
        if request.eval_kind == TaskKind.PARSER_EVAL:
            return self._run_parser_eval(task_id=task_id, request=request)
        return self._run_llm_eval(task_id=task_id, request=request)

    def _resolve_frozen_dataset(self, request: EvalRequest) -> FrozenEvalDataset | None:
        if request.dataset is None:
            return None
        if request.dataset.status != EvalDatasetStatus.FROZEN:
            raise ApdContractError(
                ErrorCode.EVAL_DATASET_INVALID,
                "Evaluation dataset must be FROZEN",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=request.dataset.dataset_id,
                        code=ErrorCode.EVAL_DATASET_INVALID,
                        retryable=False,
                    )
                ],
            )
        frozen = self._datasets.get(request.dataset.dataset_id)
        if frozen is not None and frozen.manifest_hash != request.dataset.manifest_hash:
            raise ApdContractError(
                ErrorCode.EVAL_DATASET_INVALID,
                "Frozen dataset manifest_hash mismatch",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=request.dataset.dataset_id,
                        code=ErrorCode.EVAL_DATASET_INVALID,
                        retryable=False,
                    )
                ],
            )
        return frozen

    def _run_parser_eval(self, *, task_id: str, request: EvalRequest) -> EvalReport:
        frozen = self._resolve_frozen_dataset(request)
        dataset_sensitivity = (
            frozen.sensitivity_level
            if frozen is not None
            else (
                request.dataset.sensitivity_level
                if request.dataset is not None
                else SensitivityLevel.SENSITIVE
            )
        )

        # Hard block: external parser cannot be evaluated on SENSITIVE data.
        for pv in request.parser_versions:
            if (
                _is_external_parser(pv, self._external_parser_versions)
                and dataset_sensitivity == SensitivityLevel.SENSITIVE
            ):
                raise ApdContractError(
                    ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                    f"External parser {pv!r} is forbidden on SENSITIVE dataset",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.PROVIDER,
                            ref_id=pv,
                            code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                            retryable=False,
                        )
                    ],
                )

        if request.parser_eval_mode == ParserEvalMode.BENCHMARK and frozen is None:
            raise ApdContractError(
                ErrorCode.EVAL_DATASET_INVALID,
                "BENCHMARK requires registered frozen dataset samples",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=task_id,
                        code=ErrorCode.EVAL_DATASET_INVALID,
                        retryable=False,
                    )
                ],
            )

        samples = list(frozen.samples) if frozen is not None else []
        parser_items: list[ParserEvalItem] = []
        errors: list[ErrorItem] = []
        reasons: list[str] = []

        if request.gate_mode != GateMode.REPORT_ONLY:
            reasons.append("WAVE1_FORCED_REPORT_ONLY")

        total_attempted = 0
        total_paired = 0
        total_failed = 0
        total_cost = Decimal("0.000000")
        pages_used = 0
        calls_used = 0

        for parser_version in request.parser_versions:
            outcomes_by_sample: dict[str, ParserSampleOutcome] = {}
            for sample in samples:
                # Budget check before running sample
                budget_hit = (
                    (
                        request.budget.max_calls is not None
                        and calls_used >= request.budget.max_calls
                    )
                    or (
                        request.budget.max_pages is not None
                        and pages_used >= request.budget.max_pages
                    )
                    or (
                        request.budget.max_cost is not None
                        and total_cost >= request.budget.max_cost
                    )
                )
                if budget_hit:
                    outcome = ParserSampleOutcome(
                        sample_id=sample.sample_id,
                        parser_version=parser_version,
                        succeeded=False,
                        error_code=ErrorCode.EVAL_BUDGET_EXCEEDED,
                    )
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.SAMPLE,
                            ref_id=sample.sample_id,
                            code=ErrorCode.EVAL_BUDGET_EXCEEDED,
                            retryable=False,
                        )
                    )
                elif self._parser_runner is not None:
                    outcome = self._parser_runner(sample, parser_version, request)
                else:
                    outcome = ParserSampleOutcome(
                        sample_id=sample.sample_id,
                        parser_version=parser_version,
                        succeeded=True,
                        page_timings_ms=[50.0],
                        predicted_fields=dict(sample.gold_fields),
                        predicted_tiers=dict(sample.gold_tiers),
                        rendered_ok_fields=set(sample.gold_fields.keys()),
                    )

                calls_used += 1
                pages_used += max(1, len(outcome.page_timings_ms))
                total_cost += outcome.cost
                if not outcome.succeeded and outcome.error_code is not None and not budget_hit:
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.SAMPLE,
                            ref_id=sample.sample_id,
                            code=outcome.error_code,
                            retryable=False,
                        )
                    )
                outcomes_by_sample[sample.sample_id] = outcome

            item, cov = aggregate_parser_metrics(
                parser_version=parser_version,
                samples=samples,
                outcomes_by_sample=outcomes_by_sample,
            )
            parser_items.append(item)
            total_attempted += cov.attempted
            total_paired += cov.paired
            total_failed += cov.failed

        paired_delta: dict[str, float | None] = {}
        if len(parser_items) >= 2:
            base = parser_items[0]
            cand = parser_items[-1]
            if (
                base.field_f1 is not None
                and cand.field_f1 is not None
                and base.field_f1.value is not None
                and cand.field_f1.value is not None
            ):
                paired_delta["field_f1"] = round(cand.field_f1.value - base.field_f1.value, 6)
            if (
                base.fill_accuracy is not None
                and cand.fill_accuracy is not None
                and base.fill_accuracy.value is not None
                and cand.fill_accuracy.value is not None
            ):
                paired_delta["fill_accuracy"] = round(
                    cand.fill_accuracy.value - base.fill_accuracy.value, 6
                )

        status = self._resolve_eval_task_status(
            attempted=total_attempted, paired=total_paired, failed=total_failed
        )
        return EvalReport(
            task_id=task_id,
            eval_kind=TaskKind.PARSER_EVAL,
            status=status,
            gate_mode=GateMode.REPORT_ONLY,
            gate_status=GateStatus.NOT_APPLICABLE,
            total_score=None,
            coverage=EvalCoverage(
                attempted=total_attempted,
                paired=total_paired,
                failed=total_failed,
            ),
            parser_items=parser_items,
            paired_delta=paired_delta,
            total_cost=total_cost,
            currency=request.budget.currency,
            reasons=reasons,
            errors=errors,
        )

    def _run_llm_eval(self, *, task_id: str, request: EvalRequest) -> EvalReport:
        frozen = self._resolve_frozen_dataset(request)
        dataset_sensitivity = (
            frozen.sensitivity_level
            if frozen is not None
            else (
                request.dataset.sensitivity_level
                if request.dataset is not None
                else SensitivityLevel.SENSITIVE
            )
        )

        # Hard block: external LLM-as-a-Judge is forbidden for SENSITIVE data.
        enforce_eval_judge_egress(
            dataset_sensitivity,
            allow_external_judge=self._allow_external_judge,
            ref_id=task_id,
        )

        if request.llm_eval_mode == LlmEvalMode.REGRESSION and frozen is None:
            raise ApdContractError(
                ErrorCode.EVAL_DATASET_INVALID,
                "REGRESSION requires registered frozen dataset samples",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=task_id,
                        code=ErrorCode.EVAL_DATASET_INVALID,
                        retryable=False,
                    )
                ],
            )

        samples = list(frozen.samples) if frozen is not None else []
        has_gold = request.llm_eval_mode == LlmEvalMode.REGRESSION and frozen is not None

        llm_items: list[LlmEvalItem] = []
        errors: list[ErrorItem] = []
        reasons: list[str] = []
        if request.gate_mode != GateMode.REPORT_ONLY:
            reasons.append("WAVE1_FORCED_REPORT_ONLY")

        total_attempted = 0
        total_paired = 0
        total_failed = 0
        total_cost = Decimal("0.000000")
        calls_used = 0

        for combo in request.matrix:
            combo_key = (
                f"{combo.parser_version}|{combo.prompt_version}|"
                f"{combo.model_name}|{combo.purpose.value}"
            )
            outcomes_by_sample: dict[str, LlmSampleOutcome] = {}

            eval_units: list[EvalSampleSpec] = samples
            if not eval_units and request.llm_eval_mode == LlmEvalMode.ONLINE:
                # Online single-call mode when no frozen dataset is attached.
                if self._llm_runner is not None:
                    online_outcome = self._llm_runner(None, combo_key, request)
                else:
                    online_outcome = LlmSampleOutcome(
                        sample_id="online-sample-1",
                        combination_key=combo_key,
                        succeeded=True,
                    )
                eval_units = [
                    EvalSampleSpec(
                        sample_id=online_outcome.sample_id,
                        sample_ref=online_outcome.sample_id,
                        sensitivity_level=dataset_sensitivity,
                        split="LIVE",  # type: ignore[arg-type]
                        input_ref=self._placeholder_source_ref(dataset_sensitivity),
                        sample_hash="0" * 64,
                    )
                ]
                outcomes_by_sample[online_outcome.sample_id] = online_outcome

            for sample in eval_units:
                if sample.sample_id in outcomes_by_sample:
                    outcome = outcomes_by_sample[sample.sample_id]
                else:
                    budget_hit = (
                        request.budget.max_calls is not None
                        and calls_used >= request.budget.max_calls
                    ) or (
                        request.budget.max_cost is not None
                        and total_cost >= request.budget.max_cost
                    )
                    if budget_hit:
                        outcome = LlmSampleOutcome(
                            sample_id=sample.sample_id,
                            combination_key=combo_key,
                            succeeded=False,
                            error_code=ErrorCode.EVAL_BUDGET_EXCEEDED,
                        )
                        errors.append(
                            ErrorItem(
                                scope=ErrorScope.SAMPLE,
                                ref_id=sample.sample_id,
                                code=ErrorCode.EVAL_BUDGET_EXCEEDED,
                                retryable=False,
                            )
                        )
                    elif self._llm_runner is not None:
                        outcome = self._llm_runner(sample, combo_key, request)
                    else:
                        outcome = LlmSampleOutcome(
                            sample_id=sample.sample_id,
                            combination_key=combo_key,
                            succeeded=True,
                            predictions=dict(sample.gold_fields),
                        )

                calls_used += 1
                total_cost += outcome.cost
                if not outcome.succeeded and outcome.error_code is not None and (
                    outcome.error_code != ErrorCode.EVAL_BUDGET_EXCEEDED
                ):
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.SAMPLE,
                            ref_id=sample.sample_id,
                            code=outcome.error_code,
                            retryable=False,
                        )
                    )
                outcomes_by_sample[sample.sample_id] = outcome

            item, cov = aggregate_llm_metrics(
                combination_key=combo_key,
                parser_version=combo.parser_version,
                prompt_version=combo.prompt_version,
                model_name=combo.model_name,
                purpose=combo.purpose,
                samples=eval_units,
                outcomes_by_sample=outcomes_by_sample,
                has_gold=has_gold,
            )
            llm_items.append(item)
            total_attempted += cov.attempted
            total_paired += cov.paired
            total_failed += cov.failed

        valid_scores = [it.total_score for it in llm_items if it.total_score is not None]
        run_total_score = (
            min(valid_scores) if len(valid_scores) == len(llm_items) and valid_scores else None
        )
        status = self._resolve_eval_task_status(
            attempted=total_attempted, paired=total_paired, failed=total_failed
        )

        # Wave 1 is strictly REPORT_ONLY: gate_status never blocks execution.
        return EvalReport(
            task_id=task_id,
            eval_kind=TaskKind.LLM_EVAL,
            status=status,
            gate_mode=GateMode.REPORT_ONLY,
            gate_status=GateStatus.NOT_APPLICABLE,
            total_score=run_total_score,
            coverage=EvalCoverage(
                attempted=total_attempted,
                paired=total_paired,
                failed=total_failed,
            ),
            llm_items=llm_items,
            total_cost=total_cost,
            currency=request.budget.currency,
            reasons=reasons,
            errors=errors,
        )

    @staticmethod
    def _resolve_eval_task_status(*, attempted: int, paired: int, failed: int) -> TaskStatus:
        if attempted == 0:
            return TaskStatus.FAILED
        if failed == 0:
            return TaskStatus.SUCCEEDED
        if paired > 0:
            return TaskStatus.PARTIAL_SUCCESS
        return TaskStatus.FAILED

    @staticmethod
    def _placeholder_source_ref(sensitivity: SensitivityLevel) -> SourceRef:
        return SourceRef(
            object_id="obj-online",
            version_id="v1",
            sha256="0" * 64,
            media_type="application/json",
            sensitivity_level=sensitivity,
        )


__all__ = [
    "LlmRunnerFn",
    "LocalEvaluationService",
    "ParserRunnerFn",
]
