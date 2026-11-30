"""The paired desktop is one worker of the original approved SQL tool call."""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.application.desktop_relay import e2ee
from app.application.desktop_relay.execution import ExecutionPorts, RelayTaskExecutor
from app.application.desktop_relay.polling import PollingPorts, RelayTaskDelivery
from app.application.group_chat.employee_transport import EmployeeTransport
from app.application.super_employee.relay import ORIGIN_KEY, CanonicalRelayRequired, result_binding
from app.domain.shared_services import mobile_relay_service
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_super_employee_canonical import approve
from tests.test_application.test_super_employee_canonical import core as core


@pytest.fixture
def relay(core, monkeypatch):
    @contextmanager
    def database():
        with core.actor.factory.begin() as db:
            yield db

    monkeypatch.setattr(mobile_relay_service, "get_db", database)
    service = mobile_relay_service.MobileRelayService()
    monkeypatch.setattr(service, "_notify_task_creator", lambda task: None)
    monkeypatch.setattr(EmployeeTransport, "mobile_relay_service", staticmethod(lambda: service))
    monkeypatch.setattr(
        core.service, "_invoke_native", lambda **kw: pytest.fail("server CLI bypass")
    )
    core.context.update(
        mode="task",
        source="mobile_ai_group",
        force_cli_direct=False,
        group_id="group-original",
        work_order_id="work-original",
        request_id="relay-" + uuid.uuid4().hex,
    )
    return SimpleNamespace(service=service, database=database, core=core)


def paired(relay, *, encrypted=False):
    private = e2ee.generate_private_key_b64() if encrypted else ""
    registration = relay.service.register_desktop(
        label="owned desktop",
        device_id="owned-device",
        public_key=e2ee.public_key_b64(private) if private else "",
    )
    assert relay.service.bind_mobile_by_account(
        user_id=relay.core.actor.user_id,
        username="operator",
        pairing_code=registration["pairing_code"],
    )
    return registration, private


@contextmanager
def mobile_client(relay):
    from app.fastapi_routes.mobile_extensions.routes_relay import RelayRoutes, RelayRoutesPorts

    user = SimpleNamespace(id=relay.core.actor.user_id)
    component = RelayRoutes(
        RelayRoutesPorts(
            pairing_rate_allowed=lambda *args: True,
            mobile_relay_service=lambda: relay.service,
            mobile_user_identity=lambda value: (value.id, "operator"),
            mobile_user_public_dict=lambda value: {},
            relay_mobile_auth_payload=lambda *args, **kwargs: {},
        ),
        lambda: user,
    )
    app = FastAPI()
    app.include_router(component.router)
    with TestClient(app, headers=relay.core.actor.headers) as client:
        yield client


def approve_queued(core, response):
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    queue = SQLAlchemyTaskExecutionRepository(session_factory=core.actor.factory)
    queued = approve_and_enqueue(
        core.repo,
        queue,
        run_id=response["run_id"],
        token=response["approval"]["grant"],
        principal_id=str(core.actor.user_id),
        runtime_context={},
    )
    claim = queue.claim("fixture-original-worker", run_id=queued.run_id, lease_seconds=60)
    AgentTaskDispatcher(run_repository=core.repo, execution_repository=queue)._execute_claim(
        claim, "fixture-original-worker"
    )
    return core.repo.get(queued.run_id)


