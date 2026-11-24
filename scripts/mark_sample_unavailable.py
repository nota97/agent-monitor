#!/usr/bin/env python3
"""维护人员登记已获人工批准的空样本检查；先预演，--apply 才写处置事件。"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database.session import SessionLocal
from models.workbench import Project, WorkItem
from services.fuyun_verification_service import record_sample_unavailable
from services.workbench_service import work_package_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("item_id")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--original-event-id", type=int, required=True)
    parser.add_argument("--original-check-id", required=True)
    parser.add_argument("--confirmation-event-id", type=int, required=True)
    parser.add_argument("--confirmation-check-id", required=True)
    parser.add_argument("--blocker-id", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--manual-plan", required=True)
    parser.add_argument("--apply", action="store_true")
    args = vars(parser.parse_args())
    item_id, apply = args.pop("item_id"), args.pop("apply")
    with SessionLocal() as db:
        try:
            item = db.get(WorkItem, item_id)
            project = db.get(Project, item.project_id) if item else None
            package = work_package_path(item, project) if project else None
            if package is None:
                raise ValueError("任务不存在或没有工作包")
            decision = record_sample_unavailable(db, item, package=package, **args)
            if apply:
                db.commit()
            else:
                db.rollback()
            print(json.dumps({"applied": apply, "disposition": decision}, ensure_ascii=False, indent=2))
        except (OSError, ValueError, KeyError, TypeError, StopIteration) as exc:
            db.rollback()
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
