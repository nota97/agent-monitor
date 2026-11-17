#!/usr/bin/env python3
"""只读统计最近任务；--compare N 比较最近 N 个与此前 N 个任务。"""
import argparse
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database.session import SessionLocal
from models.workbench import Review, TaskEvent, WorkItem
from services.timing_service import item_timing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--last", type=int, default=10)
    parser.add_argument("--compare", type=int)
    parser.add_argument("--project-id", type=int)
    parser.add_argument("--mode", choices=["investigate", "change", "delivery"])
    args = parser.parse_args()
    size = args.compare or args.last
    if size < 1:
        parser.error("任务数必须大于 0")
    with SessionLocal() as db:
        query = db.query(WorkItem).filter_by(status="done")
        if args.project_id is not None:
            query = query.filter_by(project_id=args.project_id)
        if args.mode:
            query = query.filter_by(mode=args.mode)
        items = query.order_by(WorkItem.created_at.desc()).limit(size * (2 if args.compare else 1)).all()
        rows = []
        for item in items:
            timing = item_timing(db, item)
            events = db.query(TaskEvent).filter_by(work_item_id=item.id).all()
            reviews = db.query(Review).filter_by(work_item_id=item.id).all()
            rows.append({"id": item.id, "title": item.title, "project_id": item.project_id, "mode": item.mode,
                         **timing, "human_rejections": sum(r.status == "rejected" for r in reviews),
                         "reviewer_blocks": sum(e.kind == "reviewer_completed" and any(json.loads(e.payload or "{}").get(k) == "block" for k in ["standards_status", "spec_status"]) for e in events)})
    result = {"items": rows}
    for name, group in [("recent", rows[:size]), ("previous", rows[size:])]:
        if group:
            result[name] = {"count": len(group), "execution_median_seconds": statistics.median(r["execution_seconds"] for r in group),
                            "model_turns_median": statistics.median(r["model_turns"] for r in group),
                            "code_scout_timeout_rate": sum(r["code_scout_timeouts"] for r in group) / max(1, sum(r["code_scout_calls"] for r in group)),
                            "delivery_generation_median_seconds": statistics.median(r["delivery_generation_seconds"] for r in group),
                            "human_rejections": sum(r["human_rejections"] for r in group),
                            "reviewer_blocks": sum(r["reviewer_blocks"] for r in group)}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
