"""Registered business tools, SQL AgentRuns and real approvals for employee handoffs."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook
from sqlalchemy import create_engine

from app.application.agent_orchestrator.approval_grant import issue_approval_grant
from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
from app.application.agent_orchestrator.artifact_files import verified_spreadsheet_path
from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.result_verification import summarize_verification
from app.application.agent_orchestrator.run_audit_scope import project_child_results
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.db.models.customer import Customer
from app.db.models.permission import Permission, Role
from app.db.models.purchase_unit import PurchaseUnit
from app.db.models.sales import SalesOrder, SalesOrderItem

EMPLOYEES = [f"employee-{name}" for name in "abcd"]
CUSTOMER = "四人员工链客户甲"
_ACTOR = ContextVar("business_chain_test_actor", default=None)


def business_plan() -> dict:
    filters = {
        "customer_id": "{{customer.data[0].id}}",
        "start_date": "2026-11-01",
        "end_date": "2026-11-30",
    }
    return {
        "employees": EMPLOYEES,
        "permissions": [
            "customers.query",
            "sales.query",
            "reports.export",
            "reports.sales_summary",
        ],
        "steps": [
            {
                "step_id": "customer",
                "tool": "customers",
                "action": "query",
                "params": {"keyword": CUSTOMER},
            },
            {"step_id": "orders", "tool": "sales", "action": "query", "params": dict(filters)},
            {
                "step_id": "export",
                "tool": "reports",
                "action": "export",
                "params": {
                    **filters,
                    "group_by": "customer",
                    "report_type": "sales",
                    "filename": "四人员工销售报表",
                },
            },
            {
                "step_id": "summary",
                "tool": "reports",
                "action": "sales_summary",
                "params": {**filters, "group_by": "customer"},
            },
        ],
    }


@contextmanager
def business_workspace(workspace: Path):
    children_before = {child.pid for child in multiprocessing.active_children()}
    workspace.mkdir(parents=True)
    engine = create_engine(f"sqlite:///{workspace / 'business.sqlite'}")
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope
    from tests.fixtures.employee_test_identity import seed_employee_identity

    factory = seed_employee_identity(engine, session_id="chain-session", username="chain-actor")

    @contextmanager
    def sessions():
        with factory() as db:
            yield db
            db.commit()

    with factory() as db:
        role = db.query(Role).filter_by(name="admin").one()
        role.permissions.append(Permission(code="tool.reports.export", name="导出报表"))
        role.permissions.append(Permission(code="tool.sales.query", name="查询销售订单"))
        for identity, tenant, name in ((101, 11, CUSTOMER), (202, 22, "其他企业客户")):
            db.add(PurchaseUnit(id=identity, unit_name=name, tenant_id=tenant, is_active=True))
            db.add(Customer(id=identity, customer_name=name, tenant_id=tenant))
        for identity, tenant, customer, amount, month in (
            (1, 11, 101, 120, 11),
            (2, 11, 101, 80, 11),
            (3, 11, 101, 700, 10),
            (4, 22, 202, 999, 11),
        ):
            db.add(
                SalesOrder(
                    id=identity,
                    order_no=f"CHAIN-{identity}",
                    customer_id=customer,
                    customer_name=CUSTOMER if tenant == 11 else "其他企业客户",
                    state="confirmed",
                    status="confirmed",
                    total_amount=amount,
                    tenant_id=tenant,
                    created_at=datetime(2026, month, 6),
                )
            )
            db.add(
                SalesOrderItem(
                    id=identity,
                    order_id=identity,
                    product_name="业务链产品",
                    quantity=1,
                    unit_price=amount,
                    amount=amount,
                    tenant_id=tenant,
                )
            )
        db.commit()
    folder = workspace / "employees"
    folder.mkdir()
    for employee in EMPLOYEES:
        (folder / f"{employee}.json").write_text(
            json.dumps({"employee_id": employee, "tenant_id": "11", "available": True}),
            encoding="utf-8",
        )
    try:
        with ExitStack() as stack:
            stack.enter_context(patch("app.db.HostSessionLocal", factory))
            stack.enter_context(patch("app.db.session.SessionLocal", factory))
            stack.enter_context(
                patch("app.application.customer_app_service.get_customers_session", factory)
            )
            stack.enter_context(patch("app.application.sales_app_service.get_db", sessions))
            stack.enter_context(patch("app.domain.shared_services.report_service.get_db", sessions))
            stack.enter_context(
                patch.dict(
                    os.environ,
                    {
                        "XCAGI_DATA_DIR": str(workspace / "data"),
                        "DATABASE_URL": str(engine.url),
                        "XCAGI_PRODUCT_SKU": "enterprise",
                        "SECRET_KEY": "employee-chain-isolated-secret-32bytes",
                        "AUDIT_LOG_PATH": str(workspace / "audit.jsonl"),
                        "XCAGI_TOOL_IDEMPOTENCY_PATH": str(workspace / "idempotency.sqlite"),
                    },
                )
            )
            binding = bind_agent_actor_scope(session_id="chain-session", user_id="11")
            token = _ACTOR.set(
                {
                    "tenant_id": "11",
                    "user_id": "11",
                    "actor_id": "11",
                    "_actor_authorization": binding,
                }
            )
            try:
                yield factory
            finally:
                _ACTOR.reset(token)
    finally:
        # Preserve the observed product failure; reclaim only this fixture's
        # surviving workers so a failed cleanup cannot hang pytest shutdown.
        for child in multiprocessing.active_children():
            if child.pid not in children_before and child.is_alive():
                child.kill()
                child.join(timeout=5)
        engine.dispose()


def _plan(plan_id: str, step: dict, *, customer_id: int | None = None) -> PlanGraph:
    params = dict(step["params"])
    if customer_id is not None:
        # Cross-run inputs come from the already persisted customer read. A
        # child never receives an unresolved reference to another run's nodes.
        params["customer_id"] = customer_id
    return PlanGraph(
        plan_id=plan_id,
        intent="fixed employee business acceptance",
        nodes=[
            WorkflowNode(
                node_id=step["step_id"],
                tool_id=step["tool"],
                action=step["action"],
                params=params,
                idempotent=step["action"] != "export",
            )
        ],
        metadata={"approval_required_node_ids": [step["step_id"]]}
        if step["action"] == "export"
        else {},
    )


def _receipt(run) -> dict:
    """Project actual SQL records without serializing the actor's signed binding."""
    context = run.metadata["runtime_context"]
    step = run.steps[0]
    return {
        "run_id": run.run_id,
        "parent_run_id": context.get("parent_run_id", ""),
        "parent_task_id": context.get("parent_task_id", ""),
        "employee_id": context["employee_id"],
        "tenant_id": str(context["tenant_id"]),
        "status": run.status,
        "error": run.error,
        "node_id": step.node_id,
        "tool_id": step.tool_id,
        "action": step.action,
        "params": step.params,
        "output": step.output,
        "tool_calls": [call.to_dict() for call in run.tool_calls],
        "verified": summarize_verification(run)["accepted"],
        "durable": run.metadata["persistence"]["durable"],
        "approval_id": (run.metadata.get("approval_receipt") or {}).get("grant_id", ""),
    }


