"""Live PostgreSQL 36-table schema, constraints, and pgvector 1024-dim tests."""

from __future__ import annotations

import uuid
from datetime import date

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import KnowledgeKind, RoleCode
from apd.storage import ALL_TABLE_MODELS, SeedRepository, session_scope
from apd.storage.models import KnowledgeEntryModel, UserModel, UserRoleModel


def test_thirty_six_tables_and_pgvector_extension(pg_engine: Engine) -> None:
    expected_tables = {model.__tablename__ for model in ALL_TABLE_MODELS}
    assert len(expected_tables) == 36

    with pg_engine.connect() as conn:
        actual_tables = set(
            conn.execute(
                sa.text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename != 'alembic_version'"
                )
            ).scalars()
        )
        assert expected_tables == actual_tables

        vector_ext = conn.execute(
            sa.text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
        ).scalar()
        assert vector_ext == "vector"


def test_knowledge_entry_1024_dim_pgvector_roundtrip_and_cosine_search(
    pg_session_factory: sessionmaker[Session],
    seed_test_user: UserModel,
) -> None:
    vec_a = [1.0] + [0.0] * 1023
    vec_b = [0.0, 1.0] + [0.0] * 1022
    source_a = f"rule-{uuid.uuid4().hex}"
    source_b = f"rule-{uuid.uuid4().hex}"

    with session_scope(pg_session_factory) as session:
        session.add_all(
            [
                KnowledgeEntryModel(
                    kind=KnowledgeKind.RULE.value,
                    source_ref=source_a,
                    version="1",
                    locale="en-US",
                    valid_from=date(2026, 1, 1),
                    content="Synthetic rule A for company legal name",
                    embedding_version="bge-m3@1",
                    dense=vec_a,
                    sparse={"101": 0.9},
                    approved_by=seed_test_user.id,
                ),
                KnowledgeEntryModel(
                    kind=KnowledgeKind.RULE.value,
                    source_ref=source_b,
                    version="1",
                    locale="en-US",
                    valid_from=date(2026, 1, 1),
                    content="Synthetic rule B for mailing address",
                    embedding_version="bge-m3@1",
                    dense=vec_b,
                    sparse={"202": 0.8},
                    approved_by=seed_test_user.id,
                ),
            ]
        )

    with session_scope(pg_session_factory) as session:
        nearest = session.execute(
            sa.select(KnowledgeEntryModel)
            .where(KnowledgeEntryModel.source_ref.in_([source_a, source_b]))
            .order_by(KnowledgeEntryModel.dense.cosine_distance(vec_a))
            .limit(1)
        ).scalar_one()
        assert nearest.source_ref == source_a


def test_user_roles_nulls_not_distinct_constraint(
    pg_session_factory: sessionmaker[Session],
) -> None:
    subject = f"null-distinct-{uuid.uuid4().hex[:8]}@local.dev"
    with session_scope(pg_session_factory) as session:
        seed = SeedRepository()
        roles = seed.ensure_default_roles(session)
        user = seed.ensure_user(session, subject=subject, display_name="Null Distinct Tester")
        user_id = user.id
        role_id = roles[RoleCode.OPERATOR].id

        session.add(
            UserRoleModel(
                user_id=user_id,
                role_id=role_id,
                company_id=None,
                permissions=["company.create"],
            )
        )

    with pytest.raises(IntegrityError), session_scope(pg_session_factory) as session:
        session.add(
            UserRoleModel(
                user_id=user_id,
                role_id=role_id,
                company_id=None,
                permissions=["batch.create"],
            )
        )
