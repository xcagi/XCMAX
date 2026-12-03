"""Natural-language HTTP tasks share the durable fixed-executor entry."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageColor

from app.application.agent_orchestrator import AgentOrchestrator, set_agent_run_repository_for_tests
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_dispatcher import (
    AgentTaskDispatcher,
    set_agent_task_dispatcher_for_tests,
    stop_agent_task_dispatcher,
)
from app.application.agent_orchestrator.task_execution_repository import (
    set_task_execution_repository_for_tests,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_runtime import gateway, goal_admission
from app.application.agent_runtime.chat import runtime_chat_payload
from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal
from app.domain.task_lifecycle.goal_review_models import goal_source_catalogue
from app.fastapi_routes.domains.agent.agent_routes import router
from app.infrastructure.xiaox import model_gateway, qualification
from app.infrastructure.xiaox.policy import (
    CODEX_VERSION,
    QUALIFICATION_CHECKS,
    ModelRoute,
    RuntimePolicyError,
    RuntimeSettings,
    qualification_host_identity,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import response as goal_review_response
from tests.fixtures.xiaox_qualification import synthetic_qualification


def use_model_transport(app, handler):
    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), **kwargs
    )


def inventory_route():
    return ModelRoute(
        base_url="http://127.0.0.1:9876/v1",
        model="fixture-model",
        provider_id="fixture",
        upstream_vendor="fixture",
        context_window=32000,
        max_output_tokens=4000,
    )


def settle_original_goal(store, grant, requirements):
    run_id = grant.binding.run_id
    run = store.get(run_id).run
    digest = validate_runtime_goal(run)
    assert digest == run.metadata["runtime_goal_digest"]
    catalogue = goal_source_catalogue(run.metadata["runtime_goal_contract"])
    obligations = [
        {
            "source_id": row.get("source_id", "request"),
            "source": row["source"],
            "kind": row["kind"],
            "acceptance": row.get("acceptance", row["source"]),
        }
        for row in requirements
    ]
    assert obligations
    for row in obligations:
        original = catalogue[row["source_id"]]
        assert row["source"] in original["text"] and row["kind"] in original["allowed_kinds"]
    if not hasattr(goal_admission, "prepare_goal_inventory"):
        return  # Earlier hosts bind the original request directly.
    if run.metadata["runtime_goal_contract"].get("obligations"):
        inventory = goal_admission.require_goal_inventory(run)
        assert [{k: row[k] for k in obligations[0]} for row in inventory["goals"]] == obligations
        return

    def prepare(parent, metadata):
        if not any(event.event_type == "runtime.goal.bound" for event in parent.events):
            parent.add_event("runtime.goal.bound", data={"goal_digest": digest})
        goal_admission.prepare_goal_inventory(parent, metadata)

    route = inventory_route()
    app = FastAPI()
    app.include_router(model_gateway.router)
    app.state.xiaox_binding_store = store
    app.state.xiaox_model_route = route
    app.state.xiaox_run_id = run_id

    def provider(request):
        prompt = json.loads(json.loads(request.content)["input"][1]["content"])
        if prompt["task"] == "extract_original_goal_obligations":
            result = {"obligations": obligations, "unresolved": []}
        else:
            assert prompt["task"] == "review_original_goal_obligations"
            candidates = prompt["candidate_obligations"]
            assert [{k: item[k] for k in obligations[0]} for item in candidates] == obligations
            result = {
                "obligations": [
                    {"goal_id": row["goal_id"], "verdict": "supported", "reason": row["source"]}
                    for row in candidates
                ],
                "unresolved": [],
                "omissions": [],
            }
        return httpx.Response(
            200, json={**goal_review_response(result), "id": "resp_" + prompt["task"]}
        )

    use_model_transport(app, provider)
    binding = store.update(run_id, prepare)
    with TestClient(app) as client:
        for phase in ("extract", "review"):
            job = binding.run.metadata[goal_admission.INVENTORY_KEY]
            assert job["phase"] == phase
            result = client.post(
                model_gateway.MODEL_PATH,
                headers={
                    "authorization": "Bearer " + grant.model_token,
                    goal_admission.INVENTORY_HEADER: job["job_id"],
                },
                json={**job["request"], "model": route.model},
            )
            assert result.status_code == 200, result.text
            binding = store.update(run_id, goal_admission.advance_goal_inventory)
    saved = store.get(run_id)
    inventory = goal_admission.require_goal_inventory(saved.run)
    assert [{k: row[k] for k in obligations[0]} for row in inventory["goals"]] == obligations
    for phase in ("extract", "review"):
        key = inventory["sources"][phase]["request_id"]
        assert saved.metadata["model_requests"][key]["state"] == "completed"
        assert any(
            call.call_id == key and call.status == "completed" for call in saved.run.llm_calls
        )


def _observe_capability_probe(route, directory, schema, output, vision):
    from tests.test_application.test_xiaox_gateway_integration import _events
    from tests.test_application.test_xiaox_qualification import message

    probe = qualification._Probe(directory)
    probe.initialize()
    headers = {
        "content-type": "text/event-stream",
        "x-litellm-attempted-retries": "0",
        "x-litellm-attempted-fallbacks": "0",
    }

    def respond(request):
        item = output
        if vision:
            (user,) = json.loads(request.content)["input"]
            picture = user["content"][1]["image_url"].removeprefix("data:image/png;base64,")
            colors = ("red", "green", "blue", "yellow", "black", "white")
            palette = {ImageColor.getrgb("lime" if c == "green" else c): c for c in colors}
            with Image.open(io.BytesIO(base64.b64decode(picture, validate=True))) as grid:
                assert grid.format == "PNG" and grid.mode == "RGB" and grid.size == (192, 144)
                item = message()
                item["content"][0]["text"] = " ".join(
                    palette[grid.getpixel((48 * x + 24, 48 * y + 24))]
                    for y in range(3)
                    for x in range(4)
                )
        frames = _events(1, item, route.response_model)
        return httpx.Response(200, headers=headers, content=b"".join(frames))

    class LocalProvider(qualification.IndependentModelTransport):
        def __init__(self, candidate):
            super().__init__(candidate)
            self._http = httpx.MockTransport(respond)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(qualification, "IndependentModelTransport", LocalProvider)
        app = qualification._probe_app(route, probe, "probe-model", "probe-mcp")
        if vision:
            asyncio.run(qualification._probe_vision(app, "probe-model", route, probe))
        else:
            text = {"format": {"type": "json_schema", "name": "probe", "schema": schema}}
            with TestClient(app) as client:
                result = client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer probe-model"},
                    json={
                        "model": route.model,
                        "stream": True,
                        "input": "Return one action",
                        "text": text,
                    },
                )
            assert result.status_code == 200, result.text
    (observed,) = probe.models
    assert observed["single_attempt"] and observed["completed"]
    return observed


def qualify_gateway_route(app, route, directory, *, schema=None, output=None, vision=False):
    """Read a local, route-bound evidence bundle through the runtime's qualification policy."""
    receipt = synthetic_qualification(route, directory)
    vision = vision and hasattr(qualification, "_probe_vision")
    if schema is not None or vision:
        observation = _observe_capability_probe(route, directory, schema, output, vision)
        evidence_path = Path(receipt["evidence_refs"][0])
        evidence = json.loads(evidence_path.read_bytes())
        raw = json.dumps({**evidence, "models": [observation]}).encode()
        evidence_path.write_bytes(raw)
        receipt["evidence_sha256"][str(evidence_path)] = hashlib.sha256(raw).hexdigest()
    certificate = directory / "gateway-qualification.json"
    certificate.write_text(json.dumps(receipt))
    settings = RuntimeSettings(route=route, qualification_file=certificate)
    assert settings.require_qualified() == route

    def require_capabilities(candidate, required):
        if candidate.identity != route.identity:
            raise RuntimePolicyError("The requested route has no qualification evidence")
        policy_check = getattr(settings, "require_capabilities", None)
        if not callable(policy_check):
            raise RuntimePolicyError("The installed policy cannot verify model capabilities")
        policy_check(required)

    app.state.xiaox_require_model_capabilities = require_capabilities


