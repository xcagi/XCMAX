"""Original SQL admission and real registered reads enforce frozen child contracts.

The deadline transport is run in-process, as in the existing handoff durability
suite. This exercises real SQL/permissions/tools, not process-crash acceptance.
"""

from __future__ import annotations

import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.subtask_contracts import (
    CONTRACT_KEY,
    check_subtask_execution,
)
from app.application.agent_orchestrator.task_context import task_context_of
from app.application.agent_orchestrator.task_execution_repository import (
    set_task_execution_repository_for_tests,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.db.models.agent import AgentRunRecord, AgentTaskRecord
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.domain.task_lifecycle.subtask_contract import (
    SubtaskContractError,
    freeze_contract,
    validate_contract,
)
from app.infrastructure.tenant_scope import tenant_scope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def admission_env(trusted_actor, monkeypatch):
    actor = trusted_actor(user_id=71, tenant_id=7, permissions=["tool.finance.ledger_query"])
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    set_agent_run_repository_for_tests(repository)
    set_task_execution_repository_for_tests(queue)
    invocations = []

    def execute_in_process(self, step, *, runtime_context, deadline_monotonic):
        invocations.append((step.tool_id, step.action, runtime_context["run_id"]))
        return self.execute(step, runtime_context=runtime_context)

    monkeypatch.setattr(AgentToolExecutor, "execute_with_deadline", execute_in_process)
    try:
        yield SimpleNamespace(
            actor=actor,
            repository=repository,
            runner=AgentOrchestrator(repository=repository),
            queue=queue,
            invocations=invocations,
        )
    finally:
        set_agent_run_repository_for_tests(None)
        set_task_execution_repository_for_tests(None)


def _plan(key, *, metadata=None):
    spec = get_tool_action_spec("finance", "ledger_query")
    return PlanGraph(
        plan_id="contract-" + key,
        intent="读取原始财务记录",
        nodes=[
            WorkflowNode(
                node_id="read_ledger",
                tool_id=spec.tool_id,
                action=spec.action,
                params={},
                risk=spec.risk,
                idempotent=spec.idempotent,
            )
        ],
        metadata=metadata or {},
    )


def _start(
    env, key, *, parent=None, persist=True, execute=False, context=None, plan=None, queue=None
):
    runtime = {
        **env.actor.context,
        "employee_id": "same-finance-employee",
        "employee_tool_allowlist": ["finance.ledger_query"],
        "task_id": "task-" + key,
    }
    if parent is not None:
        task = task_context_of(parent)
        runtime.update(
            parent_run_id=parent.run_id,
            parent_task_id=task["task_id"],
            root_run_id=task["root_run_id"],
        )
    runtime.update(context or {})
    return env.runner.start_run_from_plan(
        user_id=str(env.actor.user_id),
        message="核对当前租户财务原始记录",
        plan=plan or _plan(key),
        runtime_context=runtime,
        auto_execute=execute,
        persist=persist,
        execution_queue=queue,
    )


def _parent(env, **context):
    run = _start(env, "parent", context=context)
    run.metadata["runtime_goal_contract"] = build_goal_contract(run)
    return env.repository.save(run)


def _counts(env):
    with env.actor.factory() as db:
        return db.query(AgentRunRecord).count(), db.query(AgentTaskRecord).count()


def test_background_contract_plan_enters_original_queue_once(admission_env):
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher

    env = admission_env
    parent = _parent(env)
    child = _start(env, "queued-child", parent=parent, queue=env.queue)
    queued = env.queue.get(child.run_id)
    assert child.status == queued.state == "queued"
    assert queued.task_id == child.metadata[CONTRACT_KEY]["task_id"]
    assert child.run_id in env.repository.get(parent.run_id).metadata["child_results"]
    assert not env.invocations
    replay = _start(env, "queued-child", parent=parent, queue=env.queue)
    assert replay.run_id == child.run_id and _counts(env) == (2, 2)
    claimed = env.queue.claim("original-contract-worker", lease_seconds=60)
    assert claimed.run_id == child.run_id
    dispatcher = AgentTaskDispatcher(run_repository=env.repository, execution_repository=env.queue)
    dispatcher._execute_claim(claimed, "original-contract-worker")
    assert env.repository.get(child.run_id).status == "completed"
    assert env.queue.get(child.run_id).state == "succeeded"
    assert len(env.invocations) == 1
    replay = _start(env, "queued-child", parent=parent, queue=env.queue)
    assert replay.status == "completed" and env.queue.claim("replay", lease_seconds=60) is None
    assert len(env.invocations) == 1


def test_background_admission_rolls_back_task_run_parent_link_and_queue(admission_env, monkeypatch):
    from app.db.models.agent import AgentTaskExecutionRecord

    env = admission_env
    parent = _parent(env)
    original_parent = env.repository.get(parent.run_id).to_dict()
    enqueue = env.queue.enqueue_in_session

    def fail_after_enqueue(db, run, **kwargs):
        enqueue(db, run, **kwargs)
        raise RuntimeError("injected atomic queue publication failure")

    monkeypatch.setattr(env.queue, "enqueue_in_session", fail_after_enqueue)
    with pytest.raises(RuntimeError, match="atomic queue publication failure"):
        _start(env, "queue-rollback", parent=parent, queue=env.queue)
    assert _counts(env) == (1, 1) and not env.invocations
    assert env.repository.get(parent.run_id).to_dict() == original_parent
    with env.actor.factory() as db:
        assert db.query(AgentTaskExecutionRecord).count() == 0


@pytest.mark.parametrize("persist,execute", [(False, False), (True, True)])
def test_background_plan_cannot_escape_original_dispatcher(admission_env, persist, execute):
    env = admission_env
    with pytest.raises(ValueError, match="原 SQL 任务和执行队列"):
        _start(env, "invalid-background", persist=persist, execute=execute, queue=env.queue)
    assert _counts(env) == (0, 0) and not env.invocations


def test_background_plan_rejects_a_different_queue_database(admission_env, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator.worker_repository import TaskStorageMismatch

    env = admission_env
    engine = create_engine(f"sqlite:///{tmp_path / 'other.sqlite3'}")
    try:
        other = SQLAlchemyTaskExecutionRepository(session_factory=sessionmaker(bind=engine))
        with pytest.raises(TaskStorageMismatch):
            _start(env, "different-queue", queue=other)
    finally:
        engine.dispose()
    assert _counts(env) == (0, 0) and not env.invocations


@pytest.mark.parametrize(
    "damage", ["none", "host_scope", "step", "parent_link", "contract", "ancestor_pause", "lease"]
)
def test_original_queue_claim_requires_the_actual_contracted_descendant(admission_env, damage):
    import json
    from contextlib import nullcontext

    from app.application.agent_orchestrator.business_write_guard import (
        subtask_write_scope,
        worker_claim_scope,
    )
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_permission import begin_idempotent_replay
    from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost
    from app.db.models.agent import AgentTaskExecutionRecord

    env = admission_env
    root = _parent(env)
    middle = _start(env, "queue-middle", parent=root)
    leaf = _start(env, "queue-leaf", parent=middle)
    leaf.status = leaf.steps[0].status = "running"
    env.repository.save(leaf)
    env.queue.enqueue(root)
    claim = env.queue.claim("original-worker", lease_seconds=60)
    assert claim.run_id == root.run_id
    step = leaf.steps[0]
    context = {
        **leaf.metadata["runtime_context"],
        **task_execution_context(leaf, step),
        "run_id": leaf.run_id,
        "step_id": step.step_id,
        "node_id": step.node_id,
    }
    scope = nullcontext() if damage == "host_scope" else subtask_write_scope(env.repository, leaf)
    with worker_claim_scope(env.repository, claim, "original-worker"), scope:
        if damage == "ancestor_pause":
            env.repository.request_task_control(middle.run_id, "pause", requested_by=root.user_id)
        elif damage in {"step", "parent_link", "contract", "lease"}:
            with env.actor.factory.begin() as db:
                if damage == "lease":
                    db.query(AgentTaskExecutionRecord).filter_by(run_id=root.run_id).update(
                        {"lease_expires_at": "2000-01-01T00:00:00+00:00"}
                    )
                else:
                    record = db.get(
                        AgentRunRecord, middle.run_id if damage == "parent_link" else leaf.run_id
                    )
                    payload = json.loads(record.payload_json)
                    if damage == "step":
                        payload["steps"][0]["params"]["limit"] = 999
                    elif damage == "contract":
                        payload["metadata"][CONTRACT_KEY]["digest"] = "0" * 64
                    else:
                        payload["metadata"]["child_results"] = {}
                    record.payload_json = json.dumps(payload, ensure_ascii=False)
        if damage == "none":
            owner, result = begin_idempotent_replay(context, step.tool_id, step.action, step.params)
            assert owner and result is None
        else:
            with pytest.raises(WorkerLeaseLost):
                begin_idempotent_replay(context, step.tool_id, step.action, step.params)
    assert not env.invocations


def test_next_attempt_keeps_original_task_and_contract_without_duplicate_effect(admission_env):
    env = admission_env
    parent = _start(env, "continuation-parent", execute=True)
    assert parent.status == "completed", parent.error
    identity = task_context_of(parent)["task_id"]
    continuation = _start(
        env,
        "continuation-next",
        parent=parent,
        execute=True,
        context={"task_id": identity, "task_attempt": 2},
    )
    assert continuation.status == "completed", continuation.error
    assert _counts(env) == (2, 1)
    contract = validate_contract(continuation.metadata[CONTRACT_KEY])
    assert contract.relation == "continuation"
    assert contract.task_id == contract.parent_task_id == identity
    assert contract.run_id != contract.parent_run_id == parent.run_id
    assert task_context_of(continuation)["attempt"] == 2
    count = len(env.invocations)
    replay = _start(
        env,
        "continuation-next",
        parent=parent,
        execute=True,
        context={"task_id": identity, "task_attempt": 2},
    )
    assert replay.run_id == continuation.run_id and len(env.invocations) == count
    with pytest.raises(SubtaskContractError) as rejected:
        _start(
            env,
            "continuation-competing",
            parent=parent,
            execute=True,
            context={"task_id": identity, "task_attempt": 2},
        )
    assert rejected.value.code == "subtask_identity_conflict"
    assert _counts(env) == (2, 1) and len(env.invocations) == count


@pytest.mark.parametrize("execute_parent,attempt", [(False, 2), (True, 3)])
def test_continuation_cannot_overlap_or_skip_original_attempt(
    admission_env, execute_parent, attempt
):
    env = admission_env
    parent = _start(env, "prior-attempt", execute=execute_parent)
    before = _counts(env), len(env.invocations)
    with pytest.raises(SubtaskContractError) as rejected:
        _start(
            env,
            "invalid-next",
            parent=parent,
            execute=True,
            context={"task_id": task_context_of(parent)["task_id"], "task_attempt": attempt},
        )
    assert rejected.value.code == "subtask_continuation_invalid"
    assert (_counts(env), len(env.invocations)) == before


def test_unpublished_candidate_freezes_without_reserving_parent_or_persisting(admission_env):
    env = admission_env
    parent = _parent(env, ai_cost_budget_units=100)
    before = env.repository.get(parent.run_id).to_dict()
    before_counts = _counts(env)
    candidate = _start(env, "candidate", parent=parent, persist=False)
    assert candidate.status == "queued", candidate.error
    contract = validate_contract(candidate.metadata[CONTRACT_KEY])
    assert contract.budget.cost_units == 100
    assert env.repository.get(candidate.run_id) is None
    assert env.repository.get(parent.run_id).to_dict() == before
    assert _counts(env) == before_counts
    assert env.invocations == []


def test_child_and_parent_link_rollback_together_after_publication_failure(
    admission_env, monkeypatch
):
    env = admission_env
    parent = _parent(env)
    candidate = _start(env, "rollback", parent=parent, persist=False)
    before = env.repository.get(parent.run_id).to_dict()
    before_counts = _counts(env)
    original = env.repository._save_task_record
    reached = []

    def fail_after_parent_link(db, task):
        if task.task_id == task_context_of(candidate)["task_id"]:
            persisted_parent = env.repository._record_to_run(db.get(AgentRunRecord, parent.run_id))
            assert candidate.run_id in persisted_parent.metadata["child_results"]
            reached.append(candidate.run_id)
            raise ValueError("injected failure after parent link before child commit")
        return original(db, task)

    monkeypatch.setattr(env.repository, "_save_task_record", fail_after_parent_link)
    with pytest.raises(ValueError, match="injected failure"):
        env.repository.create_task_run(candidate, initial_only=False)
    assert reached == [candidate.run_id]
    assert env.repository.get(candidate.run_id) is None
    assert env.repository.get(parent.run_id).to_dict() == before
    assert _counts(env) == before_counts


def test_same_employee_has_distinct_tasks_and_original_contract_survives_reopen(admission_env):
    env = admission_env
    parent = _parent(env)
    first = _start(env, "first", parent=parent)
    second = _start(env, "second", parent=parent)
    assert first.status == second.status == "queued", (first.error, second.error)
    contracts = [validate_contract(run.metadata[CONTRACT_KEY]) for run in (first, second)]
    assert len({contract.task_id for contract in contracts}) == 2
    assert len({contract.run_id for contract in contracts}) == 2
    assert {contract.employee_id for contract in contracts} == {"same-finance-employee"}
    snapshots = {run.run_id: copy.deepcopy(run.metadata[CONTRACT_KEY]) for run in (first, second)}
    env.actor.factory.kw["bind"].dispose()
    reopened = SQLAlchemyAgentRunRepository(session_factory=env.actor.factory, auto_create=False)
    stored_parent = reopened.get(parent.run_id)
    assert set(stored_parent.metadata["child_results"]) == {first.run_id, second.run_id}
    for run_id, snapshot in snapshots.items():
        assert reopened.get(run_id).metadata[CONTRACT_KEY] == snapshot
        assert (
            stored_parent.metadata["child_results"][run_id]["contract_digest"] == snapshot["digest"]
        )


def test_inherited_task_id_is_separated_and_grandchild_keeps_original_root(admission_env):
    env = admission_env
    parent = _parent(env)
    child = _start(
        env, "child", parent=parent, context={"task_id": task_context_of(parent)["task_id"]}
    )
    grandchild = _start(env, "grandchild", parent=child)
    child_contract = validate_contract(child.metadata[CONTRACT_KEY])
    grand_contract = validate_contract(grandchild.metadata[CONTRACT_KEY])
    assert child_contract.task_id != task_context_of(parent)["task_id"]
    assert grand_contract.parent_task_id == child_contract.task_id
    assert grand_contract.parent_run_id == child.run_id
    assert grand_contract.root_run_id == child_contract.root_run_id == parent.run_id
    assert env.repository.get(parent.run_id).metadata["child_results"].keys() == {child.run_id}
    assert env.repository.get(child.run_id).metadata["child_results"].keys() == {grandchild.run_id}


def test_duplicate_dispatch_reads_original_sql_receipt_and_real_registered_read(admission_env):
    from app.db.models import JournalEntry

    env = admission_env
    with tenant_scope(env.actor.tenant_id), env.actor.factory.begin() as db:
        db.add(
            JournalEntry(
                tenant_id=env.actor.tenant_id,
                entry_no="ORIGINAL-003",
                journal_date=date(2026, 11, 30),
            )
        )
    parent = _parent(env)
    with tenant_scope(env.actor.tenant_id):
        first = _start(env, "read-once", parent=parent, execute=True)
    assert first.status == "completed", (
        first.error,
        first.final_output,
        [step.output for step in first.steps],
        first.metadata.get("result_verification"),
    )
    output = first.final_output["node_outputs"]["read_ledger"]
    assert output["success"] is True and output["data"][0]["entry_no"] == "ORIGINAL-003"
    before_counts = _counts(env)
    with tenant_scope(env.actor.tenant_id):
        replay = _start(env, "read-once", parent=parent, execute=True)
    assert replay.run_id == first.run_id
    assert replay.metadata[CONTRACT_KEY] == first.metadata[CONTRACT_KEY]
    assert replay.final_output == first.final_output
    assert len(env.invocations) == len(first.tool_calls) == 1
    assert _counts(env) == before_counts


@pytest.mark.parametrize("mutation", ["change", "erase"])
def test_ordinary_save_cannot_mutate_or_erase_a_frozen_contract(admission_env, mutation):
    env = admission_env
    child = _start(env, "immutable", parent=_parent(env))
    before = env.repository.get(child.run_id).to_dict()
    if mutation == "erase":
        child.metadata.pop(CONTRACT_KEY)
    else:
        child.metadata[CONTRACT_KEY]["allowed_actions"].append("finance.journal_entry_create")
    with pytest.raises(SubtaskContractError):
        env.repository.save(child)
    assert env.repository.get(child.run_id).to_dict() == before


@pytest.mark.parametrize("mutation", ["cancel", "pause", "goal", "tenant", "owner", "root"])
def test_current_parent_controls_goal_and_scope_are_rechecked_at_publication(
    admission_env, mutation
):
    env = admission_env
    parent = _parent(env)
    candidate = _start(env, "late", parent=parent, persist=False)
    if mutation == "cancel":
        env.runner.cancel_run(parent.run_id, requested_by=str(env.actor.user_id))
    elif mutation == "pause":
        env.runner.pause_run(parent.run_id, requested_by=str(env.actor.user_id))
    elif mutation == "goal":
        changed = env.repository.get(parent.run_id)
        changed.message = "替换父任务目标"
        env.repository.save(changed)
    elif mutation == "tenant":
        candidate.metadata["runtime_context"]["tenant_id"] = "other"
    elif mutation == "owner":
        candidate.user_id = "other"
    else:
        candidate.metadata["runtime_context"]["root_run_id"] = "run-other"
    before_counts = _counts(env)
    with pytest.raises((SubtaskContractError, ValueError)):
        env.repository.create_task_run(candidate, initial_only=False)
    assert env.repository.get(candidate.run_id) is None
    assert _counts(env) == before_counts
    assert candidate.run_id not in env.repository.get(parent.run_id).metadata.get(
        "child_results", {}
    )


def test_parallel_sibling_admission_cannot_double_reserve_parent_budget(admission_env):
    env = admission_env
    parent = _parent(env, ai_cost_budget_units=100)
    candidates = [
        _start(env, key, parent=parent, persist=False, context={"ai_cost_budget_units": 60})
        for key in ("budget-a", "budget-b")
    ]
    assert [
        validate_contract(run.metadata[CONTRACT_KEY]).budget.cost_units for run in candidates
    ] == [60, 60]
    barrier = threading.Barrier(2)

    def publish(run):
        repository = SQLAlchemyAgentRunRepository(
            session_factory=env.actor.factory, auto_create=False
        )
        barrier.wait(timeout=5)
        try:
            result, admitted = repository.create_task_run(run, initial_only=False)
            return result.run_id, admitted, ""
        except SubtaskContractError as exc:
            return run.run_id, False, exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, candidates))
    assert sum(admitted for _run_id, admitted, _code in results) == 1, results
    assert {code for _run_id, admitted, code in results if not admitted} == {
        "subtask_budget_exceeded"
    }
    parent = env.repository.get(parent.run_id)
    assert len(parent.metadata["child_results"]) == 1
    admitted_child = env.repository.get(next(iter(parent.metadata["child_results"])))
    assert validate_contract(admitted_child.metadata[CONTRACT_KEY]).budget.cost_units == 60
    assert _counts(env) == (2, 2)


