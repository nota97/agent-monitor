from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from database.session import get_db
from schemas import TaskCreate, TaskOut
from services.task_service import create_task, get_task, list_tasks, run_claude_task

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.post("", response_model=TaskOut)
def submit_task(payload: TaskCreate, background_tasks: BackgroundTasks, db: Session = Depends(get_db)) -> TaskOut:
    try:
        task = create_task(db, payload.agent, payload.prompt, payload.requester)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    background_tasks.add_task(run_claude_task, task.id)
    return TaskOut.model_validate(task)


@router.get("", response_model=list[TaskOut])
def tasks(limit: int = Query(default=10, ge=1, le=100), db: Session = Depends(get_db)) -> list[TaskOut]:
    return [TaskOut.model_validate(item) for item in list_tasks(db, limit)]


@router.get("/{task_id}", response_model=TaskOut)
def task_detail(task_id: str, db: Session = Depends(get_db)) -> TaskOut:
    task = get_task(db, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return TaskOut.model_validate(task)
