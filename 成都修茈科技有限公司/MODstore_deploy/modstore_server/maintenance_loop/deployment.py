"""Dispatch deployment and record verified post-merge receipts."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict

from modstore_server import models
from modstore_server.operational_errors import RECOVERABLE_ERRORS

from . import config, store


def _deployment_scope() -> Dict[str, Any]:
    """Freeze the configured delivery authority before a merge can take effect."""
    return {
        "enabled": config._env_bool("MODSTORE_SELF_MAINTENANCE_DEPLOY_RECEIPTS_ENABLED", False),
        "production_enabled": config._env_bool(
            "MODSTORE_SELF_MAINTENANCE_PRODUCTION_DEPLOY_ENABLED", False
        ),
        "repository": str(
            os.environ.get("MODSTORE_SELF_MAINTENANCE_GITHUB_REPOSITORY")
            or os.environ.get("GITHUB_REPOSITORY")
            or ""
        ).strip(),
        "ref": str(
            os.environ.get("MODSTORE_SELF_MAINTENANCE_DEPLOY_REF")
            or os.environ.get("MODSTORE_PARA_BRANCH")
            or ""
        ).strip(),
        "workflow": str(
            os.environ.get("MODSTORE_SELF_MAINTENANCE_DEPLOY_WORKFLOW") or "fhd-deploy.yml"
        ).strip(),
    }


def _record_verified_deploy_employee_metric(
    record: Dict[str, Any],
) -> bool:
    """Credit the release officer only for an exact verified production deploy.

    Dispatch acceptance, staging success and uncorrelated health checks are not
    employee evidence.  The deterministic task marker makes callback retries
    idempotent.
    """
    if not (
        str(record.get("event") or "") == "post_deploy_verified"
        and str(record.get("environment") or "").strip().lower() == "production"
        and (record.get("ok") is True)
        and (record.get("identity_verified") is True)
        and (str(record.get("status") or "").strip().lower() == "verified")
    ):
        return False
    run_id = str(record.get("run_id") or "").strip()
    merge_sha = str(record.get("merge_sha") or "").strip().lower()
    workflow_run_id = str(record.get("workflow_run_id") or "").strip()
    if not run_id or not re.fullmatch("[0-9a-f]{40,64}", merge_sha) or (not workflow_run_id):
        return False
    marker = f"[deploy-receipt:{run_id}:{merge_sha[:12]}:{workflow_run_id}]"[:128]
    try:
        sf = models.get_session_factory()
        with sf() as session:
            exists = (
                session.query(models.EmployeeExecutionMetric.id)
                .filter(
                    models.EmployeeExecutionMetric.employee_id == "deploy-release-officer",
                    models.EmployeeExecutionMetric.task == marker,
                    models.EmployeeExecutionMetric.status == "success",
                )
                .first()
            )
            if exists:
                return False
            user = (
                session.query(models.User)
                .filter(models.User.is_admin.is_(True))
                .order_by(models.User.id.asc())
                .first()
                or session.query(models.User).order_by(models.User.id.asc()).first()
            )
            if user is None:
                config.logger.warning("deploy receipt metric skipped: no user row")
                return False
            session.add(
                models.EmployeeExecutionMetric(
                    user_id=int(user.id),
                    employee_id="deploy-release-officer",
                    task=marker,
                    status="success",
                    duration_ms=0.0,
                    llm_tokens=0,
                    error="",
                    failure_kind="",
                )
            )
            session.commit()
        return True
    except RECOVERABLE_ERRORS:
        config.logger.exception("failed to record verified deploy release employee metric")
        return False


def _append_deploy_receipt_event(record: Dict[str, Any]) -> None:
    """Write the same deployment receipt to loop and governance ledgers."""
    store._append_ledger(record)
    store._append_governance_audit(
        {**record, "kind": str(record.get("event") or "deployment_receipt")}
    )
    _record_verified_deploy_employee_metric(record)


def _run_deploy_receipts_after_merge(
    *, run_id: str, merge_result: Dict[str, Any]
) -> Dict[str, Any]:
    """Run staging receipts only after a concrete pushed merge.

    This path is inert by default. It uses a new switch so a legacy dispatch
    flag cannot silently activate it. Production requires its own explicit
    switch and remains gated on a verified staging receipt.
    """
    if not config._env_bool("MODSTORE_SELF_MAINTENANCE_DEPLOY_RECEIPTS_ENABLED", False):
        return {"enabled": False, "reason": "deploy_receipts_disabled"}
    if bool(merge_result.get("merge_requested")):
        return {"enabled": True, "ok": False, "reason": "merge_not_completed"}
    merge_sha = str(merge_result.get("merge_commit_sha") or "").strip()
    if not merge_sha:
        return {"enabled": True, "ok": False, "reason": "merge_sha_missing"}
    repo_root_text = str(os.environ.get("MODSTORE_GIT_REPO_ROOT") or "").strip()
    deploy_ref = str(
        os.environ.get("MODSTORE_SELF_MAINTENANCE_DEPLOY_REF")
        or os.environ.get("MODSTORE_PARA_BRANCH")
        or ""
    ).strip()
    try:
        from modstore_server.self_maintenance_deploy_receipts import (
            GhActionsDeploymentGateway,
            run_staged_deployment_chain,
        )

        gateway = GhActionsDeploymentGateway.from_environment(
            repo_root=Path(repo_root_text).expanduser(), ref=deploy_ref
        )
        if merge_result.get("remote_task_id"):
            gateway.verify_requested_merge(
                run_id=run_id,
                merge_sha=merge_sha,
                task_id=str(merge_result["remote_task_id"]),
                branch=str(merge_result.get("branch") or ""),
            )
        result = run_staged_deployment_chain(
            gateway=gateway,
            record_event=_append_deploy_receipt_event,
            run_id=run_id,
            merge_sha=merge_sha,
            allow_production=config._env_bool(
                "MODSTORE_SELF_MAINTENANCE_PRODUCTION_DEPLOY_ENABLED", False
            ),
        )
        return {"enabled": True, **result}
    except RECOVERABLE_ERRORS as exc:
        failure = {
            "event": "deploy_verification_failed",
            "phase": "deployment",
            "run_id": run_id,
            "merge_sha": merge_sha,
            "environment": "staging",
            "status": "failed",
            "ok": False,
            "reason": "deploy_receipt_setup_failed",
            "error_type": type(exc).__name__,
        }
        _append_deploy_receipt_event(failure)
        return {"enabled": True, "ok": False, "reason": "deploy_receipt_setup_failed"}
