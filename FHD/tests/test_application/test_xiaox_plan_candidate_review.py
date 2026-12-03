"""Controlled model responses test original SQL boundaries, not model accuracy."""

from __future__ import annotations

import copy
import hashlib
import json
import time
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.application.agent_orchestrator.plan_revision import PlanRevision
from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime.plan_candidate_review import KEY, review_plan_candidates
from app.application.workflow.workflow_types import plan_from_dict, plan_to_dict
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    build_goal_contract,
    canonical_digest,
    goal_evidence_snapshot,
    goal_report_coverage,
    goal_source_catalogue,
    review_schema,
)
from app.domain.task_lifecycle.plan_selection import (
    CandidateSet,
    frozen_selection_obligations,
    selection_goal_coverage_errors,
)
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal, receipt, response, review
from tests.test_application.test_xiaox_plan_revisions import _failed_native_child
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _inventory(payload):
    obligations = []
    for index, (identity, source) in enumerate(payload["source_catalogue"].items()):
        obligations.append(
            {
                "obligation_id": f"o{index}",
                "source_id": identity,
                "source": source["text"]
                if identity == "host:constraints"
                else source["text"][:100],
                "kind": source["allowed_kinds"][0],
                "applicability": "outside_child" if identity == "request" else "remaining_child",
                "reason": "Controlled source-bound fixture; not a real model judgment",
            }
        )
    return {
        "obligations": obligations,
        "source_coverage": [
            {"source_id": identity, "status": "enumerated", "reason": "Enumerated source"}
            for identity in payload["source_catalogue"]
        ],
        "unknowns": [],
    }


def _review(payload):
    return {
        "candidates": [
            {
                "candidate_id": candidate_id,
                "coverage": [
                    {
                        "obligation_id": obligation["obligation_id"],
                        "status": "not_applicable"
                        if obligation["applicability"] == "outside_child"
                        else "covered",
                        "node_ids": []
                        if obligation["applicability"] == "outside_child"
                        else [graph["nodes"][0]["node_id"]],
                        "reason": "Controlled graph-reference fixture",
                    }
                    for obligation in payload["frozen_inventory"]["obligations"]
                ],
                "violations": [],
                "quality": 0.7,
                "confidence": 0.6,
            }
            for candidate_id, graph in payload["candidate_graphs"].items()
        ],
        "semantic_duplicates": [],
    }