def test_unknown_original_effect_blocks_employee_handoff_before_new_execution(admission_env):
    env = admission_env
    parent = _parent(env)
    parent.status = "blocked"
    parent.metadata.update(non_retryable=True, recovery={"state": "manual_reconciliation_required"})
    parent = env.repository.save(parent)
    before_counts = _counts(env)
    try:
        result = env.runner.start_employee_handoff(
            parent,
            employee_id="replacement-finance-employee",
            allowlist=["finance.ledger_query"],
            message="接管原任务并读取原始记录",
            plan=_plan("handoff"),
        )
    except SubtaskContractError:
        pass
    else:
        assert result.status == "blocked"
        assert env.repository.get(result.run_id) is None
    assert env.invocations == []
    assert _counts(env) == before_counts
    assert not env.repository.get(parent.run_id).metadata.get("child_results")


def test_frozen_child_checks_current_ancestor_cancellation_before_business_operation(admission_env):
    env = admission_env
    parent = _parent(env)
    child = _start(env, "middle", parent=parent)
    grandchild = _start(env, "leaf", parent=child)
    env.runner.cancel_run(parent.run_id, requested_by=str(env.actor.user_id))
    with pytest.raises(SubtaskContractError) as rejected:
        check_subtask_execution(grandchild, env.repository.get, action="finance.ledger_query")
    assert rejected.value.code == "subtask_parent_stopped"
    assert env.invocations == []


