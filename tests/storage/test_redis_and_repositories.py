"""Live Redis coordination, encrypted PII mask, audit chain, and idempotency tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ErrorCode,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
)
from apd.storage import (
    AuditLogRepository,
    IdempotencyRepository,
    RedisCoordinationStore,
    RedisKeys,
    hmac_digest,
    session_scope,
    sha256_bytes,
)
from apd.storage.models import UserModel


def test_redis_cache_pubsub_mask_ratelimit_and_circuit(
    redis_store: RedisCoordinationStore,
) -> None:
    assert redis_store.ping() is True
    task_id = str(uuid.uuid4())
    snap = TaskSnapshot(
        task_id=task_id,
        kind=TaskKind.PARSE,
        status=TaskStatus.RUNNING,
        stage=TaskStage.PARSE,
        completed_units=1,
        total_units=3,
        revision=2,
        last_event_id="2",
    )
    redis_store.cache_task_snapshot(snap)
    loaded = redis_store.get_cached_task_snapshot(task_id)
    assert loaded == snap
    assert 1 <= int(redis_store._client.ttl(RedisKeys.task(task_id))) <= 60

    done_snap = snap.model_copy(update={"status": TaskStatus.SUCCEEDED, "completed_units": 3})
    redis_store.cache_task_snapshot(done_snap)
    assert int(redis_store._client.ttl(RedisKeys.task(task_id))) > 60

    pubsub = redis_store.subscribe_task_events(task_id)
    try:
        redis_store.publish_event_seq(task_id, 5)
        msg = None
        for _ in range(5):
            msg = pubsub.get_message(timeout=0.5)
            if msg is not None:
                break
        assert msg is not None
        assert msg["data"] == b"5"
    finally:
        pubsub.close()

    # Encrypted PII mask mapping: single-use pop and fail-closed on miss/expiry.
    secret = "test-local-encryption-key-32bytes"
    call_id = str(uuid.uuid4())
    mapping = {"<PII_NAME_1>": "Synthetic Holder A"}
    redis_store.put_mask_mapping(call_id, mapping, encryption_key=secret, ttl_seconds=120)
    raw_stored = redis_store._client.get(RedisKeys.mask(call_id))
    assert isinstance(raw_stored, bytes)
    assert b"Synthetic Holder A" not in raw_stored

    popped = redis_store.pop_mask_mapping(call_id, encryption_key=secret)
    assert popped == mapping
    assert redis_store.pop_mask_mapping(call_id, encryption_key=secret) is None

    # Rate limiter.
    scope = f"user:{uuid.uuid4().hex[:8]}"
    assert redis_store.check_rate_limit(scope, limit=2, window_seconds=60)[0] is True
    assert redis_store.check_rate_limit(scope, limit=2, window_seconds=60)[0] is True
    assert redis_store.check_rate_limit(scope, limit=2, window_seconds=60)[0] is False

    # Circuit breaker opens on 5th failure in 60s.
    provider = f"ext-{uuid.uuid4().hex[:8]}"
    for _ in range(4):
        assert redis_store.record_circuit_failure(provider, threshold=5) is False
        assert redis_store.is_circuit_open(provider) is False
    assert redis_store.record_circuit_failure(provider, threshold=5) is True
    assert redis_store.is_circuit_open(provider) is True
    redis_store.reset_circuit(provider)
    assert redis_store.is_circuit_open(provider) is False


def test_audit_hash_chain_and_idempotency_lifecycle(
    pg_session_factory: sessionmaker[Session],
    seed_test_user: UserModel,
) -> None:
    audit_repo = AuditLogRepository()
    idem_repo = IdempotencyRepository()

    with session_scope(pg_session_factory) as session:
        first = audit_repo.append(
            session,
            request_id=uuid.uuid4(),
            actor_id=seed_test_user.id,
            action=AuditAction.BATCH_CREATED.value,
            resource_type="upload_batch",
            resource_id=uuid.uuid4(),
            decision="ALLOW",
            context={"purpose": "ingest"},
        )
        second = audit_repo.append(
            session,
            request_id=uuid.uuid4(),
            actor_id=seed_test_user.id,
            action=AuditAction.BATCH_SEALED.value,
            resource_type="upload_batch",
            resource_id=first.resource_id,
            decision="ALLOW",
            context={"route": "LOCAL"},
        )
        assert second.seq > first.seq
        assert second.prev_hash == first.entry_hash

    key_digest = hmac_digest("test-hmac-key", f"idem-{uuid.uuid4().hex}")
    req_digest = sha256_bytes(b'{"display_name":"Synthetic Corp"}')
    other_req_digest = sha256_bytes(b'{"display_name":"Other Corp"}')
    expires = datetime.now(UTC) + timedelta(hours=24)
    res_id = uuid.uuid4()

    with session_scope(pg_session_factory) as session:
        started = idem_repo.begin_or_replay(
            session,
            user_id=seed_test_user.id,
            method="POST",
            route="/api/v1/companies",
            key_digest=key_digest,
            request_digest=req_digest,
            expires_at=expires,
        )
        assert started.outcome == "NEW"
        record_id = started.record_id

    # In-progress replay raises REQ_IN_PROGRESS.
    with pytest.raises(ApdContractError) as in_prog, session_scope(pg_session_factory) as session:
        idem_repo.begin_or_replay(
            session,
            user_id=seed_test_user.id,
            method="POST",
            route="/api/v1/companies",
            key_digest=key_digest,
            request_digest=req_digest,
            expires_at=expires,
        )
    assert in_prog.value.code == ErrorCode.REQ_IN_PROGRESS

    with session_scope(pg_session_factory) as session:
        idem_repo.complete(
            session,
            record_id=record_id,
            resource_id=res_id,
            response_status=201,
            response_ref={"company_id": str(res_id)},
        )

    # Completed replay returns stored resource_id & response_ref.
    with session_scope(pg_session_factory) as session:
        replayed = idem_repo.begin_or_replay(
            session,
            user_id=seed_test_user.id,
            method="POST",
            route="/api/v1/companies",
            key_digest=key_digest,
            request_digest=req_digest,
            expires_at=expires,
        )
        assert replayed.outcome == "REPLAY"
        assert replayed.resource_id == res_id
        assert replayed.response_status == 201

    # Different payload with same key raises REQ_IDEMPOTENCY_CONFLICT.
    with pytest.raises(ApdContractError) as conflict, session_scope(pg_session_factory) as session:
        idem_repo.begin_or_replay(
            session,
            user_id=seed_test_user.id,
            method="POST",
            route="/api/v1/companies",
            key_digest=key_digest,
            request_digest=other_req_digest,
            expires_at=expires,
        )
    assert conflict.value.code == ErrorCode.REQ_IDEMPOTENCY_CONFLICT
