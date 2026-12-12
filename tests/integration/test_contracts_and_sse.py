"""Wave 2 integration tests: 36 tables, 57 routes, 35 errors, 17 sort whitelists, 6 SSE."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from apd.contracts import (
    ERROR_HTTP_STATUS,
    WAVE2_API_ROUTES,
    WAVE2_SORT_WHITELISTS,
    ErrorCode,
    ErrorEventData,
    ErrorScope,
    EvalProgressEventData,
    SensitivityLevel,
    SseEventType,
    StageChangedEventData,
    TaskEvent,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
)
from apd.storage import ALL_TABLE_MODELS, session_scope
from apd.storage.models import TaskEventModel
from tests.integration.conftest import IntegrationHarness, make_text_pdf_bytes

pytestmark = pytest.mark.wave2


def _parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        lines = [ln for ln in block.splitlines() if ln and not ln.startswith(":")]
        if not lines:
            continue
        frame: dict[str, Any] = {}
        for ln in lines:
            key, _, val = ln.partition(":")
            frame[key.strip()] = val.strip()
        if "data" in frame:
            frame["parsed_data"] = json.loads(frame["data"])
        frames.append(frame)
    return frames


def test_36_tables_57_routes_35_errors_and_17_sort_whitelists(
    integration_harness: IntegrationHarness,
) -> None:
    """Verify live PG 36 tables, mounted 57 /api/v1 routes, 35 errors, and 17 sort lists."""
    h = integration_harness

    # 1. Exact 36 physical tables in PostgreSQL
    inspector = sa.inspect(h.container.engine)
    db_tables = set(inspector.get_table_names()) - {"alembic_version"}
    expected_tables = {m.__tablename__ for m in ALL_TABLE_MODELS}
    assert len(expected_tables) == 36
    assert expected_tables.issubset(db_tables)

    # 2. Exact 57 Wave 2 /api/v1 routes mounted on runtime FastAPI app
    mounted_routes: set[tuple[str, str]] = set()
    openapi_resp = h.client.get("/openapi.json")
    assert openapi_resp.status_code == 200
    for full_path, methods_map in openapi_resp.json()["paths"].items():
        if full_path.startswith("/api/v1/"):
            rel_path = full_path.removeprefix("/api/v1")
            for method in methods_map:
                m_upper = method.upper()
                if m_upper in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                    mounted_routes.add((m_upper, rel_path))

    expected_routes = {(r.method, r.path) for r in WAVE2_API_ROUTES}
    assert len(expected_routes) == 57
    assert mounted_routes == expected_routes
    assert ("GET", "/eval/llm-dashboard") not in mounted_routes

    # 3. Exact 35 error codes mapped to HTTP statuses + envelope checks
    assert len(ErrorCode) == 35
    assert set(ErrorCode) == set(ERROR_HTTP_STATUS.keys())

    # Unauthenticated request -> 401 AUTH_REQUIRED with data=null & X-Request-ID
    unauth = h.client.get("/api/v1/me")
    assert unauth.status_code == 401
    assert unauth.json()["code"] == ErrorCode.AUTH_REQUIRED.value
    assert unauth.json()["data"] is None
    assert "X-Request-ID" in unauth.headers
    assert unauth.headers.get("Cache-Control") == "no-store"

    # 4. All 17 Wave 2 sort whitelists present and invalid sorts rejected cleanly
    assert len(WAVE2_SORT_WHITELISTS) == 17
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")

    for idx in range(2):
        resp = h.client.post(
            "/api/v1/companies",
            headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "external_ref": f"sort-ref-{uuid.uuid4().hex[:8]}",
                "display_name": f"Sort Test Co {idx}",
            },
        )
        assert resp.status_code == 201

    page1 = h.client.get("/api/v1/companies?limit=1&sort=display_name", headers=op_headers)
    assert page1.status_code == 200
    assert page1.json()["meta"]["has_more"] is True
    cursor = page1.json()["meta"]["next_cursor"]
    assert cursor
    page2 = h.client.get(
        f"/api/v1/companies?limit=1&sort=display_name&cursor={cursor}",
        headers=op_headers,
    )
    assert page2.status_code == 200
    assert len(page2.json()["data"]["items"]) == 1
    assert (
        page1.json()["data"]["items"][0]["company_id"]
        != page2.json()["data"]["items"][0]["company_id"]
    )

    bad_sort = h.client.get("/api/v1/companies?sort=unknown_col", headers=op_headers)
    assert bad_sort.status_code == 400
    assert bad_sort.json()["code"] == ErrorCode.REQ_INVALID.value

    multi_sort = h.client.get("/api/v1/tasks?sort=created_at,status", headers=op_headers)
    assert multi_sort.status_code == 400
    assert multi_sort.json()["code"] == ErrorCode.REQ_INVALID.value

    audit_resp = h.client.get("/api/v1/audit-logs?sort=-seq&limit=5", headers=admin_headers)
    assert audit_resp.status_code == 200
    assert len(audit_resp.json()["data"]["items"]) >= 1


def test_sse_6_event_types_pdf_ready_replay_and_410_recovery(
    integration_harness: IntegrationHarness,
) -> None:
    """Verify all 6 SSE event types, Last-Event-ID replay of pdf_ready, and 410 recovery."""
    h = integration_harness
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")
    suffix = uuid.uuid4().hex[:8]

    template_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"sse-tpl-{suffix}",
        field_mappings={
            "f_legal_name": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            },
            "f_ein": {
                "field_paths": ["company.ein"],
                "transform_id": "identity",
                "required": False,
                "mapping_status": "APPROVED",
            },
        },
    )

    pdf_bytes = make_text_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE NOTICE CP575\n"
            f"Legal Name: SYNTHETIC SSE CORP {suffix}\n"
            "EIN: 00-1122334\n"
            "State of Formation: DE\n"
            "Formation Date: 2020-01-15\n"
        ]
    )
    batch_id, parse_tasks = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"cp575_{suffix}.pdf", "application/pdf", pdf_bytes)],
        sensitivity=SensitivityLevel.SENSITIVE,
    )
    parse_task_id = parse_tasks[0]["task_id"]
    h.drain_online_tasks()

    # Verify PARSE SSE stream contains stage_changed and doc_parsed
    parse_sse = h.client.get(
        f"/api/v1/tasks/{parse_task_id}/events",
        headers=op_headers,
    )
    assert parse_sse.status_code == 200
    parse_frames = _parse_sse_frames(parse_sse.text)
    parse_events = [f["event"] for f in parse_frames]
    assert SseEventType.STAGE_CHANGED.value in parse_events
    assert SseEventType.DOC_PARSED.value in parse_events

    # Trigger FILL task and execute it
    fill_resp = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_id, "template_id": template_id},
    )
    assert fill_resp.status_code == 202
    fill_task_id = fill_resp.json()["data"]["task_id"]
    h.drain_online_tasks()

    # Full FILL SSE stream must have stage_changed, field_extracted, pdf_ready
    full_fill_sse = h.client.get(
        f"/api/v1/tasks/{fill_task_id}/events",
        headers=op_headers,
    )
    assert full_fill_sse.status_code == 200
    fill_frames = _parse_sse_frames(full_fill_sse.text)
    fill_events = [f["event"] for f in fill_frames]
    assert SseEventType.STAGE_CHANGED.value in fill_events
    assert SseEventType.FIELD_EXTRACTED.value in fill_events
    assert SseEventType.PDF_READY.value in fill_events

    pdf_ready_frame = next(f for f in fill_frames if f["event"] == SseEventType.PDF_READY.value)
    pdf_ready_seq = int(pdf_ready_frame["id"])
    assert "signed_url" not in pdf_ready_frame["parsed_data"]
    assert pdf_ready_frame["parsed_data"]["pdf_available"] is True

    # Disconnect & reconnect right before pdf_ready -> replays pdf_ready & later frames only
    replay_sse = h.client.get(
        f"/api/v1/tasks/{fill_task_id}/events",
        headers={**op_headers, "Last-Event-ID": str(pdf_ready_seq - 1)},
    )
    assert replay_sse.status_code == 200
    replay_frames = _parse_sse_frames(replay_sse.text)
    assert [int(f["id"]) for f in replay_frames] == sorted(int(f["id"]) for f in replay_frames)
    assert all(int(f["id"]) >= pdf_ready_seq for f in replay_frames)
    assert SseEventType.PDF_READY.value in [f["event"] for f in replay_frames]

    # Reconnecting with final Last-Event-ID returns 204
    last_seq = int(fill_frames[-1]["id"])
    done_sse = h.client.get(
        f"/api/v1/tasks/{fill_task_id}/events",
        headers={**op_headers, "Last-Event-ID": str(last_seq)},
    )
    assert done_sse.status_code == 204

    # Purge early task_events -> old Last-Event-ID gets 410 -> snapshot recovers
    with session_scope(h.container.session_factory) as session:
        session.execute(
            sa.delete(TaskEventModel).where(
                TaskEventModel.task_id == uuid.UUID(fill_task_id),
                TaskEventModel.seq <= 2,
            )
        )
    expired_sse = h.client.get(
        f"/api/v1/tasks/{fill_task_id}/events",
        headers={**op_headers, "Last-Event-ID": "1"},
    )
    assert expired_sse.status_code == 410
    assert expired_sse.json()["code"] == ErrorCode.EVENT_CURSOR_EXPIRED.value

    snap_resp = h.client.get(f"/api/v1/tasks/{fill_task_id}", headers=op_headers)
    assert snap_resp.status_code == 200
    recovered_seq = int(snap_resp.json()["data"]["last_event_id"])
    resumed_sse = h.client.get(
        f"/api/v1/tasks/{fill_task_id}/events",
        headers={**op_headers, "Last-Event-ID": str(recovered_seq)},
    )
    assert resumed_sse.status_code == 204

    # Verify remaining 2 SSE event types (eval_progress & error) stream cleanly over API
    with session_scope(h.container.session_factory) as session:
        from apd.storage.models import UserModel

        admin_row = session.execute(
            sa.select(UserModel).where(UserModel.subject == "admin@local.dev")
        ).scalar_one()
        admin_uuid = admin_row.id

    synthetic_tid = str(uuid.uuid4())
    h.container.task_store.enqueue(
        TaskSnapshot(
            task_id=synthetic_tid,
            kind=TaskKind.PARSER_EVAL,
            status=TaskStatus.QUEUED,
            stage=TaskStage.VALIDATE,
            completed_units=0,
            total_units=2,
            revision=0,
            last_event_id="1",
        ),
        [
            TaskEvent(
                task_id=synthetic_tid,
                id=1,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=synthetic_tid,
                    revision=0,
                    status=TaskStatus.QUEUED,
                    stage=TaskStage.VALIDATE,
                    completed_units=0,
                    total_units=2,
                ),
            )
        ],
        created_by=admin_uuid,
    )
    claimed = h.container.task_store.claim(
        synthetic_tid,
        "test-worker",
        datetime.now(UTC) + timedelta(seconds=60),
    )
    assert claimed is not None
    h.container.task_store.commit(
        TaskSnapshot(
            task_id=synthetic_tid,
            kind=TaskKind.PARSER_EVAL,
            status=TaskStatus.FAILED,
            stage=TaskStage.REPORT,
            completed_units=1,
            total_units=2,
            revision=claimed.revision,
            last_event_id="4",
            error_code=ErrorCode.UPSTREAM_TIMEOUT,
        ),
        [
            TaskEvent(
                task_id=synthetic_tid,
                id=2,
                event=SseEventType.EVAL_PROGRESS,
                data=EvalProgressEventData(
                    task_id=synthetic_tid,
                    revision=claimed.revision + 1,
                    completed_units=1,
                    total_units=2,
                    failed_units=1,
                ),
            ),
            TaskEvent(
                task_id=synthetic_tid,
                id=3,
                event=SseEventType.ERROR,
                data=ErrorEventData(
                    task_id=synthetic_tid,
                    revision=claimed.revision + 1,
                    code=ErrorCode.UPSTREAM_TIMEOUT,
                    scope=ErrorScope.PROVIDER,
                    ref_id="external-parser",
                    retryable=True,
                ),
            ),
            TaskEvent(
                task_id=synthetic_tid,
                id=4,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=synthetic_tid,
                    revision=claimed.revision + 1,
                    status=TaskStatus.FAILED,
                    stage=TaskStage.REPORT,
                    completed_units=1,
                    total_units=2,
                ),
            ),
        ],
        expected_revision=claimed.revision,
        lease_owner="test-worker",
    )
    eval_sse = h.client.get(f"/api/v1/tasks/{synthetic_tid}/events", headers=admin_headers)
    assert eval_sse.status_code == 200
    eval_events = [f["event"] for f in _parse_sse_frames(eval_sse.text)]
    assert SseEventType.EVAL_PROGRESS.value in eval_events
    assert SseEventType.ERROR.value in eval_events
    assert eval_events[-1] == SseEventType.STAGE_CHANGED.value