def test_changed_root_goal_blocks_grandchild_dispatch_before_tool_io(admission_env):
    env = admission_env
    parent = _parent(env)
    child = _start(env, "goal-middle", parent=parent)
    grandchild = _start(env, "goal-leaf", parent=child)
    changed = env.repository.get(parent.run_id)
    changed.message = "替换祖先的原始目标"
    env.repository.save(changed)
    with tenant_scope(env.actor.tenant_id):
        result = env.runner.execute_dispatched_run(grandchild.run_id)
    assert result.status == "blocked", (result.status, result.error)
    assert result.steps[0].output.get("error_code") in {
        "parent_goal_changed",
        "subtask_binding_changed",
    }
    assert env.invocations == []
    assert result.tool_calls == []


@pytest.mark.parametrize("existing_sibling", [False, True])
def test_native_reservation_and_other_child_share_one_parent_budget(
    admission_env, existing_sibling
):
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    env = admission_env
    parent = _parent(env, ai_cost_budget_units=100)
    parent.status = "running"
    parent = env.repository.save(parent)
    store = XiaoxBindingStore(env.repository)
    grant = store.create(parent.run_id, allowed_actions=["finance.ledger_query"])
    parent = env.repository.get(parent.run_id)
    if existing_sibling:
        _start(env, "non-native-budget", parent=parent, context={"ai_cost_budget_units": 60})
    call, created = store.claim_call(
        parent.run_id,
        "native-budget",
        tool_id="finance",
        action="ledger_query",
        params={},
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    assert created
    candidate = _start(
        env,
        "native-budget",
        parent=env.repository.get(parent.run_id),
        persist=False,
        context={"task_id": call["child_task_id"], "ai_cost_budget_units": call["budget_units"]},
    )
    if existing_sibling and call["budget_units"] > 40:
        with pytest.raises(SubtaskContractError):
            env.repository.create_task_run(candidate, initial_only=False)
    else:
        _run, admitted = env.repository.create_task_run(candidate, initial_only=False)
        assert admitted
        stored = env.repository.get(parent.run_id)
        allocation = sum(
            validate_contract(env.repository.get(identity).metadata[CONTRACT_KEY]).budget.cost_units
            for identity in stored.metadata["child_results"]
        )
        assert allocation <= 100


def test_zero_budget_sibling_does_not_consume_other_task_allocation(admission_env):
    env = admission_env
    parent = _parent(env, ai_cost_budget_units=100)
    zero = _start(env, "zero-credit", parent=parent, context={"ai_cost_budget_units": 0})
    funded = _start(env, "funded", parent=parent, context={"ai_cost_budget_units": 60})
    assert validate_contract(zero.metadata[CONTRACT_KEY]).budget.cost_units == 0
    assert validate_contract(funded.metadata[CONTRACT_KEY]).budget.cost_units == 60


def test_terminal_label_does_not_release_a_reconciliation_required_child_budget(admission_env):
    env = admission_env
    parent = _parent(env, ai_cost_budget_units=100)
    uncertain = _start(env, "unknown-credit", parent=parent, context={"ai_cost_budget_units": 80})
    uncertain.status = "failed"
    uncertain.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    env.repository.save(uncertain)
    following = _start(env, "follow-credit", parent=parent, context={"ai_cost_budget_units": 30})
    assert validate_contract(following.metadata[CONTRACT_KEY]).budget.cost_units <= 20


def _sql_controlled_child(env, *, controlled_run, action, command_status):
    root = _parent(env)
    middle = _start(env, "control-middle", parent=root)
    child = _start(env, "control-child", parent=middle)
    target = child if controlled_run == "child" else root
    command = env.repository.request_task_control(
        target.run_id, action, requested_by=str(env.actor.user_id)
    )
    if command_status == "applied":
        env.repository.mark_task_control(command.command_id, "applied")
    assert env.repository.latest_task_control(target.run_id).status == command_status
    # The durable command is authoritative even before a run projection catches up.
    assert env.repository.get(target.run_id).status == "queued"
    assert not env.repository.get(target.run_id).metadata.get("control")
    return child


@pytest.mark.parametrize("controlled_run", ["child", "ancestor"])
@pytest.mark.parametrize("action", ["cancel", "pause"])
@pytest.mark.parametrize("command_status", ["requested", "applied"])
def test_sql_control_stops_dispatch_before_real_tool_io(
    admission_env, controlled_run, action, command_status
):
    env = admission_env
    child = _sql_controlled_child(
        env, controlled_run=controlled_run, action=action, command_status=command_status
    )
    with tenant_scope(env.actor.tenant_id):
        result = env.runner.execute_dispatched_run(child.run_id)
    assert result.status in {"blocked", "cancelled", "paused"}, (result.status, result.error)
    assert env.invocations == []
    assert result.tool_calls == []


@pytest.mark.parametrize("controlled_run", ["child", "ancestor"])
@pytest.mark.parametrize("action", ["cancel", "pause"])
@pytest.mark.parametrize("command_status", ["requested", "applied"])
def test_sql_control_rechecked_inside_business_commit_transaction(
    admission_env, controlled_run, action, command_status
):
    from app.application.agent_orchestrator.subtask_contract_sql import check_subtask_write
    from app.db.models import JournalEntry

    env = admission_env
    child = _sql_controlled_child(
        env, controlled_run=controlled_run, action=action, command_status=command_status
    )
    with pytest.raises(SubtaskContractError):
        with tenant_scope(env.actor.tenant_id), env.actor.factory.begin() as db:
            check_subtask_write(db, env.repository, child.run_id)
            db.add(
                JournalEntry(
                    tenant_id=env.actor.tenant_id,
                    entry_no="DENIED-AFTER-CONTROL",
                    journal_date=date(2026, 11, 30),
                )
            )
    with env.actor.factory() as db:
        assert db.query(JournalEntry).count() == 0


def _clarifying_child(env, *, select_account=False):
    from app.application.workflow.clarification_node import build_clarify_node

    plan = _plan("clarification")
    detail = {"reason": "report_scope"}
    if select_account:
        from app.db.models.accounting import ChartOfAccount

        with tenant_scope(env.actor.tenant_id), env.actor.factory.begin() as db:
            db.add(
                ChartOfAccount(
                    id=7,
                    tenant_id=env.actor.tenant_id,
                    code="1000",
                    name="原问题中的会计科目",
                )
            )
        detail = {
            "reason": "ambiguous_target",
            "field": "account_id",
            "candidates": [{"id": 7, "name": "原问题中的会计科目"}],
        }
    plan.nodes.insert(
        0,
        build_clarify_node(
            "请确认读取当前租户的财务记录",
            ambient={
                "target_node_id": "read_ledger",
                "clarification": detail,
            },
        ),
    )
    with tenant_scope(env.actor.tenant_id):
        child = _start(env, "clarification", parent=_parent(env), plan=plan, execute=True)
    assert child.status == "waiting_user", child.error
    return env.repository.get(child.run_id)


def _answered_candidate(env, child):
    from app.application.agent_orchestrator.clarification import apply_clarification_answer

    candidate = copy.deepcopy(child)
    apply_clarification_answer(
        candidate,
        step_id=child.steps[0].step_id,
        parameters={},
        confirmed=True,
        answered_by=str(env.actor.user_id),
    )
    candidate.status = "queued"
    return candidate


def test_owner_clarification_revises_original_contract_before_continuing(admission_env):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash

    env = admission_env
    child = _clarifying_child(env)
    original = validate_contract(child.metadata[CONTRACT_KEY])
    with tenant_scope(env.actor.tenant_id):
        resumed = env.runner.continue_after_clarification(
            child.run_id,
            answered_by=str(env.actor.user_id),
            clarification_step_id=child.steps[0].step_id,
            parameters={},
            confirmed=True,
        )
    assert resumed.status == "completed", (resumed.error, resumed.final_output)
    revised = validate_contract(resumed.metadata[CONTRACT_KEY])
    assert revised.run_id == original.run_id and revised.task_id == original.task_id
    assert revised.revision == original.revision + 1
    assert revised.previous_digest == original.digest
    assert revised.allowed_actions == original.allowed_actions
    assert resumed.metadata["subtask_contract_history"] == [child.metadata[CONTRACT_KEY]]
    additions = resumed.events[len(child.events) :]
    answer = next(row for row in additions if row.event_type == "step.clarification_answered")
    feedback = [
        row
        for row in additions
        if row.event_type == "observation.recorded" and row.data.get("source") == "user"
    ]
    assert len(feedback) == 1
    observation = feedback[0]
    assert observation.data["source_id"] == answer.event_id
    assert observation.data["observed_at"] == answer.created_at
    assert observation.data["business_effect_verified"] is False
    assert observation.data["evidence_refs"] == [
        {
            "kind": "run_event",
            "event_id": answer.event_id,
            "content_sha256": canonical_hash(answer.data),
        }
    ]
    assert any(
        row["observation_id"] == observation.event_id and row["sequence"] == observation.sequence
        for row in resumed.steps[0].observations
    )
    revision = next(row for row in additions if row.event_type == "task.contract_revised")
    assert revision.data["source_event_id"] == answer.event_id
    assert len(env.invocations) == 1
    parent = env.repository.get(revised.parent_run_id)
    assert parent.metadata["child_results"][resumed.run_id]["contract_digest"] == revised.digest


def test_staged_owner_answer_uses_same_contract_revision_in_original_queue_transaction(
    admission_env,
):
    env = admission_env
    child = _clarifying_child(env, select_account=True)
    original = validate_contract(child.metadata[CONTRACT_KEY])
    staged = env.runner.stage_clarification_answer(
        child.run_id,
        step_id=child.steps[0].step_id,
        parameters={"id": 7},
        requested_by=str(env.actor.user_id),
        queue=env.queue,
    )
    revised = validate_contract(staged.metadata[CONTRACT_KEY])
    assert (revised.task_id, revised.run_id) == (original.task_id, original.run_id)
    assert revised.previous_digest == original.digest and revised.revision == 2
    assert staged.steps[-1].params["account_id"] == 7
    assert env.queue.get(child.run_id).state == "queued"
    with tenant_scope(env.actor.tenant_id):
        result = env.runner.execute_dispatched_run(child.run_id)
    assert result.status == "completed", (result.error, result.final_output)
    assert len(env.invocations) == 1


def test_valid_prepared_revision_cannot_be_published_with_ordinary_save(admission_env):
    env = admission_env
    child = _clarifying_child(env)
    candidate = _answered_candidate(env, child)
    with pytest.raises(SubtaskContractError):
        env.repository.save(candidate)
    assert env.repository.get(child.run_id).to_dict() == child.to_dict()


@pytest.mark.parametrize(
    "mutation",
    [
        "authority",
        "plan",
        "history",
        "source_event",
        "actor",
        "allowed_fields",
        "completed",
        "observation",
        "observation_source",
        "observation_missing",
    ],
)
def test_revision_cas_replays_original_answer_and_rejects_self_attested_changes(
    admission_env, mutation
):
    env = admission_env
    child = _clarifying_child(env)
    candidate = _answered_candidate(env, child)
    answer = next(
        event
        for event in candidate.events[len(child.events) :]
        if event.event_type == "step.clarification_answered"
    )
    if mutation == "authority":
        forged = copy.deepcopy(candidate.metadata[CONTRACT_KEY])
        forged.pop("digest")
        forged["allowed_actions"].append("finance.journal_entry_create")
        forged["forbidden_actions"].remove("finance.journal_entry_create")
        candidate.metadata[CONTRACT_KEY] = freeze_contract(
            forged, previous=child.metadata[CONTRACT_KEY]
        )
    elif mutation == "plan":
        candidate.steps[-1].params["per_page"] = 999
        candidate.metadata["plan"]["nodes"][-1]["params"]["per_page"] = 999
    elif mutation == "history":
        candidate.metadata["subtask_contract_history"] = []
    elif mutation == "source_event":
        candidate.events.remove(answer)
    elif mutation == "actor":
        answer.data["answered_by"] = "another-owner"
    elif mutation == "completed":
        candidate.status = "completed"
    elif mutation.startswith("observation"):
        observation = next(
            event
            for event in candidate.events[len(child.events) :]
            if event.event_type == "observation.recorded"
        )
        if mutation == "observation_missing":
            candidate.events.remove(observation)
            candidate.steps[0].observations = [
                row
                for row in candidate.steps[0].observations
                if row["observation_id"] != observation.event_id
            ]
            candidate.metadata["observation_count"] -= 1
        else:
            projected = next(
                row
                for row in candidate.steps[0].observations
                if row["observation_id"] == observation.event_id
            )
            for row in (observation.data, projected):
                if mutation == "observation":
                    row["business_effect_verified"] = True
                    row["payload"]["business_effect_verified"] = True
                else:
                    row["evidence_refs"][0]["content_sha256"] = "0" * 64
    else:
        answer.data["answer"]["allowed_fields"] = ["account_id"]
    parent_id = validate_contract(child.metadata[CONTRACT_KEY]).parent_run_id
    original_parent = env.repository.get(parent_id).to_dict()
    try:
        accepted = env.repository.save_if_unchanged(candidate, child)
    except SubtaskContractError:
        pass
    else:
        assert accepted is False
    assert env.repository.get(child.run_id).to_dict() == child.to_dict()
    assert env.repository.get(parent_id).to_dict() == original_parent
    assert env.invocations == []