def _close_fixture_runtime(state=None) -> None:
    """Return leftover SQLAlchemy sessions after the test body.

    The trusted-actor engine uses NullPool, so closing sessions also closes
    the raw sqlite checkouts without disposing the engine mid-test. Drain and
    later assertions still need that engine.
    """
    from sqlalchemy.orm import close_all_sessions

    from app.application.dataset_rag.auto_sync_scheduler import stop_auto_sync_scheduler
    from app.infrastructure.experience_readback import drain_experience_readback

    stop_auto_sync_scheduler()
    drain_experience_readback()
    close_all_sessions()


@pytest.fixture
def runtime_entry(trusted_actor, tmp_path, monkeypatch):
    actor = trusted_actor(role="admin")
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
    set_agent_run_repository_for_tests(repository)
    set_task_execution_repository_for_tests(queue)
    set_agent_task_dispatcher_for_tests(None)
    monkeypatch.setenv("XCAGI_KB_AUTO_REFRESH_HOURS", "0")
    from app.application.dataset_rag.auto_sync_scheduler import stop_auto_sync_scheduler

    stop_auto_sync_scheduler()
    route = ModelRoute(
        base_url="http://127.0.0.1:19112/v1",
        model="test-fixture-model",
        provider_id="fixture",
        upstream_vendor="test-fixture",
        context_window=32000,
        max_output_tokens=4000,
    )
    # Synthetic receipt for contract tests, never evidence of real route qualification.
    qualification = tmp_path / "fixture-qualification.json"
    qualification.write_text(json.dumps(synthetic_qualification(route, qualification.parent)))
    state = SimpleNamespace(
        actor=actor,
        repository=repository,
        queue=queue,
        calls=[],
        servers=[],
        settings=RuntimeSettings(
            engine="xiaox",
            route=route,
            runtime_root=tmp_path / "runtime",
            qualification_file=qualification,
            # Admission can spend ~230s projecting the enterprise catalog
            # before assess_task. The default 300s grant minus the 75s
            # verification reserve leaves only 225s and settles the child
            # as failed with runtime_budget_exhausted.
            turn_timeout_seconds=600,
        ),
    )

    class Server:
        url = "http://127.0.0.1:19113"

        def __init__(self, app):
            state.servers.append(app)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

    async def runtime(**kwargs):
        # Only external runtime I/O is replaced. SQL admission, authentication,
        # generation fencing and HTTP lifecycle handlers remain production code.
        state.calls.append(kwargs)
        store, run_id = kwargs["binding_store"], kwargs["run_id"]
        grant = store.create(run_id, runtime_config=kwargs["runtime_config"])

        def started(parent, metadata):
            parent.status = "running"
            metadata["runtime_status"] = "running"
            parent.add_event("runtime.xiaox.started", "测试运行器已开始执行原任务")

        store.update(run_id, started)
        result = {
            "handler": "agent",
            "runtime": "xiaox",
            "run_id": run_id,
            "ok": True,
            "business_completed": False,
            "verified_operations": False,
            "execution_state": "completed",
            "exit_status": "completed",
            "output": "库存表示可用产品的数量。",
        }

        def complete(parent, _metadata):
            parent.status = "completed"
            parent.final_output["xiaox_result"] = dict(result)
            parent.add_event("run.completed", "普通说明已完成")

        store.update(run_id, complete)
        store.close(run_id, "completed", generation=grant.binding.metadata["generation"])
        return result

    monkeypatch.setattr(gateway, "runtime_settings", lambda: state.settings)
    monkeypatch.setattr(gateway, "LocalRuntimeServer", Server)
    monkeypatch.setattr(gateway, "run_xiaox_agent", runtime)
    assert not hasattr(AgentOrchestrator, "start_run"), "retired natural-language entry remains"

    def drain(run_id):
        owner = "http-fixture-worker"
        execution = queue.claim(owner, lease_seconds=120)
        assert execution is not None and execution.run_id == run_id
        # Production coordinators renew this lease while the claim runs.
        # The fixture executes the claim on the calling thread, so a long
        # admission (goal inventory, recall, first turn) must not let the
        # original 120s lease expire before the first CAS write.
        stop = threading.Event()

        def renew():
            # A single failed heartbeat must not stop renewal: this drain can
            # run past the 120s lease, and a transient miss would then leave
            # the claim to expire mid-admission (WorkerLeaseLost -> failed).
            while not stop.wait(4.0):
                queue.heartbeat(
                    execution.run_id,
                    owner,
                    execution_count=execution.execution_count,
                    lease_seconds=120,
                )

        renewer = threading.Thread(target=renew, name="http-fixture-lease", daemon=True)
        executor = AgentTaskDispatcher(execution_repository=queue, run_repository=repository)
        renewer.start()
        try:
            executor._execute_claim(execution, owner)
        finally:
            stop.set()
            renewer.join(timeout=5)
            assert not renewer.is_alive(), "fixture lease renewal thread did not stop"
            executor.stop(timeout=5)
        return repository.get(run_id)

    state.drain = drain
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers=actor.headers) as client:
        state.client = client
        yield state
    set_agent_run_repository_for_tests(None)
    set_task_execution_repository_for_tests(None)
    stop_agent_task_dispatcher(timeout=5)
    set_agent_task_dispatcher_for_tests(None)
    _close_fixture_runtime(state)


