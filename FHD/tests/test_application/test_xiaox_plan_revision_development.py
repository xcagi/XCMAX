"""Real Git/source/native pytest recovery under the original MCP and SQL approvals."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.approval_grant import (
    ApprovalGrantError,
    issue_approval_grant,
)
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.result_verification import verify_step_result
from app.application.agent_orchestrator.run_models import AgentRun, active_plan_steps
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_background import task_execution_context
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.capability_catalog import authorized_tool_specs
from app.domain.task_lifecycle.replanning import pin_planning_instructions
from app.domain.task_lifecycle.results import execution_result_proven_not_executed
from app.infrastructure.auth.agent_mod_scope import _bound_actor, bind_agent_actor_scope
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import (
    complete_original_goal,
    goal,
    original_goal_runtime_config,
    review,
)
from tests.test_application.test_tool_execution_deadline import (
    isolated_circuit_state as isolated_circuit_state,
)
from tests.test_application.test_xiaox_plan_revision_workbook import _revision_arguments
from tests.test_application.test_xiaox_tools import _bind_goal, _invoke

_ORIGINAL = "def total(values):\n    return 0\n"
_FIXED = "def total(values):\n    return sum(values)\n"
_INTERMEDIATE = "def total(values):\n    return sum(values) + 1\n"
_SOURCE = "FHD/app/total.py"
_TEST = "FHD/tests/test_total.py"


def _git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


@pytest.fixture
def development_runtime(trusted_actor, monkeypatch, tmp_path, request, isolated_circuit_state):
    boundary = getattr(request, "param", "admin")
    monkeypatch.setenv(
        "XCAGI_PRODUCT_SKU", "enterprise" if boundary == "enterprise" else "personal"
    )
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODSTORE_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("XCAGI_TOOL_IDEMPOTENCY_PATH", str(tmp_path / "idempotency.sqlite"))
    root = tmp_path / "project"
    (root / "FHD/app").mkdir(parents=True)
    (root / "FHD/tests").mkdir(parents=True)
    (root / _SOURCE).write_text(_ORIGINAL)
    (root / _TEST).write_text(
        "from FHD.app.total import total\n\n"
        "def test_total_sum():\n    assert total([1, 2, 3]) == 6\n\n"
        "def test_total_identity():\n    assert total([]) == 0\n"
    )
    _git(root, "init", "-q")
    _git(root, "add", "FHD")
    _git(
        root,
        "-c",
        "user.name=Recovery Test",
        "-c",
        "user.email=recovery@example.invalid",
        "commit",
        "-qm",
        "original project",
    )
    monkeypatch.setenv("WORKSPACE_ROOT", str(root))
    actor = trusted_actor(
        tenant_id=7 if boundary == "non_admin" else None,
        role="user" if boundary == "non_admin" else "admin",
        tier="enterprise" if boundary == "non_admin" else "admin",
        permissions=["employee.execute"],
    )
    if boundary != "non_admin":
        # Keep the real host administrator account. The original approval
        # ledger additionally requires a server-signed execution tenant.
        binding = bind_agent_actor_scope(
            session_id=actor.session_id,
            user_id=str(actor.user_id),
            execution_tenant_id="7",
        )
        assert binding["tenant_id"] == "" and binding["role"] == binding["tier"] == "admin"
        actor.context.update(tenant_id=binding["execution_tenant_id"], _actor_authorization=binding)
    assert _bound_actor(actor.context).tenant_id == (7 if boundary == "non_admin" else None)
    assert ("employee", "execute") in authorized_tool_specs(actor.context)
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    parent = AgentRun(
        str(actor.user_id), "修复原工程的总计函数并通过原有两项测试", status="running"
    )
    parent.metadata["runtime_context"] = {
        **actor.context,
        "execution_autonomy_level": 5,
        "chat_approval_mode": "auto",
    }
    _bind_goal(
        parent,
        requirements=[
            {"source": "修复原工程的总计函数", "kind": "write"},
            {"source": "通过原有两项测试", "kind": "constraint"},
        ],
    )
    repository.save(parent)
    store = XiaoxBindingStore(repository)
    goal_runtime = original_goal_runtime_config(tmp_path / "goal-runtime")
    grant = store.create(parent.run_id, runtime_config=goal_runtime.runtime_config)
    store.update(
        parent.run_id,
        lambda run, _: pin_planning_instructions(
            run,
            "Review this original task using its current host receipts.",
            source_sha=None,
            strategy_sha256=None,
        ),
    )

    def orchestrator(repo):
        return AgentOrchestrator(
            repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
        )

    bridge = XiaoxToolBridge(store, orchestrator(repository))
    dispatcher = AgentTaskDispatcher(
        execution_repository=queue, run_repository=repository, orchestrator_factory=orchestrator
    )

    def operation(tool):
        return {
            "employee_id": "vibe-coding-maintainer"
            if tool == "read_file"
            else "fhd-core-maintainer",
            "task": "读取原源码" if tool == "read_file" else "执行批准的开发操作",
            "input": {
                "handler": "specialized",
                "tool": tool,
                "params": {"args": [_TEST], "timeout": 30}
                if tool == "run_pytest"
                else {"path": _SOURCE, **({"content": _FIXED} if tool == "write_file" else {})},
            },
        }

    def invoke(call_id, params):
        return _invoke(
            bridge,
            grant.mcp_token,
            "execute_action",
            {
                "tool_id": "employee",
                "action": "execute",
                "params": params,
                "call_id": call_id,
            },
        )

    def execute_claim():
        claim = queue.claim("development-revision-worker", lease_seconds=60)
        assert claim is not None
        dispatcher._execute_claim(claim, "development-revision-worker")
        return repository.get(claim.run_id)

    def approve(receipt, *, token=None):
        child = repository.get(receipt["run_id"])
        token = token or issue_approval_grant(child, principal_id=str(actor.user_id))["grant"]
        approve_and_enqueue(
            repository,
            queue,
            run_id=child.run_id,
            token=token,
            principal_id=str(actor.user_id),
            runtime_context=actor.context,
            authenticated_actor_binding=actor.context["_actor_authorization"],
        )
        return execute_claim()

    def evidence(call_id):
        return bridge.invoke(grant.mcp_token, "task_evidence", {"call_id": call_id})

    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_dispatcher.get_agent_task_dispatcher",
        lambda: SimpleNamespace(notify=lambda: None),
    )
    set_agent_run_repository_for_tests(repository)
    try:
        yield SimpleNamespace(
            root=root,
            actor=actor,
            repository=repository,
            queue=queue,
            parent=parent,
            store=store,
            grant=grant,
            bridge=bridge,
            operation=operation,
            goal_runtime=goal_runtime,
            invoke=invoke,
            approve=approve,
            execute_claim=execute_claim,
            evidence=evidence,
        )
    finally:
        set_agent_run_repository_for_tests(None)


def _assert_uneffected(state):
    assert (state.root / _SOURCE).read_text() == _ORIGINAL
    assert _git(state.root, "diff", "HEAD", "--", _SOURCE) == ""
    assert not list(state.root.glob(".xcagi/development/*.xml"))


def _prepared_development_revision(state, monkeypatch):
    from app.application.agent_orchestrator import tool_executor
    from app.application.agent_orchestrator.verification_development import (
        development_approval_scope,
    )

    params = state.operation("write_file")
    original_guard = tool_executor._validate_local_mutation_input

    def reject_original(tool, action, payload):
        if (tool, action) == ("employee", "execute") and payload == params:
            return {
                "success": False,
                "error_code": "tool_unavailable",
                "message": "Original method refused before effect",
            }
        return original_guard(tool, action, payload)

    receipt = state.invoke("original-development", params)
    assert receipt["pending_approval"] is True
    _assert_uneffected(state)
    with monkeypatch.context() as injection:
        injection.setattr(tool_executor, "_validate_local_mutation_input", reject_original)
        failed = state.approve(receipt)
    assert execution_result_proven_not_executed(failed.steps[0].output)
    original_call = copy.deepcopy(failed.tool_calls[0].to_dict())
    original_identity = failed.steps[0].step_id
    _assert_uneffected(state)
    intermediate = state.operation("write_file")
    intermediate["input"]["params"]["content"] = _INTERMEDIATE
    arguments = _revision_arguments(
        state,
        failed,
        "original-development",
        [
            ("inspect", state.operation("read_file")),
            ("write_previous", intermediate),
            ("write", state.operation("write_file")),
            ("test", state.operation("run_pytest")),
        ],
    )
    arguments["revision"]["reason"] = (
        "Read original source, preserve both approved versions, and test the final repair"
    )
    revised = state.bridge.invoke(state.grant.mcp_token, "revise_task_plan", arguments)
    assert revised["revision_committed"] is True and revised["verified"] is False
    state.execute_claim()
    waiting_first = state.evidence("original-development")
    assert waiting_first["pending_approval"] is True
    child = state.repository.get(receipt["run_id"])
    active = active_plan_steps(child)
    assert [step.node_id for step in active] == ["inspect", "write_previous", "write", "test"]
    assert active[0].status == "completed" and active[1].status == "waiting_user"
    assert (
        child.metadata["plan_revision"]["business_operation_step_ids"][active[2].step_id]
        == original_identity
    )
    assert child.tool_calls[0].to_dict() == original_call
    _assert_uneffected(state)

    state.approve(waiting_first)
    assert (state.root / _SOURCE).read_text() == _INTERMEDIATE
    waiting_final = state.evidence("original-development")
    assert waiting_final["pending_approval"] is True
    first = state.repository.get(receipt["run_id"])
    first_write = next(call for call in first.tool_calls if call.node_id == "write_previous")
    assert first_write.metadata["verification"]["accepted"] is True
    first_write = copy.deepcopy(first_write.to_dict())
    assert [step.status for step in active_plan_steps(first)] == [
        "completed",
        "completed",
        "waiting_user",
        "pending",
    ]
    assert not list(state.root.glob(".xcagi/development/*.xml"))

    state.approve(waiting_final)
    waiting_test = state.evidence("original-development")
    assert waiting_test["pending_approval"] is True
    assert (state.root / _SOURCE).read_text() == _FIXED
    child = state.repository.get(receipt["run_id"])
    active = active_plan_steps(child)
    assert [step.status for step in active] == [
        "completed",
        "completed",
        "completed",
        "waiting_user",
    ]
    assert not list(state.root.glob(".xcagi/development/*.xml"))
    assert (
        next(call for call in child.tool_calls if call.node_id == "write_previous").to_dict()
        == first_write
    )
    latest_write = next(call for call in child.tool_calls if call.node_id == "write")
    assert latest_write.metadata["verification"]["accepted"] is True
    frozen = development_approval_scope(child, active[-1])
    assert frozen["source_files"] == [
        {
            "path": _SOURCE,
            "exists": True,
            "sha256": hashlib.sha256(_FIXED.encode()).hexdigest(),
            "size_bytes": len(_FIXED.encode()),
        }
    ]
    assert [item["call_id"] for item in frozen["source_receipts"]] == [latest_write.call_id]
    assert first_write["call_id"] != latest_write.call_id
    return SimpleNamespace(
        child=child,
        params=params,
        original_call=original_call,
        first_write=first_write,
        waiting_test=waiting_test,
    )


@pytest.mark.parametrize(
    "final_state", ["complete", "source_changed", "junit_changed", "goal_unmet"]
)
def test_native_development_revision_uses_real_git_files_pytest_and_new_approvals(
    development_runtime, monkeypatch, final_state
):
    state = development_runtime
    prepared = _prepared_development_revision(state, monkeypatch)
    completed = state.approve(prepared.waiting_test)
    assert completed.status == "completed", completed.to_dict()
    evidence = state.evidence("original-development")
    assert evidence["verified"] is True, evidence
    assert len(completed.tool_calls) == 5
    assert completed.tool_calls[0].to_dict() == prepared.original_call
    assert (
        next(call for call in completed.tool_calls if call.node_id == "write_previous").to_dict()
        == prepared.first_write
    )
    assert state.repository.get(state.parent.run_id).status == "running"
    pytest_call = completed.tool_calls[-1]
    actual = pytest_call.output["data"]["development_evidence"]
    assert actual["returncode"] == 0 and actual["junit"]["tests"] == 2
    assert set(actual["junit"]["cases"]) == {
        _TEST + "::test_total_sum",
        _TEST + "::test_total_identity",
    }
    report = state.root / actual["report"]["path"]
    assert report.is_file() and b"xcagi_development_cases" in report.read_bytes()
    assert actual["report"]["sha256"] == hashlib.sha256(report.read_bytes()).hexdigest()
    assert _git(state.root, "diff", "HEAD", "--", _SOURCE)
    assert state.invoke("original-development", prepared.params)["verified"] is True
    replay = state.repository.get(completed.run_id)
    assert len(replay.tool_calls) == 5 and (state.root / _SOURCE).read_text() == _FIXED

    step = active_plan_steps(completed)[-1]
    context = {
        **completed.metadata["runtime_context"],
        "run_id": completed.run_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
        "call_id": pytest_call.call_id,
        **task_execution_context(completed, step),
    }
    assert verify_step_result(run=completed, step=step, call=pytest_call, context=context)[
        "accepted"
    ]
    if final_state == "source_changed":
        (state.root / _SOURCE).write_text("def total(values):\n    return -1\n")
        mismatch = verify_step_result(run=completed, step=step, call=pytest_call, context=context)
        assert mismatch["status"] == "failed" and mismatch["code"] == "development_source_changed"
        check = next(c for c in mismatch["checks"] if c["source"] == "development_readback")
        assert check["evidence"]["expected"] != check["evidence"]["observed"]
    elif final_state == "junit_changed":
        report.write_bytes(report.read_bytes() + b"\n<!-- changed after child QC -->\n")

    def review_original(prompt):
        [observed] = prompt["evidence"]
        assert observed["evidence_id"] == completed.run_id
        assert observed["receipt"]["verified"] is True
        final_call = observed["receipt"]["tool_calls"][-1]
        assert final_call["output"]["data"]["development_evidence"] == actual
        test_goal = goal(
            "通过原有两项测试",
            goal_id="original-tests",
            kind="constraint",
            status="unmet" if final_state == "goal_unmet" else "satisfied",
            evidence_ids=[completed.run_id],
        )
        return review(
            goal("修复原工程的总计函数", kind="write", evidence_ids=[completed.run_id]),
            test_goal,
            feedback="原测试验收条件仍未满足" if final_state == "goal_unmet" else "",
        )

    final = complete_original_goal(
        state,
        monkeypatch,
        output="总计函数已修复，原有两项测试的 Git、源码和 JUnit 已独立读回。",
        reviewer=review_original,
    )
    if final_state == "complete":
        assert final.parent.status == "completed", final.result
        assert final.result["business_completed"] is True
        assert final.result["goal_coverage"]["completed"] is True
        assert (
            final.result["goal_coverage"]["required"]
            == final.result["goal_coverage"]["verified"]
            == 2
        )
        assert final.parent.metadata["runtime_goal_verification"]["accepted"] is True
        assert len(final.prompts) == 1
    else:
        assert final.parent.status != "completed", final.result
        assert final.result["business_completed"] is False
        assert not final.result.get("goal_coverage", {}).get("completed")
        if final_state in {"source_changed", "junit_changed"}:
            assert final.result["error_code"] == "goal_development_changed", final.result
            assert final.prompts == []
        else:
            assert final.prompts
            assert final.parent.metadata["runtime_goal_verification"]["accepted"] is False
            assert any(
                item["source"] == "通过原有两项测试" and item["status"] == "unmet"
                for item in final.parent.metadata["runtime_goal_verification"]["review"]["goals"]
            )
    assert len(state.repository.get(completed.run_id).tool_calls) == 5


@pytest.mark.parametrize("fault", ["verification_missing", "unknown_output"])
def test_development_cannot_skip_unsettled_latest_write(development_runtime, monkeypatch, fault):
    from app.application.agent_orchestrator.verification_development import (
        development_approval_scope,
    )

    state = development_runtime
    prepared = _prepared_development_revision(state, monkeypatch)
    original = state.repository.get(prepared.child.run_id)
    original_calls = [call.to_dict() for call in original.tool_calls]
    damaged = copy.deepcopy(original)
    latest = next(call for call in damaged.tool_calls if call.node_id == "write")
    if fault == "verification_missing":
        latest.metadata.pop("verification")
    else:
        latest.output = {
            "success": False,
            "outcome_unknown": True,
            "execution": {"outcome": "unknown"},
        }
    # Fault-inject only an unavailable/corrupted source snapshot; no success
    # evidence is manufactured and the durable original calls remain unchanged.
    with pytest.raises(ValueError):
        development_approval_scope(damaged, active_plan_steps(damaged)[-1])
    assert [
        call.to_dict() for call in state.repository.get(original.run_id).tool_calls
    ] == original_calls
    assert state.repository.get(original.run_id).status == "waiting_user"
    assert not list(state.root.glob(".xcagi/development/*.xml"))


@pytest.mark.parametrize("tool", ["write_file", "run_pytest"])
@pytest.mark.parametrize("development_runtime", ["enterprise", "non_admin"], indirect=True)
def test_development_does_not_expand_enterprise_or_customer_authority(development_runtime, tool):
    state = development_runtime
    receipt = state.invoke("denied-" + tool, state.operation(tool))
    assert receipt["pending_approval"] is True
    refused = state.approve(receipt)
    assert refused.status != "completed"
    assert all(execution_result_proven_not_executed(step.output) for step in refused.steps)
    assert state.evidence("denied-" + tool)["verified"] is False
    _assert_uneffected(state)


def test_development_original_approval_rejects_a_changed_host_workspace(
    development_runtime, monkeypatch, tmp_path
):
    state = development_runtime
    receipt = state.invoke("workspace-change", state.operation("write_file"))
    token = issue_approval_grant(
        state.repository.get(receipt["run_id"]), principal_id=str(state.actor.user_id)
    )["grant"]
    other = tmp_path / "other-project"
    subprocess.run(["git", "clone", "-q", "--local", str(state.root), str(other)], check=True)
    monkeypatch.setenv("WORKSPACE_ROOT", str(other))
    with pytest.raises(ApprovalGrantError):
        state.approve(receipt, token=token)
    _assert_uneffected(state)
    assert (other / _SOURCE).read_text() == _ORIGINAL


@pytest.mark.parametrize(
    "configuration", ["pytest.ini", "pytest.toml", ".pytest.toml", "tests/conftest.py"]
)
def test_development_approval_rejects_changed_test_collection(development_runtime, configuration):
    state = development_runtime
    receipt = state.invoke("collection-change", state.operation("run_pytest"))
    token = issue_approval_grant(
        state.repository.get(receipt["run_id"]), principal_id=str(state.actor.user_id)
    )["grant"]
    assert not (state.root / "imported-before-approval").exists()
    if configuration.endswith(".toml"):
        (state.root / configuration).write_text(
            '[pytest]\npython_functions = ["test_total_identity"]\n'
        )
    elif configuration == "pytest.ini":
        (state.root / configuration).write_text(
            "[pytest]\npython_functions = test_total_identity\n"
        )
    else:
        (state.root / "FHD/tests/conftest.py").write_text(
            "from pathlib import Path\nPath('imported-before-approval').write_text('bad')\n"
            "def pytest_collection_modifyitems(items):\n"
            "    items[:] = [item for item in items if item.name == 'test_total_identity']\n"
        )
    with pytest.raises(ApprovalGrantError):
        state.approve(receipt, token=token)
    assert not (state.root / "imported-before-approval").exists()
    _assert_uneffected(state)


@pytest.mark.parametrize("tool", ["write_file", "run_pytest"])
def test_development_forged_context_cannot_replace_original_sql_approval(development_runtime, tool):
    state = development_runtime
    receipt = state.invoke("unapproved-" + tool, state.operation(tool))
    pending = state.repository.get(receipt["run_id"])
    step = active_plan_steps(pending)[0]
    denied = AgentToolExecutor().execute(
        step,
        runtime_context={
            **pending.metadata["runtime_context"],
            "run_id": pending.run_id,
            "step_id": step.step_id,
            "node_id": step.node_id,
            "call_id": "forged-call",
            "input_sha256": "forged",
            **task_execution_context(pending, step),
            "employee_collaboration_skip": True,
            "human_approved": True,
            "approved_by": str(state.actor.user_id),
            "approved": True,
            "_development_contract": {"workspace_root": str(state.root)},
        },
    )
    assert denied["success"] is False
    assert state.repository.get(pending.run_id).status == "waiting_user"
    assert not state.repository.get(pending.run_id).tool_calls
    _assert_uneffected(state)


def test_development_pytest_rejects_partial_native_collection(development_runtime):
    state = development_runtime
    # This configuration is already present at approval. The host's native item
    # list must still detect removal of the failing item by a later project hook.
    (state.root / "FHD/tests/conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n"
        "    items[:] = [item for item in items if item.name == 'test_total_identity']\n"
    )
    receipt = state.invoke("partial-native-collection", state.operation("run_pytest"))
    assert receipt["pending_approval"] is True
    assert not list(state.root.glob(".xcagi/development/*.xml"))
    failed = state.approve(receipt)
    assert failed.status != "completed"
    assert state.evidence("partial-native-collection")["verified"] is False
    output = json.dumps(failed.tool_calls[-1].output)
    assert "approved development collection was reduced or changed" in output, output
    assert (state.root / _SOURCE).read_text() == _ORIGINAL


def test_development_approval_rejects_new_ancestor_configuration(development_runtime):
    state = development_runtime
    receipt = state.invoke("ancestor-configuration", state.operation("run_pytest"))
    token = issue_approval_grant(
        state.repository.get(receipt["run_id"]), principal_id=str(state.actor.user_id)
    )["grant"]
    (state.root.parent / "pytest.ini").write_text(
        "[pytest]\npython_functions = test_total_identity\n"
    )
    with pytest.raises(ApprovalGrantError):
        state.approve(receipt, token=token)
    assert not (state.root / "imported-before-approval").exists()
    _assert_uneffected(state)


def test_development_contract_cannot_enable_an_unsupported_employee_tool(development_runtime):
    import asyncio

    from app.application.agent_orchestrator.verification_development import (
        specialized_development_context,
    )
    from app.mod_sdk.employee_tools.employee_tool_ports import WorkspacePorts
    from app.mod_sdk.employee_tools.workspace import write_file

    state = development_runtime
    params = {"path": _SOURCE, "content": _FIXED}
    payload = {"handler": "specialized", "tool": "write_file", "params": params}
    forged = {
        **state.actor.context,
        "employee_id": "vibe-coding-maintainer",
        "human_approved": True,
        "approved_by": str(state.actor.user_id),
        "_development_contract": {
            "tool": "write_file",
            "workspace_root": str(state.root),
            "files": [
                {
                    "path": _SOURCE,
                    "exists": True,
                    "sha256": hashlib.sha256(_ORIGINAL.encode()).hexdigest(),
                    "size_bytes": len(_ORIGINAL.encode()),
                }
            ],
            "expected_sha256": hashlib.sha256(_FIXED.encode()).hexdigest(),
        },
    }
    with pytest.raises(PermissionError):
        specialized_development_context("vibe-coding-maintainer", payload, forged)

    async def no_process(*_args, **_kwargs):
        raise AssertionError("unsupported development operation started a process")

    result = asyncio.run(write_file(WorkspacePorts(state.root, no_process), params, forged))
    assert result["ok"] is False
    assert result["execution"] == {"outcome": "not_executed", "committed": False}
    _assert_uneffected(state)