def run_customer_handoff(factory, context: dict, *, keyword: str, plan_id: str) -> dict:
    """Use the public canonical delegation API, with real customer reads on both sides."""
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    orchestrator = AgentOrchestrator(repository=runs)
    step = {
        "step_id": "customer",
        "tool": "customers",
        "action": "query",
        "params": {"keyword": keyword},
    }
    parent = orchestrator.start_run_from_plan(
        user_id="11",
        message=f"查询 {keyword} 并交接给员工乙",
        plan=_plan(plan_id, step),
        runtime_context={
            **{
                key: value
                for key, value in context.items()
                if key not in {"task_id", "idempotency_key"}
            },
            "employee_id": "employee-a",
            "employee_tool_allowlist": ["customers.query"],
        },
    )
    child = orchestrator.start_employee_handoff(
        parent,
        employee_id="employee-b",
        allowlist=["customers.query"],
        message=parent.message,
        plan=_plan(f"{plan_id}-employee-b", step),
    )
    persisted_parent, persisted_child = runs.get(parent.run_id), runs.get(child.run_id)
    receipts = [_receipt(persisted_parent), _receipt(persisted_child)]
    return {
        "task_id": parent.run_id,
        "receipts": receipts,
        "complete": all(
            row["status"] == "completed" and row["verified"] and row["durable"] for row in receipts
        )
        and persisted_child.message == persisted_parent.message
        and receipts[1]["parent_run_id"] == parent.run_id
        and receipts[1]["parent_task_id"] == parent.run_id
        and child.run_id in persisted_parent.metadata.get("child_results", {})
        and all(row["tenant_id"] == "11" and len(row["tool_calls"]) == 1 for row in receipts),
    }


