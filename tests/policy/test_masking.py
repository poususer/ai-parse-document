"""Unit tests for PII placeholder masking round-trip and strict restoration rejection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from apd.contracts import ApdContractError, ErrorCode, ModelPurpose, SensitivityLevel
from apd.policy import (
    MAX_MASK_TTL_SECONDS,
    InMemoryEncryptedMaskStore,
    MaskingItemInput,
    OutboundResponseItem,
    PiiMasker,
)


def _sample_items(sha: str = "a" * 64) -> list[MaskingItemInput]:
    return [
        MaskingItemInput(
            field_path="company.legal_name",
            value="SYNTHETIC EXAMPLE LOGISTICS LLC",
            doc_id="doc-1",
            page=1,
            element_id="el-1",
            span_start=12,
            span_end=43,
            source_sha256=sha,
            evidence_snippet="Legal Name: SYNTHETIC EXAMPLE LOGISTICS LLC",
        ),
        MaskingItemInput(
            field_path="company.ein",
            value="00-0000001",
            doc_id="doc-1",
            page=1,
            element_id="el-2",
            span_start=49,
            span_end=59,
            source_sha256=sha,
            evidence_snippet="EIN: 00-0000001",
        ),
    ]


def test_pii_masking_round_trip_and_encrypted_one_time_store() -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    store = InMemoryEncryptedMaskStore()
    masker = PiiMasker(store=store, now_fn=lambda: now)
    sha = "a" * 64

    bundle = masker.mask(
        task_id="task-1",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=_sample_items(sha),
        company_id="comp-1",
    )

    assert len(bundle.items) == 2
    assert store.has_key(bundle.call_id)
    # Outbound payload must contain opaque placeholders only (never raw PII or persistent IDs)
    serialized = bundle.model_dump_json()
    assert "SYNTHETIC EXAMPLE LOGISTICS LLC" not in serialized
    assert "00-0000001" not in serialized
    assert "doc-1" not in serialized
    assert "el-1" not in serialized

    response_items = [
        OutboundResponseItem(
            field_path=it.field_path,
            placeholder=it.placeholder,
            doc_alias=it.doc_alias,
            page=it.page,
            element_alias=it.element_alias,
            snippet_placeholder=it.snippet_placeholder,
        )
        for it in bundle.items
    ]
    restored = masker.restore(
        call_id=bundle.call_id,
        task_id="task-1",
        purpose=ModelPurpose.EXTRACT,
        response_items=response_items,
        current_source_hashes={"doc-1": sha},
        company_id="comp-1",
        ir_text_verifier=lambda doc_id, page, el_id, val: True,
    )

    assert [r.value for r in restored] == ["SYNTHETIC EXAMPLE LOGISTICS LLC", "00-0000001"]
    assert [r.doc_id for r in restored] == ["doc-1", "doc-1"]
    assert [r.element_id for r in restored] == ["el-1", "el-2"]
    # Store entry must be destroyed immediately after one-time consumption
    assert not store.has_key(bundle.call_id)

    # Replay attempt must be rejected
    with pytest.raises(ApdContractError) as exc_replay:
        masker.restore(
            call_id=bundle.call_id,
            task_id="task-1",
            purpose=ModelPurpose.EXTRACT,
            response_items=response_items,
            current_source_hashes={"doc-1": sha},
            company_id="comp-1",
        )
    assert exc_replay.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_pii_masking_rejects_expired_missing_and_tampered_mappings() -> None:
    clock = [datetime(2026, 12, 12, 12, 0, tzinfo=UTC)]
    store = InMemoryEncryptedMaskStore()
    masker = PiiMasker(store=store, now_fn=lambda: clock[0])
    sha = "b" * 64

    # TTL > 10 minutes (600s) is rejected
    with pytest.raises(ApdContractError) as exc_ttl:
        masker.mask(
            task_id="task-ttl",
            purpose=ModelPurpose.EXTRACT,
            sensitivity_level=SensitivityLevel.SENSITIVE,
            items=_sample_items(sha),
            company_id="comp-1",
            ttl_seconds=MAX_MASK_TTL_SECONDS + 1,
        )
    assert exc_ttl.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # Missing call_id is rejected
    with pytest.raises(ApdContractError) as exc_missing:
        masker.restore(
            call_id="call-missing",
            task_id="task-1",
            purpose=ModelPurpose.EXTRACT,
            response_items=[],
            current_source_hashes={"doc-1": sha},
            company_id="comp-1",
        )
    assert exc_missing.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # Expired mapping is rejected when clock advances past expires_at
    bundle_exp = masker.mask(
        task_id="task-exp",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=_sample_items(sha),
        uploaded_by="user-1",
        batch_id="batch-1",
        binding_revision=0,
        ttl_seconds=300,
    )
    resp_exp = [
        OutboundResponseItem(
            field_path=it.field_path,
            placeholder=it.placeholder,
            doc_alias=it.doc_alias,
            page=it.page,
            element_alias=it.element_alias,
            snippet_placeholder=it.snippet_placeholder,
        )
        for it in bundle_exp.items
    ]
    clock[0] = clock[0] + timedelta(seconds=301)
    with pytest.raises(ApdContractError) as exc_expired:
        masker.restore(
            call_id=bundle_exp.call_id,
            task_id="task-exp",
            purpose=ModelPurpose.EXTRACT,
            response_items=resp_exp,
            current_source_hashes={"doc-1": sha},
            uploaded_by="user-1",
            batch_id="batch-1",
            binding_revision=0,
        )
    assert exc_expired.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # Tampered ciphertext in store is rejected
    bundle_tamper = masker.mask(
        task_id="task-tamper",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=_sample_items(sha),
        company_id="comp-1",
    )
    store.corrupt_for_test(bundle_tamper.call_id, b"tampered-ciphertext")
    with pytest.raises(ApdContractError) as exc_tamper:
        masker.restore(
            call_id=bundle_tamper.call_id,
            task_id="task-tamper",
            purpose=ModelPurpose.EXTRACT,
            response_items=[],
            current_source_hashes={"doc-1": sha},
            company_id="comp-1",
        )
    assert exc_tamper.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_pii_masking_rejects_splicing_cross_field_cross_location_and_hash_drift() -> None:
    masker = PiiMasker()
    sha = "c" * 64

    # 1. Cross-field reuse
    bundle = masker.mask(
        task_id="task-cross",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=_sample_items(sha),
        company_id="comp-1",
    )
    first, second = bundle.items[0], bundle.items[1]
    with pytest.raises(ApdContractError) as exc_field:
        masker.restore(
            call_id=bundle.call_id,
            task_id="task-cross",
            purpose=ModelPurpose.EXTRACT,
            response_items=[
                OutboundResponseItem(
                    field_path=second.field_path,  # swapped field_path!
                    placeholder=first.placeholder,
                    doc_alias=first.doc_alias,
                    page=first.page,
                    element_alias=first.element_alias,
                    snippet_placeholder=first.snippet_placeholder,
                )
            ],
            current_source_hashes={"doc-1": sha},
            company_id="comp-1",
        )
    assert exc_field.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # 2. Spliced / concatenated placeholder
    bundle2 = masker.mask(
        task_id="task-splice",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=_sample_items(sha),
        company_id="comp-1",
    )
    item0 = bundle2.items[0]
    with pytest.raises(ApdContractError) as exc_splice:
        masker.restore(
            call_id=bundle2.call_id,
            task_id="task-splice",
            purpose=ModelPurpose.EXTRACT,
            response_items=[
                OutboundResponseItem(
                    field_path=item0.field_path,
                    placeholder=f"{item0.placeholder} EXTRA",
                    doc_alias=item0.doc_alias,
                    page=item0.page,
                    element_alias=item0.element_alias,
                    snippet_placeholder=item0.snippet_placeholder,
                )
            ],
            current_source_hashes={"doc-1": sha},
            company_id="comp-1",
        )
    assert exc_splice.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # 3. Cross-location reuse (wrong page)
    bundle3 = masker.mask(
        task_id="task-loc",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=_sample_items(sha),
        company_id="comp-1",
    )
    item0 = bundle3.items[0]
    with pytest.raises(ApdContractError) as exc_loc:
        masker.restore(
            call_id=bundle3.call_id,
            task_id="task-loc",
            purpose=ModelPurpose.EXTRACT,
            response_items=[
                OutboundResponseItem(
                    field_path=item0.field_path,
                    placeholder=item0.placeholder,
                    doc_alias=item0.doc_alias,
                    page=item0.page + 1,
                    element_alias=item0.element_alias,
                    snippet_placeholder=item0.snippet_placeholder,
                )
            ],
            current_source_hashes={"doc-1": sha},
            company_id="comp-1",
        )
    assert exc_loc.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # 4. Source SHA-256 drift
    bundle4 = masker.mask(
        task_id="task-hash",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=_sample_items(sha),
        company_id="comp-1",
    )
    item0 = bundle4.items[0]
    with pytest.raises(ApdContractError) as exc_hash:
        masker.restore(
            call_id=bundle4.call_id,
            task_id="task-hash",
            purpose=ModelPurpose.EXTRACT,
            response_items=[
                OutboundResponseItem(
                    field_path=item0.field_path,
                    placeholder=item0.placeholder,
                    doc_alias=item0.doc_alias,
                    page=item0.page,
                    element_alias=item0.element_alias,
                    snippet_placeholder=item0.snippet_placeholder,
                )
            ],
            current_source_hashes={"doc-1": "d" * 64},
            company_id="comp-1",
        )
    assert exc_hash.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # 5. Non-whitelisted PII field and JUDGE blocked on mask()
    with pytest.raises(ApdContractError) as exc_non_wl:
        masker.mask(
            task_id="task-wl",
            purpose=ModelPurpose.EXTRACT,
            sensitivity_level=SensitivityLevel.SENSITIVE,
            items=[
                MaskingItemInput(
                    field_path="people.owner.ssn",
                    value="000-00-0001",
                    doc_id="doc-1",
                    page=1,
                    element_id="el-1",
                    span_start=0,
                    span_end=11,
                    source_sha256=sha,
                )
            ],
            company_id="comp-1",
        )
    assert exc_non_wl.value.code == ErrorCode.POLICY_EGRESS_DENIED
