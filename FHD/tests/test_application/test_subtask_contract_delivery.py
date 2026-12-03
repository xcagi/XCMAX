"""Delivery schemas bind actual payloads and the original SDK/verifier path."""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract, canonical_digest
from app.domain.task_lifecycle.subtask_contract import (
    SubtaskContractError,
    freeze_contract,
    validate_contract,
    validate_contract_output,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.fixtures.xiaox_runtime import Store, Transport, completed
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime
from tests.test_application.test_subtask_contract_admission import (
    _parent,
    _start,
)
from tests.test_application.test_subtask_contract_admission import (
    admission_env as admission_env,
)
from tests.test_domain.test_subtask_contract import _proposal

DELIVERY = {
    "type": "object",
    "required": ["report"],
    "properties": {"report": {"type": "string", "minLength": 1}},
    "additionalProperties": False,
}
ENVELOPE = {
    "type": "object",
    "required": ["xiaox_result"],
    "properties": {
        "xiaox_result": {
            "type": "object",
            "required": ["ok", "output"],
            "properties": {"ok": {"const": True}, "output": {"type": "string"}},
        }
    },
}


def _contract(**changes):
    return freeze_contract(
        _proposal(
            output_schema=ENVELOPE,
            delivery_kind="json_text",
            delivery_schema=DELIVERY,
            **changes,
        )
    )


@pytest.mark.parametrize(
    "text",
    [
        "{}",
        '{"report":3}',
        '{"report":""}',
        "Done",
        '```json\n{"report":"done"}\n```',
        '{"report":"done"} trailing',
        '{"report":"forged","report":"done"}',
        '{"report":NaN}',
        "[" * 100 + "]" * 100,
    ],
)
def test_json_delivery_rejects_invalid_real_output_even_with_a_forged_top_level_report(text):
    with pytest.raises(SubtaskContractError):
        validate_contract_output(
            _contract(), {"xiaox_result": {"ok": True, "output": text}, "report": "forged"}
        )


def test_native_delivery_checks_the_original_envelope_then_the_decoded_output():
    payload = {"xiaox_result": {"ok": True, "output": '{"report":"original JSON"}'}}
    validate_contract_output(_contract(), payload)
    payload["xiaox_result"]["ok"] = False
    with pytest.raises(SubtaskContractError, match="output"):
        validate_contract_output(_contract(), payload)


def test_graph_delivery_only_checks_original_node_outputs():
    schema = {
        "type": "object",
        "required": ["read"],
        "properties": {"read": DELIVERY},
        "additionalProperties": False,
    }
    frozen = freeze_contract(
        _proposal(
            output_schema={"type": "object", "required": ["node_outputs"]},
            delivery_kind="node_outputs",
            delivery_schema=schema,
        )
    )
    validate_contract_output(frozen, {"node_outputs": {"read": {"report": "original"}}})
    for output in (
        {"node_outputs": {}, "read": {"report": "forged"}},
        {"node_outputs": {"read": {}}, "report": "forged"},
        {"node_outputs": None},
    ):
        with pytest.raises(SubtaskContractError):
            validate_contract_output(frozen, output)


def test_delivery_schema_is_validated_and_frozen_in_the_original_digest():
    for change in (
        {"delivery_kind": "model_chosen_path"},
        {"delivery_schema": {"$ref": "https://example.invalid/remote"}},
    ):
        with pytest.raises(SubtaskContractError):
            freeze_contract({**_proposal(), **change})
    frozen = _contract()
    frozen["delivery_schema"]["required"] = []
    with pytest.raises(SubtaskContractError):
        validate_contract(frozen)


def test_legacy_envelope_contract_keeps_its_digest_without_granting_new_delivery_fields():
    legacy = freeze_contract(_proposal())
    legacy.pop("delivery_schema")
    legacy.pop("delivery_kind")
    legacy["digest"] = canonical_digest(
        {key: value for key, value in legacy.items() if key != "digest"}
    )
    contract = validate_contract(legacy)
    assert contract.delivery_kind == "envelope" and contract.delivery_schema == {}
    validate_contract_output(contract, {"count": 1, "source": "original"})
    legacy["delivery_schema"] = DELIVERY
    with pytest.raises(SubtaskContractError):
        validate_contract(legacy)


@pytest.mark.parametrize(
    "scenario", ["valid", "malformed", "repair", "recover_valid", "recover_malformed"]
)
def test_native_assignment_passes_schema_to_sdk_and_keeps_real_sql_goal_verification(
    dynamic_chat_runtime, monkeypatch, scenario
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_runtime import gateway, xiaox_runtime
    from app.application.agent_runtime.verification_budget import JOB_KEY
    from app.application.employee_runtime.orchestrator import EmployeeOrchestrator
    from app.domain.employee.collaboration_graph import CollaborationGraph
    from app.infrastructure import xiaox

    state = dynamic_chat_runtime
    task = "返回一个 JSON 对象，report 为完整的简短报告。"
    plan = EmployeeOrchestrator(CollaborationGraph()).build_plan(
        "lead",
        task,
        assignments=[
            {
                "task_id": "report",
                "employee_id": "writer",
                "objective": task,
                "output_schema": DELIVERY,
            }
        ],
        runtime_context=state.actor.context,
    )
    parent = AgentOrchestrator(repository=state.repository).start_run_from_plan(
        user_id=str(state.actor.user_id),
        message=task,
        plan=plan,
        runtime_context=state.actor.context,
        auto_execute=False,
    )
    assert parent.steps, parent.error
    state.actions = []
    state.inventory_kind = "reply"
    valid = scenario not in {"malformed", "recover_malformed"}
    state.reply = '{"report":"合同指定的 JSON 报告"}' if valid else "没有 JSON 结构的报告"
    state.review = lambda prompt: fixture_goal_review(
        prompt,
        kind="reply",
        status="unmet" if scenario == "repair" and len(state.model_requests) == 1 else "satisfied",
        feedback="补全原报告。",
    )
    if scenario == "repair":
        state.script = lambda *_args: (
            state.reply if state.model_requests else '{"report":"尚待补全的原报告"}'
        )
    schemas = []
    original_stream = xiaox.XiaoxTransport.stream_turn

    async def observed_stream(self, text, **kwargs):
        schemas.append(copy.deepcopy(kwargs.get("output_schema")))
        async for event in original_stream(self, text, **kwargs):
            yield event

    monkeypatch.setattr(xiaox.XiaoxTransport, "stream_turn", observed_stream)
    finish = xiaox_runtime.finish_verification
    if scenario.startswith("recover_"):
        from app.domain.task_lifecycle.control import SessionBook
        from app.infrastructure.xiaox.binding import XiaoxBindingError

        def lose_worker_after_review(store, run_id, **kwargs):
            finish(store, run_id, **kwargs)
            state.crash_run = copy.deepcopy(store.get(run_id).run)
            with state.actor.factory() as db:
                state.crash_control = copy.deepcopy(
                    SessionBook(db).get("agent", str(state.actor.tenant_id), run_id)
                )
            state.crash_queue = None
            raise XiaoxBindingError("injected_process_loss_after_verification", "fault injection")

        monkeypatch.setattr(xiaox_runtime, "finish_verification", lose_worker_after_review)
    result = asyncio.run(
        gateway.run_runtime_task_async(
            task=task,
            system_prompt="按宿主冻结 Schema 交付报告并独立验收。",
            runtime_context={
                **state.actor.context,
                "parent_run_id": parent.run_id,
                "run_id": parent.run_id,
                "step_id": parent.steps[0].step_id,
                "node_id": parent.steps[0].node_id,
                "employee_id": "writer",
                "turn_id": "structured-delivery",
            },
            completion_mode="reply",
            allowed_actions=[],
            settings=state.settings,
        )
    )
    attempts = 2 if scenario == "repair" else 1
    assert schemas == [DELIVERY] * attempts, result
    child = state.repository.get(result["run_id"])
    if scenario.startswith("recover_"):
        from app.infrastructure.xiaox.binding import XiaoxBindingStore
        from app.infrastructure.xiaox.queued_runtime import recover_abandoned_goal_verification
        from tests.test_application.test_goal_verification_recovery import (
            _forbid_execution,
            _restore_last_pre_crash_commit,
        )

        monkeypatch.setattr(xiaox_runtime, "finish_verification", finish)
        state.parent_id = child.run_id
        before = _restore_last_pre_crash_commit(state)
        _forbid_execution(monkeypatch)
        state.review = lambda _prompt: pytest.fail("settled review must not execute again")
        store = XiaoxBindingStore(state.repository)
        if valid:
            assert recover_abandoned_goal_verification(store, child.run_id)
            child = state.repository.get(child.run_id)
            result = child.final_output["xiaox_result"]
        else:
            with pytest.raises(XiaoxBindingError) as denied:
                recover_abandoned_goal_verification(store, child.run_id)
            assert denied.value.code == "contract_delivery_invalid"
            child = state.repository.get(child.run_id)
            assert child.to_dict() == before.to_dict()
            assert child.status != "completed" and not child.final_output.get(
                "xiaox_result", {}
            ).get("ok")
            assert child.metadata[JOB_KEY]["state"] == "verified"
            assert len(state.model_requests) == len(state.transports) == 1
            return
    contract = validate_contract(child.metadata["subtask_contract"])
    assert contract.delivery_schema == DELIVERY and contract.delivery_kind == "json_text"
    assert contract.output_schema == ENVELOPE
    assert len(state.model_requests) == attempts
    assert state.model_requests[-1]["response"] == state.reply
    assert child.metadata["runtime_goal_verification"]["accepted"] is True, child.metadata[
        "runtime_goal_verification"
    ]
    if valid:
        assert result["ok"] is True and child.status == "completed", result
        validate_contract_output(contract, child.final_output)
        assert json.loads(result["output"]) == {"report": "合同指定的 JSON 报告"}
    else:
        assert result["ok"] is False and child.status != "completed", result
        assert result["error_code"] == "contract_delivery_invalid"
        assert child.metadata["runtime_failure_stage"] == "verification"


def test_plan_delivery_schema_cannot_silently_override_a_frozen_json_delivery(setup_runtime):
    invoke, _ = setup_runtime
    store = Store()
    store.run.metadata.update(
        runtime_requested_deliverable="action_plan",
        runtime_execution_mode="plan",
        plan_delivery_version=1,
        subtask_contract=_contract(),
    )
    goal = build_goal_contract(store.run)
    store.run.metadata.update(runtime_goal_contract=goal, runtime_goal_digest=goal["digest"])
    store.declare_goals()
    transport = Transport(store, completed('{"report":"wrong representation"}'))
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))
    assert result["ok"] is False
    assert result["error_code"] == "subtask_delivery_schema_conflict"
    assert transport.schemas == [] and transport.inputs == []


