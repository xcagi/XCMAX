#!/usr/bin/env python3
"""Apply and account for the bounded PR #3872 ownership-quarantine repair."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FHD = ROOT / "FHD"
BUDGET = FHD / "app/application/agent_orchestrator/budget.py"
QUEUE = FHD / "app/application/agent_orchestrator/task_execution_sql_repository.py"
REVIEW = ROOT / "config/source_growth_reviews.json"


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"{path}: expected one repair target, found {count}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def apply() -> None:
    text = BUDGET.read_text(encoding="utf-8")
    start = text.find("\ndef observe_queue_time(")
    end = text.find("\ndef preserve_time_budget", start)
    if start < 0 or end < 0:
        raise SystemExit("observe_queue_time block not found")
    replacement = '''

def observe_queue_time(db, execution, *, now, finished=False) -> bool:
    """Freeze the old lease and report ownership drift to the queue caller."""
    from sqlalchemy import inspect

    from app.application.agent_orchestrator.run_record_mapping import _record_to_run
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord

    if not execution.lease_owner or not inspect(db.connection()).has_table(
        AgentRunRecord.__tablename__
    ):
        return False
    record = db.get(AgentRunRecord, execution.run_id)
    queued = _record_to_run(record) if record is not None else None
    from app.application.agent_orchestrator.task_models import tenant_id_of_run

    if queued is None:
        return False
    if queued.user_id != execution.user_id or tenant_id_of_run(queued) != str(
        execution.tenant_id or ""
    ):
        return True
    ownership_mismatch = False
    child_ids = [queued.run_id]
    if queued.metadata.get("runtime_type") == "xiaox":
        child_ids += [
            row["child_run_id"]
            for row in (queued.metadata.get("xiaox_runtime", {}).get("calls") or {}).values()
            if row.get("child_run_id")
        ]
    for child_id in sorted(
        set(child_ids), key=lambda identity: (identity == queued.run_id, identity)
    ):
        preview_record = db.get(AgentRunRecord, child_id)
        preview = _record_to_run(preview_record) if preview_record is not None else None
        if not preview or not (preview.metadata.get("execution") or {}).get("active_time"):
            continue
        saved = (
            db.query(AgentRunRecord)
            .filter(AgentRunRecord.run_id == child_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        child = _record_to_run(saved) if saved is not None else None
        activity = (child.metadata.get("execution") or {}).get("active_time") if child else None
        if child is None or not activity:
            continue
        if child_id != queued.run_id and not any(
            _owned_time_child(queued, child, call)
            for call in (queued.metadata.get("xiaox_runtime", {}).get("calls") or {}).values()
        ):
            ownership_mismatch = True
            continue
        changed = False
        for segment in activity["segments"]:
            if segment.get("finished_at") is not None or (
                segment["lease_run_id"],
                segment["lease_owner"],
                segment["execution_count"],
            ) != (execution.run_id, execution.lease_owner, execution.execution_count):
                continue
            previous_segment = copy.deepcopy(segment)
            observed = max(segment["observed_at"], _stamp(execution.heartbeat_at))
            segment.update(
                observed_at=observed, lease_expires_at=_stamp(execution.lease_expires_at)
            )
            if finished:
                segment.update(
                    observed_at=max(observed, _stamp(now)), finished_at=max(observed, _stamp(now))
                )
            changed = changed or segment != previous_segment
        if changed:
            with time_budget_write(child.run_id):
                SQLAlchemyAgentRunRepository(auto_create=False).save_in_session(db, child)
    return ownership_mismatch
'''
    BUDGET.write_text(text[:start] + replacement + text[end:], encoding="utf-8")

    replace_once(
        QUEUE,
        "                effects: list[Any] = []\n                if recovered:\n",
        "                effects: list[Any] = []\n"
        "                ownership_mismatch = False\n"
        "                if recovered:\n",
    )
    replace_once(
        QUEUE,
        "                    observe_queue_time(db, candidate, now=current)\n",
        "                    ownership_mismatch = observe_queue_time(\n"
        "                        db, candidate, now=current\n"
        "                    )\n",
    )
    replace_once(
        QUEUE,
        "                exhausted = int(candidate.execution_count or 0) + 1 > DEFAULT_MAX_ATTEMPTS\n"
        "                if recovered and (effects or exhausted):\n"
        "                    target = \"unknown\" if effects else \"failed\"\n"
        "                    code = \"needs_verification\" if effects else \"retries_exhausted\"\n",
        "                needs_verification = bool(effects) or ownership_mismatch\n"
        "                exhausted = int(candidate.execution_count or 0) + 1 > DEFAULT_MAX_ATTEMPTS\n"
        "                if recovered and (needs_verification or exhausted):\n"
        "                    target = \"unknown\" if needs_verification else \"failed\"\n"
        "                    code = (\n"
        "                        \"needs_verification\"\n"
        "                        if needs_verification\n"
        "                        else \"retries_exhausted\"\n"
        "                    )\n",
    )
    replace_once(
        QUEUE,
        "                            AgentTaskExecutionRecord.finished_at: None if effects else current,\n",
        "                            AgentTaskExecutionRecord.finished_at: (\n"
        "                                None if needs_verification else current\n"
        "                            ),\n",
    )
    replace_once(
        QUEUE,
        "            observe_queue_time(db, existing, now=now, finished=require_claim)\n",
        "            if observe_queue_time(db, existing, now=now, finished=require_claim):\n"
        "                raise ValueError(\"queue activity ownership changed\")\n",
    )


def refresh() -> None:
    payload = json.loads(REVIEW.read_text(encoding="utf-8"))
    reviews = payload["reviews"]
    note = (
        " Current repair quarantines historical child-ownership drift as "
        "needs_verification during lease recovery while retaining fail-closed "
        "behavior for winning state transitions."
    )
    for local in (BUDGET, QUEUE):
        repo_path = local.relative_to(ROOT).as_posix()
        review = reviews.get(repo_path)
        if review is None:
            continue
        review["head_blob"] = subprocess.check_output(
            ["git", "-C", str(ROOT), "hash-object", repo_path], text=True
        ).strip()
        review["after_lines"] = len(local.read_text(encoding="utf-8").splitlines())
        if note.strip() not in review["validation"]:
            review["validation"] += note
    REVIEW.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in {"apply", "refresh"}:
        raise SystemExit("usage: pr3872_queue_ownership_repair.py {apply|refresh}")
    if sys.argv[1] == "apply":
        apply()
    else:
        refresh()


if __name__ == "__main__":
    main()
