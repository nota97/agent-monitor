from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.orm import Session

from database.session import get_db
from schemas import WechatCommandIn, WechatCommandOut, WechatPushIn
from providers.wechaty_provider import push_message
from services.audit_service import record_audit
from services.command_service import handle_wechat_command

router = APIRouter(prefix="/api/wechat", tags=["wechat"])


@router.post("/command", response_model=WechatCommandOut)
def command(payload: WechatCommandIn, background_tasks: BackgroundTasks, db: Session = Depends(get_db)) -> WechatCommandOut:
    try:
        result = handle_wechat_command(payload.user_id, payload.command, db, background_tasks)
        record_audit(db, payload.user_id, payload.command, result.content != "无权限", result.content[:1000], None)
        return result
    except Exception as exc:
        record_audit(db, payload.user_id, payload.command, False, None, str(exc))
        raise


@router.post("/push")
def push(payload: WechatPushIn) -> dict[str, str]:
    ok = push_message(payload.user_id, payload.content, payload.type, payload.path)
    return {"status": "ok" if ok else "failed"}