def settle_with_original_dispatcher(core, run):
    from app.application.agent_orchestrator.task_dispatcher import AgentTaskDispatcher
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )

    queue = SQLAlchemyTaskExecutionRepository(session_factory=core.actor.factory)
    dispatcher = AgentTaskDispatcher(run_repository=core.repo, execution_repository=queue)
    # The default dispatcher's normal poll invokes this same background observer.
    # No HTTP observer, test-selected verifier, new planner, or tool replay is used.
    try:
        dispatcher._recover_outcomes()
        observer = dispatcher._outcome_workers["verification"].thread
        assert observer is not None
        deadline = time.monotonic() + 10
        observer.join(timeout=max(0.0, deadline - time.monotonic()))
        assert not observer.is_alive()
        # The bounded scanner submits the original run's independent SQL readback.
        with dispatcher._active_lock:
            readback = dispatcher._recovery_reads.get(("verification", run.run_id))
        if readback is not None:
            readback.join(timeout=max(0.0, deadline - time.monotonic()))
            assert not readback.is_alive()
        queued = core.repo.get(run.run_id)
        assert queued.status == "queued", json.dumps(
            {
                "verification": queued.metadata.get("verification"),
                "recovery": queued.metadata.get("verification_recovery"),
                "queue": queue.get(run.run_id).to_dict(),
            },
            ensure_ascii=False,
        )
        assert queued.metadata["verification"]["accepted"] is True
        assert queued.tool_calls[0].output == run.tool_calls[0].output
        claim = queue.claim("original-verification-finalizer", run_id=run.run_id, lease_seconds=60)
        assert claim is not None
        dispatcher._execute_claim(claim, "original-verification-finalizer")
        finished = core.repo.get(run.run_id)
        assert finished.status == "completed", finished.error
        assert queue.get(run.run_id).state == "succeeded"
        return finished
    finally:
        dispatcher.stop(timeout=2)


def dispatch(relay):
    core = relay.core
    response = core.service.invoke(
        user_id=core.actor.user_id, message="approved task", context=core.context
    )
    run = approve_queued(core, response)
    assert run.status == "blocked", (run.error, run.steps[0].output)
    receipt = run.steps[0].output["external_receipt"]["dispatch"]
    assert receipt["status"] == "queued" and receipt["accepted"] is True
    task = relay.service.get_task(user_id=core.actor.user_id, task_id=receipt["task_id"])
    assert task is not None
    return run, task


def test_direct_queue_and_http_cannot_create_an_external_agent_without_core_approval(relay):
    registration, _ = paired(relay)
    with pytest.raises(CanonicalRelayRequired):
        relay.service.create_task(
            user_id=relay.core.actor.user_id,
            relay_id=registration["relay_id"],
            kind="codex.invoke",
            payload={"message": "bypass"},
        )
    from app.fastapi_routes.mobile_extensions.routes_relay import RelayRoutes, RelayRoutesPorts

    user = SimpleNamespace(id=relay.core.actor.user_id)
    component = RelayRoutes(
        RelayRoutesPorts(
            pairing_rate_allowed=lambda *args: True,
            mobile_relay_service=lambda: relay.service,
            mobile_user_identity=lambda value: (value.id, "operator"),
            mobile_user_public_dict=lambda value: {},
            relay_mobile_auth_payload=lambda *args, **kwargs: {},
        ),
        lambda: user,
    )
    app = FastAPI()
    app.include_router(component.router)
    with TestClient(app) as client:
        response = client.post(
            "/relay/tasks",
            json={
                "relay_id": registration["relay_id"],
                "kind": "codex.invoke",
                "payload": {"message": "bypass"},
            },
        )
    assert response.status_code == 403
    assert response.json()["data"]["error_code"] == "canonical_runtime_required"
    assert (
        relay.service.poll_desktop(
            relay_id=registration["relay_id"], desktop_token=registration["desktop_token"]
        )["tasks"]
        == []
    )


@pytest.mark.parametrize("mutation", ["payload", "call", "owner", "actor_revoked"])
def test_relay_claim_rejects_original_payload_identity_or_authority_changes(relay, mutation):
    registration, _ = paired(relay)
    _, task = dispatch(relay)
    with relay.database() as db:
        if mutation == "actor_revoked":
            from app.db.models.user import Session

            db.get(Session, relay.core.actor.session_row_id).market_is_admin = False
        elif mutation == "owner":
            db.execute(
                text(
                    "UPDATE mobile_relay_tasks SET created_by_user_id = :owner WHERE task_id = :task"
                ),
                {"owner": relay.core.actor.user_id + 1, "task": task["task_id"]},
            )
        else:
            payload = copy.deepcopy(task["payload"])
            if mutation == "payload":
                payload["message"] = "different operation"
            else:
                payload[ORIGIN_KEY]["call_id"] = "another-call"
            db.execute(
                text("UPDATE mobile_relay_tasks SET payload_json = :payload WHERE task_id = :task"),
                {"payload": json.dumps(payload), "task": task["task_id"]},
            )
    result = relay.service.poll_desktop(
        relay_id=registration["relay_id"], desktop_token=registration["desktop_token"]
    )
    assert result["tasks"] == []