@pytest.mark.parametrize(
    "changed", ["schema", "deleted", "task", "employee", "dependency", "capability"]
)
def test_current_parent_assignment_cannot_change_a_frozen_child_delivery(admission_env, changed):
    from app.application.agent_orchestrator.subtask_contracts import check_subtask_execution

    env = admission_env
    parent = _parent(env)
    descriptor = {
        "task_id": "task_original_assignment",
        "employee_id": "same-finance-employee",
        "objective": "核对当前租户财务原始记录",
        "output_schema": {"type": "object"},
        "required_capabilities": ["finance.ledger_query"],
    }
    parent.metadata["plan"]["metadata"]["assignment_contracts"] = {"assigned": descriptor}
    env.repository.save(parent)
    child = _start(env, "assigned-child", parent=parent, context={"node_id": "assigned"})
    check_subtask_execution(child, env.repository.get)
    parent = env.repository.get(parent.run_id)
    proposal = parent.metadata["plan"]["metadata"]["assignment_contracts"]["assigned"]
    if changed == "schema":
        proposal["output_schema"] = {"type": "string"}
    elif changed == "deleted":
        parent.metadata["plan"]["metadata"]["assignment_contracts"].clear()
    else:
        field, value = {
            "task": ("task_id", "task_other"),
            "employee": ("employee_id", "other-employee"),
            "dependency": ("dependency_task_ids", ["task_other"]),
            "capability": ("required_capabilities", ["business_db.write"]),
        }[changed]
        proposal[field] = value
    env.repository.save(parent)
    with pytest.raises(SubtaskContractError) as denied:
        check_subtask_execution(child, env.repository.get)
    assert denied.value.code in {"subtask_delivery_changed", "subtask_assignment_changed"}
    assert not env.invocations
