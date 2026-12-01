"""Hold durable ownership through a business transaction, preserving Mod database routing."""

import copy
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from app.application.agent_orchestrator.worker_repository import (
    WorkerLeaseLost as WorkerLeaseLost,
)
from app.application.agent_orchestrator.worker_repository import lock_execution_claim
from app.domain.task_lifecycle.write_authority import write_transaction_guard

_claim = ContextVar("agent_business_write_claim", default=None)
_elt_step = ContextVar("agent_elt_checkpoint_step", default="")
_subtask_write = ContextVar("agent_subtask_business_write", default=None)
_WRITE_TRANSACTION = "agent_original_write_transaction"
_WRITE_HOOKS = "agent_original_write_hooks"


@contextmanager
def subtask_write_scope(repository, run, *, step=None):
    """Bind the actual host-dispatched child, never a caller's runtime marker."""
    from app.domain.task_lifecycle.subtask_contract import validate_contract

    reference = None
    if (run.metadata.get("runtime_context") or {}).get("parent_run_id") and run.metadata.get(
        "subtask_contract"
    ):
        contract = validate_contract(run.metadata.get("subtask_contract"))
        if contract.run_id != run.run_id:
            raise WorkerLeaseLost("subtask write scope does not match the dispatched run")
        selected = step or (run.steps[0] if len(run.steps) == 1 else None)
        if selected is None or selected.step_id not in {item.step_id for item in run.steps}:
            raise WorkerLeaseLost("subtask write scope requires its original execution step")
        reference = (
            repository,
            run.run_id,
            contract.digest,
            selected.step_id,
            _step_input_digest(selected),
        )
    token = _subtask_write.set(reference)
    guard_token = write_transaction_guard.set(worker_write_guard)
    try:
        yield
    finally:
        write_transaction_guard.reset(guard_token)
        _subtask_write.reset(token)


def capture_subtask_write_scope():
    """Transport only host-held identity separately from serialized tool input."""
    reference = _subtask_write.get()
    return reference[1:] if reference is not None else None


@contextmanager
def restore_subtask_write_scope(reference):
    if reference is None:
        yield
        return
    from app.application.agent_orchestrator.run_sql_repository import (
        SQLAlchemyAgentRunRepository,
    )

    claim = _claim.get()
    repository = claim[0] if claim is not None else SQLAlchemyAgentRunRepository(auto_create=False)
    token = _subtask_write.set((repository, *reference))
    guard_token = write_transaction_guard.set(worker_write_guard)
    try:
        yield
    finally:
        write_transaction_guard.reset(guard_token)
        _subtask_write.reset(token)


@contextmanager
def worker_claim_scope(repository, execution, owner_id):
    token = _claim.set((repository, copy.deepcopy(execution), owner_id))
    guard_token = write_transaction_guard.set(worker_write_guard)
    try:
        yield
    finally:
        write_transaction_guard.reset(guard_token)
        _claim.reset(token)


def _lock_claim(db, execution, owner_id):
    lock_execution_claim(
        db,
        run_id=execution.run_id,
        owner_id=owner_id,
        execution_count=execution.execution_count,
    )


@contextmanager
def worker_claim_guard():
    """Hold the current server-owned queue generation through a receipt CAS."""
    claim = _claim.get()
    if claim is None:
        yield None
        return
    repository, execution, owner_id = claim
    with repository.transaction() as db:
        _lock_claim(db, execution, owner_id)
        yield (execution.run_id, owner_id, execution.execution_count)


def recheck_worker_claim():
    """Fence live ownership again after a server-side lock wait, without holding HOST."""
    with worker_claim_guard():
        pass


