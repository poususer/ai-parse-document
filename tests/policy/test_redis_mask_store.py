"""Live Redis encrypted PII mask store and expiry rejection tests."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime

import pytest

from apd.contracts import ApdContractError, ErrorCode, ModelPurpose, SensitivityLevel
from apd.policy import (
    MaskingItemInput,
    OutboundResponseItem,
    PiiMasker,
    RedisEncryptedMaskStore,
)
from apd.storage import RedisCoordinationStore


def test_redis_encrypted_mask_store_roundtrip_and_expiry_rejection(
    redis_store: RedisCoordinationStore,
) -> None:
    store = RedisEncryptedMaskStore(redis_store._client)
    masker = PiiMasker(store=store)
    sha = "d" * 64
    items = [
        MaskingItemInput(
            field_path="company.legal_name",
            value="SYNTHETIC REDIS LOGISTICS LLC",
            doc_id="doc-r1",
            page=1,
            element_id="el-r1",
            span_start=0,
            span_end=29,
            source_sha256=sha,
            evidence_snippet="SYNTHETIC REDIS LOGISTICS LLC",
        )
    ]

    bundle = masker.mask(
        task_id=f"task-{uuid.uuid4().hex[:8]}",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=items,
        company_id="comp-r1",
        ttl_seconds=120,
    )
    assert store.has_key(bundle.call_id)
    raw_bytes = redis_store._client.get(f"apd:v1:mask:{bundle.call_id}")
    assert isinstance(raw_bytes, bytes)
    assert b"SYNTHETIC REDIS LOGISTICS LLC" not in raw_bytes

    resp_items = [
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
        task_id=bundle.task_id,
        purpose=ModelPurpose.EXTRACT,
        response_items=resp_items,
        current_source_hashes={"doc-r1": sha},
        company_id="comp-r1",
    )
    assert restored[0].value == "SYNTHETIC REDIS LOGISTICS LLC"
    assert not store.has_key(bundle.call_id)

    # Expired key in Redis (1s TTL) must be rejected on restoration.
    # Share the same clock between PiiMasker and RedisEncryptedMaskStore so
    # (expires_at - now) is exactly 1.0s and math.ceil(remaining) stays 1s.
    now = datetime.now(UTC)
    short_masker = PiiMasker(
        store=RedisEncryptedMaskStore(redis_store._client, now_fn=lambda: now),
        now_fn=lambda: now,
    )
    exp_bundle = short_masker.mask(
        task_id=f"task-exp-{uuid.uuid4().hex[:8]}",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        items=items,
        company_id="comp-r1",
        ttl_seconds=1,
    )
    time.sleep(1.25)
    assert not store.has_key(exp_bundle.call_id)
    with pytest.raises(ApdContractError) as exc_exp:
        short_masker.restore(
            call_id=exp_bundle.call_id,
            task_id=exp_bundle.task_id,
            purpose=ModelPurpose.EXTRACT,
            response_items=[
                OutboundResponseItem(
                    field_path=it.field_path,
                    placeholder=it.placeholder,
                    doc_alias=it.doc_alias,
                    page=it.page,
                    element_alias=it.element_alias,
                    snippet_placeholder=it.snippet_placeholder,
                )
                for it in exp_bundle.items
            ],
            current_source_hashes={"doc-r1": sha},
            company_id="comp-r1",
        )
    assert exc_exp.value.code == ErrorCode.POLICY_EGRESS_DENIED