def test_host_constraints_survive_shared_schema_and_final_coverage():
    """Controlled reports exercise source binding, not actual business completion."""
    from jsonschema import Draft202012Validator

    from app.application.agent_orchestrator.run_models import AgentRun
    from tests.fixtures.xiaox_goal_review import freeze_inventory, official_inventory_requirements

    constraints = {"service_region": "成都", "response_language": "中文"}
    host = AgentRun("owner", "用中文说明下周安排", run_id="host-constraints-parent")
    host.metadata["runtime_context"] = {"_runtime_goal_constraints": constraints}
    contract = build_goal_contract(host)
    host.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    freeze_inventory(host, official_inventory_requirements(host, kind="reply"))
    contract = host.metadata["runtime_goal_contract"]
    sources = goal_source_catalogue(contract)
    inventory = _inventory({"source_catalogue": sources})
    obligation = next(
        item for item in inventory["obligations"] if item["source_id"] == "host:constraints"
    )
    assert obligation["source"] == json.dumps(
        constraints, ensure_ascii=False, sort_keys=True, allow_nan=False
    )
    assert obligation["kind"] == "constraint"
    row = receipt("selected")
    proof = {
        "parent_goal_digest": contract["digest"],
        "child_run_id": row["child_run_id"],
        "decision_id": canonical_digest({"controlled_fixture": "host_constraints"}),
        "plan_version": 0,
        "inventory_digest": canonical_digest(inventory),
        "inventory": inventory,
    }
    proof["digest"] = canonical_digest(proof)
    row["receipt"]["candidate_selection"] = proof
    frozen = frozen_selection_obligations(contract, [row])
    assert {item["source_id"] for item in frozen} == {"request", "host:constraints"}
    official_goals = contract["obligations"]["goals"]
    assert {item["source_id"] for item in official_goals} == {"request", "host:constraints"}
    final_review = review(
        *(
            goal(
                item["source"],
                goal_id=item["goal_id"],
                source_id=item["source_id"],
                kind=item["kind"],
                evidence_ids=["response"],
            )
            for item in official_goals
        )
    )
    Draft202012Validator(review_schema(contract)).validate(final_review)
    output = "下周在成都安排工作，并以中文说明。"

    def coverage(value):
        report = {
            "protocol": GOAL_PROTOCOL,
            "goal_digest": contract["digest"],
            "evidence_digest": goal_evidence_snapshot(contract, [row], output, [])["digest"],
            "response_digest": canonical_digest(output),
            "status": "verified",
            "accepted": True,
            "review": value,
        }
        report["report_digest"] = canonical_digest(report)
        return goal_report_coverage(contract, [row], output, [], report)

    assert coverage(final_review)["completed"] is True
    omitted = copy.deepcopy(final_review)
    omitted["goals"] = [
        item for item in omitted["goals"] if item["source_id"] != "host:constraints"
    ]
    result = coverage(omitted)
    assert result["completed"] is False
    official_constraint = next(
        item for item in official_goals if item["source_id"] == "host:constraints"
    )
    assert (
        f"selection_obligation_unverified:{row['child_run_id']}:{obligation['obligation_id']}"
        in result["errors"]
        or f"goal_obligation_missing: 原冻结目标 {official_constraint['goal_id']} 未提供逐项核验"
        in result["errors"]
    )
    # A new digest cannot relabel the original host requirement as mere context.
    inventory["obligations"].remove(obligation)
    next(item for item in inventory["source_coverage"] if item["source_id"] == "host:constraints")[
        "status"
    ] = "context_only"
    proof["inventory_digest"] = canonical_digest(inventory)
    proof["digest"] = canonical_digest(
        {key: value for key, value in proof.items() if key != "digest"}
    )
    assert selection_goal_coverage_errors(contract, [row], final_review) == [
        "selection_inventory_host_constraints_omitted"
    ]