def owns_handoff_read(context, tool_id, action, params):
    """Bind a registered child read to the original worker's durable ancestors.

    Called while worker_claim_guard holds the existing queue fence. Neither a
    caller's parent_run_id nor a copied employee marker establishes ownership.
    """
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.task_context import task_context_of
    from app.application.employee_runtime.handoff_commit import _same_task_scope

    claim = _claim.get()
    if claim is None:
        return False
    repository, execution, _ = claim
    root = repository.get(execution.run_id)
    child = repository.get(str(context.get("run_id") or context.get("agent_run_id") or ""))
    if root is None or child is None or child.run_id == root.run_id:
        return False
    saved = child.metadata.get("runtime_context") or {}
    step = child.steps[0] if len(child.steps) == 1 else None
    if (
        step is None
        or step.status != "running"
        or context.get("agent_run_id", child.run_id) != child.run_id
        or (step.step_id, step.node_id, step.tool_id, step.action)
        != (context.get("step_id"), context.get("node_id"), tool_id, action)
        or step.params != {key: value for key, value in params.items() if key != "_runtime_context"}
        or context.get("idempotency_key") != task_execution_context(child, step)["idempotency_key"]
        or any(
            context.get(key) != saved.get(key)
            for key in (
                "tenant_id",
                "user_id",
                "task_id",
                "parent_task_id",
                "parent_run_id",
                "workspace_path",
                "workspace_id",
                "employee_id",
                "employee_tool_allowlist",
                "_actor_authorization",
                "_mod_authorization",
            )
        )
        or f"{tool_id}.{action}" not in (saved.get("employee_tool_allowlist") or [])
    ):
        return False
    original = root.metadata.get("runtime_context") or {}
    identity = {
        "task_id": task_context_of(root).get("task_id"),
        "tenant_id": str(original.get("tenant_id") or ""),
        "user_id": root.user_id,
    }
    bindings = {
        "workspace_path": task_context_of(root).get("workspace_path"),
        **{
            key: original.get(key)
            for key in ("_actor_authorization", "_mod_authorization", "workspace_id")
        },
    }
    if not all(identity.values()) or not bindings["workspace_path"]:
        return False
    visited = set()
    while child.run_id != root.run_id:
        runtime = child.metadata.get("runtime_context") or {}
        plan = child.metadata.get("plan") or {}
        fingerprint = (plan.get("metadata") or {}).get("handoff_request")
        if (
            child.run_id in visited
            or len(visited) >= 64
            or not _same_task_scope(child, identity, bindings)
            or runtime.get("parent_task_id") != identity["task_id"]
            or plan.get("plan_id") != f"handoff-{identity['task_id']}"
            or not isinstance(fingerprint, str)
            or len(fingerprint) != 64
            or any(char not in "0123456789abcdef" for char in fingerprint)
        ):
            return False
        visited.add(child.run_id)
        child = repository.get(str(runtime.get("parent_run_id") or ""))
        if child is None:
            return False
    return _same_task_scope(root, identity, bindings)


def capture_worker_claim():
    """Pass only the server-held fence across spawn, never caller runtime fields."""
    claim = _claim.get()
    if claim is None:
        return None
    _, execution, owner_id = claim
    return (execution.run_id, owner_id, execution.execution_count)


def worker_claim_owns_run(run_id):
    """Accept only the claimed run or its host-bound, original SQL descendant."""
    claim = _claim.get()
    if claim is None:
        return False
    repository, execution, _ = claim
    if run_id == execution.run_id:
        return True
    reference = _subtask_write.get()
    if reference is not None:
        return _contract_claim_owns_run(repository, execution, reference, run_id)
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    parent, child = repository.get(execution.run_id), repository.get(run_id)
    if parent is None or child is None:
        return False
    if (
        parent.intent != "xiaox.runtime"
        or parent.metadata.get("runtime_type") != "xiaox"
        or child.user_id != parent.user_id
        or tenant_id_of_run(child) != tenant_id_of_run(parent)
        or mod_id_of_run(child) != mod_id_of_run(parent)
        or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != parent.run_id
    ):
        return False
    calls = (parent.metadata.get("xiaox_runtime") or {}).get("calls") or {}
    return any(
        isinstance(call, dict) and call.get("child_run_id") == child.run_id
        for call in calls.values()
    )


