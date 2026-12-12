"""PostgreSQL engine, transaction scopes, and advisory lock / heavy-compute permits."""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import sqlalchemy as sa
from sqlalchemy import Connection, Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def create_db_engine(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 10,
    pool_pre_ping: bool = True,
) -> Engine:
    """Create a configured SQLAlchemy PostgreSQL engine."""
    return create_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=pool_pre_ping,
        future=True,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a sessionmaker bound to the given engine."""
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False, future=True)


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional SQLAlchemy Session scope with commit/rollback."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def advisory_lock_key(name: str) -> int:
    """Derive a deterministic signed 64-bit PostgreSQL advisory lock key from a string."""
    digest = hashlib.sha256(name.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


class PostgresAdvisoryLockManager:
    """PostgreSQL session-level and transaction-level advisory lock primitives."""

    def try_session_lock(self, conn: Connection, name: str) -> bool:
        """Attempt non-blocking session-level pg_try_advisory_lock."""
        key = advisory_lock_key(name)
        acquired: bool = bool(
            conn.execute(
                sa.text("SELECT pg_try_advisory_lock(:key)"),
                {"key": key},
            ).scalar_one()
        )
        return acquired

    def acquire_session_lock(self, conn: Connection, name: str) -> None:
        """Acquire blocking session-level pg_advisory_lock."""
        key = advisory_lock_key(name)
        conn.execute(sa.text("SELECT pg_advisory_lock(:key)"), {"key": key})

    def release_session_lock(self, conn: Connection, name: str) -> bool:
        """Release session-level pg_advisory_unlock."""
        key = advisory_lock_key(name)
        released: bool = bool(
            conn.execute(
                sa.text("SELECT pg_advisory_unlock(:key)"),
                {"key": key},
            ).scalar_one()
        )
        return released

    def xact_lock(self, session: Session, name: str) -> None:
        """Acquire transaction-scoped pg_advisory_xact_lock (auto-released on commit/rollback)."""
        key = advisory_lock_key(name)
        session.execute(sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def try_xact_lock(self, session: Session, name: str) -> bool:
        """Attempt non-blocking transaction-scoped pg_try_advisory_xact_lock."""
        key = advisory_lock_key(name)
        acquired: bool = bool(
            session.execute(
                sa.text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": key},
            ).scalar_one()
        )
        return acquired

    @contextmanager
    def heavy_compute_permit(
        self,
        engine: Engine,
        *,
        is_eval: bool = False,
        online_queue_busy_check: Callable[[], bool] | None = None,
        lock_name: str = "heavy_compute:global",
        blocking: bool = False,
    ) -> Iterator[bool]:
        """Compete for the single-host heavy-compute concurrency=1 permit (Architecture §6).

        Session-level lock stays tied to a dedicated connection; if the worker dies or loses
        connectivity, PostgreSQL automatically releases the lock. Evaluation workers yield
        immediately when the online queue is busy.
        """
        if is_eval and online_queue_busy_check is not None and online_queue_busy_check():
            yield False
            return

        with engine.connect() as conn:
            conn = conn.execution_options(isolation_level="AUTOCOMMIT")
            acquired = False
            try:
                if blocking:
                    self.acquire_session_lock(conn, lock_name)
                    acquired = True
                else:
                    acquired = self.try_session_lock(conn, lock_name)
                yield acquired
            finally:
                if acquired:
                    with contextlib.suppress(Exception):
                        # Connection drop releases session advisory lock automatically.
                        self.release_session_lock(conn, lock_name)