@pytest.fixture
def candidate_review(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, _ = _failed_native_child(setup, monkeypatch)
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata.update(
            active_phase="execution",
            deadline_at=time.time() + 90,
            execution_deadline_at=time.time() + 60,
        ),
    )
    config = SimpleNamespace(
        scope_id=hashlib.sha256(setup.run.run_id.encode()).hexdigest(),
        model="fixture-model",
        provider_token=setup.grant.model_token,
        provider_url="http://127.0.0.1:41111/api/agent-runtime/xiaox",
        context_window=32000,
        auto_compact_token_limit=24000,
        timeout_seconds=30,
        turn_timeout_seconds=60,
    )
    setup.bridge.plan_review_config = config
    candidate_set = CandidateSet.model_validate(
        {
            "context_digest": "1" * 64,
            "candidates": [
                {
                    "candidate_id": "candidate-a",
                    "strategy": "serial",
                    "revision": args["revision"],
                    "schema_digests": args["schema_digests"],
                    "predictions": {
                        "quality": {
                            "value": 0.99,
                            "confidence": 0.99,
                            "rationale": "GENERATOR_SELF_SCORE",
                        }
                    },
                }
            ],
        }
    )
    prepared = prepare_plan_revision(child, PlanRevision.model_validate(args["revision"]))
    graph = plan_to_dict(plan_from_dict(prepared.metadata["plan"]))
    graph["metadata"]["selected_candidate_id"] = "UNTRUSTED_WINNER"
    state = SimpleNamespace(
        setup=setup,
        child=child,
        config=config,
        candidates=candidate_set,
        graphs={"candidate-a": graph},
        requests=[],
        options=[],
        dispatched=dispatched,
        transform=None,
        response_transform=None,
        after_request=None,
        record_usage=True,
        ledger_transform=None,
        timeout=False,
    )
    real_client = openai.OpenAI

    def handle(request):
        body = json.loads(request.content)
        payload = json.loads(body["input"][1]["content"])
        state.requests.append((request, payload, body))
        if state.timeout:
            setup.store.update(
                setup.run.run_id,
                lambda _run, metadata: metadata.setdefault("model_requests", {}).update(
                    {"model-fixture-timeout": {"state": "unknown"}}
                ),
            )
            raise httpx.ReadTimeout("Controlled timeout", request=request)
        value = (
            _inventory(payload)
            if payload["task"] == "freeze_original_plan_obligations"
            else _review(payload)
        )
        if state.transform:
            state.transform(payload, value)
        if state.after_request:
            state.after_request(payload)
        raw = response(value)
        if state.response_transform:
            state.response_transform(raw)
        if state.record_usage:
            call_id = f"model-fixture-{len(state.requests)}"
            record = {
                "state": "completed",
                "model": "fixture-model",
                "purpose": "execution",
                "usage_key": "controlled-fixture",
                "reserved_units": 0,
                "request_digest": canonical_digest(body),
                "provider_response_id": raw["id"],
                "provider_response_digest": canonical_digest(raw),
                "model_identity_verified": True,
                "observed_model": raw["model"],
            }
            if state.ledger_transform:
                state.ledger_transform(record)
            setup.store.update(
                setup.run.run_id,
                lambda _run, metadata: metadata.setdefault("model_requests", {}).update(
                    {call_id: record}
                ),
            )
        return httpx.Response(200, json=raw)

    def client(**kwargs):
        original = kwargs.pop("http_client")
        state.options.append(
            {
                **kwargs,
                "trust_env": original._trust_env,
                "follow_redirects": original.follow_redirects,
            }
        )
        original.close()
        return real_client(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handle))
        )

    monkeypatch.setattr(openai, "OpenAI", client)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("candidate review attempted business execution")

    monkeypatch.setattr(setup.bridge.orchestrator._tool_executor, "execute", forbidden)
    state.run = lambda: review_plan_candidates(
        state.setup.bridge,
        state.setup.store.get(setup.run.run_id),
        state.child,
        state.candidates,
        state.graphs,
    )
    return state


def test_inventory_freezes_before_candidate_exposure_and_sql_reopen_replays(candidate_review):
    state = candidate_review
    snapshots = []

    def observe(payload):
        if payload["task"] == "review_frozen_candidate_graphs":
            stored = state.setup.store.repository.get(state.child.run_id)
            context = next(iter(stored.metadata[KEY]["contexts"].values()))
            snapshots.append(copy.deepcopy(context["stages"]["inventory"]))

    state.after_request = observe
    report = state.run()
    assert report["status"] == "REVIEWED", report
    assert report["source"] == report["candidates"]["candidate-a"]["source"] == "model"
    assert report["scope"] == "remaining_child_contract"
    assert not any(
        report[key]
        for key in ("accepted", "verified", "business_completed", "full_parent_coverage")
    )
    assert len(state.requests) == 2
    assert snapshots[0]["state"] == "response_received"
    assert snapshots[0]["response_digest"] and snapshots[0]["model_receipts_digest"]
    first, second = (row[1] for row in state.requests)
    assert "candidate_graphs" not in first and "frozen_inventory" not in first
    assert first["original_request"] == second["original_request"]
    assert second["inventory_digest"] == report["inventory_digest"]
    assert all(
        marker not in json.dumps(row[1])
        for row in state.requests
        for marker in ("GENERATOR_SELF_SCORE", "UNTRUSTED_WINNER")
    )
    assert state.dispatched == ["unavailable"]
    for request, _payload, body in state.requests:
        assert request.headers["authorization"] == "Bearer " + state.setup.grant.model_token
        assert body["tools"] == [] and body["store"] is False
        assert "x-xcagi-verification-job" not in request.headers
        assert str(request.url).startswith(state.config.provider_url)
    assert all(
        option["max_retries"] == 0
        and option["trust_env"] is False
        and option["follow_redirects"] is False
        for option in state.options
    )
    repository = SQLAlchemyAgentRunRepository(
        session_factory=state.setup.actor.factory, auto_create=False
    )
    new_store = XiaoxBindingStore(repository)
    bridge = XiaoxToolBridge(new_store, state.setup.bridge.orchestrator)
    replay = review_plan_candidates(
        bridge,
        new_store.get(state.setup.run.run_id),
        repository.get(state.child.run_id),
        state.candidates,
        state.graphs,
    )
    assert replay == report
    assert len(state.requests) == 2
    persisted = json.dumps(repository.get(state.child.run_id).to_dict())
    assert (
        state.setup.grant.model_token not in persisted
        and state.setup.grant.mcp_token not in persisted
    )


