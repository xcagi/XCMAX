# mypy: disable-error-code="arg-type, assignment, union-attr"
"""Employee CR approval: preserve the reviewed baseline and record uncertain effects."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, cast

from sqlalchemy.engine import CursorResult

from modstore_server.employee_change_request_submission import (
    defer_write_as_change_request as defer_write_as_change_request,
)
from modstore_server.employee_change_request_verification import (
    ChangeConflict,
    ChangeWriteUnconfirmed,
)
from modstore_server.employee_change_request_verification import (
    _git_suggestions as _git_suggestions,
)
from modstore_server.employee_change_request_verification import (
    _guard_under_workspace as _guard_under_workspace,
)
from modstore_server.employee_change_request_verification import (
    _maybe_run_post_apply_consistency as _maybe_run_post_apply_consistency,
)
from modstore_server.employee_change_request_verification import (
    _maybe_run_post_apply_pytest as _maybe_run_post_apply_pytest,
)
from modstore_server.employee_change_request_verification import (
    _request_post_apply_self_repair as _request_post_apply_self_repair,
)
from modstore_server.employee_change_request_verification import (
    _run_post_apply_verification as _run_post_apply_verification,
)
from modstore_server.employee_change_request_verification import (
    file_baseline,
    git_workspace_baseline,
    locked_change_target,
    replace_reviewed_file,
)
from modstore_server.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _snapshot_globs(data: dict, key: str) -> list[str]:
    value = data.get(key, [])
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ValueError("invalid policy snapshot: " + key)
    return value


def _authorize_apply(session, row, data: dict, target: str, actor: int, repo: Path) -> str:
    """Re-read the current identity and pack; snapshots may restrict, never grant."""
    from modstore_server.employee_runtime import load_employee_pack
    from modstore_server.employee_scope_policy import (
        validate_agent_repo_write,
        workspace_policy_from_manifest,
    )
    from modstore_server.models import User

    if type(actor) is not int or actor < 0:
        raise PermissionError("invalid approval identity")
    if actor:
        user = session.get(User, actor, populate_existing=True)
        if (
            user is None
            or not user.is_admin
            or user.deleted_at is not None
            or str(user.account_state or "") == "suspended"
        ):
            raise PermissionError("approver is no longer an active administrator")
    pack = load_employee_pack(session, str(row.source_employee_id or ""))
    if not isinstance(pack, dict) or not isinstance(pack.get("manifest"), dict):
        raise PermissionError("employee pack or current scope unavailable")
    sg, fg, ag = workspace_policy_from_manifest(pack["manifest"])
    rel_repo = str(Path(target).relative_to(repo)).replace("\\", "/")
    for scope, forbidden in (
        (sg, fg),
        (
            _snapshot_globs(data, "scope_globs_snapshot"),
            _snapshot_globs(data, "forbidden_globs_snapshot"),
        ),
    ):
        allowed, reason = validate_agent_repo_write(rel_repo, scope, forbidden)
        if not allowed:
            raise PermissionError(reason)
    if not actor:
        from modstore_server.auto_approve_policy import (
            _auto_approve_enabled,
            _path_requires_manual_approval,
            _require_ci,
            classify_change_risk,
        )
        from modstore_server.autonomy_guard_delegate import evaluate_risk
        from modstore_server.retort_clarification_gate import (
            clarification_blocks_auto_approve,
        )

        row_globs = json.loads(row.approval_required_globs_json or "[]")
        if not isinstance(row_globs, list) or any(not isinstance(v, str) for v in row_globs):
            raise ValueError("invalid approval policy snapshot")
        approval = [
            *ag,
            *_snapshot_globs(data, "approval_required_globs_snapshot"),
            *row_globs,
        ]
        if not _auto_approve_enabled() or _path_requires_manual_approval(rel_repo, approval):
            raise PermissionError("current policy requires human approval")
        if clarification_blocks_auto_approve(int(row.id)).get("blocked"):
            raise PermissionError("clarification requires human approval")
        risk, _ = classify_change_risk(
            rel_repo,
            data["content"],
            scope_globs=sg,
            forbidden_globs=fg,
            approval_required_globs=approval,
        )
        decision = evaluate_risk(
            {"action": "code_write", "risk_level": risk},
            {
                "change_request_id": int(row.id),
                "path": rel_repo,
                "content_sha256": hashlib.sha256(data["content"].encode("utf-8")).hexdigest(),
            },
            action_id=f"change-request:{int(row.id)}:apply",
            source="modstore.employee_change_request_service",
        )
        if not decision.allowed or getattr(decision, "requires_confirmation", True):
            raise PermissionError(decision.reason)
        if _require_ci() or os.environ.get("MODSTORE_CR_NARROW_CI_ENABLED", "1").lower() in (
            "1",
            "true",
            "yes",
            "on",
        ):
            from modstore_server.cr_narrow_ci import run_narrow_ci_validation

            narrow = run_narrow_ci_validation(rel_repo, data["content"])
            if not narrow.get("ok") or narrow.get("skipped"):
                raise PermissionError("automatic approval lacks successful narrow CI evidence")
    return rel_repo


def _persist_attempt(
    sf, cid: int, expected_blob: str, data: dict, status: str, error: str = "", **values
) -> str:
    """Conditional settlement cannot undo another approval or replay an uncertain write."""
    from sqlalchemy import update

    from modstore_server.models import EmployeeChangeRequest

    blob = json.dumps(data, ensure_ascii=False)
    with sf() as session:
        persist_result = cast(
            CursorResult[Any],
            session.execute(
                update(EmployeeChangeRequest)
                .where(
                    EmployeeChangeRequest.id == cid,
                    EmployeeChangeRequest.status == "applying",
                    EmployeeChangeRequest.diff_blob == expected_blob,
                )
                .values(status=status, diff_blob=blob, error=error[:2000], **values)
            ),
        )
        if persist_result.rowcount != 1:
            raise RuntimeError("approval fence lost; outcome requires reconciliation")
        session.commit()
    return blob


def _confirm_git_receipt(repo: Path, rel: str, receipt: dict, result: dict) -> str:
    """A success/no-op must identify the exact commit containing the applied bytes."""
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True,
        timeout=15,
        shell=False,
    )
    sha = head.stdout.decode("ascii").strip()
    if head.returncode or not sha:
        raise ValueError("applied commit SHA unavailable")
    if result.get("commit_sha") and result["commit_sha"] != sha:
        raise ValueError("HEAD changed before applied commit verification")
    blob = subprocess.run(
        ["git", "-C", str(repo), "show", f"{sha}:{rel}"],
        capture_output=True,
        timeout=15,
        shell=False,
    )
    if blob.returncode or hashlib.sha256(blob.stdout).hexdigest() != receipt["sha256"]:
        raise ValueError("Git receipt does not contain the reviewed file")
    return sha


def apply_employee_change_request(
    change_request_id: int, approved_by_user_id: int
) -> Dict[str, Any]:
    """Claim once, compare the original worktree, apply atomically, then verify."""
    from sqlalchemy import update

    from modstore_server.change_merge import change_data, resolve_conflict
    from modstore_server.incident_bus import publish
    from modstore_server.integrations.ops_action_handlers import repo_root
    from modstore_server.models import EmployeeChangeRequest, get_session_factory

    cid, actor = int(change_request_id), approved_by_user_id
    sf = get_session_factory()
    raw_blob = ""
    src = ""
    claimed = False
    write_started = False
    receipt = None
    expected_blob = ""
    data: dict = {}
    strategy = os.environ.get("MODSTORE_CR_MERGE_STRATEGY", "fail_on_conflict").strip().lower()
    try:
        with sf() as session:
            row = session.get(EmployeeChangeRequest, cid)
            if row is None:
                return {"ok": False, "error": "not found"}
            if row.status != "pending":
                return {
                    "ok": False,
                    "error": f"status is {row.status}, expected pending",
                }
            raw_blob, src = row.diff_blob, str(row.source_employee_id or "")
            if strategy not in ("fail_on_conflict", "llm_merge"):
                raise ValueError("unsupported merge strategy; automatic overwrite is forbidden")
            data, workspace, path, target = change_data(row)
            repo = repo_root().resolve()
            rel_repo = _authorize_apply(session, row, data, target, actor, repo)
            git_baseline = data.get("git_baseline")
            if (
                not isinstance(git_baseline, dict)
                or git_workspace_baseline(workspace, path) != git_baseline
            ):
                raise ChangeConflict("Git workspace/HEAD/index baseline changed or unavailable")
            if git_baseline.get("kind") == "git" and git_baseline.get("root") != str(repo):
                raise ValueError(
                    "target belongs to a different Git worktree than the verification pipeline"
                )
            if git_baseline.get("kind") not in ("git", "none"):
                raise ValueError("Git baseline cannot be confirmed")
            git_branch, staged_commit = (
                str(row.git_branch or ""),
                str(row.staged_commit_sha or ""),
            )
            summary, risk = str(row.diff_summary or ""), str(row.risk_level or "")
        # A busy directory leaves the request pending: no claim or write has happened.
        # Once a claim is committed, it is never automatically reset to pending.
        with locked_change_target(workspace, path, data["file_baseline"]) as (
            parent_fd,
            name,
            prepared_baseline,
        ):
            with sf() as session:
                current = session.get(EmployeeChangeRequest, cid, populate_existing=True)
                if current is None or current.status != "pending" or current.diff_blob != raw_blob:
                    return {"ok": False, "error": "proposal or approval status changed"}
                _authorize_apply(session, current, data, target, actor, repo)
                for other in session.query(EmployeeChangeRequest).filter(
                    EmployeeChangeRequest.id != cid,
                    EmployeeChangeRequest.status.in_(["applying", "outcome_unknown"]),
                ):
                    try:
                        _, _, _, other_target = change_data(other)
                    except RECOVERABLE_ERRORS:
                        if other.workspace_root_hint == current.workspace_root_hint:
                            raise ChangeConflict(
                                "another unconfirmed workspace change requires reconciliation"
                            )
                    else:
                        if other_target == target:
                            raise ChangeConflict(
                                f"CR-{other.id} has an unconfirmed effect on this target"
                            )
                if file_baseline(workspace, path) != prepared_baseline:
                    raise ChangeConflict("target changed since submission; preserve current work")
                if git_workspace_baseline(workspace, path) != git_baseline:
                    raise ChangeConflict("Git baseline changed before claiming the proposal")
                attempt: Dict[str, Any] = {
                    "id": uuid.uuid4().hex,
                    "started_at": datetime.now(UTC).isoformat(),
                    "approval_mode": "administrator" if actor else "autonomy",
                    "expected_sha256": hashlib.sha256(data["content"].encode("utf-8")).hexdigest(),
                    "stage": "claimed",
                }
                data["apply_attempt"] = attempt
                expected_blob = json.dumps(data, ensure_ascii=False)
                claim_result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(EmployeeChangeRequest)
                        .where(
                            EmployeeChangeRequest.id == cid,
                            EmployeeChangeRequest.status == "pending",
                            EmployeeChangeRequest.diff_blob == raw_blob,
                        )
                        .values(
                            status="applying",
                            diff_blob=expected_blob,
                            error="",
                            approved_by_user_id=actor or None,
                            approved_at=datetime.now(UTC),
                        )
                    ),
                )
                if claim_result.rowcount != 1:
                    return {
                        "ok": False,
                        "error": "another approval already claimed this request",
                    }
                # A lost acknowledgement can leave a durable claim. Never write on that uncertainty.
                claimed = True
                session.commit()
            # Refresh authorization after the durable claim, under the same filesystem lock.
            with sf() as session:
                current = session.get(EmployeeChangeRequest, cid, populate_existing=True)
                if (
                    current is None
                    or current.status != "applying"
                    or current.diff_blob != expected_blob
                ):
                    raise ValueError("approval claim no longer belongs to this attempt")
                _authorize_apply(session, current, data, target, actor, repo)
            if git_workspace_baseline(workspace, path) != git_baseline:
                raise ChangeConflict("Git baseline changed before replacement")
            write_started = True
            receipt = replace_reviewed_file(
                parent_fd,
                name,
                data["content"],
                prepared_baseline,
                workspace_root=workspace,
            )
            attempt["file_receipt"], attempt["stage"] = receipt, "files_applied"
            expected_blob = _persist_attempt(
                sf,
                cid,
                expected_blob,
                data,
                "applying",
                applied_at=datetime.now(UTC),
            )
            # "applied" describes a confirmed file effect only, never a complete delivery.
            try:
                publish(
                    "change_request.applied",
                    {
                        "change_request_id": cid,
                        "path": path[:500],
                        "approved_by_user_id": actor,
                        "verified": False,
                        "file_sha256": receipt["sha256"],
                        "attempt_id": attempt["id"],
                    },
                    source=src or "system",
                )
            except RECOVERABLE_ERRORS:
                logger.exception("CR file-effect notification failed")
            verify_out = _run_post_apply_verification(
                repo,
                change_request_id=cid,
                source_employee_id=src,
                repo_relative_path=rel_repo,
                workspace_root=workspace,
                workspace_path=path,
                file_receipt=receipt,
            )
            checks = verify_out.get("checks")
            verify_ok = (
                verify_out.get("ok") is True
                and isinstance(checks, list)
                and bool(checks)
                and all(isinstance(c, dict) and c.get("ok") is True for c in checks)
            )
            apply_commit: Dict[str, Any] = {
                "ok": False,
                "reason": "verification_not_passed",
            }
            if file_baseline(workspace, path) != receipt:
                raise ChangeWriteUnconfirmed(
                    "target changed during verification; reconcile actual contents"
                )
            git_ok = git_baseline["kind"] == "none"
            commit_sha = ""
            if verify_ok and git_baseline["kind"] == "git":
                from modstore_server.cr_git_pipeline import commit_cr_apply

                before_commit = git_workspace_baseline(workspace, path)
                if (
                    before_commit["head_sha"] != git_baseline["head_sha"]
                    or before_commit["index"] != git_baseline["index"]
                ):
                    raise ChangeWriteUnconfirmed(
                        "Git changed during verification; commit not attempted"
                    )
                apply_commit = commit_cr_apply(cid, src or "unknown", rel_repo)
                if apply_commit.get("ok") is True:
                    commit_sha = _confirm_git_receipt(repo, rel_repo, receipt, apply_commit)
                    git_ok = True
            elif git_ok:
                apply_commit = {"ok": False, "reason": "confirmed_non_git_workspace"}
            if file_baseline(workspace, path) != receipt:
                raise ChangeWriteUnconfirmed(
                    "target changed during commit; reconcile actual contents"
                )
            complete = verify_ok and git_ok
            reason = (
                "applied+verified"
                if complete
                else str(
                    (verify_out.get("reason") if not verify_ok else apply_commit.get("reason"))
                    or "verification or commit evidence missing"
                )
            )
            attempt.update(
                {
                    "stage": "verified" if complete else "applied_unverified",
                    "verification": verify_out,
                    "git": apply_commit,
                    "commit_sha": commit_sha,
                }
            )
            expected_blob = _persist_attempt(
                sf,
                cid,
                expected_blob,
                data,
                "applied" if complete else "applied_unverified",
                "" if complete else reason,
            )
    except RECOVERABLE_ERRORS as exc:
        # A known pre-rename refusal has no file effect. Any write/DB acknowledgement
        # uncertainty keeps an explicit non-replayable state and the intended digest.
        uncertain = claimed and (
            receipt is not None or (write_started and not isinstance(exc, ChangeConflict))
        )
        error = str(exc) or type(exc).__name__
        terminal_recorded = False
        if claimed:
            status = (
                "outcome_unknown"
                if uncertain
                else ("conflicted" if isinstance(exc, ChangeConflict) else "failed")
            )
            data.setdefault("apply_attempt", {})["stage"] = status
            if receipt is not None:
                data["apply_attempt"]["file_receipt"] = receipt
            try:
                _persist_attempt(sf, cid, expected_blob, data, status, error)
                terminal_recorded = not uncertain
            except RECOVERABLE_ERRORS:
                # The previous commit may already be durable. Retain its applying
                # fence; do not infer rollback and do not replay the file operation.
                uncertain = True
                logger.exception("CR-%d settlement acknowledgement unavailable", cid)
        elif raw_blob and not isinstance(exc, (PermissionError, BlockingIOError)):
            try:
                with sf() as session:
                    settlement_result = cast(
                        CursorResult[Any],
                        session.execute(
                            update(EmployeeChangeRequest)
                            .where(
                                EmployeeChangeRequest.id == cid,
                                EmployeeChangeRequest.status == "pending",
                                EmployeeChangeRequest.diff_blob == raw_blob,
                            )
                            .values(
                                status=(
                                    "conflicted" if isinstance(exc, ChangeConflict) else "failed"
                                ),
                                error=error[:2000],
                            )
                        ),
                    )
                    session.commit()
                    terminal_recorded = settlement_result.rowcount == 1
            except RECOVERABLE_ERRORS:
                logger.exception("CR-%d refusal could not be persisted", cid)
        if terminal_recorded:
            _publish_cr_result(cid, src, False, error)
        failure_result: Dict[str, Any] = {
            "ok": False,
            "error": error,
            "requires_reconciliation": uncertain,
            "retryable": not claimed and isinstance(exc, BlockingIOError),
        }
        if isinstance(exc, ChangeConflict) and strategy == "llm_merge" and not write_started:
            failure_result["merge_candidate"] = resolve_conflict(cid, strategy)
        return failure_result

    # No success signal is published until file, validation, Git and SQL receipts agree.
    ci_out = (
        verify_out.get("pytest") if isinstance(verify_out.get("pytest"), dict) else {"ran": False}
    )
    consistency = (
        verify_out.get("consistency")
        if isinstance(verify_out.get("consistency"), dict)
        else {"ran": False}
    )
    failed_checks = [
        str(c.get("name") or "unknown")
        for c in (verify_out.get("checks") or [])
        if isinstance(c, dict) and c.get("ok") is not True
    ]
    if not verify_ok and not failed_checks:
        failed_checks = ["verification_evidence_missing"]
    if not git_ok:
        failed_checks.append("git_commit")
    try:
        publish(
            "change_request.ci_complete",
            {
                "change_request_id": cid,
                **{k: v for k, v in ci_out.items() if k != "stdout_tail"},
                "stdout_tail_chars": len(ci_out.get("stdout_tail") or ""),
                "summary_ok": bool(ci_out.get("ok")),
                "file_sha256": receipt["sha256"],
                "commit_sha": commit_sha,
            },
            source=src or "system",
        )
    except RECOVERABLE_ERRORS:
        logger.exception("CR CI notification failed")
    try:
        publish(
            "change_request.verify_complete",
            {
                "change_request_id": cid,
                "ok": complete,
                "reason": reason,
                "employee_id": src,
                "repo_relative_path": rel_repo,
                "file_sha256": receipt["sha256"],
                "commit_sha": commit_sha,
                "failed_checks": failed_checks,
                "consistency_ran": bool(consistency.get("ran")),
                "consistency_ok": bool(consistency.get("ok")),
                "consistency_total_errors": int(consistency.get("total_errors") or 0),
            },
            source=src or "system",
            fingerprint=None,
        )
    except RECOVERABLE_ERRORS:
        logger.exception("CR verification notification failed")
    _publish_cr_result(cid, src, complete, reason)
    repair: Dict[str, Any] = {"ok": False, "reason": "not_required"}
    if not verify_ok:
        try:
            repair = _request_post_apply_self_repair(
                change_request_id=cid,
                source_employee_id=src,
                repo_relative_path=rel_repo,
                verify_out=verify_out,
            )
        except RECOVERABLE_ERRORS:
            logger.exception("CR verification repair request failed")
    pr_out: Dict[str, Any] = {"ok": False, "reason": "not_required"}
    if complete and git_branch:
        try:
            from modstore_server.cr_git_pipeline import maybe_open_pr_for_cr

            pr_out = maybe_open_pr_for_cr(
                cid,
                git_branch,
                summary=f"path={rel_repo}\nsummary={summary[:1000]}",
                risk_level=risk,
            )
        except RECOVERABLE_ERRORS:
            logger.exception("CR PR creation failed; delivery receipts remain explicit")
    deploy_event: Dict[str, Any] = {"ok": False, "reason": "not_required"}
    if complete and risk.strip().lower() == "high":
        try:
            publish(
                "ops.change_request.approved",
                {
                    "change_request_id": cid,
                    "risk_level": risk,
                    "approved_by_user_id": actor,
                    "source_employee_id": src,
                    "repo_relative_path": rel_repo,
                    "git_branch": git_branch,
                    "staged_commit": staged_commit,
                    "commit_sha": commit_sha,
                    "file_sha256": receipt["sha256"],
                    "verify_ok": True,
                },
                source="change-request-auditor",
                fingerprint=None,
            )
            deploy_event = {"ok": True}
        except RECOVERABLE_ERRORS:
            deploy_event = {"ok": False, "error": "deployment notification unconfirmed"}
    return {
        "ok": complete,
        "error": "" if complete else reason,
        "path": target,
        "repo_relative_path": rel_repo,
        "file_receipt": receipt,
        "git_suggestions": _git_suggestions(
            cid, rel_repo, git_branch=git_branch, staged_commit=staged_commit
        ),
        "git_branch": git_branch,
        "staged_commit": staged_commit,
        "commit_sha": commit_sha,
        "apply_commit": apply_commit,
        "pr": pr_out,
        "post_apply_pytest": ci_out,
        "post_apply_verify": verify_out,
        "post_apply_self_repair": repair,
        "deploy_event": deploy_event,
    }


def _publish_cr_result(cr_id: int, source_employee_id: str, ok: bool, reason: str) -> None:
    """Publish only the confirmed outcome, never an optimistic write acknowledgement."""
    try:
        from modstore_server.incident_bus import publish

        publish(
            "change_request.result",
            {
                "change_request_id": cr_id,
                "ok": ok,
                "reason": reason[:500],
                "employee_id": source_employee_id,
            },
            source=source_employee_id or "system",
            fingerprint=None,
        )
    except RECOVERABLE_ERRORS:
        logger.exception("_publish_cr_result failed for CR %d", cr_id)


def reject_employee_change_request(
    change_request_id: int,
    *,
    rejected_reason: str,
    rejected_by_user_id: int,
) -> Dict[str, Any]:
    from sqlalchemy import update

    from modstore_server.models import EmployeeChangeRequest, User, get_session_factory

    with get_session_factory()() as session:
        row = session.get(EmployeeChangeRequest, int(change_request_id))
        actor = session.get(User, int(rejected_by_user_id or 0))
        if (
            actor is None
            or not actor.is_admin
            or actor.deleted_at is not None
            or str(actor.account_state or "") == "suspended"
        ):
            return {
                "ok": False,
                "error": "current administrator authorization required",
            }
        if row is None:
            return {"ok": False, "error": "not found"}
        src = str(row.source_employee_id or "")
        changed = session.execute(
            update(EmployeeChangeRequest)
            .where(
                EmployeeChangeRequest.id == int(change_request_id),
                EmployeeChangeRequest.status == "pending",
            )
            .values(
                status="rejected",
                rejected_reason=(rejected_reason or "")[:4000],
                approved_by_user_id=actor.id,
                approved_at=datetime.now(UTC),
            )
        )
        if cast(CursorResult[Any], changed).rowcount != 1:
            return {"ok": False, "error": "request is no longer pending"}
        session.commit()
    _publish_cr_result(int(change_request_id), src, False, rejected_reason or "rejected")
    return {"ok": True}


__all__ = [
    "defer_write_as_change_request",
    "apply_employee_change_request",
    "reject_employee_change_request",
    "_publish_cr_result",
]