@pytest.mark.parametrize("encrypted,decryptable", [(False, True), (True, True), (True, False)])
def test_authenticated_desktop_executes_original_call_once_without_a_second_run(
    relay, encrypted, decryptable
):
    registration, private = paired(relay, encrypted=encrypted)
    run, task = dispatch(relay)
    native_calls, execution_tasks = [], []

    class NativeService:
        def invoke(self, **kwargs):
            pytest.fail("desktop attempted a second public AgentRun")

        def _invoke_native(self, **kwargs):
            native_calls.append(kwargs)
            return {
                "dispatch": {"status": "completed", "accepted": True},
                "assistant_message": {"body": "original desktop result"},
            }

    executor = RelayTaskExecutor(
        ExecutionPorts(
            ensure_services=lambda: None,
            claude_factory=lambda: NativeService,
            codex_factory=lambda: NativeService,
            cursor_factory=lambda: NativeService,
            trae_factory=lambda: NativeService,
            git_op=lambda *args: pytest.fail("unexpected git dispatch"),
            git_message=lambda *args: None,
            classify_result=lambda *args, **kw: (True, "completed", ""),
            terminal_message=lambda *args, **kw: None,
            tool_calls=lambda *args: [],
            environment=lambda: {},
            monotonic=time.monotonic,
            sleep=lambda _: None,
        ),
        logging.getLogger(__name__),
    )

    def execute(task):
        execution_tasks.append(task)
        return executor.execute(task)

    config = {
        "relay_id": registration["relay_id"],
        "desktop_token": registration["desktop_token"],
        "relay_base_url": "https://relay.example.test",
        "e2ee_private_key": private if decryptable else e2ee.generate_private_key_b64(),
    }
    inflight, state_lock, inflight_lock, stopped = (
        set(),
        threading.Lock(),
        threading.Lock(),
        threading.Event(),
    )

    def http(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/poll"):
            result = relay.service.poll_desktop(**body)
        else:
            result = relay.service.complete_desktop_task(
                task_id=request.url.path.split("/")[-2], **body
            )
        return httpx.Response(200 if result is not None else 404, json={"data": result})

    class ImmediateWorker:
        def __init__(self, target):
            self.target = target

        def start(self):
            self.target()

    delivery = RelayTaskDelivery(
        PollingPorts(
            read_config=lambda: config,
            update_config=lambda binding, values: config.update(values) or config,
            base_url=lambda: config["relay_base_url"],
            api_url=lambda path, base: base + path,
            http_client=lambda timeout: httpx.Client(
                transport=httpx.MockTransport(http), trust_env=False
            ),
            timeout=lambda: 2,
            now=time.time,
            monotonic=time.monotonic,
            state_lock=lambda: state_lock,
            stop_signal=lambda: stopped,
            inflight=lambda: inflight,
            inflight_lock=lambda: inflight_lock,
            max_concurrent=lambda: 1,
            create_worker=lambda target, name: ImmediateWorker(target),
            complete_task=lambda: delivery.complete,
            execute_task=execute,
        ),
        logging.getLogger(__name__),
    )
    delivery.poll_once()
    if not decryptable:
        from app.application.agent_orchestrator.verification_recovery import reverify_run

        assert not native_calls
        failed = relay.service.get_task(user_id=relay.core.actor.user_id, task_id=task["task_id"])
        assert failed["status"] == "failed" and failed["result"]["e2ee_error"] is True
        assert failed["result"][ORIGIN_KEY] == result_binding(task)
        observed = reverify_run(
            relay.core.repo,
            run.run_id,
            runtime_context=relay.core.context,
            require_stopped_queue=True,
        )
        assert observed.metadata["verification"]["accepted"] is False
        assert observed.metadata["verification"]["status"] == "failed"
        assert observed.tool_calls[0].output == run.tool_calls[0].output
        return
    assert len(native_calls) == 1
    assert native_calls[0]["user_id"] == relay.core.actor.user_id
    context = native_calls[0]["context"]
    assert context["agent_call_id"] == run.tool_calls[0].call_id
    assert "_actor_authorization" not in context
    assert context["source"] == "mobile_relay" and context["mode"] == "code"
    assert executor.execute(execution_tasks[0])["error_code"] == "canonical_relay_claim_required"
    forged = {
        key: value
        for key, value in execution_tasks[0].items()
        if key != "_verified_relay_execution"
    }
    forged["payload"]["context"]["_verified_relay_execution"] = True
    assert executor.execute(forged)["error_code"] == "canonical_relay_claim_required"
    delivery.poll_once()
    assert len(native_calls) == 1
    stored = relay.service.get_task(user_id=relay.core.actor.user_id, task_id=task["task_id"])
    assert stored["status"] == "completed"
    assert stored["result"][ORIGIN_KEY] == result_binding(task)
    if encrypted:
        assert e2ee.is_envelope(stored["result"], require_epk=False)
        assert "original desktop result" not in json.dumps(stored["result"])
    assert len(relay.core.repo.list_recent()) == 1
    original = relay.core.repo.get(run.run_id)
    assert original.status == "blocked" and len(original.tool_calls) == 1
    replay = relay.core.service.invoke(
        user_id=relay.core.actor.user_id, message="approved task", context=relay.core.context
    )
    assert replay["execution_state"] == "queued" and replay["success"] is False
    finished = settle_with_original_dispatcher(relay.core, run)
    assert len(native_calls) == len(finished.tool_calls) == finished.steps[0].attempt_count == 1
    assert finished.tool_calls[0].output == run.tool_calls[0].output


def test_result_cannot_be_bound_to_another_core_call_or_unclaimed_task(relay):
    registration, _ = paired(relay)
    _, task = dispatch(relay)
    args = {
        "relay_id": registration["relay_id"],
        "desktop_token": registration["desktop_token"],
        "task_id": task["task_id"],
        "status": "completed",
    }
    result = {"ok": True, ORIGIN_KEY: result_binding(task)}
    assert relay.service.complete_desktop_task(**args, result=result) is None
    assert (
        relay.service.poll_desktop(
            relay_id=registration["relay_id"], desktop_token=registration["desktop_token"]
        )["task_count"]
        == 1
    )
    result[ORIGIN_KEY]["call_id"] = "another-call"
    assert relay.service.complete_desktop_task(**args, result=result) is None
    stored = relay.service.get_task(user_id=relay.core.actor.user_id, task_id=task["task_id"])
    assert stored["status"] == "running" and stored["result"] == {}


@pytest.mark.parametrize("tool", ["codex", "claude_code", "cursor_agent", "trae"])
def test_every_profile_uses_its_original_wire_kind_after_approval(
    relay, monkeypatch, tmp_path, tool
):
    from app.application.super_employee import canonical
    from app.application.super_employee.profiles import (
        CLAUDE_PROFILE,
        CODEX_PROFILE,
        CURSOR_PROFILE,
        TRAE_PROFILE,
    )
    from app.application.super_employee.relay import PROFILE_RELAY_KINDS
    from app.application.super_employee_service import SuperEmployeeService

    profile = next(
        p
        for p in (CODEX_PROFILE, CLAUDE_PROFILE, CURSOR_PROFILE, TRAE_PROFILE)
        if p.tool_name == tool
    )
    service = SuperEmployeeService(profile, storage_root=tmp_path / tool)
    relay.core.service = service
    monkeypatch.setattr(canonical, "external_service", lambda name: service)
    monkeypatch.setattr(
        service, "_invoke_native", lambda **kwargs: pytest.fail("native before relay")
    )
    registration, _ = paired(relay)
    run, task = dispatch(relay)
    assert task["kind"] == PROFILE_RELAY_KINDS[tool]
    claimed = relay.service.poll_desktop(
        relay_id=registration["relay_id"], desktop_token=registration["desktop_token"]
    )
    assert claimed["task_count"] == 1
    assert claimed["tasks"][0]["payload"][ORIGIN_KEY]["call_id"] == run.tool_calls[0].call_id


def test_mobile_original_ciphertext_waits_for_core_approval_then_recovers_same_relay_task(relay):
    registration, private = paired(relay, encrypted=True)
    original = {"message": "private mobile task plaintext canary", "context": {"mode": "code"}}
    envelope, ephemeral_private, _ = e2ee.seal_payload(original, e2ee.public_key_b64(private))
    body = {
        "relay_id": registration["relay_id"],
        "kind": "codex.invoke",
        "payload": envelope,
        "client_request_id": "encrypted-original-" + uuid.uuid4().hex,
    }
    with mobile_client(relay) as client:
        response = client.post("/relay/tasks", json=body)
        assert response.status_code == 200, response.text
        waiting = response.json()["data"]["task"]
        assert waiting["canonical"] is True and waiting["status"] == "waiting_approval"
        assert waiting["task_id"] == waiting["agent_run_id"]
        assert waiting["state_dimensions"] == run_state_dimensions(
            relay.core.repo.get(waiting["agent_run_id"])
        )
        assert waiting["state_dimensions"]["approval_status"] == "pending"
        assert (
            waiting["payload"] == envelope
            and waiting["client_request_id"] == body["client_request_id"]
        )
        assert (
            client.post("/relay/tasks", json=body).json()["data"]["task"]["task_id"]
            == waiting["task_id"]
        )
        changed = copy.deepcopy(body)
        changed["payload"]["ct"] = "different-ciphertext"
        assert client.post("/relay/tasks", json=changed).status_code == 409
        assert (
            client.post("/relay/tasks", json={**body, "kind": "claude.invoke"}).status_code == 409
        )
        with relay.database() as db:
            assert db.execute(text("SELECT COUNT(*) FROM mobile_relay_tasks")).scalar() == 0
        lookup = {"relay_id": body["relay_id"], "client_request_id": body["client_request_id"]}
        assert (
            client.get("/relay/tasks", params=lookup).json()["data"]["task"]["task_id"]
            == waiting["task_id"]
        )
        assert (
            client.get("/relay/tasks/" + waiting["task_id"]).json()["data"]["task"]["status"]
            == "waiting_approval"
        )
        run = approve_queued(
            relay.core, {"run_id": waiting["agent_run_id"], "approval": waiting["approval"]}
        )
        assert run.status == "blocked", run.error
        assert "private mobile task plaintext canary" not in json.dumps(run.to_dict())
        task = client.get("/relay/tasks/" + waiting["task_id"]).json()["data"]["task"]
        assert task["canonical"] is True and task["agent_run_id"] == waiting["agent_run_id"]
        assert task["task_id"] != waiting["task_id"] and task["status"] == "queued"
        assert task["state_dimensions"] == run_state_dimensions(run)
        assert {key: task["payload"][key] for key in envelope} == envelope
        assert (
            client.get("/relay/tasks", params=lookup).json()["data"]["task"]["task_id"]
            == task["task_id"]
        )
        assert (
            client.get("/relay/tasks/" + task["task_id"]).json()["data"]["task"]["agent_run_id"]
            == run.run_id
        )
        assert len(relay.core.repo.list_recent()) == 1
        claimed = relay.service.poll_desktop(
            relay_id=registration["relay_id"], desktop_token=registration["desktop_token"]
        )["tasks"]
        assert len(claimed) == 1
        plain, shared = e2ee.open_envelope(claimed[0]["payload"], private)
        assert plain == original
        ciphertext_result = e2ee.seal_result(
            {"ok": True, "answer": "private result"}, shared, ref=envelope["ref"]
        )
        ciphertext_result[ORIGIN_KEY] = result_binding(claimed[0])
        completion = client.post(
            "/relay/desktop/tasks/" + task["task_id"] + "/complete",
            json={
                "relay_id": registration["relay_id"],
                "desktop_token": registration["desktop_token"],
                "status": "completed",
                "result": ciphertext_result,
            },
        )
        assert completion.status_code == 200, completion.text
        completed = completion.json()["data"]["task"]
        assert (
            e2ee.open_result(completed["result"], ephemeral_private, e2ee.public_key_b64(private))[
                "answer"
            ]
            == "private result"
        )
        finished = settle_with_original_dispatcher(relay.core, run)
        assert len(finished.tool_calls) == finished.steps[0].attempt_count == 1
        assert finished.tool_calls[0].output == run.tool_calls[0].output
        assert (
            client.get("/relay/tasks/" + waiting["task_id"]).json()["data"]["task"]["status"]
            == "completed"
        )


@pytest.mark.parametrize("kind", ["", "   ", " codex.invoke ", "\tcodex.invoke\n"])
def test_mobile_kind_normalization_keeps_default_and_approval_without_dispatch(relay, kind):
    registration, private = paired(relay, encrypted=True)
    envelope, _, _ = e2ee.seal_payload({"message": "private task"}, e2ee.public_key_b64(private))
    with mobile_client(relay) as client:
        response = client.post(
            "/relay/tasks",
            json={
                "relay_id": registration["relay_id"],
                "kind": kind,
                "payload": envelope,
                "client_request_id": "kind-original",
            },
        )
        assert response.status_code == 200, response.text
        task = response.json()["data"]["task"]
        assert task["kind"] == (kind.strip() or "codex.invoke")
        assert task["status"] == "waiting_approval" and task["canonical"] is True
        assert (
            relay.service.poll_desktop(
                relay_id=registration["relay_id"], desktop_token=registration["desktop_token"]
            )["tasks"]
            == []
        )


@pytest.mark.parametrize(
    "phase,address",
    [
        ("waiting", "run"),
        ("queued", "run"),
        ("queued", "relay"),
        ("claimed", "run"),
        ("claimed", "relay"),
    ],
)
def test_mobile_cancel_controls_original_run_and_retains_claimed_unknown(relay, phase, address):
    from app.application.agent_orchestrator.approval_grant import ApprovalGrantError

    registration, private = paired(relay, encrypted=True)
    envelope, _, _ = e2ee.seal_payload({"message": "private task"}, e2ee.public_key_b64(private))
    with mobile_client(relay) as client:
        response = client.post(
            "/relay/tasks",
            json={
                "relay_id": registration["relay_id"],
                "kind": "codex.invoke",
                "payload": envelope,
                "client_request_id": "cancel-original",
            },
        )
        assert response.status_code == 200, response.text
        waiting = response.json()["data"]["task"]
        approval = {"run_id": waiting["agent_run_id"], "approval": waiting["approval"]}
        if phase != "waiting":
            approve_queued(relay.core, approval)
        task = client.get("/relay/tasks/" + waiting["task_id"]).json()["data"]["task"]
        if phase == "claimed":
            claimed = relay.service.poll_desktop(
                relay_id=registration["relay_id"], desktop_token=registration["desktop_token"]
            )
            assert claimed["task_count"] == 1
        endpoint = (
            "/relay/tasks/"
            + (waiting["task_id"] if address == "run" else task["task_id"])
            + "/cancel"
        )
        denied = client.post(endpoint, headers={"X-Session-ID": ""})
        assert denied.status_code == 403
        assert relay.core.repo.get(waiting["agent_run_id"]).status != "cancelled"
        cancelled = client.post(endpoint)
        assert cancelled.status_code == 200, cancelled.text
        receipt = cancelled.json()["data"]["task"]
        assert receipt["status"] == ("unknown" if phase == "claimed" else "cancelled")
        assert receipt["canonical"] is True and receipt["agent_run_id"] == waiting["agent_run_id"]
        run = relay.core.repo.get(waiting["agent_run_id"])
        assert run.status == "cancelled"
        assert len(run.tool_calls) == (0 if phase == "waiting" else 1)
        assert (
            relay.service.poll_desktop(
                relay_id=registration["relay_id"], desktop_token=registration["desktop_token"]
            )["tasks"]
            == []
        )
        with pytest.raises(ApprovalGrantError):
            approve_queued(relay.core, approval)
        assert len(relay.core.repo.list_recent()) == 1