def fixture_goal_review(
    prompt, *, kind, source=None, evidence_ids=None, status="satisfied", feedback=""
):
    """Explicit fixture judgement; the production host still checks every proof."""
    verified = [
        row["evidence_id"] for row in prompt["evidence"] if row["receipt"].get("verified") is True
    ]

    def goal_evidence(goal_kind):
        if evidence_ids is not None:
            return evidence_ids
        return ["response"] if goal_kind == "reply" else verified

    obligations = prompt.get("original_obligations") or []
    if obligations:
        # A frozen obligation inventory is authoritative: the review must answer
        # every original obligation with its own stable identity and delivery kind.
        goals = [
            {
                "goal_id": row["goal_id"],
                "source_id": row["source_id"],
                "source": row["source"],
                "kind": row["kind"],
                "status": status,
                "evidence_ids": goal_evidence(row["kind"]),
                "reason": "Explicit synthetic review of this test's frozen original obligation",
            }
            for row in obligations
        ]
        return {"goals": goals, "violations": [], "uncovered_sources": [], "feedback": feedback}
    if evidence_ids is None:
        evidence_ids = ["response"] if kind == "reply" else verified
    return {
        "goals": [
            {
                "goal_id": "fixture-goal",
                "source_id": "request",
                "source": source or prompt["original_request"]["text"],
                "kind": kind,
                "status": status,
                "evidence_ids": evidence_ids,
                "reason": "Explicit synthetic model review of this test's declared original goal",
            }
        ],
        "violations": [],
        "uncovered_sources": [],
        "feedback": feedback,
    }


