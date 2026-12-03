"""Original completion receipts cannot promote a narrower execution scope.

SQLite, approval, queue execution, canonical outbox and independent readback are
real components. Only external CLI/document generation uses local fixtures;
these cases do not represent live enterprise acceptance.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.result_verification import (
    _accepted_report_valid,
    summarize_verification,
    verified_step_output,
)
from app.application.agent_orchestrator.run_audit_scope import project_child_results
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_context import apply_task_context
from app.application.employee_runtime.task_continuity import _project_run
from app.application.super_employee.profiles import CODEX_PROFILE
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_evidence_snapshot,
    validate_goal_review,
)
from app.domain.task_lifecycle.agent_runtime_results import receipt_verified
from app.domain.task_lifecycle.results import verification_supports_business_completion
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from app.infrastructure.xiaox.receipts import read_call_receipt
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import inventory_route, settle_original_goal
from tests.test_application.test_subtask_contract_group_dispatch import (
    _approve,
    _pending_super_group,
)
from tests.test_application.test_subtask_contract_group_dispatch import super_group as super_group
from tests.test_application.test_subtask_contract_lifecycle import (
    verified_finance_child as verified_finance_child,
)
from tests.test_application.test_super_employee_canonical import core as core
from tests.test_application.test_verification_readback import office_output as office_output
from tests.test_application.test_verification_readback import owner as owner
from tests.test_application.test_verification_readback import verify as verify_original_file
from tests.test_application.test_xiaox_tools import _invoke


def _completed_row(child, report):
    """Reconstruct the old successful envelope from an original completed call.

    This intentionally retains the old adapter's optimistic booleans. The
    domain consumer must inspect the untouched original verification report.
    """
    step = child.steps[0]
    operation = {
        "tool_id": step.tool_id,
        "action": step.action,
        "params": copy.deepcopy(step.params),
    }
    task_id = child.metadata["task_context"]["task_id"]
    return {
        **operation,
        "fingerprint": canonical_digest(operation),
        "child_run_id": child.run_id,
        "child_task_id": task_id,
        "state": child.status,
        "read_only": False,
        "receipt": {
            "status": child.status,
            "success": child.status == "completed" and report["accepted"] is True,
            "verified": report["accepted"] is True,
            "run_id": child.run_id,
            "task_id": task_id,
            "verification": copy.deepcopy(report),
        },
    }


def _write_goal_errors(row):
    goal = build_goal_contract(AgentRun(user_id="71", message="完成这项写入并核对原始业务事实"))
    output = "已完成原始业务写入。"
    snapshot = goal_evidence_snapshot(goal, [row], output)
    review = {
        "goals": [
            {
                "goal_id": "original-write",
                "source_id": "request",
                "source": goal["request"]["text"],
                "kind": "write",
                "status": "satisfied",
                "evidence_ids": [row["child_run_id"]],
                "reason": "引用原任务回执核验写入",
            }
        ],
        "violations": [],
        "uncovered_sources": [],
        "feedback": "",
    }
    assert snapshot["conflicts"] == []
    return validate_goal_review(review, goal, snapshot, output)[1]


def _original_external_receipt(core, child):
    assert child.status == "completed", child.to_dict()
    assert len(child.steps) == len(child.tool_calls) == 1
    step, call = child.steps[0], child.tool_calls[0]
    assert (step.tool_id, step.action) == ("super_employee", "execute")
    assert step.output == call.output and call.output["success"] is True
    assert call.output["completion_scope"] == "external_tool_receipt"
    assert child.final_output["business_result"]["success"] is True
    report = summarize_verification(child)
    assert report["accepted"] is True and report["status"] == "verified", report
    checks = [check for item in report["steps"] for check in item["checks"]]
    assert any(check["source"] == "super_employee_outbox" for check in checks)
    service = core.services[step.params["tool"]]
    outbox = service._messages.read_dispatch_request(core.actor.user_id, step.params["request_id"])
    assert outbox is not None
    assert outbox["raw_context"]["agent_run_id"] == child.run_id
    assert outbox["raw_context"]["agent_call_id"] == call.call_id
    assert len(core.effects) == 1
    return report, copy.deepcopy(outbox)


def test_original_external_completion_stays_completed_without_business_success(
    super_group, monkeypatch
):
    core = super_group
    _, parent, pending = _pending_super_group(core)
    assert pending.status == "waiting_user" and core.effects == []
    child = _approve(core.repo, pending, core.actor, core.context)
    report, outbox = _original_external_receipt(core, child)
    before = copy.deepcopy(core.repo.get(child.run_id).to_dict())

    # All three predicates previously used by the public projection are true.
    assert child.status == "completed"
    assert report["accepted"] is True
    assert child.final_output["business_result"]["success"] is True
    assert verification_supports_business_completion(report) is False
    for _ in range(2):
        projected = project_child_results(
            core.repo.get(parent.run_id), core.repo.get, require_verified_completion=True
        )[child.run_id]
        assert projected["status"] == projected["execution_state"] == "completed"
        assert projected["success"] is False
        assert projected["execution_receipt_verified"] is True
        assert projected["business_effect_verified"] is False
        public = _project_run(core.repo.get(child.run_id), CODEX_PROFILE.employee_id)
        assert public["status"] == public["execution_state"] == "completed"
        assert public["business_success"] is public["independent_verified"] is False

    old_row = _completed_row(child, report)
    assert old_row["receipt"]["success"] is old_row["receipt"]["verified"] is True
    assert receipt_verified(old_row) is False
    assert any("缺少独立核验的原任务回执" in error for error in _write_goal_errors(old_row))

    from sqlalchemy import select

    from app.application import neuro_learning
    from app.db.models.neuro_event_log import NeuroEventLog
    from app.db.models.task_lifecycle import TaskLifecycleIdempotency, TaskLifecycleRecord
    from app.infrastructure.neuro_learning import LearningStore

    with core.actor.factory.begin() as db:
        for model in (NeuroEventLog, TaskLifecycleIdempotency, TaskLifecycleRecord):
            model.__table__.create(db.get_bind(), checkfirst=True)
    store = LearningStore(core.actor.factory)
    monkeypatch.setattr(neuro_learning, "get_learning_store", lambda: store)
    feedback = neuro_learning.record_verified_run_feedback(
        run_id=child.run_id, user_id=child.user_id
    )
    assert feedback["eligible"] is False
    with core.actor.factory() as db:
        event = db.scalar(
            select(NeuroEventLog).where(NeuroEventLog.correlation_id == feedback["event_id"])
        )
        sample = json.loads(event.payload)
    assert sample["reward"] is sample["success"] is None
    assert sample["extra"]["independent"] is False
    assert (
        neuro_learning.record_verified_run_feedback(run_id=child.run_id, user_id=child.user_id)[
            "inserted"
        ]
        is False
    )

    # Hydrate a legacy mixed report over the original SQL call. Keep its frozen
    # identity, input, output and approval intact; only the historical report
    # claims a business delivery above the real external-only checks.
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    historical = core.repo.get(parent.run_id)
    parent_before = copy.deepcopy(historical.to_dict())
    parent_step, parent_call = historical.steps[0], historical.tool_calls[0]
    delivery = copy.deepcopy(child.final_output)
    upper = {
        "check_id": "original-child-delivery",
        "status": "passed",
        "source": "super_employee_run",
        "evidence": {
            "task_id": child.metadata["task_context"]["task_id"],
            "child_run_id": child.run_id,
            "parent_run_id": parent.run_id,
            "employee_id": CODEX_PROFILE.employee_id,
            "business_effect_verified": True,
            "verified_delivery": delivery,
        },
    }
    assert (
        verification_supports_business_completion(
            {"status": "verified", "accepted": True, "checks": [upper]}
        )
        is True
    )
    mixed = parent_call.metadata["verification"]
    mixed.update(
        status="verified",
        accepted=True,
        code="result_verified",
        checks=[upper, *copy.deepcopy(report["steps"][0]["checks"])],
    )
    mixed["evidence_sha256"] = canonical_hash(mixed["checks"])
    mixed.pop("report_sha256", None)
    mixed["report_sha256"] = canonical_hash(mixed)
    assert _accepted_report_valid(historical, parent_step, parent_call) is True
    assert verification_supports_business_completion(mixed) is False
    projected_delivery = verified_step_output(historical, parent_step)
    assert projected_delivery.get("data") != delivery
    assert projected_delivery.get("message") != "子任务交付已由原 SQL 与独立业务证据核验"

    from app.application.agent_orchestrator.observation_contract import record_tool_observation

    historical_child = core.repo.get(child.run_id)
    original_call = historical_child.tool_calls[0]
    old_observation = original_call.metadata["verification"]
    old_observation["checks"].insert(0, copy.deepcopy(upper))
    old_observation["evidence_sha256"] = canonical_hash(old_observation["checks"])
    old_observation.pop("report_sha256", None)
    old_observation["report_sha256"] = canonical_hash(old_observation)
    assert (
        _accepted_report_valid(historical_child, historical_child.steps[0], original_call) is True
    )
    observed = record_tool_observation(
        historical_child, historical_child.steps[0], tool_call=original_call, success=True
    )
    assert observed["success"] is True and observed["status"] == "completed"
    assert observed["business_effect_verified"] is False
    assert core.repo.get(parent.run_id).to_dict() == parent_before
    assert core.repo.get(child.run_id).to_dict() == before
    assert _original_external_receipt(core, child)[1] == outbox


def test_native_reader_rechecks_original_external_call_without_replaying(super_group):
    core = super_group
    parent = AgentRun(
        user_id=str(core.actor.user_id),
        message="调用已授权外部工具并核对实际业务效果",
        status="running",
        metadata={
            "runtime_context": copy.deepcopy(core.context),
            "runtime_type": "xiaox",
            "runtime_allowed_actions": ["super_employee.execute"],
        },
    )
    apply_task_context(parent, parent.metadata["runtime_context"])
    goal = build_goal_contract(parent)
    parent.metadata.update(runtime_goal_contract=goal, runtime_goal_digest=goal["digest"])
    core.repo.save(parent)
    store = XiaoxBindingStore(core.repo)
    grant = store.create(
        parent.run_id,
        allowed_actions=["super_employee.execute"],
        runtime_config=inventory_route().runtime_identity(),
    )
    store.update(
        parent.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 30)
    )
    settle_original_goal(store, grant, [{"source": parent.message, "kind": "write"}])
    bridge = XiaoxToolBridge(store, AgentOrchestrator(repository=core.repo))
    args = {
        "tool_id": "super_employee",
        "action": "execute",
        "call_id": "original-external-call",
        "params": {
            "tool": CODEX_PROFILE.tool_name,
            "message": "核对当前授权工作区",
            "request_id": "original-native-external-request",
            "scope": "product",
            "workspace_id": "",
            "transport": "dispatch",
            "options": {"mode": "chat", "force_cli_direct": True},
        },
    }
    pending = _invoke(bridge, grant.mcp_token, "execute_action", args)
    assert pending["status"] == "waiting_user" and pending["pending_approval"] is True
    assert core.effects == []
    child = _approve(core.repo, core.repo.get(pending["run_id"]), core.actor, core.context)
    report, outbox = _original_external_receipt(core, child)
    before = copy.deepcopy(core.repo.get(child.run_id).to_dict())
    binding = store.get(parent.run_id)
    call = binding.metadata["calls"][args["call_id"]]
    assert call["child_run_id"] == child.run_id
    assert call["child_task_id"] == child.metadata["task_context"]["task_id"]

    for _ in range(2):
        receipt = read_call_receipt(store, store.get(parent.run_id), call)
        assert receipt["status"] == "completed"
        assert receipt["success"] is receipt["verified"] is False
        assert receipt["execution_receipt_verified"] is True
        assert receipt["business_effect_verified"] is False
    repeated = _invoke(bridge, grant.mcp_token, "execute_action", args)
    assert repeated["run_id"] == child.run_id and repeated["status"] == "completed"
    assert repeated["success"] is repeated["verified"] is False
    row = store.get(parent.run_id).metadata["calls"][args["call_id"]]
    assert receipt_verified(row) is False
    old_row = _completed_row(child, report)
    assert receipt_verified(old_row) is False
    assert any("缺少独立核验的原任务回执" in error for error in _write_goal_errors(old_row))
    assert core.repo.get(child.run_id).to_dict() == before
    assert _original_external_receipt(core, child)[1] == outbox


def test_original_finance_readback_still_supports_parent_and_goal_completion(
    verified_finance_child,
):
    actor, parent, child = verified_finance_child
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    # The SQL publication itself creates the parent backlink atomically.
    parent.metadata.pop("child_results", None)
    repository.save(parent)
    repository.save(child)
    child = repository.get(child.run_id)
    before = copy.deepcopy(child.to_dict())
    projected = project_child_results(
        repository.get(parent.run_id), repository.get, require_verified_completion=True
    )[child.run_id]
    assert projected["success"] is True
    assert projected["execution_receipt_verified"] is projected["business_effect_verified"] is True
    report = summarize_verification(child)
    assert report["accepted"] is True and verification_supports_business_completion(report) is True
    assert any(
        check["source"] == "finance_sql" for item in report["steps"] for check in item["checks"]
    )
    row = _completed_row(child, report)
    assert receipt_verified(row) is True
    assert _write_goal_errors(row) == []
    assert repository.get(child.run_id).to_dict() == before


def test_original_file_integrity_remains_eligible_after_pickup_is_consumed(office_output):
    from app.domain.shared_services.kitten_ai_document.pickup import pop_document_pickup

    case, output, content, generated = office_output("docx", registered=True)
    assert pop_document_pickup(output["pickup_token"])[0] == content
    assert pop_document_pickup(output["pickup_token"]) is None
    report = verify_original_file(case, output)
    assert report["status"] == "verified", report
    check = report["checks"][0]
    assert check["source"] == "run_artifact"
    assert check["evidence"]["verification_scope"] == "artifact_integrity"
    assert check["evidence"]["sha256"] == hashlib.sha256(content).hexdigest()
    assert check["evidence"]["run_id"] == case.run.run_id
    assert verification_supports_business_completion(report) is True
    changed = copy.deepcopy(output)
    changed["artifacts"][0]["metadata"]["sha256"] = "0" * 64
    rejected = verify_original_file(case, changed)
    assert rejected["status"] != "verified"
    assert verification_supports_business_completion(rejected) is False
    assert len(generated) == 1


def _read_only_report():
    return {
        "status": "not_required",
        "accepted": True,
        "code": "read_only_output_contract_checked",
        "checks": [
            {
                "check_id": "output_schema",
                "status": "passed",
                "source": "host_tool_contract",
                "evidence": {"schema_sha256": canonical_digest({"type": "object"})},
            }
        ],
    }


def test_exact_read_only_contract_report_is_valid_but_control_alone_is_not():
    read = _read_only_report()
    assert verification_supports_business_completion(read) is True
    control = {
        "status": "not_required",
        "accepted": True,
        "code": "host_control_answer_confirmed",
        "checks": [
            {
                "status": "passed",
                "source": "host_confirmation_event",
                "evidence": {"event_id": "original-confirmation"},
            }
        ],
    }
    assert (
        verification_supports_business_completion(
            {"status": "not_required", "accepted": True, "steps": [control, read]}
        )
        is True
    )
    assert (
        verification_supports_business_completion(
            {"status": "not_required", "accepted": True, "steps": [control]}
        )
        is False
    )


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_code",
        "wrong_source",
        "no_hash",
        "invalid_hash",
        "missing_check",
        "extra_evidence",
        "unaccepted",
    ],
)
def test_read_only_shape_cannot_grant_an_unrelated_completion_scope(fault):
    report = _read_only_report()
    check = report["checks"][0]
    if fault == "wrong_code":
        report["code"] = "unverified_output"
    elif fault == "wrong_source":
        check["source"] = "executor_claim"
    elif fault == "no_hash":
        check["evidence"].clear()
    elif fault == "invalid_hash":
        check["evidence"]["schema_sha256"] = "F" * 64
    elif fault == "missing_check":
        report["checks"] = []
    elif fault == "extra_evidence":
        check["evidence"]["scope"] = "external_tool_receipt"
    else:
        report["accepted"] = False
    assert verification_supports_business_completion(report) is False
    assert (
        verification_supports_business_completion(
            {"status": "verified", "accepted": True, "steps": [_read_only_report(), report]}
        )
        is False
    )
