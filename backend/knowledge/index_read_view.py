from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.core.config import DATABASE_URL
from backend.db.models import IndexVersion
from backend.indexing import pg_store

# A reader may use additional ordinary database sessions for retrieval. Give
# the transaction holding its protection lock a separate, bounded pool.
_view_engine = create_engine(
    DATABASE_URL, pool_pre_ping=True, pool_size=4, max_overflow=4, pool_timeout=5,
    connect_args={"connect_timeout": 10},
)


@dataclass(frozen=True)
class IndexReadView:
    version_id: int
    content_revision: int


_current_view: ContextVar[IndexReadView | None] = ContextVar("current_index_read_view", default=None)


@contextmanager
def index_read_view() -> Iterator[None]:
    if _current_view.get() is not None:
        yield
        return
    for _ in range(3):
        with Session(_view_engine) as session, session.begin():
            active = pg_store.require_active_version(session)
            version_id = active.id
            pg_store.lock_index_version_for_read(session, version_id)
            version = session.get(IndexVersion, version_id, populate_existing=True)
            if version is None:
                continue
            token = _current_view.set(IndexReadView(version.id, version.content_revision))
            try:
                yield
            finally:
                _current_view.reset(token)
            return
    raise pg_store.VersionError("Active index changed before a retrieval view could be opened")


def current_read_view() -> IndexReadView | None:
    return _current_view.get()


def require_search_version(session: Session) -> IndexVersion:
    view = current_read_view()
    if view is None:
        return pg_store.require_active_version(session)
    version = session.get(IndexVersion, view.version_id)
    if version is None or version.content_revision != view.content_revision:
        raise pg_store.VersionError("The pinned retrieval view is unavailable")
    return version