def fixture_task_complexity(*, source, tools):
    """Explicit synthetic SDK report for a test-declared request, not recognition.

    Callers choose the source/capabilities. This helper neither guesses a user's
    meaning nor disables the real host's semantic, authority or budget gates.
    """
    from app.domain.task_lifecycle.task_complexity import DIMENSIONS

    return {
        "intent": "execution",
        "explicit_goals": [
            {
                "goal_id": "fixture-goal",
                "source_id": "request",
                "source_excerpt": source,
                "text": source,
            }
        ],
        "implicit_prerequisites": [],
        "constraints": [],
        "conflicts": [],
        "dimensions": {
            name: {
                "score": 0,
                "confidence": 0.9,
                "evidence": ["Explicit fixture classification of the test-declared request"],
            }
            for name in DIMENSIONS
        },
        "required_tools": list(tools),
        "dependency_edges": [],
        "collaboration": {
            "needed": False,
            "benefit": 0.0,
            "cost": 0.0,
            "reason": "Test declares one existing agent",
        },
        "persistent_goal": {"requested": False, "evidence": []},
        "confidence": 0.9,
    }


def finish_queued_chat(state, ack):
    if ack["execution_state"] != "queued":
        return ack
    run = state.drain(ack["run_id"])
    context = ack.get("runtime_context_update") or {}
    return runtime_chat_payload(
        run.final_output["xiaox_result"], conversation_id=context.get("conversation_id") or ""
    )