@pytest.mark.parametrize(
    "variant,code",
    [
        ("source", "plan_review_source_fabricated"),
        ("missing_source", "plan_review_source_omitted"),
        ("duplicate", "plan_review_obligation_duplicate"),
        ("unknown", "plan_review_inventory_unknown"),
        ("child_context_only", "plan_review_inventory_incomplete"),
    ],
)
def test_inventory_refuses_fabrication_omission_and_unknown(candidate_review, variant, code):
    state = candidate_review

    def transform(_payload, value):
        if variant == "source":
            value["obligations"][0]["source"] = "This text never occurred in the original request"
        elif variant == "missing_source":
            value["source_coverage"].pop()
        elif variant == "duplicate":
            value["obligations"][1]["obligation_id"] = value["obligations"][0]["obligation_id"]
        elif variant == "unknown":
            value["obligations"][1]["applicability"] = "unknown"
        else:
            identity = value["obligations"][1]["source_id"]
            value["obligations"].pop(1)
            next(row for row in value["source_coverage"] if row["source_id"] == identity)[
                "status"
            ] = "context_only"

    state.transform = transform
    result = state.run()
    assert result["status"] == "BLOCKED" and result["error_code"] == code, result
    assert state.run() == result
    assert len(state.requests) == 1


@pytest.mark.parametrize(
    "variant,code",
    [
        ("omit", "plan_review_obligation_omitted"),
        ("node", "plan_review_node_fabricated"),
        ("scope", "plan_review_scope_changed"),
        ("outside", "plan_review_scope_changed"),
        ("candidate", "plan_review_candidate_omitted"),
        ("duplicate", "plan_review_duplicate_pair_invalid"),
        ("nan", "plan_review_contract_invalid"),
    ],
)
def test_judge_cannot_change_frozen_scope_or_invent_graph_evidence(candidate_review, variant, code):
    state = candidate_review

    def transform(payload, value):
        if payload["task"] != "review_frozen_candidate_graphs":
            return
        row = value["candidates"][0]
        if variant == "omit":
            row["coverage"].pop()
        elif variant == "node":
            row["coverage"][1]["node_ids"] = ["missing-node"]
        elif variant == "scope":
            row["coverage"][1].update(status="not_applicable", node_ids=[])
        elif variant == "outside":
            outside = next(
                item["obligation_id"]
                for item in payload["frozen_inventory"]["obligations"]
                if item["applicability"] == "outside_child"
            )
            next(item for item in row["coverage"] if item["obligation_id"] == outside).update(
                status="covered", node_ids=["lookup"]
            )
        elif variant == "candidate":
            row["candidate_id"] = "unknown-candidate"
        elif variant == "duplicate":
            value["semantic_duplicates"] = [
                {
                    "left": "candidate-a",
                    "right": "candidate-a",
                    "confidence": 0.7,
                    "reason": "Invalid self pair",
                }
            ]
        else:
            # JSON encoded as text permits a hostile nonfinite number to reach
            # the strict host parser rather than the HTTP encoder.
            row["quality"] = float("nan")

    state.transform = transform
    result = state.run()
    assert result["status"] == "BLOCKED" and result["error_code"] == code, result
    assert state.run() == result
    assert len(state.requests) == 2


