from __future__ import annotations

from sqlalchemy.orm import Session

from models.audit import Audit


def record_audit(db: Session, user_id: str, command: str, success: bool, result: str | None = None, error: str | None = None) -> None:
    db.add(Audit(user_id=user_id, command=command, success=success, result=result, error=error))
    db.commit()