@pytest.fixture
def dynamic_chat_runtime(runtime_entry, monkeypatch):
    """Real prepare/SQL/MCP/verifier/gateway; only Xiaox SDK and upstream are fixtures."""
    import copy

    import httpx
    import openai

    from app.application.agent_runtime import goal_admission, xiaox_runtime
    from app.infrastructure.xiaox.model_gateway import MODEL_PATH

    state = runtime_entry
    state.model_requests, state.admissions, state.transports, state.receipts = [], [], [], []
    state.assessments = []
    # These are actual, separately metered HTTP requests before the SDK starts.
    # model_requests continues to name final-result reviews for legacy assertions.
    state.inventory_requests = []
    state.inventory_kind = "read"
    state.inventory_requirements = None
    state.on_turn = lambda binding: None
    state.actions = None
    state.reply = "本轮模型已结束。"
    state.script = None
    state.review = lambda prompt: pytest.fail(
        "fixture must explicitly declare its independent review"
    )
    drain_claim = state.drain

    def drain(run_id):
        # Exercise the production coordinator's periodic receipt scan before
        # claiming a ready task, as its worker loop does after child approvals.
        # Stop the dispatcher after the scan so recovery threads honour
        # cancelled() and cannot spin past the fixture deadline or leave
        # SQLAlchemy connections for pytest's unraisable hook.
        dispatcher = AgentTaskDispatcher(
            execution_repository=state.queue,
            run_repository=state.repository,
            recovery_timeout_seconds=10.0,
        )
        try:
            dispatcher._recover_outcomes()
            dispatcher.stop(timeout=dispatcher._recovery_timeout_seconds)
            for observer in dispatcher._outcome_workers.values():
                assert observer.thread is not None
                if observer.thread.is_alive():
                    observer.thread.join(timeout=0)
                assert not observer.thread.is_alive(), (
                    "receipt recovery exceeded the fixture deadline"
                )
            with dispatcher._active_lock:
                readers = tuple(dispatcher._recovery_reads.values())
            for reader in readers:
                if reader.is_alive():
                    reader.join(timeout=0)
                assert not reader.is_alive(), "original readback exceeded the fixture deadline"
            return drain_claim(run_id)
        finally:
            if not dispatcher._stop.is_set():
                dispatcher.stop(timeout=5.0)

    state.drain = drain
    actual_openai, actual_prepare = openai.OpenAI, goal_admission.prepare_runtime_goal

    def upstream(request):
        body = json.loads(request.content)
        assert body["tools"] == [] and body["store"] is False
        prompt = json.loads(body["input"][1]["content"])
        if prompt["task"] == "verify_runtime_goal":
            state.model_requests.append(prompt)
            reviewed = state.review(prompt)
        else:
            state.inventory_requests.append(prompt)
            if prompt["task"] == "extract_original_goal_obligations":
                requirements = state.inventory_requirements
                if callable(requirements):
                    requirements = requirements(prompt)
                from tests.fixtures.xiaox_goal_review import official_inventory_requirements

                requirements = requirements or official_inventory_requirements(
                    kind=state.inventory_kind, catalogue=prompt["source_catalogue"]
                )
                reviewed = {
                    "obligations": [
                        {"source_id": "request", "acceptance": item["source"], **item}
                        for item in requirements
                    ],
                    "unresolved": [],
                }
            else:
                assert prompt["task"] == "review_original_goal_obligations"
                reviewed = {
                    "obligations": [
                        {
                            "goal_id": item["goal_id"],
                            "verdict": "supported",
                            "reason": "Declared test input",
                        }
                        for item in prompt["candidate_obligations"]
                    ],
                    "omissions": [],
                    "unresolved": [],
                }
        reply = goal_review_response(reviewed)
        reply.update(
            id="resp_dynamic_fixture",
            model=body["model"],
            usage={"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
        )
        reply["output"][0]["id"] = "msg_dynamic_fixture"
        return httpx.Response(200, json=reply)

    class Server:
        url = "http://127.0.0.1:19113"

        def __init__(self, app):
            state.servers.append(app)
            app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(upstream), **kwargs
            )

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

    def loopback(request):
        # Route through the actual model gateway: grant authentication, debit,
        # original deadline and usage settlement are not replaced by this fixture.
        assert request.url.path == MODEL_PATH
        with TestClient(state.servers[-1]) as client:
            response = client.post(
                MODEL_PATH, content=request.content, headers=dict(request.headers)
            )
        return httpx.Response(
            response.status_code, headers=dict(response.headers), content=response.content
        )

    def client(**kwargs):
        kwargs.pop("http_client").close()
        return actual_openai(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(loopback))
        )

    def prepare_goal(binding, *, history=None, repository=None):
        if not binding.run.metadata.get("runtime_goal_contract"):
            state.admissions.append(copy.deepcopy(binding.run))
        return actual_prepare(binding, history=history, repository=repository)

    class Transport:
        def __init__(self, config):
            self.config = config
            state.transports.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def start_thread(self, *, developer_instructions, history=None):
            self.history = copy.deepcopy(history or [])
            return "dynamic-chat-fixture"

        async def resume_thread(self, thread_id, *, developer_instructions):
            return thread_id

        async def interrupt(self):
            return None

        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            bridge = state.servers[-1].state.xiaox_tool_bridge
            binding = bridge.store.authenticate(self.config.mcp_token)
            state.bridge, state.token = bridge, self.config.mcp_token
            # Native SDK identities are fresh for each attempt, including after
            # a SQL-only restart. Deliberately keep business callbacks before
            # turn/started to exercise the persisted dispatch-intent race.
            turn_number = len((binding.metadata.get("lifecycle") or {}).get("turns", {})) + 1
            turn_id = f"dynamic-fixture-turn-{turn_number}"
            item_id = f"dynamic-fixture-message-{turn_number}"

            def assess(report):
                current = bridge.invoke(self.config.mcp_token, "assess_task", {})["complexity"]
                result = bridge.invoke(
                    self.config.mcp_token,
                    "assess_task",
                    {
                        "assessment": copy.deepcopy(report),
                        "expected_revision": current["revision"],
                        "observation_digest": current["observation_digest"],
                    },
                )
                state.assessments.append(copy.deepcopy(result))
                return result

            def execute(tool_id, action, params, call_id):
                described = bridge.invoke(
                    self.config.mcp_token,
                    "capability_describe",
                    {"tool_id": tool_id, "action": action},
                )
                receipt = bridge.invoke(
                    self.config.mcp_token,
                    "execute_action",
                    {
                        "tool_id": tool_id,
                        "action": action,
                        "params": params,
                        "call_id": call_id,
                        "schema_digest": described["capability"]["schema_digest"],
                    },
                )
                state.receipts.append(receipt)
                return receipt

            state.execute, state.assess = execute, assess
            state.on_turn(binding)
            if state.script is not None:
                reply = state.script(binding, text)
            else:
                assert state.actions is not None, (
                    "fixture must explicitly specify its Xiaox actions"
                )
                current_complexity = bridge.invoke(self.config.mcp_token, "assess_task", {})[
                    "complexity"
                ]
                if current_complexity.get("status") in {
                    "unknown",
                    "blocked",
                } or current_complexity.get("reassessment_required"):
                    assess(
                        fixture_task_complexity(
                            source=binding.run.message,
                            tools=[
                                f"{operation['tool_id']}.{operation['action']}"
                                for operation in state.actions
                            ],
                        )
                    )
                for operation in state.actions:
                    observed = execute(**operation)
                    if observed.get("status") in {
                        "waiting_user",
                        "blocked",
                        "unknown",
                        "running",
                        "queued",
                    }:
                        break
                reply = state.reply
            for method, payload in (
                ("turn/started", {"turn": {"id": turn_id, "status": "inProgress"}}),
                (
                    "item/completed",
                    {"item": {"id": item_id, "type": "agentMessage", "text": reply}},
                ),
                ("turn/completed", {"turn": {"id": turn_id, "status": "completed"}}),
            ):
                yield {
                    "method": method,
                    "payload": payload,
                    "thread_id": "dynamic-chat-fixture",
                    "turn_id": turn_id,
                    "item_id": item_id if method.startswith("item/") else None,
                }

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv(
        "MODEL_USAGE_LEDGER_PATH", str(state.settings.runtime_root.parent / "model-usage.json")
    )
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv(
        "XCAGI_TOOL_IDEMPOTENCY_PATH",
        str(state.settings.runtime_root.parent / "tool-idempotency.sqlite"),
    )
    monkeypatch.setattr(openai, "OpenAI", client)
    monkeypatch.setattr(goal_admission, "prepare_runtime_goal", prepare_goal)
    monkeypatch.setattr(gateway, "LocalRuntimeServer", Server)
    monkeypatch.setattr(gateway, "run_xiaox_agent", xiaox_runtime.run_xiaox_agent)
    monkeypatch.setattr("app.infrastructure.xiaox.XiaoxTransport", Transport)
    monkeypatch.setattr(
        "app.application.agent_runtime.gateway.runtime_settings", lambda: state.settings
    )
    return state


