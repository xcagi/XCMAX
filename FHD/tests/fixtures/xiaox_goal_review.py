"""Controlled Responses SDK fixtures for original-goal and host-evidence verification.

These fixtures do not measure real-model quality."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_runtime.goal_verifier import verify_runtime_goal
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_answers,
)
from app.domain.task_lifecycle.agent_runtime_results import (
    base_runtime_result,
    classify_runtime_result,
)
from app.domain.task_lifecycle.goal_review_models import goal_source_catalogue
from app.infrastructure.xiaox.binding import XiaoxBinding
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def receipt(name="first", *, read_only=True):
    operation = {
        "tool_id": "products" if read_only else "sales",
        "action": "query" if read_only else "confirm",
        "params": {"target": name},
    }
    return {
        **operation,
        "fingerprint": canonical_digest(operation),
        "call_id": "call-" + name,
        "child_run_id": "child-" + name,
        "child_task_id": "task-" + name,
        "state": "completed",
        "read_only": read_only,
        "created_at": "2026-11-22T10:00:00Z",
        "receipt": {
            "run_id": "child-" + name,
            "task_id": "task-" + name,
            "status": "completed",
            "success": True,
            "verified": True,
            # Controlled domain input, not an integration-test business readback.
            # Completion still needs a complete source report, not a bare flag.
            "verification": {
                "status": "verified",
                "accepted": True,
                "steps": [
                    {
                        "status": "verified",
                        "accepted": True,
                        "checks": [
                            {
                                "check_id": "controlled_original_receipt",
                                "source": "controlled_host_receipt",
                                "status": "passed",
                                "evidence": {"target": name, "read_only": read_only},
                            }
                        ],
                    }
                ],
            },
            "tool_calls": [{"output": {"success": True, "data": {"target": name}}}],
        },
    }


def goal(
    source="查询first",
    *,
    goal_id="first",
    kind="read",
    status="satisfied",
    evidence_ids=None,
    source_id="request",
):
    original_source_id = (
        "request"
        if source_id in {"original_request", "input", "user_request"}
        else "history:0:user"
        if source_id == "history"
        else source_id
    )
    identity = (
        goal_id
        if goal_id.startswith(("item", "global"))
        else "goal_"
        + canonical_digest(
            {"source_id": original_source_id, "source": source, "kind": kind, "acceptance": source}
        )[:40]
    )
    return {
        "goal_id": identity,
        "source_id": source_id,
        "source": source,
        "kind": kind,
        "status": status,
        "evidence_ids": ["child-" + goal_id] if evidence_ids is None else evidence_ids,
        "reason": "按原目标核对宿主证据",
    }


def review(*goals, violations=None, feedback="", feedback_disposition="none"):
    return {
        "goals": list(goals),
        "violations": violations or [],
        "uncovered_sources": [],
        "feedback": feedback,
        "feedback_disposition": feedback_disposition,
    }


def response(payload, *, status="completed", output=None, text=None):
    return {
        "id": "resp-fixture",
        "object": "response",
        "created_at": 1,
        "model": "fixture-model",
        "status": status,
        "output": output
        if output is not None
        else [
            {
                "type": "message",
                "id": "msg-fixture",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": text
                        if text is not None
                        else json.dumps(payload, ensure_ascii=False),
                        "annotations": [],
                    }
                ],
            }
        ],
        "usage": {"input_tokens": 20, "output_tokens": 20, "total_tokens": 40},
    }


def settle_inventory_response(run, payload):
    """Controlled original gateway receipt; production freeze/validation is unchanged."""
    from app.application.agent_orchestrator.run_models import LLMCall
    from app.application.agent_runtime.goal_admission import (
        INVENTORY_KEY,
        inventory_request_context,
    )

    metadata = run.metadata["xiaox_runtime"]
    job = run.metadata[INVENTORY_KEY]
    context = inventory_request_context(run, metadata, job["request"], job["job_id"])
    request_id = "fixture_inventory_" + context["inventory_phase"]
    raw = response(payload)
    raw["id"] = "resp_" + request_id
    metadata.setdefault("model_requests", {})[request_id] = {
        **context,
        "state": "completed",
        "purpose": "execution",
        "model_identity_verified": True,
        "inventory_wire_digest": canonical_digest(job["request"]),
        "inventory_response": raw,
        "inventory_response_digest": canonical_digest(raw),
        "usage": {"prompt_tokens": 20, "completion_tokens": 20, "total_tokens": 40},
        "cost_units": 0,
        "model": "fixture-model",
        "route_identity": "fixture-route",
    }
    run.llm_calls.append(LLMCall(call_id=request_id, status="completed", cost_units=0))
    run.add_event("runtime.model.started", data={"request_id": request_id, "purpose": "execution"})
    run.add_event(
        "runtime.model.completed", data={"request_id": request_id, "purpose": "execution"}
    )


def official_inventory_requirements(run=None, *, kind="write", catalogue=None):
    """Cover official catalogue sources so freeze/review goal_ids stay aligned."""
    sources = catalogue or goal_source_catalogue(
        run.metadata.get("runtime_goal_contract") or build_goal_contract(run)
    )
    requirements = []
    request = sources["request"]
    request_kind = kind if kind in request["allowed_kinds"] else request["allowed_kinds"][0]
    requirements.append(
        {
            "source_id": "request",
            "source": request["text"],
            "kind": request_kind,
            "acceptance": request["text"],
        }
    )
    if "objective" in sources:
        objective = sources["objective"]
        objective_kind = (
            kind if kind in objective["allowed_kinds"] else objective["allowed_kinds"][0]
        )
        requirements.append(
            {
                "source_id": "objective",
                "source": objective["text"],
                "kind": objective_kind,
                "acceptance": objective["text"],
            }
        )
    if "host:constraints" in sources:
        constraints = sources["host:constraints"]
        requirements.append(
            {
                "source_id": "host:constraints",
                "source": constraints["text"],
                "kind": "constraint",
                "acceptance": constraints["text"],
            }
        )
    return requirements


def freeze_inventory(run, requirements):
    """Declare semantic test inputs before execution; never derive them from result reviews."""
    from app.application.agent_runtime.goal_admission import (
        advance_goal_inventory,
        prepare_goal_inventory,
        require_goal_inventory,
    )

    metadata = run.metadata.setdefault("xiaox_runtime", {})
    if not metadata:
        # Initialize only a fresh fixture; never repair an existing binding.
        metadata["version"] = 1
    metadata.setdefault("generation", 1)
    contract = run.metadata["runtime_goal_contract"]
    if not any(event.event_type == "runtime.goal.bound" for event in run.events):
        run.add_event("runtime.goal.bound", data={"goal_digest": contract["digest"]})
    obligations = [
        {
            "source_id": item.get("source_id", "request"),
            "source": item["source"],
            "kind": item["kind"],
            "acceptance": item.get("acceptance", item["source"]),
        }
        for item in requirements
    ]
    job = prepare_goal_inventory(run, metadata)
    for _ in range(job.get("batch_count", 1)):
        spans = json.loads(job["request"]["input"][1]["content"]).get("source_batch")
        batch = (
            obligations
            if spans is None
            else [
                row
                for row in obligations
                if any(
                    row["source_id"] == span["source_id"] and row["source"] in span["text"]
                    for span in spans
                )
            ]
        )
        obligations = [row for row in obligations if row not in batch]
        settle_inventory_response(run, {"obligations": batch, "unresolved": []})
        job = advance_goal_inventory(run, metadata)
        payload = json.loads(job["request"]["input"][1]["content"])
        settle_inventory_response(
            run,
            {
                "obligations": [
                    {
                        "goal_id": item["goal_id"],
                        "verdict": "supported",
                        "reason": "Explicit semantic test input",
                    }
                    for item in payload["candidate_obligations"]
                ],
                "omissions": [],
                "unresolved": [],
            },
        )
        job = advance_goal_inventory(run, metadata)
    assert not obligations, "A declared test obligation has no original batch"
    return require_goal_inventory(run)


@pytest.fixture
def verifier(monkeypatch):
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

    run = AgentRun(user_id="71", message="查询first，再查询second", run_id="goal-parent")
    run.metadata.update(
        runtime_context={"user_id": "71", "tenant_id": "7"},
        _xiaox_history=[],
        _xiaox_input_data=None,
        xiaox_runtime={"deadline_at": time.time() + 30},
    )
    apply_task_context(run, run.metadata["runtime_context"])
    run.metadata["runtime_goal_contract"] = build_goal_contract(run)
    state = SimpleNamespace(
        run=run,
        rows=[receipt("first"), receipt("second")],
        output="已分别查询first与second。",
        replies=[],
        requests=[],
        client_options=[],
    )

    def freeze(*requirements):
        # Each explicit call declares a fresh unit-test scenario before its
        # synthetic business receipts are submitted to the result verifier.
        source_ids = {
            call.call_id for call in run.llm_calls if call.call_id.startswith("fixture_inventory_")
        }
        run.llm_calls[:] = [call for call in run.llm_calls if call.call_id not in source_ids]
        run.events[:] = [
            event
            for event in run.events
            if not (
                event.event_type.startswith("runtime.goal.inventory.")
                or event.event_type == "runtime.goal.bound"
                or event.data.get("request_id") in source_ids
            )
        ]
        run.metadata.pop("runtime_goal_inventory_task", None)
        for key in source_ids:
            run.metadata["xiaox_runtime"].get("model_requests", {}).pop(key, None)
        return freeze_inventory(run, requirements)

    state.freeze = freeze
    freeze({"source": "查询first", "kind": "read"}, {"source": "再查询second", "kind": "read"})
    state.config = SimpleNamespace(
        model="fixture-model",
        provider_url="http://127.0.0.1:41111/api/agent-runtime/xiaox",
        provider_token="scoped-model-grant",
        context_window=32000,
        auto_compact_token_limit=24000,
        timeout_seconds=20,
        turn_timeout_seconds=30,
    )
    real_client = openai.OpenAI

    def handle(request):
        state.requests.append(request)
        if observer := getattr(state, "observe_request", None):
            observer(request)
        assert state.replies, "verifier exceeded its expected budget"
        result = state.replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return httpx.Response(200, json=result)

    def client(**kwargs):
        original = kwargs.pop("http_client")
        state.client_options.append(
            {**kwargs, "trust_env": original._trust_env, "redirects": original.follow_redirects}
        )
        original.close()
        return real_client(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handle))
        )

    def no_execution(*_args, **_kwargs):
        raise AssertionError("result verifier attempted a business action")

    monkeypatch.setattr(openai, "OpenAI", client)
    monkeypatch.setattr(AgentToolExecutor, "execute", no_execution)

    def consume_format_retry():
        metadata = state.run.metadata["xiaox_runtime"]
        if metadata.get("goal_format_retry_used", False) is not False:
            return False
        metadata["goal_format_retry_used"] = True
        return True

    state.verify = lambda: verify_runtime_goal(
        XiaoxBinding(state.run),
        state.config,
        rows=state.rows,
        output=state.output,
        consume_format_retry=consume_format_retry,
    )

    def classify(report, *, runtime_status="completed", mode="auto"):
        result = base_runtime_result(run.run_id)
        result["output"] = state.output
        metadata = {
            **run.metadata["xiaox_runtime"],
            "goal_contract": run.metadata["runtime_goal_contract"],
            "goal_answers": goal_answers(run),
            "goal_verification": report,
        }
        status = classify_runtime_result(result, state.rows, metadata, mode, runtime_status)
        return status, result

    state.classify = classify
    return state


def original_goal_runtime_config(tmp_path):
    """Freeze the original coordinator configuration before any child is admitted."""
    from app.infrastructure.xiaox import (
        CODEX_RUNTIME_VERSION,
        CODEX_SDK_VERSION,
        XiaoxTransportConfig,
    )

    config = XiaoxTransportConfig(
        runtime_root=tmp_path.resolve(),
        scope_id="original-goal-fixture",
        model="fixture-model",
        provider_url="http://127.0.0.1:41111/api/agent-runtime/xiaox",
        provider_token="unused-until-original-grant",
        mcp_url="http://127.0.0.1:41111/mcp",
        mcp_token="unused-until-original-grant",
        context_window=32000,
        auto_compact_token_limit=24000,
        timeout_seconds=20,
        turn_timeout_seconds=60,
    )
    pinned = {
        "provider_id": "controlled-goal-provider",
        "route_identity": "controlled-original-goal-route",
        "runtime": "xiaox",
        "model": config.model,
        "runtime_version": CODEX_RUNTIME_VERSION,
        "sdk_version": CODEX_SDK_VERSION,
        "completion_mode": "business",
        "max_active_seconds": float(config.turn_timeout_seconds),
    }
    return SimpleNamespace(config=config, runtime_config=pinned)


def complete_original_goal(state, monkeypatch, *, output, reviewer):
    """Resume the original SQL parent; replace only external SDK/model transports."""
    import asyncio
    import copy

    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_runtime.xiaox_runtime import run_xiaox_agent
    from tests.fixtures.xiaox_runtime import Transport, completed

    original = state.repository.get(state.parent.run_id)
    goal_contract = copy.deepcopy(original.metadata["runtime_goal_contract"])
    rows = state.store.receipt_snapshot(original.run_id)
    calls = {
        row["child_run_id"]: [
            call.to_dict() for call in state.repository.get(row["child_run_id"]).tool_calls
        ]
        for row in rows
        if row.get("child_run_id")
    }
    generation = state.store.get(original.run_id).metadata["generation"]
    state.store.close(original.run_id, "controlled-sdk-turn-yielded", generation=generation)
    trace = SimpleNamespace(log=[], run=state.repository.get(original.run_id))
    transport = Transport(trace, events=completed(output))
    prompts = []
    requests = []
    actual_client = openai.OpenAI

    def upstream(request):
        body = json.loads(request.content)
        assert body["tools"] == [] and body["store"] is False
        prompt = json.loads(body["input"][1]["content"])
        assert prompt["task"] == "verify_runtime_goal"
        assert prompt["original_request"]["text"] == original.message
        requests.append(request)
        prompts.append(prompt)
        return httpx.Response(200, json=response(reviewer(prompt)))

    def client(**kwargs):
        original_client = kwargs.pop("http_client")
        assert original_client._trust_env is False
        assert original_client.follow_redirects is False
        original_client.close()
        return actual_client(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(upstream))
        )

    def no_execution(*_args, **_kwargs):
        raise AssertionError("original goal review attempted another business dispatch")

    with monkeypatch.context() as review_io:
        review_io.setattr(openai, "OpenAI", client)
        review_io.setattr(AgentToolExecutor, "execute", no_execution)
        result = asyncio.run(
            run_xiaox_agent(
                run_id=original.run_id,
                task=original.message,
                system_prompt="Review this original task using its current host receipts.",
                config=state.goal_runtime.config,
                binding_store=state.store,
                transport_factory=transport.factory,
                runtime_config=state.goal_runtime.runtime_config,
                completion_mode="business",
            )
        )
    persisted = state.repository.get(original.run_id)
    assert persisted.metadata["runtime_goal_contract"] == goal_contract
    assert result["run_id"] == original.run_id
    for child_id, original_calls in calls.items():
        assert [
            call.to_dict() for call in state.repository.get(child_id).tool_calls
        ] == original_calls, "goal acceptance changed or replayed a child invocation"
    return SimpleNamespace(
        result=result, parent=persisted, prompts=prompts, requests=requests, transport=transport
    )