def _contract_claim_owns_run(repository, execution, reference, run_id):
    """Keep the queue generation while checking the actual dispatched leaf and every edge."""
    from app.application.agent_orchestrator.run_audit_scope import (
        bound_child_run_ids,
        contracted_child_identity,
    )
    from app.application.agent_orchestrator.subtask_contracts import check_subtask_execution

    source, identity, digest, step_id, input_digest = reference
    if identity != run_id:
        return False
    with (
        source.transaction(read_only=True) as scope_db,
        repository.transaction(read_only=True) as db,
    ):
        if not _same_database(scope_db.get_bind(), db.get_bind()):
            return False
    leaf = repository.get(run_id)
    if leaf is None or (leaf.metadata.get("subtask_contract") or {}).get("digest") != digest:
        return False
    step = next((item for item in leaf.steps if item.step_id == step_id), None)
    if step is None or step.status != "running" or _step_input_digest(step) != input_digest:
        return False
    current = leaf
    visited = set()
    try:
        for _ in range(64):
            if current.run_id == execution.run_id:
                check_subtask_execution(
                    leaf, repository.get, action=f"{step.tool_id}.{step.action}"
                )
                return True
            if current.run_id in visited:
                return False
            visited.add(current.run_id)
            parent_id = (current.metadata.get("runtime_context") or {}).get("parent_run_id")
            parent = repository.get(str(parent_id or ""))
            if parent is None or current.run_id not in bound_child_run_ids(parent):
                return False
            contracted_child_identity(parent, current)
            current = parent
    except (TypeError, ValueError):
        return False
    return False


def capture_elt_worker_claim(step, context):
    """Capture the approved stored step from the host, never a client marker."""
    claim = _claim.get()
    if claim is None or (step.tool_id, step.action) != ("elt_import", "execute"):
        return None
    repository, execution, _ = claim
    run = repository.get(execution.run_id)
    from app.application.agent_orchestrator.elt_checkpoint_recovery import (
        ELT_CHECKPOINT_PROTOCOL,
        checkpoint_step,
    )
    from app.application.agent_orchestrator.task_background import task_execution_context

    dispatch = run.metadata.get("dispatch") if run else None
    if (
        not isinstance(dispatch, dict)
        or dispatch.get("elt_checkpoint_protocol") != ELT_CHECKPOINT_PROTOCOL
    ):
        return None
    approved = checkpoint_step(run)
    if (
        approved is None
        or (step.step_id, step.node_id, step.params)
        != (approved.step_id, approved.node_id, approved.params)
        or approved.step_id != context.get("step_id")
        or str(context.get("run_id") or "") != execution.run_id
        or str(context.get("tenant_id") or "") != str(execution.tenant_id or "")
        or context.get("idempotency_key")
        != task_execution_context(run, approved)["idempotency_key"]
    ):
        raise WorkerLeaseLost("ELT checkpoint scope does not match the current approved claim")
    recheck_worker_claim()
    return capture_worker_claim()


def owns_elt_step(context):
    claim = capture_worker_claim()
    return bool(
        _elt_step.get()
        and _elt_step.get() == context.get("step_id")
        and claim
        and claim[0] == context.get("run_id")
    )


@contextmanager
def restore_worker_claim(reference, *, elt_step_id=""):
    if reference is None:
        yield
        return
    from app.application.agent_orchestrator.run_sql_repository import (
        SQLAlchemyAgentRunRepository,
    )
    from app.application.agent_orchestrator.task_execution_models import (
        AgentTaskExecution,
    )

    run_id, owner_id, count = reference
    execution = AgentTaskExecution(run_id=run_id, task_id="", user_id="", execution_count=count)
    with worker_claim_scope(SQLAlchemyAgentRunRepository(), execution, owner_id):
        token = _elt_step.set(elt_step_id)
        try:
            if elt_step_id:
                recheck_worker_claim()
            yield
        finally:
            _elt_step.reset(token)


