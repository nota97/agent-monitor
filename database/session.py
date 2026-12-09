from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from settings import BASE_DIR, get_settings

settings = get_settings()
database_url = settings.app.database_url
if database_url.startswith("sqlite:///./"):
    db_path = BASE_DIR / database_url.removeprefix("sqlite:///./")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    database_url = f"sqlite:///{db_path}"

is_sqlite = database_url.startswith("sqlite")
engine = create_engine(
    database_url,
    connect_args={"check_same_thread": False, "timeout": 30.0} if is_sqlite else {},
)


if is_sqlite:
    @event.listens_for(engine, "connect")
    def configure_sqlite(connection, _record) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    from models.audit import Audit  # noqa: F401
    from models.task import Task  # noqa: F401
    from models.workbench import Blocker, ExecutionRun, Project, Review, ReviewImageArtifact, RunnerCommand, TaskEvent, WorkItem, WorkItemImportReceipt  # noqa: F401

    Base.metadata.create_all(bind=engine)
    if is_sqlite:
        from database.migrations import apply_sqlite_migrations

        with engine.begin() as connection:
            apply_sqlite_migrations(connection)