def test_unknown_coverage_is_preserved_without_claiming_feasibility(candidate_review):
    state = candidate_review

    def transform(payload, value):
        if payload["task"] == "review_frozen_candidate_graphs":
            value["candidates"][0]["coverage"][1].update(status="unknown", node_ids=[])
            value["candidates"][0].update(quality=None, confidence=0.0)

    state.transform = transform
    report = state.run()
    assert report["status"] == "REVIEWED"
    row = report["candidates"]["candidate-a"]
    assert row["quality"] is None and row["confidence"] == 0
    assert row["coverage"][1]["status"] == "unknown"
    assert report["accepted"] is False


@pytest.mark.parametrize("variant", ["timeout", "usage_missing"])
def test_unconfirmed_request_is_durable_and_never_retried(candidate_review, variant):
    state = candidate_review
    state.timeout = variant == "timeout"
    state.record_usage = variant != "usage_missing"
    result = state.run()
    assert result["status"] == "BLOCKED"
    assert result["error_code"] in {
        "plan_review_transport_unconfirmed",
        "plan_review_usage_unconfirmed",
    }
    state.timeout = False
    state.record_usage = True

    # Even after another actor reconciles billing, a lost semantic response is
    # not automatically regenerated under a fresh candidate-set digest.
    def _reconcile_billing(_run, metadata):
        # Official settlement recomputes this flag from remaining unknown/reserved
        # rows; marking only request states completed would leave a stale hold.
        requests = metadata.get("model_requests") or {}
        for key, row in requests.items():
            if not str(key).startswith("fixture_inventory_"):
                row.update(state="completed")
        metadata["model_reconciliation_required"] = any(
            item.get("state") in {"reserved", "unknown"} for item in requests.values()
        )

    state.setup.store.update(state.setup.run.run_id, _reconcile_billing)
    state.candidates = state.candidates.model_copy(update={"context_digest": "2" * 64})
    assert state.run()["error_code"] == "plan_review_request_unconfirmed"
    assert len(state.requests) == 1


@pytest.mark.parametrize("variant", ["scope", "token", "endpoint", "deadline", "missing_config"])
def test_run_credentials_and_execution_deadline_are_required(candidate_review, variant):
    state = candidate_review
    if variant == "scope":
        state.config.scope_id = "other-run"
    elif variant == "token":
        state.config.provider_token = state.setup.grant.mcp_token
    elif variant == "endpoint":
        state.config.provider_url = "https://provider.example/v1"
    elif variant == "deadline":
        state.setup.store.update(
            state.setup.run.run_id,
            lambda _run, metadata: metadata.update(execution_deadline_at=time.time() - 1),
        )
    else:
        del state.setup.bridge.plan_review_config
    report = state.run()
    assert report["status"] == "BLOCKED" and report["error_code"]
    assert state.requests == []


def test_parent_progress_change_during_judgment_rejects_old_context(candidate_review):
    state = candidate_review

    def race(payload):
        if payload["task"] == "review_frozen_candidate_graphs":
            state.setup.store.update(
                state.setup.run.run_id,
                lambda _run, metadata: metadata["calls"]["original"].update(state="running"),
            )

    state.after_request = race
    report = state.run()
    assert (
        report["status"] == "BLOCKED" and report["error_code"] == "plan_review_context_changed"
    ), report
    assert len(state.requests) == 2


def test_cached_model_billing_evidence_cannot_be_replaced(candidate_review):
    state = candidate_review
    assert state.run()["status"] == "REVIEWED"
    with pytest.raises(ValueError, match="model request receipt identity cannot change"):
        state.setup.store.update(
            state.setup.run.run_id,
            lambda _run, metadata: metadata["model_requests"]["model-fixture-1"].update(
                model="changed-model"
            ),
        )
    assert len(state.requests) == 2


def test_stale_prepared_child_cannot_adopt_a_new_original_snapshot(candidate_review):
    state = candidate_review
    state.child = copy.deepcopy(state.child)
    state.child.metadata["plan"]["nodes"][0]["params"]["keyword"] = "another-business-input"
    assert state.run()["error_code"] == "plan_review_context_changed"
    assert state.requests == []