@pytest.fixture
def receipt_task(runtime_entry, local_tools, monkeypatch, request):
    from sqlalchemy import func, select

    from app.application.agent_orchestrator.approval_consumption_repository import (
        SQLAlchemyApprovalConsumptionRepository,
    )
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.application.agent_runtime.verification_budget import VERIFIER_VERSION
    from app.db.models.purchase_unit import PurchaseUnit
    from app.domain.task_lifecycle.agent_runtime_contract import (
        GOAL_PROTOCOL,
        build_goal_contract,
        canonical_digest,
        goal_answers,
        goal_evidence_snapshot,
        validate_goal_review,
    )
    from app.domain.task_lifecycle.agent_runtime_results import (
        base_runtime_result,
        classify_runtime_result,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.infrastructure.xiaox.tools import XiaoxToolBridge

    state = runtime_entry
    scenario = getattr(request, "param", {})
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setattr(
        "app.application.agent_orchestrator.approval_grant._consumption_repository",
        lambda: SQLAlchemyApprovalConsumptionRepository(state.actor.factory),
    )
    with state.actor.factory() as db:
        PurchaseUnit.__table__.create(db.get_bind(), checkfirst=True)
    monkeypatch.setattr(
        "app.application.customer_app_service.get_customers_session", state.actor.factory
    )
    state.outcome = "completed"

    from app.application.facades.tools_facade import execute_registered_workflow_tool

    def dispatch(tool, action, params):
        assert (tool, action) == ("customers", "create")
        if state.outcome == "failed":
            return {"success": False, "error": "fixture business rejection"}
        result = execute_registered_workflow_tool(tool, action, params)
        if state.outcome == "unknown":
            return {
                "success": False,
                "outcome": "unknown",
                "retryable": False,
                "reconciliation_required": True,
            }
        if state.outcome == "pending":
            return {**result, "success": state.acknowledged_success, "execution_state": "pending"}
        return result

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    operation = {
        "tool_id": "customers",
        "action": "create",
        "params": {"unit_name": "receipt-only"},
    }
    parent = AgentRun(
        user_id=str(state.actor.user_id),
        message=scenario.get("request", "创建客户"),
        status="running",
        intent="xiaox.runtime",
    )
    context = {**state.actor.context, "task_id": parent.run_id, "source": "xiaox_runtime"}
    parent.metadata.update(
        runtime_type="xiaox",
        runtime_context=context,
        runtime_route_identity=state.settings.route.identity,
        runtime_instruction_digest=canonical_digest("original instructions"),
        _xiaox_system_prompt="original instructions",
        _xiaox_input_data=None,
        _xiaox_history=None,
        runtime_allowed_actions=None,
        runtime_requests={},
        runtime_completion_mode="business",
    )
    contract = build_goal_contract(parent)
    parent.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    apply_task_context(parent, context)
    state.repository.save(parent)
    claim = None
    if scenario.get("queued_parent", True):
        state.queue.enqueue(parent)
        claim = state.queue.claim("original-parent-worker", run_id=parent.run_id, lease_seconds=120)
        assert claim is not None
    store = XiaoxBindingStore(state.repository)
    grant = store.create(
        parent.run_id,
        runtime_config={
            **state.settings.route.runtime_identity(),
            "gate_required": False,
            "runtime": "xiaox",
            "model": state.settings.route.model,
            "runtime_version": "0.171.0",
            "sdk_version": "0.171.0",
            "completion_mode": "business",
            "max_active_seconds": float(state.settings.turn_timeout_seconds),
        },
    )
    from tests.fixtures.xiaox_goal_review import freeze_inventory

    requirements = [{"source": "创建客户", "kind": "write"}]
    if scenario.get("reply_goal"):
        requirements.append({"source": scenario["reply_goal"], "kind": "reply"})
    store.update(parent.run_id, lambda run, _metadata: freeze_inventory(run, requirements))
    contract = store.get(parent.run_id).run.metadata["runtime_goal_contract"]
    store.record_thread(
        parent.run_id, "original-thread", generation=grant.binding.metadata["generation"]
    )
    bridge = XiaoxToolBridge(store, AgentOrchestrator(repository=state.repository))
    receipt = bridge.invoke(
        grant.mcp_token,
        "execute_action",
        {
            "call_id": "only-write",
            **operation,
            "schema_digest": bridge.invoke(
                grant.mcp_token,
                "capability_describe",
                {key: operation[key] for key in ("tool_id", "action")},
            )["capability"]["schema_digest"],
        },
    )
    assert receipt["pending_approval"] is True
    rows = store.receipt_snapshot(parent.run_id)
    result = base_runtime_result(parent.run_id)
    classify_runtime_result(result, rows, {"goal_contract": contract}, "business", "completed")

    def wait(parent, metadata):
        parent.status = "waiting_user"
        parent.final_output["xiaox_result"] = result
        metadata["runtime_status"] = "completed"

    store.update(parent.run_id, wait)
    store.close(parent.run_id, "completed")
    if claim is not None:
        state.queue.finish(
            parent.run_id,
            "original-parent-worker",
            "waiting_approval",
            execution_count=claim.execution_count,
        )
    state.parent_id, state.child_id, state.store = parent.run_id, receipt["run_id"], store

    def complete_child():
        approval = state.client.get(f"/api/agent/runs/{state.child_id}").json()["approval"]["grant"]
        accepted = state.client.post(
            f"/api/agent/runs/{state.child_id}/continue", json={"approval_grant": approval}
        )
        assert accepted.status_code == 202, accepted.text
        state.drain(state.child_id)
        # Simulate a reopened process before the first result read.
        state.repository = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
        set_agent_run_repository_for_tests(state.repository)
        state.store = XiaoxBindingStore(state.repository)
        monkeypatch.setattr(
            "app.application.facades.tools_facade.execute_registered_workflow_tool",
            lambda *a, **kw: pytest.fail("receipt read repeated effect"),
        )

    def effect_count():
        with state.actor.factory() as db:
            return db.scalar(
                select(func.count())
                .select_from(PurchaseUnit)
                .execution_options(skip_tenant_filter=True)
            )

    state.resume_count = 0
    state.native_turns = []
    from app.application.agent_runtime.xiaox_runtime import run_xiaox_agent
    from tests.fixtures.xiaox_runtime import completed

    class Transport:
        def __init__(self, config):
            self.config = config

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def start_thread(self, **_options):
            pytest.fail("A completed child must resume the original thread")

        async def resume_thread(self, thread_id, **_options):
            assert thread_id == "original-thread"
            state.resume_count += 1
            return thread_id

        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            if goal_feedback is None:
                assert "创建客户" in text
            else:
                assert text is None and "原目标仍有一项条件待核对" in goal_feedback
            turn_id = f"original-turn-{len(state.native_turns) + 1}"
            state.native_turns.append(turn_id)
            answers = getattr(state, "answers", ["原客户已创建并核验"])
            answer = answers[min(len(state.native_turns) - 1, len(answers) - 1)]
            for event in completed(answer):
                event.update(thread_id="original-thread", turn_id=turn_id)
                payload = event["payload"]
                if "turn" in payload:
                    payload["turn"]["id"] = turn_id
                if "item" in payload:
                    payload["item"]["id"] = f"{turn_id}-message"
                yield event

        async def interrupt(self):
            return None

    async def resumed_runtime(**kwargs):
        return await run_xiaox_agent(**kwargs, transport_factory=Transport)

    def review(
        binding,
        _config,
        *,
        rows,
        output,
        consume_format_retry,
        on_progress=None,
        replay_response=None,
    ):
        assert callable(consume_format_retry)
        contract = binding.run.metadata["runtime_goal_contract"]
        snapshot = goal_evidence_snapshot(contract, rows, output, goal_answers(binding.run))
        raw = {
            "goals": [
                {
                    "goal_id": contract["obligations"]["goals"][0]["goal_id"],
                    "source_id": "request",
                    "source": "创建客户",
                    "kind": "write",
                    "status": "satisfied",
                    "evidence_ids": [state.child_id],
                    "reason": "SQL business readback matches the original approved customer",
                }
            ],
            "violations": [],
            "uncovered_sources": [],
            "feedback": "",
        }
        if scenario.get("reply_goal"):
            raw["goals"].append(
                {
                    "goal_id": contract["obligations"]["goals"][1]["goal_id"],
                    "source_id": "request",
                    "source": scenario["reply_goal"],
                    "kind": "reply",
                    "status": "satisfied",
                    "evidence_ids": ["response"],
                    "reason": "The remaining explanation is bound to the original request",
                }
            )
        reviewed, errors = validate_goal_review(raw, contract, snapshot, output)
        assert not errors, errors
        report = {
            "protocol": GOAL_PROTOCOL,
            "verifier_version": VERIFIER_VERSION,
            "goal_digest": contract["digest"],
            "evidence_digest": snapshot["digest"],
            "response_digest": canonical_digest(output),
            "review": reviewed,
            "status": "verified",
            "accepted": True,
            "feedback": "",
        }
        return {**report, "report_digest": canonical_digest(report)}

    monkeypatch.setattr(gateway, "run_xiaox_agent", resumed_runtime)
    monkeypatch.setattr("app.application.agent_runtime.goal_verifier.verify_runtime_goal", review)
    state.complete_child, state.effect_count = complete_child, effect_count
    return state
