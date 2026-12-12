"""Worker-side TEMPLATE_IMPORT task runner and PostgreSQL TemplateSchema loader."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    AdHocFieldSpec,
    ApdContractError,
    DefaultRuleSpec,
    ErrorCode,
    ErrorEventData,
    ErrorItem,
    ErrorScope,
    FieldScope,
    MappingStatus,
    ObjectStore,
    SensitivityLevel,
    SourceRef,
    SseEventType,
    StageChangedEventData,
    TaskEvent,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
    TemplateFieldMapping,
    TemplateFieldSpec,
    TemplateMode,
    TemplateSchema,
    TemplateSource,
    TemplateStatus,
    WidgetSpec,
)
from apd.storage import PostgresTaskStore, bytes32_to_hex, session_scope
from apd.storage.models import (
    FieldDefinitionModel,
    FormTemplateModel,
    ObjectModel,
    TemplateFieldModel,
    TemplateImportModel,
    TemplateMappingModel,
)
from apd.templates.registry import LocalTemplateRegistry


def infer_field_scope(field_path: str) -> FieldScope:
    """Infer FieldDefinition scope from canonical field_path prefix."""
    if field_path.startswith("application."):
        return FieldScope.TASK
    if field_path.startswith("checklist."):
        return FieldScope.BATCH
    if field_path.startswith("compliance."):
        return FieldScope.TEMPLATE
    return FieldScope.COMPANY


def ensure_field_definition(
    session: Session,
    *,
    schema_version: str,
    field_path: str,
    value_type: str = "string",
) -> FieldDefinitionModel:
    """Fetch or create a canonical FieldDefinitionModel row."""
    row = session.execute(
        sa.select(FieldDefinitionModel).where(
            FieldDefinitionModel.schema_version == schema_version,
            FieldDefinitionModel.field_path == field_path,
        )
    ).scalar_one_or_none()
    if row is None:
        row = FieldDefinitionModel(
            schema_version=schema_version,
            field_path=field_path,
            value_type=value_type,
            scope=infer_field_scope(field_path).value,
            constraints={},
        )
        session.add(row)
        session.flush()
    return row


def load_template_schema_from_db(
    session: Session,
    template_uuid: uuid.UUID,
) -> tuple[FormTemplateModel, ObjectModel, TemplateSchema]:
    """Load FormTemplateModel, ObjectModel, and full TemplateSchema from PostgreSQL."""
    tpl = session.get(FormTemplateModel, template_uuid)
    if tpl is None:
        raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template not found")
    obj = session.get(ObjectModel, tpl.object_id)
    if obj is None:
        raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template source object not found")

    field_rows = session.execute(
        sa.select(TemplateFieldModel)
        .where(TemplateFieldModel.template_id == tpl.id)
        .order_by(TemplateFieldModel.page.asc(), TemplateFieldModel.field_id.asc())
    ).scalars().all()

    field_ids = [f.id for f in field_rows]
    mappings_by_field: dict[uuid.UUID, list[tuple[TemplateMappingModel, str | None]]] = {}
    if field_ids:
        mapping_rows = session.execute(
            sa.select(TemplateMappingModel, FieldDefinitionModel.field_path)
            .outerjoin(
                FieldDefinitionModel,
                TemplateMappingModel.definition_id == FieldDefinitionModel.id,
            )
            .where(TemplateMappingModel.template_field_id.in_(field_ids))
            .order_by(TemplateMappingModel.position.asc())
        ).all()
        for m_row, f_path in mapping_rows:
            mappings_by_field.setdefault(m_row.template_field_id, []).append(
                (m_row, str(f_path) if f_path is not None else None)
            )

    field_specs: list[TemplateFieldSpec] = []
    for f_row in field_rows:
        m_items: list[TemplateFieldMapping] = []
        for m_row, mapped_path in mappings_by_field.get(f_row.id, []):
            params = dict(m_row.parameters or {})
            raw_ad_hoc = params.pop("ad_hoc", None)
            ad_hoc = AdHocFieldSpec.model_validate(raw_ad_hoc) if raw_ad_hoc is not None else None
            m_items.append(
                TemplateFieldMapping(
                    position=m_row.position,
                    field_path=mapped_path,
                    transform_id=m_row.transform_id,
                    parameters=params,
                    ad_hoc=ad_hoc,
                    mapping_source=m_row.mapping_source,
                    confidence=float(m_row.confidence) if m_row.confidence is not None else None,
                )
            )

        widgets = [WidgetSpec.model_validate(w) for w in (f_row.widgets or [])]
        default_rule = (
            DefaultRuleSpec.model_validate(f_row.default_rule)
            if f_row.default_rule is not None
            else None
        )
        max_len = None
        if isinstance(f_row.constraints, dict) and f_row.constraints.get("max_length") is not None:
            max_len = int(f_row.constraints["max_length"])

        field_specs.append(
            TemplateFieldSpec(
                template_field_id=str(f_row.id),
                field_id=f_row.field_id,
                ft=f_row.ft,
                tu=f_row.tu,
                page=f_row.page,
                rect=(
                    float(f_row.rect[0]),
                    float(f_row.rect[1]),
                    float(f_row.rect[2]),
                    float(f_row.rect[3]),
                ),
                widgets=widgets,
                required=f_row.required,
                max_length=max_len,
                constraints=dict(f_row.constraints or {}),
                default_rule=default_rule,
                mapping_status=MappingStatus(f_row.mapping_status),
                mappings=m_items,
            )
        )

    schema = TemplateSchema(
        template_id=str(tpl.id),
        template_key=tpl.template_key,
        version_no=tpl.version_no,
        mode=TemplateMode(tpl.mode),
        status=TemplateStatus(tpl.status),
        page_count=tpl.page_count or 1,
        source_hash=bytes32_to_hex(obj.sha256),
        schema_version=tpl.schema_version,
        rule_version=tpl.rule_version,
        mapping_hash=bytes32_to_hex(tpl.mapping_hash) if tpl.mapping_hash else None,
        fields=field_specs,
    )
    return tpl, obj, schema


class TemplateImportRunner:
    """Executes queued `TEMPLATE_IMPORT` tasks through VALIDATE -> INSPECT -> MAP -> STORE."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        task_store: PostgresTaskStore,
        object_store: ObjectStore,
        registry: LocalTemplateRegistry | None = None,
        lease_owner: str = "worker-template",
        lease_seconds: int = 120,
    ) -> None:
        self._session_factory = session_factory
        self._task_store = task_store
        self._object_store = object_store
        self._registry = registry or LocalTemplateRegistry(object_store)
        self._lease_owner = lease_owner
        self._lease_seconds = lease_seconds

    def run_task(self, task_id: str) -> TaskSnapshot | None:
        """Claim and execute a queued TEMPLATE_IMPORT task."""
        lease_until = datetime.now(UTC) + timedelta(seconds=self._lease_seconds)
        claimed = self._task_store.claim(task_id, self._lease_owner, lease_until)
        if claimed is None:
            return None

        seq = int(claimed.last_event_id)
        rev = claimed.revision

        with session_scope(self._session_factory) as session:
            task_uuid = uuid.UUID(task_id)
            imp = session.get(TemplateImportModel, task_uuid)
            if imp is None:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    ref_id=task_id,
                )
            tpl = session.get(FormTemplateModel, imp.template_id)
            if tpl is None:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    ref_id=str(imp.template_id),
                )
            obj = session.get(ObjectModel, tpl.object_id)
            if obj is None:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    ref_id=str(tpl.object_id),
                )
            tpl_source = TemplateSource(
                template_id=str(tpl.id),
                template_key=tpl.template_key,
                version_no=tpl.version_no,
                mode=TemplateMode(tpl.mode),
                source_ref=SourceRef(
                    object_id=str(obj.id),
                    version_id=obj.version_id,
                    sha256=bytes32_to_hex(obj.sha256),
                    media_type=obj.media_type,
                    sensitivity_level=SensitivityLevel(obj.sensitivity_level),
                    size_bytes=obj.size_bytes,
                ),
            )
            tpl_id_uuid = tpl.id
            schema_version = tpl.schema_version

        # Transition VALIDATE -> INSPECT
        seq += 1
        snap = self._task_store.commit(
            TaskSnapshot(
                task_id=task_id,
                kind=TaskKind.TEMPLATE_IMPORT,
                status=TaskStatus.RUNNING,
                stage=TaskStage.INSPECT,
                completed_units=0,
                total_units=0,
                revision=rev,
                last_event_id=str(seq),
            ),
            [
                TaskEvent(
                    task_id=task_id,
                    id=seq,
                    event=SseEventType.STAGE_CHANGED,
                    data=StageChangedEventData(
                        task_id=task_id,
                        revision=rev + 1,
                        status=TaskStatus.RUNNING,
                        stage=TaskStage.INSPECT,
                        completed_units=0,
                        total_units=0,
                    ),
                )
            ],
            expected_revision=rev,
            lease_owner=self._lease_owner,
        )
        rev = snap.revision

        try:
            schema = self._registry.inspect(tpl_source)
        except ApdContractError as exc:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.INSPECT,
                code=exc.code,
                ref_id=str(tpl_id_uuid),
            )
        except Exception:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.INSPECT,
                code=ErrorCode.TEMPLATE_UNSUPPORTED,
                ref_id=str(tpl_id_uuid),
            )

        total_fields = len(schema.fields)

        # Transition INSPECT -> MAP
        seq += 1
        snap = self._task_store.commit(
            TaskSnapshot(
                task_id=task_id,
                kind=TaskKind.TEMPLATE_IMPORT,
                status=TaskStatus.RUNNING,
                stage=TaskStage.MAP,
                completed_units=0,
                total_units=total_fields,
                revision=rev,
                last_event_id=str(seq),
            ),
            [
                TaskEvent(
                    task_id=task_id,
                    id=seq,
                    event=SseEventType.STAGE_CHANGED,
                    data=StageChangedEventData(
                        task_id=task_id,
                        revision=rev + 1,
                        status=TaskStatus.RUNNING,
                        stage=TaskStage.MAP,
                        completed_units=0,
                        total_units=total_fields,
                    ),
                )
            ],
            expected_revision=rev,
            lease_owner=self._lease_owner,
        )
        rev = snap.revision

        with session_scope(self._session_factory) as session:
            tpl_row = session.execute(
                sa.select(FormTemplateModel)
                .where(FormTemplateModel.id == tpl_id_uuid)
                .with_for_update()
            ).scalar_one()
            tpl_row.mode = schema.mode.value
            tpl_row.page_count = schema.page_count
            tpl_row.revision += 1

            # Clear any stale draft fields if re-materializing
            existing_fids = session.execute(
                sa.select(TemplateFieldModel.id).where(
                    TemplateFieldModel.template_id == tpl_id_uuid
                )
            ).scalars().all()
            if existing_fids:
                session.execute(
                    sa.delete(TemplateMappingModel).where(
                        TemplateMappingModel.template_field_id.in_(existing_fids)
                    )
                )
                session.execute(
                    sa.delete(TemplateFieldModel).where(
                        TemplateFieldModel.template_id == tpl_id_uuid
                    )
                )

            for field in schema.fields:
                constraints: dict[str, Any] = dict(field.constraints)
                if field.max_length is not None:
                    constraints["max_length"] = field.max_length
                tf_row = TemplateFieldModel(
                    template_id=tpl_id_uuid,
                    field_id=field.field_id,
                    ft=field.ft,
                    tu=field.tu,
                    page=field.page,
                    rect=[float(c) for c in field.rect],
                    widgets=[w.model_dump(mode="json") for w in field.widgets],
                    required=field.required,
                    constraints=constraints,
                    default_rule=(
                        field.default_rule.model_dump(mode="json")
                        if field.default_rule is not None
                        else None
                    ),
                    mapping_status=field.mapping_status.value,
                )
                session.add(tf_row)
                session.flush()

                for mapping in field.mappings:
                    params = dict(mapping.parameters)
                    def_id: uuid.UUID | None = None
                    if mapping.ad_hoc is not None:
                        params["ad_hoc"] = mapping.ad_hoc.model_dump(mode="json")
                    elif mapping.field_path is not None:
                        defn = ensure_field_definition(
                            session,
                            schema_version=schema_version,
                            field_path=mapping.field_path,
                        )
                        def_id = defn.id

                    session.add(
                        TemplateMappingModel(
                            template_field_id=tf_row.id,
                            definition_id=def_id,
                            position=mapping.position,
                            transform_id=mapping.transform_id,
                            parameters=params,
                            mapping_source=mapping.mapping_source,
                            confidence=(
                                Decimal(str(round(mapping.confidence, 5)))
                                if mapping.confidence is not None
                                else None
                            ),
                        )
                    )

        unmapped_count = sum(
            1 for f in schema.fields if f.mapping_status == MappingStatus.UNMAPPED
        )
        is_partial = (
            schema.mode == TemplateMode.COORDINATE_OVERLAY or unmapped_count > 0
        )
        final_status = (
            TaskStatus.PARTIAL_SUCCESS if is_partial else TaskStatus.SUCCEEDED
        )

        next_rev = rev + 1
        seq += 1
        final_event = TaskEvent(
            task_id=task_id,
            id=seq,
            event=SseEventType.STAGE_CHANGED,
            data=StageChangedEventData(
                task_id=task_id,
                revision=next_rev,
                status=final_status,
                stage=TaskStage.STORE,
                completed_units=total_fields,
                total_units=total_fields,
            ),
        )
        return self._task_store.commit(
            TaskSnapshot(
                task_id=task_id,
                kind=TaskKind.TEMPLATE_IMPORT,
                status=final_status,
                stage=TaskStage.STORE,
                completed_units=total_fields,
                total_units=total_fields,
                revision=rev,
                last_event_id=str(seq),
            ),
            [final_event],
            expected_revision=rev,
            lease_owner=self._lease_owner,
        )

    def _fail_task(
        self,
        snap: TaskSnapshot,
        *,
        seq: int,
        stage: TaskStage,
        code: ErrorCode,
        ref_id: str,
    ) -> TaskSnapshot:
        next_rev = snap.revision + 1
        err_item = ErrorItem(
            scope=ErrorScope.TASK,
            ref_id=ref_id,
            code=code,
            retryable=False,
        )
        ev1 = TaskEvent(
            task_id=snap.task_id,
            id=seq + 1,
            event=SseEventType.ERROR,
            data=ErrorEventData(
                task_id=snap.task_id,
                revision=next_rev,
                code=code,
                scope=ErrorScope.TASK,
                ref_id=ref_id,
                retryable=False,
            ),
        )
        ev2 = TaskEvent(
            task_id=snap.task_id,
            id=seq + 2,
            event=SseEventType.STAGE_CHANGED,
            data=StageChangedEventData(
                task_id=snap.task_id,
                revision=next_rev,
                status=TaskStatus.FAILED,
                stage=stage,
                completed_units=snap.completed_units,
                total_units=snap.total_units,
            ),
        )
        return self._task_store.commit(
            TaskSnapshot(
                task_id=snap.task_id,
                kind=TaskKind.TEMPLATE_IMPORT,
                status=TaskStatus.FAILED,
                stage=stage,
                completed_units=snap.completed_units,
                total_units=snap.total_units,
                revision=snap.revision,
                last_event_id=str(seq + 2),
                error_code=code,
                errors=[err_item],
            ),
            [ev1, ev2],
            expected_revision=snap.revision,
            lease_owner=self._lease_owner,
        )