def test_cached_judgment_is_bound_to_complete_candidate_graph(candidate_review):
    state = candidate_review
    assert state.run()["status"] == "REVIEWED"
    state.graphs["candidate-a"]["nodes"][0]["params"]["keyword"] = "changed-candidate-input"
    result = state.run()
    assert result["status"] == "BLOCKED" and result["error_code"] == "plan_review_input_changed"
    assert len(state.requests) == 2


@pytest.mark.parametrize(
    "variant,code",
    [
        ("incomplete", "plan_review_response_incomplete"),
        ("function_call", "plan_review_output_invalid"),
    ],
)
def test_incomplete_or_executable_model_response_cannot_advance_inventory(
    candidate_review, variant, code
):
    state = candidate_review

    def raw_response(raw):
        if variant == "incomplete":
            raw["status"] = "incomplete"
        else:
            raw["output"] = [
                {
                    "type": "function_call",
                    "id": "fc-hostile",
                    "name": "execute_action",
                    "call_id": "forged",
                    "arguments": "{}",
                }
            ]

    state.response_transform = raw_response
    report = state.run()
    assert report["status"] == "BLOCKED" and report["error_code"] == code
    assert state.run() == report
    assert len(state.requests) == 1 and state.dispatched == ["unavailable"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("request_digest", "0" * 64),
        ("provider_response_id", "another-response"),
        ("provider_response_digest", "0" * 64),
        ("model_identity_verified", False),
        ("purpose", "verification"),
    ],
)
def test_completed_concurrent_receipt_cannot_stand_in_for_this_request(
    candidate_review, field, value
):
    state = candidate_review
    state.ledger_transform = lambda record: record.update({field: value})
    report = state.run()
    assert report["status"] == "BLOCKED" and report["error_code"] == "plan_review_usage_unconfirmed"
    assert len(state.requests) == 1


def test_unrelated_completed_request_in_same_window_is_not_bound_to_review(candidate_review):
    state = candidate_review

    def unrelated(_payload):
        state.setup.store.update(
            state.setup.run.run_id,
            lambda _run, metadata: metadata.setdefault("model_requests", {}).update(
                {
                    f"unrelated-{len(state.requests)}": {
                        "state": "completed",
                        "request_digest": "0" * 64,
                        "purpose": "execution",
                        "provider_response_id": "resp-fixture",
                        "model_identity_verified": True,
                    }
                }
            ),
        )

    state.after_request = unrelated
    assert state.run()["status"] == "REVIEWED"
    stored = state.setup.store.repository.get(state.child.run_id).metadata[KEY]
    stages = next(iter(stored["contexts"].values()))["stages"]
    assert all(
        len(row["model_request_ids"]) == 1
        and row["model_request_ids"][0].startswith("model-fixture-")
        for row in stages.values()
    )
    requests = state.setup.store.get(state.setup.run.run_id).metadata["model_requests"]
    assert {key for key in requests if str(key).startswith("model-fixture-")} == {
        "model-fixture-1",
        "model-fixture-2",
    }
    assert {key for key in requests if str(key).startswith("unrelated-")} == {
        "unrelated-1",
        "unrelated-2",
    }
    assert {"fixture_inventory_extract", "fixture_inventory_review"} <= set(requests)
    assert len(requests) == 6


