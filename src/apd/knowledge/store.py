"""Knowledge entry stores: in-memory and PostgreSQL pgvector (`knowledge_entries`)."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Protocol, cast, runtime_checkable

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import KnowledgeKind
from apd.knowledge.embedder import cosine_similarity
from apd.knowledge.models import KnowledgeEntryRecord
from apd.storage.db import session_scope
from apd.storage.models import KnowledgeEntryModel


@runtime_checkable
class KnowledgeStore(Protocol):
    """Port for storing and scoping non-sensitive RULE/MAPPING knowledge entries."""

    def upsert(self, record: KnowledgeEntryRecord) -> KnowledgeEntryRecord:
        """Insert or update a knowledge entry."""
        ...

    def query_dense_top_k(
        self,
        *,
        query_dense: list[float],
        as_of_date: date,
        kind: KnowledgeKind | None = None,
        locale: str | None = None,
        limit: int = 20,
    ) -> list[tuple[KnowledgeEntryRecord, float]]:
        """Return top-k active entries ordered by dense cosine similarity."""
        ...

    def list_scoped(
        self,
        *,
        as_of_date: date,
        kind: KnowledgeKind | None = None,
        locale: str | None = None,
    ) -> list[KnowledgeEntryRecord]:
        """List all active scoped RULE/MAPPING entries."""
        ...


class InMemoryKnowledgeStore:
    """In-memory KnowledgeStore for isolated unit tests."""

    def __init__(self) -> None:
        self._records: dict[tuple[KnowledgeKind, str, str, str], KnowledgeEntryRecord] = {}

    def upsert(self, record: KnowledgeEntryRecord) -> KnowledgeEntryRecord:
        key = (record.kind, record.source_ref, record.version, record.locale)
        stored = record.model_copy(
            update={"entry_id": record.entry_id or str(uuid.uuid4())}
        )
        self._records[key] = stored
        return stored

    def list_scoped(
        self,
        *,
        as_of_date: date,
        kind: KnowledgeKind | None = None,
        locale: str | None = None,
    ) -> list[KnowledgeEntryRecord]:
        matched: list[KnowledgeEntryRecord] = []
        for rec in self._records.values():
            if kind is not None and rec.kind != kind:
                continue
            if locale is not None and rec.locale != locale:
                continue
            if rec.valid_from > as_of_date:
                continue
            if rec.valid_to is not None and rec.valid_to < as_of_date:
                continue
            matched.append(rec)
        return matched

    def query_dense_top_k(
        self,
        *,
        query_dense: list[float],
        as_of_date: date,
        kind: KnowledgeKind | None = None,
        locale: str | None = None,
        limit: int = 20,
    ) -> list[tuple[KnowledgeEntryRecord, float]]:
        scoped = self.list_scoped(as_of_date=as_of_date, kind=kind, locale=locale)
        scored = [(rec, cosine_similarity(query_dense, rec.dense)) for rec in scoped]
        scored.sort(key=lambda pair: (-pair[1], pair[0].source_ref, pair[0].version))
        return scored[:limit]


class PostgresKnowledgeStore:
    """PostgreSQL `knowledge_entries` store backed by pgvector(1024) + JSONB sparse."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        source_ref_prefix: str | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._source_ref_prefix = source_ref_prefix

    @staticmethod
    def _to_record(row: KnowledgeEntryModel) -> KnowledgeEntryRecord:
        dense_list = [float(x) for x in (row.dense if row.dense is not None else [0.0] * 1024)]
        return KnowledgeEntryRecord(
            entry_id=str(row.id),
            kind=KnowledgeKind(row.kind),
            source_ref=row.source_ref,
            version=row.version,
            locale=row.locale,
            valid_from=row.valid_from,
            valid_to=row.valid_to,
            content=row.content,
            embedding_version=row.embedding_version,
            dense=dense_list,
            sparse={str(k): float(v) for k, v in (row.sparse or {}).items()},
            approved_by=str(row.approved_by),
            aliases=[],
        )

    def _scope_filters(
        self,
        *,
        as_of_date: date,
        kind: KnowledgeKind | None,
        locale: str | None,
    ) -> list[sa.ColumnElement[bool]]:
        filters: list[sa.ColumnElement[bool]] = [
            KnowledgeEntryModel.valid_from <= as_of_date,
            sa.or_(
                KnowledgeEntryModel.valid_to.is_(None),
                KnowledgeEntryModel.valid_to >= as_of_date,
            ),
        ]
        if kind is not None:
            filters.append(KnowledgeEntryModel.kind == kind.value)
        if locale is not None:
            filters.append(KnowledgeEntryModel.locale == locale)
        if self._source_ref_prefix is not None:
            filters.append(KnowledgeEntryModel.source_ref.startswith(self._source_ref_prefix))
        return filters

    def upsert(self, record: KnowledgeEntryRecord) -> KnowledgeEntryRecord:
        approved_uuid = uuid.UUID(record.approved_by)
        with session_scope(self._session_factory) as session:
            existing = session.execute(
                sa.select(KnowledgeEntryModel).where(
                    KnowledgeEntryModel.kind == record.kind.value,
                    KnowledgeEntryModel.source_ref == record.source_ref,
                    KnowledgeEntryModel.version == record.version,
                    KnowledgeEntryModel.locale == record.locale,
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.valid_from = record.valid_from
                existing.valid_to = record.valid_to
                existing.content = record.content
                existing.embedding_version = record.embedding_version
                existing.dense = record.dense
                existing.sparse = record.sparse
                existing.approved_by = approved_uuid
                session.flush()
                return self._to_record(existing)

            row = KnowledgeEntryModel(
                kind=record.kind.value,
                source_ref=record.source_ref,
                version=record.version,
                locale=record.locale,
                valid_from=record.valid_from,
                valid_to=record.valid_to,
                content=record.content,
                embedding_version=record.embedding_version,
                dense=record.dense,
                sparse=record.sparse,
                approved_by=approved_uuid,
            )
            session.add(row)
            session.flush()
            return self._to_record(row)

    def list_scoped(
        self,
        *,
        as_of_date: date,
        kind: KnowledgeKind | None = None,
        locale: str | None = None,
    ) -> list[KnowledgeEntryRecord]:
        with session_scope(self._session_factory) as session:
            filters = self._scope_filters(as_of_date=as_of_date, kind=kind, locale=locale)
            rows = (
                session.execute(
                    sa.select(KnowledgeEntryModel)
                    .where(*filters)
                    .order_by(KnowledgeEntryModel.source_ref, KnowledgeEntryModel.version)
                )
                .scalars()
                .all()
            )
            return [self._to_record(r) for r in rows]

    def query_dense_top_k(
        self,
        *,
        query_dense: list[float],
        as_of_date: date,
        kind: KnowledgeKind | None = None,
        locale: str | None = None,
        limit: int = 20,
    ) -> list[tuple[KnowledgeEntryRecord, float]]:
        with session_scope(self._session_factory) as session:
            filters = self._scope_filters(as_of_date=as_of_date, kind=kind, locale=locale)
            filters.append(KnowledgeEntryModel.dense.is_not(None))
            dist_expr = KnowledgeEntryModel.dense.cosine_distance(query_dense)
            rows = session.execute(
                sa.select(KnowledgeEntryModel, dist_expr.label("dist"))
                .where(*filters)
                .order_by(dist_expr)
                .limit(limit)
            ).all()
            return [
                (
                    self._to_record(cast(KnowledgeEntryModel, row[0])),
                    max(0.0, 1.0 - float(row[1])),
                )
                for row in rows
            ]


__all__ = [
    "InMemoryKnowledgeStore",
    "KnowledgeStore",
    "PostgresKnowledgeStore",
]
