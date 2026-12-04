"""HTTP/approval/ELT/SQL/download contracts with real, isolated SQLite effects.

The workbook is synthetic and ELT's existing deterministic fixture is used. These
tests measure module contracts, not model quality or production acceptance.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from io import BytesIO

import pytest
from openpyxl import load_workbook

from app.application.agent_orchestrator.artifact_files import artifact_path
from app.application.agent_orchestrator.run_repository import set_agent_run_repository_for_tests
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import stop_agent_task_dispatcher
from app.application.agent_orchestrator.task_execution_repository import (
    set_task_execution_repository_for_tests,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.models.elt import EltRun, EltRunRow
from app.db.models.task_lifecycle import TaskLifecycleRecord
from app.infrastructure.tenant_scope import tenant_scope
from tests.test_application.test_core_execution_reliability import (
    _approval_id,
    _client,
    _models,
    _post_task,
    _product_models,
    _task_body,
)
from tests.test_application.test_core_execution_reliability import (
    _reset_agent_repositories as _reset_agent_repositories,
)


@pytest.fixture
def contract_client(tmp_path, monkeypatch):
    env = _client(tmp_path, monkeypatch)
    try:
        yield env
    finally:
        stop_agent_task_dispatcher(timeout=5)
        env["client"].close()
        env["engine"].dispose()


def _completed(env, task_id):
    created = _post_task(env, task_id, _models("BOUND")[:2])
    approved = env["client"].post(
        f"/api/approval/requests/{_approval_id(created)}/approve", json={"opinion": "同意"}
    )
    assert approved.status_code == 200 and approved.json()["success"] is True, approved.text
    run = env["runs"].get(created["data"]["run_id"])
    assert run.status == "completed" and len(run.artifacts) == 1
    return created, run


def _reopen(env):
    """Drop repository objects and pooled connections, retaining only the SQL file."""
    stop_agent_task_dispatcher(timeout=5)
    env["engine"].dispose()
    env["runs"] = SQLAlchemyAgentRunRepository(session_factory=env["factory"], auto_create=False)
    env["queue"] = SQLAlchemyTaskExecutionRepository(
        session_factory=env["factory"], auto_create=False
    )
    set_agent_run_repository_for_tests(env["runs"])
    set_task_execution_repository_for_tests(env["queue"])


@pytest.mark.parametrize("status", ["succeeded", "timed_out"])
def test_late_approval_rejection_preserves_a_canonical_terminal_run(contract_client, status):
    from app.application.agent_orchestrator.cross_module_chain import reject_cross_module_task
    from app.application.agent_orchestrator.run_models import AgentRun

    env = contract_client
    run = AgentRun(str(env["user_id"]), "原任务已结束", status=status)
    run.metadata["runtime_context"] = {"tenant_id": "1", "task_id": f"terminal-{status}"}
    env["runs"].save(run)
    before = env["runs"].get(run.run_id).to_dict()
    result = reject_cross_module_task(run.run_id, "迟到的审批拒绝")
    assert result.to_dict() == before
    assert env["runs"].get(run.run_id).to_dict() == before
    assert env["queue"].get(run.run_id) is None


def test_committed_import_binds_elt_rows_queue_http_and_download(contract_client, monkeypatch):
    from app.application.agent_orchestrator import cross_module_chain as chain
    from app.application.agent_orchestrator.business_write_guard import capture_worker_claim
    from app.db.models.agent import AgentRunRecord

    env = contract_client
    task_id = "contract-bound-import"
    import_products = chain.import_products
    writes = []

    def import_after_durable_start(db, rows):
        claim = capture_worker_claim()
        assert claim is not None
        assert db.get(AgentRunRecord, claim[0]).status == "running"
        writes.append(claim[0])
        return import_products(db, rows)

    monkeypatch.setattr(chain, "import_products", import_after_durable_start)
    created, original = _completed(env, task_id)
    checkpoint = original.metadata["runtime_context"]["cross_module_checkpoint"]
    _reopen(env)
    run = env["runs"].get(original.run_id)
    assert run.to_dict() == original.to_dict()
    starts = [event for event in run.events if event.event_type == "run.started"]
    assert len(starts) == 1 and starts[0].data["execution_count"] == 1
    execution = env["queue"].get(run.run_id)
    assert (execution.task_id, execution.user_id, execution.tenant_id) == (
        task_id,
        str(env["user_id"]),
        "1",
    )
    assert execution.state == "succeeded" and execution.execution_count == 1
    with env["factory"]() as db, tenant_scope(1):
        preview = db.get(EltRun, _task_body(env, task_id)["params"]["run_id"])
        elt_receipt = json.loads(preview.receipt_json)
        assert preview.status == "completed" and preview.executed_rows == 2
        assert elt_receipt["cross_module_run_id"] == run.run_id
        assert elt_receipt["rows_written"] is True and elt_receipt["executed_rows"] == 2
        rows = db.query(EltRunRow).filter_by(run_id=preview.id).order_by(EltRunRow.id).all()
        assert len(rows) == 2 and all(row.execution_status == "success" for row in rows)
        products = db.query(env["product_model"]).order_by(env["product_model"].id).all()
        assert {int(row.match_ref) for row in rows} == {row.id for row in products}
        ledger = db.get(TaskLifecycleRecord, ("cross_module_import", "1", run.run_id))
        delivery = json.loads(ledger.body_json)["delivery"]
        assert delivery["binding"] == {
            "tenant_id": "1",
            "user_id": str(env["user_id"]),
            "task_id": task_id,
            "run_id": run.run_id,
        }
        assert delivery["fingerprint"] == checkpoint["approval_fingerprint"]
        assert {int(item["match_ref"]) for item in delivery["written"]} == {
            row.id for row in products
        }
    replay = env["client"].post("/api/agent/tasks", json=_task_body(env, task_id))
    assert replay.status_code == 200 and replay.json()["idempotent_replay"] is True
    body = replay.json()
    assert body["request_digest"] == checkpoint["approval_fingerprint"]
    assert body["business_result_ref"]["run_id"] == run.run_id
    assert body["data"]["stored_count"] == 2
    artifact = run.artifacts[0]
    downloaded = env["client"].get(artifact.uri)
    assert downloaded.status_code == 200
    digest = hashlib.sha256(downloaded.content).hexdigest()
    assert digest == artifact.metadata["sha256"] == checkpoint["result_sha256"]
    assert downloaded.headers["X-Artifact-SHA256"] == digest
    assert int(downloaded.headers["X-Artifact-Size"]) == len(downloaded.content)
    assert downloaded.headers["Cache-Control"] == "private, no-store"
    workbook = load_workbook(BytesIO(downloaded.content), data_only=True)
    try:
        downloaded_models = [
            row[1] for row in workbook.worksheets[0].iter_rows(min_row=2, values_only=True)
        ]
    finally:
        workbook.close()
    assert downloaded_models == _product_models(env) == ["BOUND-1", "BOUND-2"]
    assert env["queue"].get(run.run_id).to_dict() == execution.to_dict()
    with env["factory"]() as db:
        assert db.query(env["approval_model"]).count() == 1
        assert db.get(env["approval_model"], _approval_id(created)).status == "approved"
    assert writes == [original.run_id]


@pytest.mark.parametrize("fault", ["deleted", "corrupted"])
def test_download_fault_does_not_reexecute_committed_import(contract_client, fault):
    env = contract_client
    task_id = "contract-file-fault"
    _created, run = _completed(env, task_id)
    artifact = run.artifacts[0]
    assert env["client"].get(artifact.uri).status_code == 200
    baseline = env["client"].post("/api/agent/tasks", json=_task_body(env, task_id)).json()
    execution = env["queue"].get(run.run_id).to_dict()
    path = artifact_path(run.run_id, artifact.artifact_id)
    if fault == "deleted":
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b"contract-corruption")
    _reopen(env)
    unavailable = env["client"].get(artifact.uri)
    assert unavailable.status_code == 410 and unavailable.json()["success"] is False
    assert "X-Artifact-SHA256" not in unavailable.headers
    # Read failure is a delivery failure; it does not erase or replay the effect.
    replay = env["client"].post("/api/agent/tasks", json=_task_body(env, task_id))
    assert replay.status_code == 200 and replay.json() == baseline
    assert env["runs"].get(run.run_id).to_dict() == run.to_dict()
    assert env["queue"].get(run.run_id).to_dict() == execution
    assert _product_models(env) == ["BOUND-1", "BOUND-2"]


@pytest.mark.parametrize("tenant", [1, 2], ids=["other-account", "other-tenant"])
def test_import_receipt_and_download_keep_original_scope(contract_client, tenant):
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.utils.time import utc_now_naive

    env = contract_client
    _created, run = _completed(env, "contract-scope")
    artifact = run.artifacts[0]
    execution = env["queue"].get(run.run_id).to_dict()
    sid = f"contract-foreign-{tenant}"
    with env["factory"].begin() as db, tenant_scope(tenant):
        user = User(
            username=sid,
            password="not-a-secret",
            display_name=sid,
            role="admin",
            is_active=True,
            tenant_id=tenant,
            tier="enterprise",
        )
        db.add(user)
        db.flush()
        db.add(
            UserSession(
                session_id=sid,
                user_id=user.id,
                tenant_id=tenant,
                account_kind="enterprise",
                expires_at=utc_now_naive() + timedelta(days=1),
            )
        )
    env["client"].cookies.set("session_id", sid)
    for endpoint in (f"/api/agent/runs/{run.run_id}", artifact.uri):
        denied = env["client"].get(endpoint)
        assert denied.status_code == 403 and denied.json()["success"] is False
        assert artifact.metadata["sha256"] not in denied.text
        assert "BOUND-1" not in denied.text
    assert env["runs"].get(run.run_id).to_dict() == run.to_dict()
    assert env["queue"].get(run.run_id).to_dict() == execution
    assert _product_models(env) == ["BOUND-1", "BOUND-2"]
    env["client"].cookies.set("session_id", "sid-reliability")
    assert env["client"].get(artifact.uri).status_code == 200


def test_approval_handoff_rechecks_permission_before_first_elt_write(contract_client, monkeypatch):
    from app.application.agent_orchestrator import cross_module_execution as execution
    from app.db.models.permission import Role

    env = contract_client
    task_id = "contract-revoked-at-dispatch"
    created = _post_task(env, task_id, _models("REVOKED")[:2])
    run_id = created["data"]["run_id"]
    injected = []

    def revoke_at_first_effect(point):
        if point != "crash_before_import":
            return
        current = env["queue"].get(run_id)
        assert current.state == "running" and current.execution_count == 1
        assert env["runs"].get(run_id).status == "running"
        assert _product_models(env) == []
        with env["factory"].begin() as db:
            role = db.query(Role).filter_by(name="admin").one()
            role.permissions = [
                permission for permission in role.permissions if permission.code != "product.edit"
            ]
        injected.append(run_id)

    monkeypatch.setattr(execution, "raise_if_tx_fault", revoke_at_first_effect)
    approved = env["client"].post(
        f"/api/approval/requests/{_approval_id(created)}/approve", json={"opinion": "同意"}
    )
    assert approved.status_code == 409 and approved.json()["success"] is False, approved.text
    assert injected == [run_id]
    assert _product_models(env) == []
    current = env["queue"].get(run_id)
    assert current.state == "failed" and current.last_error_code == "invalid_approved_input"
    assert current.execution_count == 1
    assert env["queue"].claim("late-worker", lease_seconds=30, run_id=run_id) is None
    public = env["client"].get(f"/api/agent/tasks/{task_id}")
    assert public.status_code == 200 and public.json()["data"]["status"] == "failed"
    with env["factory"]() as db:
        preview = db.get(EltRun, _task_body(env, task_id)["params"]["run_id"])
        assert preview.status == "preview_ready" and preview.executed_rows == 0
        assert not json.loads(preview.receipt_json).get("rows_written")
        assert db.get(TaskLifecycleRecord, ("cross_module_import", "1", run_id)) is None


@pytest.mark.parametrize("fault", ["run_changed", "lease_replaced"])
def test_cross_module_requires_original_claim_and_running_cas_before_first_effect(
    contract_client, monkeypatch, fault
):
    from app.application.agent_orchestrator.worker_repository import (
        ClaimedRunRepository,
        WorkerLeaseLost,
    )
    from app.db.models.agent import AgentTaskExecutionRecord

    env = contract_client
    created = _post_task(env, "contract-start-fence", _models("FENCED")[:2])
    run_id = created["data"]["run_id"]
    save = ClaimedRunRepository.save_if_unchanged
    injected = []

    def change_before_start(repository, candidate, previous):
        if (
            candidate.run_id == run_id
            and previous.status == "queued"
            and candidate.status == "running"
        ):
            assert _product_models(env) == []
            if fault == "run_changed":
                concurrent = env["runs"].get(run_id)
                concurrent.add_event("test.concurrent_observation", "same original run changed")
                env["runs"].save(concurrent)
            else:
                with env["factory"].begin() as db:
                    db.query(AgentTaskExecutionRecord).filter_by(run_id=run_id).update(
                        {"lease_expires_at": "2000-01-01T00:00:00+00:00"}
                    )
                replacement = env["queue"].claim(
                    "replacement-worker", lease_seconds=60, run_id=run_id
                )
                assert replacement is not None and replacement.execution_count == 2
            injected.append(run_id)
        return save(repository, candidate, previous)

    monkeypatch.setattr(ClaimedRunRepository, "save_if_unchanged", change_before_start)
    with pytest.raises(WorkerLeaseLost):
        env["client"].post(
            f"/api/approval/requests/{_approval_id(created)}/approve", json={"opinion": "同意"}
        )
    assert injected == [run_id] and _product_models(env) == []
    original = env["runs"].get(run_id)
    assert original.status == "queued"
    assert not any(event.event_type == "run.started" for event in original.events)
    with env["factory"]() as db:
        preview = db.get(EltRun, _task_body(env, "contract-start-fence")["params"]["run_id"])
        assert preview.status == "preview_ready" and preview.executed_rows == 0
        assert db.get(TaskLifecycleRecord, ("cross_module_import", "1", run_id)) is None