def test_real_loopback_gateway_sql_and_wallet_keep_goal_verification_reserve(
    trusted_actor,
    monkeypatch,
    tmp_path,
):
    """Only upstream Responses text is controlled; HTTP, admission and billing run."""
    from fastapi import FastAPI

    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.agent_runtime.verification_budget import (
        initialize_verification_budget,
        verification_reserve,
    )
    from app.application.enterprise_cognition.goals import GoalService
    from app.infrastructure.billing import model_usage as ledger
    from app.infrastructure.xiaox.local_server import LocalRuntimeServer
    from app.infrastructure.xiaox.model_gateway import MODEL_PATH, router
    from app.infrastructure.xiaox.policy import ModelRoute
    from tests.test_application.test_enterprise_goals import Projections, definition
    from tests.test_application.test_xiaox_tools import _bind_goal

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_XIAOX_MAX_MODEL_CALLS", "5")
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    monkeypatch.setenv("MODEL_USAGE_WALLET_REQUIRED", "1")
    actor = trusted_actor(permissions=["customer.view", "customer.edit"])
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    parent = AgentRun(str(actor.user_id), "查询原任务数据并独立验证结果", status="running")
    # Persist a real host goal with the existing controlled projection fixture.
    # The original enterprise gate still checks its owner, tenant, Mod and hash.
    enterprise_goal = GoalService(actor.factory, projections=Projections()).create(
        definition(objective="核对成都订单 42 的剩余待发数量"),
        tenant_id=actor.tenant_id,
        actor_id=str(actor.user_id),
        mod_id=str(actor.context.get("mod_id") or ""),
    )
    request_digest = canonical_digest(
        {
            "goal": enterprise_goal["binding_sha256"],
            "message": parent.message,
            "task_id": parent.run_id,
        }
    )
    constraints = {
        "objective": enterprise_goal["objective"],
        "entity_type": enterprise_goal["entity_type"],
        "entity_id": enterprise_goal["entity_id"],
        "goal_binding_sha256": enterprise_goal["binding_sha256"],
        "request_sha256": request_digest,
        "requires_approval": True,
        "service_region": "成都",
        "response_language": "中文",
    }
    parent.metadata.update(
        runtime_context={
            **actor.context,
            "enterprise_cognition": {"goal": enterprise_goal, "request_sha256": request_digest},
            "_runtime_goal_constraints": constraints,
        },
        ai_cost_budget_units=200,
    )
    _bind_goal(parent)
    repository.save(parent)
    store = XiaoxBindingStore(repository)
    route = ModelRoute(
        base_url="http://127.0.0.1:19999/v1",
        model="wg06-controlled-model",
        provider_id="wg06-fixture",
        upstream_vendor="local",
        context_window=32000,
        max_output_tokens=8000,
        max_model_calls=5,
    )
    grant = store.create(parent.run_id, runtime_config=route.runtime_identity())
    bridge = XiaoxToolBridge(
        store,
        AgentOrchestrator(
            repository=repository,
            tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute),
        ),
    )
    setup = SimpleNamespace(store=store, run=parent, grant=grant, bridge=bridge)
    ledger.set_model_wallet_balance(str(actor.user_id), 200)
    child, args, dispatched, _notifications = _failed_native_child(setup, monkeypatch)
    baseline_dispatches = list(dispatched)

    def execution_budget(run, metadata):
        initialize_verification_budget(
            run, metadata, context_window=route.context_window, max_model_calls=5, total_seconds=90
        )
        metadata.update(
            active_phase="execution",
            deadline_at=time.time() + 90,
            execution_deadline_at=time.time() + 65,
        )

    store.update(parent.run_id, execution_budget)
    reserved = verification_reserve(store.get(parent.run_id).metadata)
    original_spend = int(store.get(parent.run_id).run.metadata.get("ai_cost_units_total") or 0)
    assert reserved == (1, 32)
    ledger.set_model_wallet_balance(str(actor.user_id), 200)
    prepared = prepare_plan_revision(child, PlanRevision.model_validate(args["revision"]))
    graphs = {"candidate-a": plan_to_dict(plan_from_dict(prepared.metadata["plan"]))}
    candidates = CandidateSet.model_validate(
        {
            "context_digest": "1" * 64,
            "candidates": [
                {
                    "candidate_id": "candidate-a",
                    "strategy": "serial",
                    "revision": args["revision"],
                    "schema_digests": args["schema_digests"],
                }
            ],
        }
    )
    outbound, raw_responses = [], []

    def controlled_upstream(request):
        body = json.loads(request.content)
        assert body["tools"] == [] and body["store"] is False
        assert body["model"] == route.model
        payload = json.loads(body["input"][1]["content"])
        assert payload["host_constraints"] == constraints
        assert (
            payload["source_catalogue"]["host:constraints"]
            == goal_source_catalogue(parent.metadata["runtime_goal_contract"])["host:constraints"]
        )
        assert list(payload["source_catalogue"]).count("host:constraints") == 1
        if payload["task"] == "review_frozen_candidate_graphs":
            frozen_host = next(
                item
                for item in payload["frozen_inventory"]["obligations"]
                if item["source_id"] == "host:constraints"
            )
            assert frozen_host["kind"] == "constraint"
            assert frozen_host["applicability"] == "remaining_child"
            assert frozen_host["source"] == payload["source_catalogue"]["host:constraints"]["text"]
        # The original wallet already holds the model ceiling before upstream I/O.
        assert ledger.get_model_wallet(str(actor.user_id))["balance_units"] < 200 - len(outbound)
        outbound.append(body)
        result = (
            _inventory(payload)
            if payload["task"] == "freeze_original_plan_obligations"
            else _review(payload)
        )
        raw = response(result)
        raw.update(id=f"resp-wg06-{len(outbound)}", model=route.response_model)
        raw_responses.append(raw)
        return httpx.Response(200, json=raw)

    app = FastAPI()
    app.state.xiaox_binding_store = store
    app.state.xiaox_model_route = route
    app.state.xiaox_run_id = parent.run_id
    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(controlled_upstream), **kwargs
    )
    app.include_router(router)
    with LocalRuntimeServer(app) as server:
        bridge.plan_review_config = SimpleNamespace(
            scope_id=hashlib.sha256(parent.run_id.encode()).hexdigest(),
            model=route.model,
            provider_url=server.url + MODEL_PATH.removesuffix("/responses"),
            provider_token=grant.model_token,
            context_window=route.context_window,
            auto_compact_token_limit=route.context_window - route.max_output_tokens,
            timeout_seconds=30,
            turn_timeout_seconds=60,
        )
        report = review_plan_candidates(bridge, store.get(parent.run_id), child, candidates, graphs)
        assert report["status"] == "REVIEWED", report
        assert len(outbound) == 2 and dispatched == baseline_dispatches
        current = store.get(parent.run_id)
        assert verification_reserve(current.metadata) == reserved
        requests = current.metadata["model_requests"]
        inventory = {
            key: row for key, row in requests.items() if str(key).startswith("fixture_inventory_")
        }
        review = {key: row for key, row in requests.items() if key not in inventory}
        assert set(inventory) == {"fixture_inventory_extract", "fixture_inventory_review"}
        assert len(review) == 2
        assert len(requests) == len(current.run.llm_calls) == 4
        assert all(
            row["purpose"] == "execution" and row["state"] == "completed"
            for row in requests.values()
        )
        assert {row["provider_response_digest"] for row in review.values()} == {
            canonical_digest(raw) for raw in raw_responses
        }
        assert {row["request_digest"] for row in review.values()} == {
            canonical_digest(body) for body in outbound
        }
        billed = ledger.list_model_usage_entries(run_id=parent.run_id)
        assert len(billed) == 2 and all(
            row["metadata"]["usage_status"] == "settled" for row in billed
        )
        actual = sum(row["cost_units"] for row in billed)
        assert original_spend + actual == current.run.metadata["ai_cost_units_total"]
        assert ledger.get_model_wallet(str(actor.user_id))["balance_units"] == 200 - actual
        # Third execution request cannot spend the one remaining goal-verifier call.
        with httpx.Client(trust_env=False) as client:
            exhausted = client.post(
                server.url + MODEL_PATH,
                headers={"authorization": "Bearer " + grant.model_token},
                json={"model": route.model, "input": "another execution request"},
            )
            wrong_audience = client.post(
                server.url + MODEL_PATH,
                headers={"authorization": "Bearer " + grant.mcp_token},
                json={"model": route.model, "input": "wrong grant"},
            )
        assert exhausted.status_code == 429 and wrong_audience.status_code == 403
        assert (
            len(outbound) == 2
            and verification_reserve(store.get(parent.run_id).metadata) == reserved
        )
        reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory, auto_create=False)
        reopened_store = XiaoxBindingStore(reopened)
        replay = review_plan_candidates(
            XiaoxToolBridge(reopened_store, bridge.orchestrator),
            reopened_store.get(parent.run_id),
            reopened.get(child.run_id),
            candidates,
            graphs,
        )
        assert replay == report and len(outbound) == 2
