"""Shared dependency container wiring all Wave 2/3 services, stores, and runners."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from celery import Celery  # type: ignore[import-untyped]
from minio import Minio
from redis import Redis
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from apd.auth import (
    AuthContainer,
    AuthSettings,
    LocalIntranetIdentityStore,
    get_auth_settings,
)
from apd.contracts import (
    DeploymentVersionRef,
    ModelGateway,
    ModelPurpose,
    ParserAdapter,
    RoleCode,
    SensitivityLevel,
    TaskEvent,
    TaskSnapshot,
)
from apd.dashboard import DashboardContainer
from apd.evaluation import EvaluationContainer, LlmEvalRunner, ParserEvalRunner
from apd.feedback import LocalFeedbackService, PostgresFeedbackRepository
from apd.filling import FillingService, FillTaskRunner
from apd.gateway import (
    GovernedModelGateway,
    HttpModelTransport,
    ModelTransport,
    PostgresModelCallRecorder,
    PostgresPromptRegistry,
)
from apd.ingest import IngestService, ParseTaskRunner
from apd.maintenance import BackpressureController, OrphanCleanupService
from apd.parsing import LocalParserAdapter, ProxyExternalParserAdapter
from apd.pdf import LocalPdfEngine
from apd.policy import PiiMasker, RedisEncryptedMaskStore
from apd.quality import LocalQualityGateService, ensure_default_gate_policies_in_session
from apd.runtime.celery_app import (
    build_celery_app,
    normalize_broker_queue,
    task_name_for_queue,
)
from apd.runtime.config import RuntimeSettings, get_runtime_settings
from apd.shadow import LocalShadowEvalService
from apd.storage import (
    AuditLogRepository,
    MinioObjectStore,
    OutboxDispatcher,
    PostgresAdvisoryLockManager,
    PostgresTaskStore,
    RedisCoordinationStore,
    SeedRepository,
    StorageSettings,
    create_db_engine,
    create_session_factory,
    get_storage_settings,
    session_scope,
)
from apd.storage.models import UserRoleModel
from apd.tasks import TaskOutboxCoordinator, TasksContainer
from apd.templates import LocalTemplateRegistry, TemplateImportRunner, TemplateService


@dataclass
class RuntimeContainer:
    """Complete wired runtime container for API, workers, and maintenance timers."""

    runtime_settings: RuntimeSettings
    storage_settings: StorageSettings
    auth_settings: AuthSettings
    engine: Engine
    session_factory: sessionmaker[Session]
    minio_client: Minio
    object_store: MinioObjectStore
    redis_client: Redis
    redis_store: RedisCoordinationStore
    lock_manager: PostgresAdvisoryLockManager
    celery_app: Celery
    task_store: PostgresTaskStore
    outbox_coordinator: TaskOutboxCoordinator
    outbox_dispatcher: OutboxDispatcher
    identity_store: LocalIntranetIdentityStore
    auth_container: AuthContainer
    tasks_container: TasksContainer
    ingest_service: IngestService
    template_service: TemplateService
    filling_service: FillingService
    evaluation_container: EvaluationContainer
    dashboard_container: DashboardContainer
    shadow_eval_service: LocalShadowEvalService
    quality_gate_service: LocalQualityGateService
    feedback_repository: PostgresFeedbackRepository
    feedback_service: LocalFeedbackService
    cleanup_service: OrphanCleanupService
    backpressure: BackpressureController
    owns_resources: bool = True
    _bootstrapped: bool = field(default=False, repr=False)

    @classmethod
    def build(
        cls,
        *,
        runtime_settings: RuntimeSettings | None = None,
        storage_settings: StorageSettings | None = None,
        auth_settings: AuthSettings | None = None,
        engine: Engine | None = None,
        minio_client: Minio | None = None,
        redis_client: Redis | None = None,
        celery_app: Celery | None = None,
        enqueue_broker: Callable[[str, str], None] | None = None,
        identity_store: LocalIntranetIdentityStore | None = None,
        owns_resources: bool = True,
    ) -> RuntimeContainer:
        """Assemble the full Wave 2 runtime dependency graph."""
        r_cfg = runtime_settings or get_runtime_settings()
        s_cfg = storage_settings or get_storage_settings()
        a_cfg = auth_settings or get_auth_settings()

        db_engine = engine or create_db_engine(s_cfg.database_url)
        session_factory = create_session_factory(db_engine)
        m_client = minio_client or Minio(
            s_cfg.minio_endpoint,
            access_key=s_cfg.minio_access_key,
            secret_key=s_cfg.minio_secret_key,
            secure=s_cfg.minio_secure,
        )
        object_store = MinioObjectStore(m_client, session_factory)

        r_client = redis_client or Redis.from_url(s_cfg.redis_url, decode_responses=False)
        redis_store = RedisCoordinationStore(
            r_client,
            running_ttl_seconds=s_cfg.task_cache_running_ttl_seconds,
            terminal_ttl_seconds=s_cfg.task_cache_terminal_ttl_seconds,
        )
        lock_manager = PostgresAdvisoryLockManager()
        c_app = celery_app or build_celery_app(s_cfg)

        def _default_enqueue(queue: str, task_id: str) -> None:
            target_queue = normalize_broker_queue(queue)
            task_name = task_name_for_queue(target_queue)
            c_app.send_task(task_name, args=[task_id], queue=target_queue)

        broker_fn = enqueue_broker or _default_enqueue

        coordinator_holder: list[TaskOutboxCoordinator] = []

        def _on_committed(snapshot: TaskSnapshot, events: list[TaskEvent]) -> None:
            if coordinator_holder:
                coordinator_holder[0].on_committed(snapshot, events)

        task_store = PostgresTaskStore(
            session_factory,
            on_committed=_on_committed,
        )
        outbox_coordinator = TaskOutboxCoordinator(
            session_factory=session_factory,
            task_store=task_store,
            redis_store=redis_store,
            enqueue_broker=broker_fn,
            dedup_ttl_seconds=s_cfg.outbox_dedup_ttl_seconds,
        )
        coordinator_holder.append(outbox_coordinator)

        outbox_dispatcher = OutboxDispatcher(
            task_store=task_store,
            redis_store=redis_store,
            enqueue_broker=broker_fn,
            dedup_ttl_seconds=s_cfg.outbox_dedup_ttl_seconds,
        )

        id_store = identity_store or LocalIntranetIdentityStore()
        auth_container = AuthContainer.build(
            session_factory=session_factory,
            auth_settings=a_cfg,
            storage_settings=s_cfg,
            identity_verifier=id_store,
            redis_store=redis_store,
        )
        tasks_container = TasksContainer.build(
            session_factory=session_factory,
            auth_container=auth_container,
            redis_store=redis_store,
            task_store=task_store,
            outbox_coordinator=outbox_coordinator,
        )
        audit_repo = AuditLogRepository(lock_manager)
        ingest_service = IngestService(
            session_factory=session_factory,
            object_store=object_store,
            settings=s_cfg,
            outbox_dispatcher=outbox_dispatcher,
            audit_repo=audit_repo,
            lock_manager=lock_manager,
        )
        template_service = TemplateService(
            session_factory=session_factory,
            object_store=object_store,
            settings=s_cfg,
            task_store=task_store,
            outbox_dispatcher=outbox_dispatcher,
            audit_repo=audit_repo,
            lock_manager=lock_manager,
        )
        filling_service = FillingService(
            session_factory=session_factory,
            object_store=object_store,
            settings=s_cfg,
            task_store=task_store,
            outbox_dispatcher=outbox_dispatcher,
            audit_repo=audit_repo,
            lock_manager=lock_manager,
        )
        evaluation_container = EvaluationContainer.build(
            session_factory=session_factory,
            object_store=object_store,
            auth_container=auth_container,
            redis_store=redis_store,
            task_store=task_store,
            outbox_dispatcher=outbox_dispatcher,
            external_parser_versions=r_cfg.parsed_external_parser_versions(),
        )
        dashboard_container = DashboardContainer.build(
            session_factory=session_factory,
            auth_container=auth_container,
            object_store=object_store,
        )
        shadow_eval_service = LocalShadowEvalService(
            default_iou_threshold=r_cfg.shadow_iou_threshold,
        )
        feedback_repository = PostgresFeedbackRepository(session_factory)
        feedback_service = LocalFeedbackService(postgres_repo=feedback_repository)
        cleanup_service = OrphanCleanupService(
            engine=db_engine,
            session_factory=session_factory,
            minio_client=m_client,
            object_store=object_store,
            lock_manager=lock_manager,
            audit_repo=audit_repo,
        )
        backpressure = BackpressureController(redis_client=r_client)

        container = cls(
            runtime_settings=r_cfg,
            storage_settings=s_cfg,
            auth_settings=a_cfg,
            engine=db_engine,
            session_factory=session_factory,
            minio_client=m_client,
            object_store=object_store,
            redis_client=r_client,
            redis_store=redis_store,
            lock_manager=lock_manager,
            celery_app=c_app,
            task_store=task_store,
            outbox_coordinator=outbox_coordinator,
            outbox_dispatcher=outbox_dispatcher,
            identity_store=id_store,
            auth_container=auth_container,
            tasks_container=tasks_container,
            ingest_service=ingest_service,
            template_service=template_service,
            filling_service=filling_service,
            evaluation_container=evaluation_container,
            dashboard_container=dashboard_container,
            shadow_eval_service=shadow_eval_service,
            quality_gate_service=LocalQualityGateService(
                judge_model_alias=r_cfg.judge_model_alias,
                judge_prompt_version=r_cfg.judge_prompt_version,
            ),
            feedback_repository=feedback_repository,
            feedback_service=feedback_service,
            cleanup_service=cleanup_service,
            backpressure=backpressure,
            owns_resources=owns_resources,
        )
        container.quality_gate_service = container.build_quality_gate_service(
            model_gateway=container.build_model_gateway(is_external_provider=True),
            persist_state=True,
        )
        return container

    def bootstrap(self, *, ensure_buckets: bool | None = None) -> None:
        """Idempotently initialize buckets, RBAC roles, baseline rules, prompts, and dev users."""
        if self._bootstrapped:
            return
        should_ensure_buckets = (
            self.runtime_settings.ensure_buckets_on_startup
            if ensure_buckets is None
            else ensure_buckets
        )
        if should_ensure_buckets:
            self.object_store.ensure_buckets(enable_versioning=True)

        with session_scope(self.session_factory) as session:
            seed = SeedRepository()
            roles = seed.ensure_default_roles(session)
            seed.ensure_rule_set(
                session,
                rule_version="rules@1",
                definitions={"cbp_importer_suffix": "00"},
                published_at=datetime.now(UTC),
            )
            ensure_default_gate_policies_in_session(
                session,
                audit_repo=AuditLogRepository(self.lock_manager),
            )

            if (
                self.runtime_settings.seed_dev_accounts
                and self.auth_settings.app_env == "development"
                and self.auth_settings.dev_default_password
            ):
                admin_user = seed.ensure_user(
                    session,
                    subject=self.auth_settings.dev_admin_email,
                    display_name="Local Dev Admin",
                )
                op_user = seed.ensure_user(
                    session,
                    subject=self.auth_settings.dev_operator_email,
                    display_name="Local Dev Operator",
                )
                self._ensure_org_role(session, admin_user.id, roles[RoleCode.ADMIN].id)
                self._ensure_org_role(
                    session,
                    op_user.id,
                    roles[RoleCode.OPERATOR].id,
                    permissions=["sensitive.download"],
                )
                self.identity_store.register(
                    self.auth_settings.dev_admin_email,
                    self.auth_settings.dev_default_password,
                )
                self.identity_store.register(
                    self.auth_settings.dev_operator_email,
                    self.auth_settings.dev_default_password,
                )

        import sqlalchemy as sa

        from apd.gateway import InMemoryPromptRegistry
        from apd.storage.models import PromptVersionModel

        prompt_registry = PostgresPromptRegistry(self.session_factory)
        default_items = InMemoryPromptRegistry(load_defaults=True).list_versions()
        with session_scope(self.session_factory) as session:
            missing_items = [
                item
                for item in default_items
                if session.execute(
                    sa.select(PromptVersionModel.id).where(
                        PromptVersionModel.purpose == item.purpose.value,
                        PromptVersionModel.prompt_version == item.prompt_version,
                    )
                ).scalar_one_or_none()
                is None
            ]
        for item in missing_items:
            prompt_registry.register(item, publish=True)

        self.quality_gate_service.restore_from_db()
        for purpose in (ModelPurpose.CLASSIFY, ModelPurpose.EXTRACT, ModelPurpose.MAP):
            if self.quality_gate_service.get_active_version(purpose) is None:
                self.quality_gate_service.register_initial_version(
                    DeploymentVersionRef(
                        version_id=f"baseline-{purpose.value.lower()}@1",
                        parser_version="local-cpu@1",
                        prompt_version=f"{purpose.value.lower()}@1",
                        model_name="baseline-local",
                        model_revision="rev-1",
                        rule_version="rules@1",
                        purpose=purpose,
                        sensitivity_scope=SensitivityLevel.NON_SENSITIVE,
                        rollbackable=True,
                    ),
                    set_active=True,
                )
        self._bootstrapped = True

    @staticmethod
    def _ensure_org_role(
        session: Session,
        user_id: Any,
        role_id: Any,
        *,
        permissions: list[str] | None = None,
    ) -> None:
        import sqlalchemy as sa

        desired_perms = list(permissions or [])
        existing = session.execute(
            sa.select(UserRoleModel).where(
                UserRoleModel.user_id == user_id,
                UserRoleModel.role_id == role_id,
                UserRoleModel.company_id.is_(None),
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                UserRoleModel(
                    user_id=user_id,
                    role_id=role_id,
                    company_id=None,
                    permissions=desired_perms,
                )
            )
        elif desired_perms:
            current = list(existing.permissions or [])
            merged = list(dict.fromkeys([*current, *desired_perms]))
            if merged != current:
                existing.permissions = merged

    def build_model_gateway(
        self,
        *,
        is_external_provider: bool = True,
        transport: ModelTransport | None = None,
    ) -> ModelGateway:
        """Build a GovernedModelGateway wired to model-gateway HTTP proxy and Redis masks."""
        import base64

        from apd.storage import sha256_bytes

        fernet_key = base64.urlsafe_b64encode(
            sha256_bytes(self.storage_settings.encryption_key.encode("utf-8"))
        )
        masker = PiiMasker(
            store=RedisEncryptedMaskStore(self.redis_client),
            fernet_key=fernet_key,
        )
        effective_transport = transport or HttpModelTransport(
            self.runtime_settings.model_gateway_url,
            connect_timeout_seconds=self.runtime_settings.gateway_connect_timeout_seconds,
            api_key=self.runtime_settings.external_model_api_key.get_secret_value().strip() or None,
        )
        return GovernedModelGateway(
            transport=effective_transport,
            prompt_registry=PostgresPromptRegistry(self.session_factory),
            pii_masker=masker,
            call_recorder=PostgresModelCallRecorder(self.session_factory),
            redis_store=self.redis_store,
            is_external_provider=is_external_provider,
        )

    def build_shadow_eval_service(self) -> LocalShadowEvalService:
        """Construct LocalShadowEvalService with configured IoU threshold."""
        return LocalShadowEvalService(
            default_iou_threshold=self.runtime_settings.shadow_iou_threshold,
        )

    def build_quality_gate_service(
        self,
        *,
        model_gateway: ModelGateway | None = None,
        initial_versions: list[DeploymentVersionRef] | None = None,
        require_verdict_for_cutover: bool = True,
        persist_state: bool | None = None,
    ) -> LocalQualityGateService:
        """Construct LocalQualityGateService wired to ModelGateway and optional PG persistence."""
        gw = model_gateway or self.build_model_gateway(is_external_provider=True)
        should_persist = (initial_versions is None) if persist_state is None else persist_state
        return LocalQualityGateService(
            model_gateway=gw,
            judge_model_alias=self.runtime_settings.judge_model_alias,
            judge_prompt_version=self.runtime_settings.judge_prompt_version,
            initial_versions=initial_versions,
            require_verdict_for_cutover=require_verdict_for_cutover,
            session_factory=self.session_factory if should_persist else None,
        )

    def build_feedback_service(
        self,
        *,
        state_path: Path | None = None,
    ) -> LocalFeedbackService:
        """Construct LocalFeedbackService wired to PostgresFeedbackRepository."""
        repo = PostgresFeedbackRepository(self.session_factory)
        if state_path is not None:
            return LocalFeedbackService.from_state_file(state_path, postgres_repo=repo)
        return LocalFeedbackService(postgres_repo=repo)

    def build_external_parser_adapter(self) -> ParserAdapter:
        """Build ProxyExternalParserAdapter targeting the isolated parser-proxy service."""
        return ProxyExternalParserAdapter(
            proxy_base_url=self.runtime_settings.parser_proxy_url,
        )

    def build_parse_runner(
        self,
        *,
        parser_adapter: ParserAdapter | None = None,
        lease_owner: str = "worker-online",
    ) -> ParseTaskRunner:
        """Construct ParseTaskRunner with local + optional external proxy fallback."""
        adapter = parser_adapter or LocalParserAdapter(
            self.object_store,
            external_adapter=self.build_external_parser_adapter(),
            allow_external_fallback=True,
        )
        return ParseTaskRunner(
            session_factory=self.session_factory,
            task_store=self.task_store,
            object_store=self.object_store,
            parser_adapter=adapter,
            engine=self.engine,
            lock_manager=self.lock_manager,
            audit_repo=AuditLogRepository(self.lock_manager),
            lease_owner=lease_owner,
        )

    def build_template_runner(
        self,
        *,
        lease_owner: str = "worker-online",
    ) -> TemplateImportRunner:
        """Construct TemplateImportRunner."""
        return TemplateImportRunner(
            session_factory=self.session_factory,
            task_store=self.task_store,
            object_store=self.object_store,
            registry=LocalTemplateRegistry(self.object_store),
            lease_owner=lease_owner,
        )

    def build_fill_runner(
        self,
        *,
        model_gateway: ModelGateway | None = None,
        lease_owner: str = "worker-online",
    ) -> FillTaskRunner:
        """Construct FillTaskRunner using local extraction unless gateway is explicitly enabled."""
        gw = model_gateway
        if gw is None and self.runtime_settings.external_model_url.strip():
            gw = self.build_model_gateway(is_external_provider=True)
        return FillTaskRunner(
            session_factory=self.session_factory,
            task_store=self.task_store,
            object_store=self.object_store,
            settings=self.storage_settings,
            model_gateway=gw,
            engine=self.engine,
            lock_manager=self.lock_manager,
            audit_repo=AuditLogRepository(self.lock_manager),
            lease_owner=lease_owner,
        )

    def build_parser_eval_runner(
        self,
        *,
        external_parser_adapter: ParserAdapter | None = None,
        model_gateway: ModelGateway | None = None,
        lease_owner: str = "worker-eval",
    ) -> ParserEvalRunner:
        """Construct ParserEvalRunner for Wave 2 BENCHMARK runs."""
        ext_adapter = external_parser_adapter or self.build_external_parser_adapter()
        gw = model_gateway
        if gw is None and self.runtime_settings.external_model_url.strip():
            gw = self.build_model_gateway(is_external_provider=True)
        return ParserEvalRunner(
            session_factory=self.session_factory,
            task_store=self.task_store,
            object_store=self.object_store,
            local_parser_adapter=LocalParserAdapter(self.object_store),
            external_parser_adapter=ext_adapter,
            model_gateway=gw,
            template_registry=LocalTemplateRegistry(self.object_store),
            pdf_engine=LocalPdfEngine(self.object_store),
            external_parser_versions=self.runtime_settings.parsed_external_parser_versions(),
            audit_repo=AuditLogRepository(self.lock_manager),
            lease_owner=lease_owner,
        )

    def build_llm_eval_runner(
        self,
        *,
        model_gateway: ModelGateway | None = None,
        external_parser_adapter: ParserAdapter | None = None,
        allow_external_judge: bool | None = None,
        lease_owner: str = "worker-eval",
    ) -> LlmEvalRunner:
        """Construct LlmEvalRunner wired with runtime gateway and judge settings."""
        ext_adapter = external_parser_adapter or self.build_external_parser_adapter()
        gw = model_gateway or self.build_model_gateway(is_external_provider=True)
        effective_judge = (
            self.runtime_settings.allow_external_judge
            if allow_external_judge is None
            else allow_external_judge
        )
        return LlmEvalRunner(
            session_factory=self.session_factory,
            task_store=self.task_store,
            object_store=self.object_store,
            model_gateway=gw,
            local_parser_adapter=LocalParserAdapter(self.object_store),
            external_parser_adapter=ext_adapter,
            external_parser_versions=self.runtime_settings.parsed_external_parser_versions(),
            allow_external_judge=effective_judge,
            quality_gate_service=self.quality_gate_service,
            judge_model_alias=self.runtime_settings.judge_model_alias,
            judge_prompt_version=self.runtime_settings.judge_prompt_version,
            audit_repo=AuditLogRepository(self.lock_manager),
            lease_owner=lease_owner,
        )

    def dispose(self) -> None:
        """Dispose database and Redis connections if owned by this container."""
        if not self.owns_resources:
            return
        try:
            self.redis_client.close()
        finally:
            self.engine.dispose()