@contextmanager
def worker_write_guard(business_db):
    claim = _claim.get()
    subtask = _subtask_write.get()
    if claim is None and subtask is None:
        yield
        return
    repository = claim[0] if claim is not None else subtask[0]
    from app.application.agent_orchestrator.subtask_contract_sql import check_subtask_write

    def fence(db):
        if claim is not None:
            _, execution, owner_id = claim
            _lock_claim(db, execution, owner_id)
            check_subtask_write(db, repository, execution.run_id)
        if subtask is not None:
            from app.db.models.agent import AgentRunRecord
            from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

            _, run_id, digest, step_id, input_digest = subtask
            check_subtask_write(db, repository, run_id)
            record = db.get(AgentRunRecord, run_id, populate_existing=True)
            current = repository._record_to_run(record) if record is not None else None
            if (
                current is None
                or (current.metadata.get("subtask_contract") or {}).get("digest") != digest
            ):
                raise SubtaskContractError(
                    "subtask_binding_changed", "业务提交时原子任务合同已改变"
                )
            step = next((item for item in current.steps if item.step_id == step_id), None)
            if step is None or _step_input_digest(step) != input_digest:
                raise SubtaskContractError(
                    "subtask_input_changed", "业务提交时原子任务步骤或输入已改变"
                )
            from app.application.agent_orchestrator.tool_permission import actor_tool_denial

            denied = actor_tool_denial(
                step.tool_id, step.action, current.metadata.get("runtime_context"), step.params
            )
            if denied is not None:
                raise SubtaskContractError(
                    "subtask_authority_revoked", "业务提交前原账号或工具权限已失效"
                )

    state = business_db.info.get(_WRITE_TRANSACTION)
    if state is None:
        from sqlalchemy import event

        resources = ExitStack()
        registered = False
        try:
            ownership_db = resources.enter_context(repository.transaction())
            if _same_database(ownership_db.get_bind(), business_db.get_bind()):
                # Do not create a second SQLite writer, including after spawn.
                resources.close()
                ownership_db = business_db
            state = {
                "transaction": business_db.get_transaction() or business_db.begin(),
                "authority_db": ownership_db,
                "resources": resources,
                "checks": {},
            }
            if not business_db.info.get(_WRITE_HOOKS):
                event.listen(business_db, "before_commit", _before_business_commit)
                event.listen(business_db, "after_transaction_end", _after_business_transaction)
                business_db.info[_WRITE_HOOKS] = True
            business_db.info[_WRITE_TRANSACTION] = state
            registered = True
        finally:
            if not registered:
                resources.close()
    with repository.transaction(read_only=True) as source_db:
        if not _same_database(source_db.get_bind(), state["authority_db"].get_bind()):
            raise WorkerLeaseLost("business transaction changed its original task store")
    if subtask is not None and subtask[0] is not repository:
        with subtask[0].transaction(read_only=True) as scope_db:
            if not _same_database(scope_db.get_bind(), state["authority_db"].get_bind()):
                raise WorkerLeaseLost("subtask contract and worker claim use different stores")
    identity = (
        (claim[1].run_id, claim[2], claim[1].execution_count) if claim else None,
        subtask[1:] if subtask else None,
    )
    state["checks"][identity] = fence
    fence(state["authority_db"])
    # get_db may commit only after this lexical context exits. Keep the original
    # ownership session and final checks until that exact SQL transaction ends.
    yield


def _before_business_commit(session):
    state = session.info.get(_WRITE_TRANSACTION)
    if state is not None:
        for check in tuple(state["checks"].values()):
            check(state["authority_db"])


def _after_business_transaction(session, transaction):
    state = session.info.get(_WRITE_TRANSACTION)
    if state is not None and state["transaction"] is transaction:
        session.info.pop(_WRITE_TRANSACTION)
        state["resources"].close()


def _same_database(left, right):
    """A restored SQLite factory can use a new Engine for the same physical file."""
    import os

    left, right = getattr(left, "engine", left), getattr(right, "engine", right)
    if left is right:
        return True
    if left.dialect.name != "sqlite" or right.dialect.name != "sqlite":
        return False
    paths = [left.url.database, right.url.database]
    if any(not path or path == ":memory:" for path in paths):
        return False
    try:
        return os.path.samefile(*paths)
    except OSError:
        return False


def _step_input_digest(step):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    return canonical_digest({"tool_id": step.tool_id, "action": step.action, "params": step.params})
