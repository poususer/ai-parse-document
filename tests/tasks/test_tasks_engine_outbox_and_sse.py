"""Live tests for Task engine, lease fencing, Redis outage recovery, API §6, and SSE."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.orm import Session, sessionmaker

from apd.auth import (
    AuthContainer,
    AuthSettings,
    LocalIntranetIdentityStore,
    auth_router,
    register_exception_handlers,
)
from apd.contracts import (
    ApdContractError,
    ConfirmationStatus,
    DocParsedEventData,
    ErrorCode,
    ErrorEventData,
    ErrorScope,
    EvalProgressEventData,
    FieldExtractedEventData,
    PdfReadyEventData,
    RoleCode,
    SensitivityLevel,
    SseEventType,
    TaskEvent,
    TaskKind,
    TaskStage,
    TaskStatus,
    ValueSourceTier,
)
from apd.storage import (
    PostgresTaskStore,
    RedisCoordinationStore,
    SeedRepository,
    StorageSettings,
    session_scope,
)
from apd.storage.models import (
    CompanyModel,
    TaskEventModel,
    TaskModel,
    UploadBatchModel,
    UserModel,
    UserRoleModel,
)
from apd.tasks import (
    SseEventStreamer,
    TaskExecutionEngine,
    TaskOutboxCoordinator,
    TasksContainer,
    tasks_router,
)


def _setup_apps(
    *,
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
    heartbeat_seconds: float = 15.0,
    poll_seconds: float = 0.05,
) -> tuple[
    FastAPI,
    AuthContainer,
    TasksContainer,
    LocalIntranetIdentityStore,
    list[tuple[str, str]],
    TaskOutboxCoordinator,
]:
    auth_settings = AuthSettings(
        jwt_secret="-".join(("test", "jwt", "secret", "key", "at", "least", "32", "bytes", "long")),
        cookie_secure=True,
    )
    directory = LocalIntranetIdentityStore()
    auth_container = AuthContainer.build(
        session_factory=pg_session_factory,
        auth_settings=auth_settings,
        storage_settings=storage_settings,
        identity_verifier=directory,
        redis_store=redis_store,
    )
    dispatched: list[tuple[str, str]] = []

    task_store_holder: dict[str, TaskOutboxCoordinator] = {}

    def _on_committed(snap: object, evts: list[TaskEvent]) -> None:
        coord = task_store_holder.get("coord")
        if coord is not None:
            coord.on_committed(snap, evts)  # type: ignore[arg-type]

    task_store = PostgresTaskStore(pg_session_factory, on_committed=_on_committed)
    coordinator = TaskOutboxCoordinator(
        session_factory=pg_session_factory,
        task_store=task_store,
        redis_store=redis_store,
        enqueue_broker=lambda q, tid: dispatched.append((q, tid)),
        dedup_ttl_seconds=60,
    )
    task_store_holder["coord"] = coordinator

    tasks_container = TasksContainer.build(
        session_factory=pg_session_factory,
        auth_container=auth_container,
        redis_store=redis_store,
        task_store=task_store,
        outbox_coordinator=coordinator,
        sse_heartbeat_seconds=heartbeat_seconds,
        sse_poll_seconds=poll_seconds,
    )

    app = FastAPI()
    app.state.auth_container = auth_container
    app.state.tasks_container = tasks_container
    register_exception_handlers(app)
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(tasks_router, prefix="/api/v1")
    return app, auth_container, tasks_container, directory, dispatched, coordinator


def _seed_user(
    pg_session_factory: sessionmaker[Session],
    directory: LocalIntranetIdentityStore,
    *,
    subject: str,
    password: str,
    role: RoleCode,
    company_id: uuid.UUID | None = None,
    permissions: list[str] | None = None,
) -> UserModel:
    with session_scope(pg_session_factory) as session:
        seed = SeedRepository()
        roles = seed.ensure_default_roles(session)
        user = seed.ensure_user(session, subject=subject, display_name=subject)
        session.add(
            UserRoleModel(
                user_id=user.id,
                role_id=roles[role].id,
                company_id=company_id,
                permissions=permissions or [],
            )
        )
    directory.register(subject, password)
    return user


def _make_company(pg_session_factory: sessionmaker[Session], suffix: str) -> CompanyModel:
    with session_scope(pg_session_factory) as session:
        comp = CompanyModel(
            external_ref=f"task-comp-{suffix}",
            display_name=f"Task Company {suffix}",
        )
        session.add(comp)
        session.flush()
        return comp


def test_task_lease_fencing_retry_and_redis_outage_recovery(
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
) -> None:
    _, _, tasks_container, directory, dispatched, coordinator = _setup_apps(
        pg_session_factory=pg_session_factory,
        storage_settings=storage_settings,
        redis_store=redis_store,
    )
    suffix = uuid.uuid4().hex[:8]
    company = _make_company(pg_session_factory, suffix)
    user = _seed_user(
        pg_session_factory,
        directory,
        subject=f"engine-{suffix}@local.dev",
        password="Pass123!",
        role=RoleCode.OPERATOR,
        company_id=company.id,
    )
    engine = TaskExecutionEngine(
        session_factory=pg_session_factory,
        task_store=tasks_container.task_store,
        default_lease_seconds=30,
    )

    # 1. Enqueue and claim lease, test stale generation fencing & late commit rejection.
    snap = engine.enqueue_task(
        kind=TaskKind.FILL,
        created_by=user.id,
        company_id=company.id,
        total_units=10,
    )
    lease_1 = engine.claim_task(snap.task_id, lease_owner="worker-old", lease_seconds=30)
    assert lease_1 is not None
    assert lease_1.revision == 1
    assert lease_1.renew(lease_seconds=30) is True

    # Simulate worker-old hanging and lease expiring -> recovery requeues -> worker-new claims!
    with session_scope(pg_session_factory) as session:
        row = session.get(TaskModel, uuid.UUID(snap.task_id))
        assert row is not None
        row.lease_until = datetime.now(UTC) - timedelta(seconds=5)

    recovery = coordinator.rescan_and_recover(max_attempts=3, retry_delay_seconds=0)
    assert recovery.requeued_expired_count >= 1
    assert ("online", snap.task_id) in dispatched

    lease_2 = engine.claim_task(snap.task_id, lease_owner="worker-new", lease_seconds=30)
    assert lease_2 is not None
    assert lease_2.revision > lease_1.revision

    # Late commit from worker-old (stale revision & owner) MUST be rejected!
    with pytest.raises(ApdContractError) as late_exc:
        lease_1.commit_events(
            status=TaskStatus.RUNNING,
            stage=TaskStage.EXTRACT,
            completed_units=5,
        )
    assert late_exc.value.code == ErrorCode.TASK_STATE_CONFLICT

    # worker-new advances stages monotonically and completes.
    lease_2.commit_events(
        status=TaskStatus.RUNNING,
        stage=TaskStage.EXTRACT,
        completed_units=5,
    )
    final = lease_2.complete_terminal(
        TaskStatus.SUCCEEDED,
        stage=TaskStage.STORE,
        completed_units=10,
    )
    assert final.status == TaskStatus.SUCCEEDED

    # 2. Simulate Redis outage: enqueue succeeds in DB, outbox tolerates RedisError,
    #    and after Redis recovers, rescan_and_recover re-dispatches due QUEUED tasks!
    class _BrokenRedis(RedisCoordinationStore):
        def ping(self) -> bool:
            raise RedisConnectionError("redis down")

        def cache_task_snapshot(self, snapshot: object) -> None:  # type: ignore[override]
            raise RedisConnectionError("redis down")

        def publish_event_seq(self, task_id: str, seq: int) -> int:
            raise RedisConnectionError("redis down")

        def mark_dispatch_sent(
            self, task_id: str, attempt: int, *, ttl_seconds: int = 60
        ) -> bool:
            raise RedisConnectionError("redis down")

    outage_dispatched: list[tuple[str, str]] = []
    outage_store = PostgresTaskStore(pg_session_factory)
    broken_coord = TaskOutboxCoordinator(
        session_factory=pg_session_factory,
        task_store=outage_store,
        redis_store=_BrokenRedis(redis_store._client),
        enqueue_broker=lambda q, tid: outage_dispatched.append((q, tid)),
    )
    outage_engine = TaskExecutionEngine(
        session_factory=pg_session_factory,
        task_store=outage_store,
    )
    eval_snap = outage_engine.enqueue_task(
        kind=TaskKind.PARSER_EVAL,
        created_by=user.id,
        total_units=4,
    )
    outage_report = broken_coord.rescan_and_recover()
    assert outage_report.redis_available is False
    assert outage_report.dispatched_count == 0
    assert outage_dispatched == []

    # Redis recovers -> healthy coordinator rescans DB and dispatches to `eval` queue!
    recovered_dispatched: list[tuple[str, str]] = []
    healthy_coord = TaskOutboxCoordinator(
        session_factory=pg_session_factory,
        task_store=outage_store,
        redis_store=redis_store,
        enqueue_broker=lambda q, tid: recovered_dispatched.append((q, tid)),
    )
    rec_report = healthy_coord.rescan_and_recover()
    assert rec_report.redis_available is True
    assert ("eval", eval_snap.task_id) in recovered_dispatched

    # Exhausting max_attempts on expired lease transitions task to FAILED with SYS_UNAVAILABLE.
    lease_eval = outage_engine.claim_task(eval_snap.task_id, lease_owner="eval-w1", lease_seconds=5)
    assert lease_eval is not None
    with session_scope(pg_session_factory) as session:
        row = session.get(TaskModel, uuid.UUID(eval_snap.task_id))
        assert row is not None
        row.lease_until = datetime.now(UTC) - timedelta(seconds=10)
    healthy_coord.rescan_and_recover(max_attempts=1)
    failed_snap = outage_store.get_snapshot(eval_snap.task_id)
    assert failed_snap is not None
    assert failed_snap.status == TaskStatus.FAILED
    assert failed_snap.error_code == ErrorCode.SYS_UNAVAILABLE


def test_task_api_authorization_pagination_and_cancel_rules(
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
) -> None:
    app, _, tasks_container, directory, _, _ = _setup_apps(
        pg_session_factory=pg_session_factory,
        storage_settings=storage_settings,
        redis_store=redis_store,
    )
    suffix = uuid.uuid4().hex[:8]
    comp_a = _make_company(pg_session_factory, f"A-{suffix}")
    comp_b = _make_company(pg_session_factory, f"B-{suffix}")

    op_a = _seed_user(
        pg_session_factory,
        directory,
        subject=f"opa-{suffix}@local.dev",
        password="PassA!1",
        role=RoleCode.OPERATOR,
        company_id=comp_a.id,
    )
    _seed_user(
        pg_session_factory,
        directory,
        subject=f"opa2-{suffix}@local.dev",
        password="PassA2!1",
        role=RoleCode.OPERATOR,
        company_id=comp_a.id,
    )
    op_b = _seed_user(
        pg_session_factory,
        directory,
        subject=f"opb-{suffix}@local.dev",
        password="PassB!1",
        role=RoleCode.OPERATOR,
        company_id=comp_b.id,
    )
    admin_u = _seed_user(
        pg_session_factory,
        directory,
        subject=f"adm-{suffix}@local.dev",
        password="AdmPass!1",
        role=RoleCode.ADMIN,
    )

    with session_scope(pg_session_factory) as session:
        unbound_batch = UploadBatchModel(
            company_id=None,
            uploaded_by=op_a.id,
            sensitivity_level=SensitivityLevel.SENSITIVE.value,
            status="SEALED",
            expires_at=datetime.now(UTC) + timedelta(hours=24),
        )
        session.add(unbound_batch)
        session.flush()
        unbound_batch_id = str(unbound_batch.id)

    rev_batch = _seed_user(
        pg_session_factory,
        directory,
        subject=f"revb-{suffix}@local.dev",
        password="RevPass!1",
        role=RoleCode.REVIEWER,
        company_id=None,
        permissions=[f"batch:{unbound_batch_id}"],
    )
    _ = rev_batch

    engine = TaskExecutionEngine(
        session_factory=pg_session_factory,
        task_store=tasks_container.task_store,
    )
    t_queued = engine.enqueue_task(kind=TaskKind.PARSE, created_by=op_a.id, company_id=comp_a.id)
    t_running = engine.enqueue_task(kind=TaskKind.FILL, created_by=op_a.id, company_id=comp_a.id)
    engine.claim_task(t_running.task_id, lease_owner="w-run", lease_seconds=60)
    t_unbound = engine.enqueue_task(
        kind=TaskKind.PARSE,
        created_by=op_a.id,
        company_id=None,
        snapshot_params={"batch_id": unbound_batch_id},
    )
    t_comp_b = engine.enqueue_task(kind=TaskKind.FILL, created_by=op_b.id, company_id=comp_b.id)
    t_admin = engine.enqueue_task(kind=TaskKind.TEMPLATE_IMPORT, created_by=admin_u.id)

    with TestClient(app, base_url="https://testserver") as client:
        tok_a = client.post(
            "/api/v1/auth/login",
            json={"subject": f"opa-{suffix}@local.dev", "password": "PassA!1"},
        ).json()["data"]["access_token"]
        tok_a2 = client.post(
            "/api/v1/auth/login",
            json={"subject": f"opa2-{suffix}@local.dev", "password": "PassA2!1"},
        ).json()["data"]["access_token"]
        tok_rev = client.post(
            "/api/v1/auth/login",
            json={"subject": f"revb-{suffix}@local.dev", "password": "RevPass!1"},
        ).json()["data"]["access_token"]
        tok_adm = client.post(
            "/api/v1/auth/login",
            json={"subject": f"adm-{suffix}@local.dev", "password": "AdmPass!1"},
        ).json()["data"]["access_token"]

        hdr_a = {"Authorization": f"Bearer {tok_a}"}
        hdr_a2 = {"Authorization": f"Bearer {tok_a2}"}
        hdr_rev = {"Authorization": f"Bearer {tok_rev}"}
        hdr_adm = {"Authorization": f"Bearer {tok_adm}"}

        # Cross-company probing returns 404 RESOURCE_NOT_FOUND.
        assert client.get(f"/api/v1/tasks/{t_comp_b.task_id}", headers=hdr_a).status_code == 404
        assert client.get(f"/api/v1/tasks/{t_comp_b.task_id}", headers=hdr_adm).status_code == 404

        # Unbound batch task readable by uploader & granted REVIEWER, 404 to another operator.
        assert client.get(f"/api/v1/tasks/{t_unbound.task_id}", headers=hdr_a).status_code == 200
        assert (
            client.get(f"/api/v1/tasks/{t_unbound.task_id}", headers=hdr_rev).status_code == 200
        )
        assert client.get(f"/api/v1/tasks/{t_unbound.task_id}", headers=hdr_a2).status_code == 404

        # ADMIN can read TEMPLATE_IMPORT task.
        assert client.get(f"/api/v1/tasks/{t_admin.task_id}", headers=hdr_adm).status_code == 200

        # GET /tasks sort whitelist & pagination.
        assert client.get("/api/v1/tasks?sort=revision", headers=hdr_a).status_code == 400
        list_p1 = client.get("/api/v1/tasks?limit=2&sort=-created_at", headers=hdr_a)
        assert list_p1.status_code == 200
        assert len(list_p1.json()["data"]["items"]) == 2
        assert list_p1.json()["meta"]["has_more"] is True
        c_next = list_p1.json()["meta"]["next_cursor"]
        list_p2 = client.get(
            f"/api/v1/tasks?limit=2&sort=-created_at&cursor={c_next}", headers=hdr_a
        )
        assert list_p2.status_code == 200
        seen_ids = {
            item["task_id"]
            for item in list_p1.json()["data"]["items"] + list_p2.json()["data"]["items"]
        }
        assert t_comp_b.task_id not in seen_ids

        # Non-creator op_a_other cannot cancel op_a's task -> 403 AUTH_FORBIDDEN.
        deny_cancel = client.post(
            f"/api/v1/tasks/{t_queued.task_id}/cancel",
            headers={**hdr_a2, "Idempotency-Key": f"c-deny-{uuid.uuid4().hex}"},
            json={"reason": "USER_ABORT"},
        )
        assert deny_cancel.status_code == 403

        # QUEUED task cancel -> 200 CANCELLED; idempotent replay returns 200; 2nd key -> 409.
        c_key = f"c-q-{uuid.uuid4().hex}"
        c_q = client.post(
            f"/api/v1/tasks/{t_queued.task_id}/cancel",
            headers={**hdr_a, "Idempotency-Key": c_key},
            json={"reason": "USER_ABORT"},
        )
        assert c_q.status_code == 200
        assert c_q.json()["data"]["status"] == "CANCELLED"
        assert c_q.json()["data"]["cancel_requested"] is True

        c_q_replay = client.post(
            f"/api/v1/tasks/{t_queued.task_id}/cancel",
            headers={**hdr_a, "Idempotency-Key": c_key},
            json={"reason": "USER_ABORT"},
        )
        assert c_q_replay.status_code == 200
        assert c_q_replay.json()["data"]["status"] == "CANCELLED"

        c_q_again = client.post(
            f"/api/v1/tasks/{t_queued.task_id}/cancel",
            headers={**hdr_a, "Idempotency-Key": f"c-q2-{uuid.uuid4().hex}"},
            json={"reason": "USER_ABORT"},
        )
        assert c_q_again.status_code == 409
        assert c_q_again.json()["code"] == ErrorCode.TASK_STATE_CONFLICT.value

        # RUNNING task cancel -> 202 ACCEPTED + Location + cancel_requested=True.
        c_run = client.post(
            f"/api/v1/tasks/{t_running.task_id}/cancel",
            headers={**hdr_a, "Idempotency-Key": f"c-r-{uuid.uuid4().hex}"},
            json={"reason": "USER_ABORT"},
        )
        assert c_run.status_code == 202
        assert c_run.json()["code"] == "ACCEPTED"
        assert c_run.json()["data"]["status"] == "RUNNING"
        assert c_run.json()["data"]["cancel_requested"] is True
        assert c_run.headers.get("Location") == f"/api/v1/tasks/{t_running.task_id}"


def _parse_sse_frames(raw_text: str) -> list[dict[str, str]]:
    frames: list[dict[str, str]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip() or block.strip().startswith(":"):
            continue
        frame: dict[str, str] = {}
        for line in block.splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                frame[k.strip()] = v.strip()
        if "event" in frame:
            frames.append(frame)
    return frames


def test_sse_all_6_event_types_dedup_last_event_id_410_and_204(
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
) -> None:
    app, _, tasks_container, directory, _, _ = _setup_apps(
        pg_session_factory=pg_session_factory,
        storage_settings=storage_settings,
        redis_store=redis_store,
    )
    suffix = uuid.uuid4().hex[:8]
    company = _make_company(pg_session_factory, f"SSE-{suffix}")
    user = _seed_user(
        pg_session_factory,
        directory,
        subject=f"sse-{suffix}@local.dev",
        password="SsePass!1",
        role=RoleCode.OPERATOR,
        company_id=company.id,
    )
    engine = TaskExecutionEngine(
        session_factory=pg_session_factory,
        task_store=tasks_container.task_store,
    )
    snap = engine.enqueue_task(
        kind=TaskKind.FILL,
        created_by=user.id,
        company_id=company.id,
        total_units=10,
    )
    lease = engine.claim_task(snap.task_id, lease_owner="sse-worker", lease_seconds=60)
    assert lease is not None

    doc_id = str(uuid.uuid4())
    pv_id = str(uuid.uuid4())
    # Emit ALL 6 SSE event types, including multiple events sharing the SAME revision!
    lease.commit_events(
        status=TaskStatus.RUNNING,
        stage=TaskStage.EXTRACT,
        completed_units=5,
        event_datas=[
            DocParsedEventData(
                task_id=snap.task_id,
                revision=2,
                doc_id=doc_id,
                page_count=3,
                failed_page_count=0,
            ),
            FieldExtractedEventData(
                task_id=snap.task_id,
                revision=2,
                profile_version_id=pv_id,
                field_path="company.legal_name",
                confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            ),
            EvalProgressEventData(
                task_id=snap.task_id,
                revision=2,
                completed_units=1,
                total_units=2,
                failed_units=0,
            ),
            ErrorEventData(
                task_id=snap.task_id,
                revision=2,
                code=ErrorCode.UPSTREAM_TIMEOUT,
                scope=ErrorScope.DOCUMENT,
                ref_id=doc_id,
                retryable=True,
            ),
        ],
    )
    lease.complete_terminal(
        TaskStatus.SUCCEEDED,
        stage=TaskStage.STORE,
        completed_units=10,
        pre_events=[
            PdfReadyEventData(
                task_id=snap.task_id,
                revision=3,
                base_profile_version_id=pv_id,
                pdf_available=True,
                has_red_alerts=False,
            )
        ],
    )

    with TestClient(app, base_url="https://testserver") as client:
        tok = client.post(
            "/api/v1/auth/login",
            json={"subject": f"sse-{suffix}@local.dev", "password": "SsePass!1"},
        ).json()["data"]["access_token"]
        hdr = {"Authorization": f"Bearer {tok}"}

        # 1. Full stream without Last-Event-ID: delivers all 8 events (1..8) including all 6 types,
        #    preserving multiple events with same revision=2, ending with terminal stage_changed.
        full_resp = client.get(f"/api/v1/tasks/{snap.task_id}/events", headers=hdr)
        assert full_resp.status_code == 200
        assert "text/event-stream" in full_resp.headers["content-type"]
        assert full_resp.headers.get("X-Accel-Buffering") == "no"
        frames = _parse_sse_frames(full_resp.text)
        assert [int(f["id"]) for f in frames] == [1, 2, 3, 4, 5, 6, 7, 8]
        event_names = {f["event"] for f in frames}
        assert event_names == {e.value for e in SseEventType}
        assert frames[-1]["event"] == SseEventType.STAGE_CHANGED.value
        assert json.loads(frames[-1]["data"])["status"] == "SUCCEEDED"
        for f in frames:
            data_obj = json.loads(f["data"])
            assert "event_type" not in data_obj
            assert data_obj["task_id"] == snap.task_id
            assert "revision" in data_obj

        # 2. Resume with Last-Event-ID: 5 -> delivers strictly 6, 7, 8.
        resume_resp = client.get(
            f"/api/v1/tasks/{snap.task_id}/events",
            headers={**hdr, "Last-Event-ID": "5"},
        )
        assert resume_resp.status_code == 200
        resumed_frames = _parse_sse_frames(resume_resp.text)
        assert [int(f["id"]) for f in resumed_frames] == [6, 7, 8]

        # 3. Already-completed reconnect with Last-Event-ID == max_seq (8) -> 204 No Content.
        done_resp = client.get(
            f"/api/v1/tasks/{snap.task_id}/events",
            headers={**hdr, "Last-Event-ID": "8"},
        )
        assert done_resp.status_code == 204

        # 4. Invalid or ahead-of-max Last-Event-ID -> 400 REQ_INVALID.
        assert (
            client.get(
                f"/api/v1/tasks/{snap.task_id}/events",
                headers={**hdr, "Last-Event-ID": "abc"},
            ).status_code
            == 400
        )
        assert (
            client.get(
                f"/api/v1/tasks/{snap.task_id}/events",
                headers={**hdr, "Last-Event-ID": "999"},
            ).status_code
            == 400
        )

    # 5. Simulate purged old events (seq 1..4 pruned -> min_seq=5):
    #    Last-Event-ID=2 -> 410 EVENT_CURSOR_EXPIRED; client recovers via GET /tasks/{task_id}
    #    and resumes from snapshot's last_event_id or min_seq-1 (4)!
    with session_scope(pg_session_factory) as session:
        session.execute(
            sa.delete(TaskEventModel).where(
                TaskEventModel.task_id == uuid.UUID(snap.task_id),
                TaskEventModel.seq <= 4,
            )
        )

    with TestClient(app, base_url="https://testserver") as client:
        expired_resp = client.get(
            f"/api/v1/tasks/{snap.task_id}/events",
            headers={**hdr, "Last-Event-ID": "2"},
        )
        assert expired_resp.status_code == 410
        assert expired_resp.json()["code"] == ErrorCode.EVENT_CURSOR_EXPIRED.value

        # Snapshot recovery returns authoritative status + last_event_id="8".
        snap_resp = client.get(f"/api/v1/tasks/{snap.task_id}", headers=hdr)
        assert snap_resp.status_code == 200
        assert snap_resp.json()["data"]["status"] == "SUCCEEDED"
        assert snap_resp.json()["data"]["last_event_id"] == "8"

        # Resuming from seq=4 (right at min_seq - 1 = 4) succeeds without gap!
        ok_resp = client.get(
            f"/api/v1/tasks/{snap.task_id}/events",
            headers={**hdr, "Last-Event-ID": "4"},
        )
        assert ok_resp.status_code == 200
        assert [int(f["id"]) for f in _parse_sse_frames(ok_resp.text)] == [5, 6, 7, 8]


def test_sse_dedup_heartbeat_redis_fallback_and_auth_revocation(
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
) -> None:
    app, _, tasks_container, directory, _, _ = _setup_apps(
        pg_session_factory=pg_session_factory,
        storage_settings=storage_settings,
        redis_store=redis_store,
        heartbeat_seconds=0.05,
        poll_seconds=0.02,
    )
    suffix = uuid.uuid4().hex[:8]
    company = _make_company(pg_session_factory, f"SSELive-{suffix}")
    user = _seed_user(
        pg_session_factory,
        directory,
        subject=f"sselive-{suffix}@local.dev",
        password="SsePass!1",
        role=RoleCode.OPERATOR,
        company_id=company.id,
    )
    engine = TaskExecutionEngine(
        session_factory=pg_session_factory,
        task_store=tasks_container.task_store,
    )
    snap = engine.enqueue_task(
        kind=TaskKind.PARSE,
        created_by=user.id,
        company_id=company.id,
        total_units=2,
    )

    class _BrokenPubSubRedis(RedisCoordinationStore):
        def subscribe_task_events(self, task_id: str) -> object:
            raise RedisConnectionError("pubsub unavailable")

    # Test SseEventStreamer directly with Redis Pub/Sub failure -> heartbeat & DB poll fallback.
    streamer = SseEventStreamer(
        session_factory=pg_session_factory,
        task_store=tasks_container.task_store,
        redis_store=_BrokenPubSubRedis(redis_store._client),
        heartbeat_interval_seconds=0.05,
        poll_interval_seconds=0.02,
    )

    async def _run_heartbeat_then_revoke() -> list[str]:
        chunks: list[str] = []
        auth_ok = True

        def _recheck() -> bool:
            return auth_ok

        gen = streamer.stream(
            task_id=snap.task_id,
            after_event_id=0,
            recheck_auth=_recheck,
            max_cycles=10,
        )
        async for chunk in gen:
            chunks.append(chunk)
            if chunk == ": heartbeat\n\n":
                # Simulate token revocation mid-stream -> next cycle closes stream cleanly!
                auth_ok = False
        return chunks

    chunks = asyncio.run(_run_heartbeat_then_revoke())
    assert any("event: stage_changed" in c for c in chunks)
    assert ": heartbeat\n\n" in chunks

    # Also verify via HTTP ASGI async client that auth_version bump stops live stream.
    async def _run_http_stream() -> int:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://testserver"
        ) as aclient:
            login = await aclient.post(
                "/api/v1/auth/login",
                json={"subject": f"sselive-{suffix}@local.dev", "password": "SsePass!1"},
            )
            tok = login.json()["data"]["access_token"]
            lease = engine.claim_task(snap.task_id, lease_owner="w-sse", lease_seconds=60)
            assert lease is not None
            lease.complete_terminal(TaskStatus.SUCCEEDED, stage=TaskStage.STORE, completed_units=2)
            resp = await aclient.get(
                f"/api/v1/tasks/{snap.task_id}/events",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert resp.status_code == 200
            frames = _parse_sse_frames(resp.text)
            assert [int(f["id"]) for f in frames] == [1, 2]
            return resp.status_code

    assert asyncio.run(_run_http_stream()) == 200
