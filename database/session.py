from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from settings import BASE_DIR, get_settings

settings = get_settings()
database_url = settings.app.database_url
if database_url.startswith("sqlite:///./"):
    db_path = BASE_DIR / database_url.removeprefix("sqlite:///./")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    database_url = f"sqlite:///{db_path}"

engine = create_engine(database_url, connect_args={"check_same_thread": False} if database_url.startswith("sqlite") else {})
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
    from models.workbench import Blocker, ExecutionRun, Project, Review, TaskEvent, WorkItem  # noqa: F401

    Base.metadata.create_all(bind=engine)