def _artifacts(run) -> list[dict]:
    result = []
    for artifact in run.final_output.get("artifacts") or []:
        if (
            artifact.get("mime_type")
            != "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ):
            continue
        path = verified_spreadsheet_path(run.run_id, artifact)
        result.append(
            {
                "path": str(path),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "mtime_ns": path.stat().st_mtime_ns,
            }
        )
    return result


class SummaryUnavailableOnce(AgentToolExecutor):
    """Importable by the real spawned worker; only the host injects a no-start fault."""

    unavailable = False

    def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
        if self.unavailable and (step.tool_id, step.action) == ("reports", "sales_summary"):
            self.unavailable = False
            # Known host refusal before the read starts; never manufacture
            # a safe retry receipt for an unknown business side effect.
            return {
                "success": False,
                "error_code": "tool_temporarily_unavailable",
                "execution_status": "not_started",
                "outcome": "not_started",
                "retryable": True,
            }
        return super().execute_with_deadline(
            step, runtime_context=runtime_context, deadline_monotonic=deadline_monotonic
        )


def run_business_chain(workspace: Path, *, fail_last_hop: bool = False) -> dict:
    with business_workspace(workspace) as factory:
        runs = SQLAlchemyAgentRunRepository(session_factory=factory)
        queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
        executor = SummaryUnavailableOnce()
        executor.unavailable = fail_last_hop
        orchestrator = AgentOrchestrator(repository=runs, tool_executor=executor)
        dispatcher = AgentTaskDispatcher(
            execution_repository=queue,
            run_repository=runs,
            orchestrator_factory=lambda repo: AgentOrchestrator(
                repository=repo, tool_executor=executor
            ),
        )

        def dispatch(run_id):
            claim = queue.claim("business-chain-worker", lease_seconds=120, run_id=run_id)
            assert claim is not None
            dispatcher._execute_claim(claim, "business-chain-worker")
            return runs.get(run_id)

        plan = business_plan()
        parent = orchestrator.start_run_from_plan(
            user_id="11",
            message="查询客户订单，生成销售 Excel，并汇总销售额",
            plan=_plan(f"{workspace.name}-customer", plan["steps"][0]),
            runtime_context={
                **_ACTOR.get(),
                "employee_id": EMPLOYEES[0],
                "employee_tool_allowlist": plan["permissions"],
            },
        )
        assert parent.status == "completed", _receipt(parent)
        customer_id = parent.steps[0].output["data"][0]["id"]
        run_ids = [parent.run_id]
        for employee, step in zip(EMPLOYEES[1:], plan["steps"][1:], strict=True):
            child = orchestrator.start_employee_handoff(
                runs.get(parent.run_id),
                employee_id=employee,
                allowlist=[f"{step['tool']}.{step['action']}"],
                message=parent.message,
                plan=_plan(f"{workspace.name}-{step['step_id']}", step, customer_id=customer_id),
            )
            if step["action"] == "export":
                assert child.status == "waiting_user", _receipt(child)
                assert not _artifacts(child)
                grant = issue_approval_grant(child, principal_id="11")["grant"]
                approve_and_enqueue(
                    runs,
                    queue,
                    run_id=child.run_id,
                    token=grant,
                    principal_id="11",
                    runtime_context={},
                )
                child = dispatch(child.run_id)
                assert orchestrator.attach_child_run(parent.run_id, child)
            run_ids.append(child.run_id)
        before = [_receipt(runs.get(run_id)) for run_id in run_ids]
        child_snapshots = runs.get(parent.run_id).metadata["child_results"]
        artifacts_before = _artifacts(runs.get(run_ids[2]))
        first = before[-1]
        if fail_last_hop:
            assert first["status"] in {"failed", "blocked"}, first
            queued = orchestrator.retry_run(run_ids[-1], requested_by="11", runtime_context={})
            assert queued.run_id == run_ids[-1]
            dispatch(queued.run_id)
            # The failed attempt is immutable evidence. Read the original
            # child afresh rather than rewriting its terminal parent snapshot.
            assert runs.get(parent.run_id).metadata["child_results"] == child_snapshots
        receipts = [_receipt(runs.get(run_id)) for run_id in run_ids]
        artifacts = _artifacts(runs.get(run_ids[2]))
        replay = orchestrator.retry_run(run_ids[-1], requested_by="11", runtime_context={})
        replayed = [_receipt(runs.get(run_id)) for run_id in run_ids]
        replay_artifacts = _artifacts(runs.get(run_ids[2]))
        summary = receipts[-1]["output"].get("summary", {})
        workbook_rows = []
        if len(artifacts) == 1:
            book = load_workbook(artifacts[0]["path"], read_only=True, data_only=True)
            try:
                workbook_rows = list(book.active.iter_rows(values_only=True))
            finally:
                book.close()
        complete = (
            all(
                row["status"] == "completed" and row["verified"] and row["durable"]
                for row in receipts
            )
            and [row["employee_id"] for row in receipts] == EMPLOYEES
            and len(set(run_ids)) == 4
            and all(
                row["parent_run_id"] == parent.run_id and row["parent_task_id"] == parent.run_id
                for row in receipts[1:]
            )
            and all(row["tenant_id"] == "11" for row in receipts)
            and set(runs.get(parent.run_id).metadata["child_results"]) == set(run_ids[1:])
            and all(
                child["status"] == "completed"
                for child in project_child_results(runs.get(parent.run_id), runs.get).values()
            )
            and {row["id"] for row in receipts[1]["output"].get("data", [])} == {1, 2}
            and summary.get("total_amount") == 200
            and workbook_rows == [("customer_name", "order_count", "amount"), (CUSTOMER, 2, 200)]
            and bool(receipts[2]["approval_id"])
        )
        recovered = (
            fail_last_hop
            and first["status"] in {"failed", "blocked"}
            and first["output"].get("execution_status") == "not_started"
            and all(row["status"] == "completed" for row in before[:3])
            and before[:3] == receipts[:3] == replayed[:3]
            and len(receipts[-1]["tool_calls"]) == len(first["tool_calls"]) + 1
            and artifacts_before == artifacts == replay_artifacts
            and receipts == replayed
            and replay.status == "completed"
            and len(receipts[2]["tool_calls"]) == 1
        )
        return {
            "task_id": parent.run_id,
            "complete": complete,
            "recovered": recovered,
            "first_result": first,
            "result": receipts[-1],
            "receipts": receipts,
            "tool_calls": [call for row in receipts for call in row["tool_calls"]],
            "summary": summary,
            "workbook_rows": workbook_rows,
            "artifacts": artifacts,
            "completed_before": [row["node_id"] for row in before if row["status"] == "completed"],
            "error": receipts[-1]["error"],
        }
