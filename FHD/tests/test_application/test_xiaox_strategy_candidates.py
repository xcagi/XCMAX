"""Candidate review uses the original SQL task and never executes an alternative."""

from __future__ import annotations

import copy
import json

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.plan_revision import PlanRevision, goal_digest
from app.application.agent_orchestrator.redecomposition import (
    recovery_learning_candidate,
    recovery_learning_metadata,
    reserve_redecomposition_attempt,
)
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_plan_revisions import _failed_native_child
from tests.test_application.test_xiaox_tools import _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def _candidate(args, identity="path-a", *, keyword=None, rename=False):
    candidate = {
        "candidate_id": identity,
        "approach": f"Investigate available customer sources using {identity}",
        "revision": copy.deepcopy(args["revision"]),
        "schema_digests": copy.deepcopy(args["schema_digests"]),
    }
    revision = candidate["revision"]
    if keyword is not None:
        revision["nodes"][0]["params"]["keyword"] = keyword
    if rename:
        names = {node["node_id"]: f"renamed_{node['node_id']}" for node in revision["nodes"]}
        for node in revision["nodes"]:
            node["node_id"] = names[node["node_id"]]
            node["depends_on"] = [names[source] for source in node["depends_on"]]
        revision["replacements"] = {
            source: [names[target] for target in targets]
            for source, targets in revision["replacements"].items()
        }
        revision["output_sources"] = {
            source: names[target] for source, target in revision["output_sources"].items()
        }
        revision["contracts"] = {
            names[name]: contract for name, contract in revision["contracts"].items()
        }
        candidate["schema_digests"] = {
            names[name]: digest for name, digest in candidate["schema_digests"].items()
        }
    return candidate


def _batch(setup, candidates, *, batch_id="batch-1"):
    context = setup.bridge.invoke(
        setup.grant.mcp_token, "task_recovery_context", {"call_id": "original"}
    )
    return {
        "call_id": "original",
        "batch": {
            "batch_id": batch_id,
            "context_digest": context["strategies"]["context_digest"],
            "candidates": candidates,
        },
    }


def _propose(setup, arguments):
    return setup.bridge.invoke(setup.grant.mcp_token, "propose_task_strategies", arguments)


def _select(setup, args, identity="path-a", **extra):
    return setup.bridge.invoke(
        setup.grant.mcp_token,
        "revise_task_plan",
        {
            **args,
            "strategy_candidate_id": identity,
            "selection_reason": "This candidate preserves the original goal and available inputs.",
            **extra,
        },
    )


def _ledger(setup, child):
    return copy.deepcopy(setup.store.repository.get(child.run_id).metadata["strategy_candidates"])


def test_candidate_tool_is_discovered_on_original_bridge(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, _, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    before = setup.store.repository.get(child.run_id).to_dict()
    tools = {tool.name: tool for tool in setup.bridge.list_tool_definitions(setup.grant.mcp_token)}
    assert "propose_task_strategies" in tools
    context = setup.bridge.invoke(
        setup.grant.mcp_token, "task_recovery_context", {"call_id": "original"}
    )
    assert len(context["strategies"]["context_digest"]) == 64
    assert setup.store.repository.get(child.run_id).to_dict() == before
    assert dispatched == ["unavailable"] and notifications == []


def test_two_candidates_select_one_then_reopen_original_sql_and_execute_once(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    old_receipt = child.tool_calls[0].to_dict()
    proposal = _batch(setup, [_candidate(args), _candidate(args, "path-b", keyword="directory")])
    result = _propose(setup, proposal)
    assert result["success"] is True
    assert [(row["candidate_id"], row["status"]) for row in result["candidates"]] == [
        ("path-a", "viable"),
        ("path-b", "viable"),
    ]
    prepared = setup.store.repository.get(child.run_id)
    assert prepared.metadata["plan"] == child.metadata["plan"]
    assert prepared.tool_calls[0].to_dict() == old_receipt
    assert not (prepared.metadata.get("plan_revision") or {}).get("attempts")
    assert dispatched == ["unavailable"] and notifications == []
    source_ledger = _ledger(setup, child)

    fresh = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
    setup.bridge = XiaoxToolBridge(
        XiaoxBindingStore(fresh),
        AgentOrchestrator(repository=fresh, tool_executor=setup.bridge.orchestrator._tool_executor),
    )
    selected = _select(setup, args)
    assert selected["revision_committed"] is True and selected["verified"] is False
    continued = setup.bridge.orchestrator.execute_dispatched_run(child.run_id)
    assert continued.status == "completed", continued.error
    assert continued.tool_calls[0].to_dict() == old_receipt
    assert continued.metadata["strategy_candidates"] == source_ledger
    history = continued.metadata["plan_revision"]["history"][-1]
    assert history["selected_strategy"]["candidate_id"] == "path-a"
    assert history["selected_strategy"]["batch_id"] == "batch-1"
    assert history["selected_strategy"]["context_digest"] == proposal["batch"]["context_digest"]
    receipt = setup.bridge.invoke(setup.grant.mcp_token, "task_evidence", {"call_id": "original"})
    assert receipt["verified"] is True
    persisted = fresh.get(child.run_id)
    quality = json.loads(recovery_learning_metadata(persisted)["recovery_strategy_quality"])
    assert quality["counts"]["total"] == 2
    assert quality["counts"]["committed"] == 1
    assert quality["observed_outcome"] == "verified_local_effect"
    verified_calls = sorted(call.call_id for call in persisted.tool_calls[1:])
    assert quality["verified_replacement_call_ids"] == verified_calls
    assert quality["automatically_applied"] is False
    learning = recovery_learning_candidate(persisted)
    assert learning["source"]["verified_replacement_call_ids"] == verified_calls
    assert learning["stage"] == "proposed" and learning["acceptance"] == "BLOCKED"
    assert learning["blocked_reason"] == "independent_holdout_and_release_authority_required"
    assert learning["automatically_applied"] is False
    assert fresh.get(setup.run.run_id).status == "running"
    assert dispatched == ["unavailable", "lookup", "refine"]
    replay = _select(setup, args)
    assert replay["replayed"] is True
    assert dispatched == ["unavailable", "lookup", "refine"]
    assert len(fresh.get(child.run_id).metadata["plan_revision"]["history"]) == 1


def test_renaming_nodes_does_not_create_a_second_strategy(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    result = _propose(
        setup, _batch(setup, [_candidate(args), _candidate(args, "copy", rename=True)])
    )
    original, duplicate = result["candidates"]
    assert original["status"] == "viable"
    assert duplicate["status"] == "rejected"
    assert "duplicate" in duplicate["error_code"]
    assert len(_ledger(setup, child)["batches"][0]["candidates"]) == 2
    assert dispatched == ["unavailable"] and notifications == []


@pytest.mark.parametrize(
    "defect,code",
    [
        ("goal", "goal_changed"),
        ("schema", "schema_changed"),
        ("authority", "identity_override"),
        ("output", "incompatible_output"),
        ("risk", "revision_policy_mismatch"),
    ],
)
def test_bad_candidate_is_archived_without_changing_original_task(
    bridge_setup, monkeypatch, defect, code
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    bad = _candidate(args, "invalid")
    if defect == "goal":
        bad["revision"]["goal_digest"] = "0" * 64
    elif defect == "schema":
        bad["schema_digests"]["lookup"] = "0" * 64
    elif defect == "authority":
        bad["revision"]["nodes"][0]["params"]["tenant_id"] = 999
    elif defect == "output":
        bad["revision"]["contracts"]["refine"]["output_schema"] = {"type": "string"}
    else:
        bad["revision"]["nodes"][0]["risk"] = "high"
    result = _propose(setup, _batch(setup, [bad, _candidate(args)]))
    rejected, valid = result["candidates"]
    assert rejected["status"] == "rejected" and rejected["error_code"] == code
    assert valid["status"] == "viable"
    saved = setup.store.repository.get(child.run_id)
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert saved.tool_calls[0].to_dict() == child.tool_calls[0].to_dict()
    assert not (saved.metadata.get("plan_revision") or {}).get("attempts")
    assert dispatched == ["unavailable"] and notifications == []


def test_batch_ack_replay_after_repository_reopen_retains_exact_evidence(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    arguments = _batch(setup, [_candidate(args)])
    first = _propose(setup, arguments)
    frozen = _ledger(setup, child)
    fresh = SQLAlchemyAgentRunRepository(session_factory=setup.actor.factory, auto_create=False)
    setup.bridge = XiaoxToolBridge(XiaoxBindingStore(fresh), AgentOrchestrator(repository=fresh))
    replay = _propose(setup, arguments)
    assert replay["replayed"] is True
    assert replay["candidates"] == first["candidates"]
    assert fresh.get(child.run_id).metadata["strategy_candidates"] == frozen
    assert dispatched == ["unavailable"] and notifications == []


def test_reusing_batch_identity_with_other_payload_cannot_rewrite_evidence(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    arguments = _batch(setup, [_candidate(args)])
    _propose(setup, arguments)
    frozen = _ledger(setup, child)
    arguments["batch"]["candidates"][0]["revision"]["nodes"][0]["params"]["keyword"] = "other"
    with pytest.raises(XiaoxBindingError):
        _propose(setup, arguments)
    assert _ledger(setup, child) == frozen
    assert dispatched == ["unavailable"] and notifications == []


@pytest.mark.parametrize("reason", ["", "  "])
def test_candidate_selection_requires_actual_comparison_reason(bridge_setup, monkeypatch, reason):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    with pytest.raises(XiaoxBindingError) as failure:
        _select(setup, args, selection_reason=reason)
    assert failure.value.code == "strategy_selection_required"
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_existing_candidate_catalog_cannot_be_bypassed_by_legacy_submission(
    bridge_setup, monkeypatch
):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    with pytest.raises(XiaoxBindingError) as failure:
        setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert failure.value.code == "strategy_selection_required"
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


@pytest.mark.parametrize("field", ["revision", "schema_digests"])
def test_selection_cannot_substitute_an_unreviewed_candidate(bridge_setup, monkeypatch, field):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    changed = copy.deepcopy(args)
    if field == "revision":
        changed[field]["nodes"][0]["params"]["keyword"] = "unreviewed"
    else:
        changed[field]["lookup"] = "0" * 64
    with pytest.raises(XiaoxBindingError) as failure:
        _select(setup, changed)
    assert failure.value.code == "strategy_selection_mismatch"
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_rejected_candidate_cannot_be_selected(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    candidate = _candidate(args)
    candidate["schema_digests"]["lookup"] = "0" * 64
    _propose(setup, _batch(setup, [candidate]))
    with pytest.raises(XiaoxBindingError) as failure:
        _select(setup, args)
    assert failure.value.code == "strategy_candidate_rejected"
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_context_from_superseded_original_plan_cannot_reserve_a_batch(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    arguments = _batch(setup, [_candidate(args)])
    committed = setup.bridge.invoke(setup.grant.mcp_token, "revise_task_plan", args)
    assert committed["revision_committed"] is True
    current = setup.store.repository.get(child.run_id)
    assert current.metadata["plan_revision"]["version"] == 1
    with pytest.raises(XiaoxBindingError) as failure:
        _propose(setup, arguments)
    assert failure.value.code == "strategy_context_stale"
    saved = setup.store.repository.get(child.run_id)
    assert not saved.metadata.get("strategy_candidates")
    assert saved.metadata["plan"] == current.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == [True]


def test_new_original_failure_observation_invalidates_reviewed_candidate(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    previous = setup.store.repository.get(child.run_id)
    observed = copy.deepcopy(previous)
    observed.steps[0].observations.append(
        {"source": "reconciliation", "fact": "Original customer source remains unavailable"}
    )
    assert setup.store.repository.save_if_unchanged(observed, previous)
    with pytest.raises(XiaoxBindingError) as failure:
        _select(setup, args)
    assert failure.value.code == "strategy_context_stale"
    saved = setup.store.repository.get(child.run_id)
    assert saved.steps[0].observations == observed.steps[0].observations
    assert saved.metadata["strategy_candidates"] == previous.metadata["strategy_candidates"]
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_revocation_after_review_never_activates_a_candidate(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    frozen = _ledger(setup, child)
    setup.store.close(setup.run.run_id, reason="cancelled")
    with pytest.raises(XiaoxBindingError):
        _select(setup, args)
    saved = setup.store.repository.get(child.run_id)
    assert saved.metadata["strategy_candidates"] == frozen
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_changed_capability_scope_invalidates_reviewed_candidate(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    setup.store.update(
        setup.run.run_id,
        lambda _run, metadata: metadata.update(allowed_actions=["customers.query"]),
    )
    with pytest.raises(XiaoxBindingError) as failure:
        _select(setup, args)
    assert failure.value.code == "strategy_context_stale"
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_current_employee_gate_can_reject_a_previously_viable_candidate(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    checked = []

    def revoked(tool, action, params):
        checked.append((tool, action))
        return {"ok": False, "reason": "The original employee action was revoked"}

    setup.bridge.gate = revoked
    with pytest.raises(XiaoxBindingError) as failure:
        _select(setup, args)
    assert failure.value.code == "gate_denied"
    assert checked == [("customers", "query")]
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_stale_worker_save_preserves_candidates_in_original_sql(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    stale = setup.store.repository.get(child.run_id)
    _propose(setup, _batch(setup, [_candidate(args)]))
    frozen = _ledger(setup, child)
    stale.metadata["diagnostic_note"] = "a late original worker observation"
    setup.store.repository.save(stale)
    assert _ledger(setup, child) == frozen
    assert dispatched == ["unavailable"] and notifications == []


def test_candidate_result_rewrite_is_rejected_at_original_sql_cas(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    original = setup.store.repository.get(child.run_id)
    altered = copy.deepcopy(original)
    altered.metadata["strategy_candidates"]["batches"][0]["results"][0]["status"] = "rejected"
    with pytest.raises(ValueError):
        setup.store.repository.save_if_unchanged(altered, original)
    assert _ledger(setup, child) == original.metadata["strategy_candidates"]
    assert dispatched == ["unavailable"] and notifications == []


def test_unbound_probe_claim_is_not_independent_preview_evidence(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    candidate = _candidate(args)
    candidate["evidence_call_ids"] = ["invented-probe-from-another-task"]
    result = _propose(setup, _batch(setup, [candidate]))
    [record] = result["candidates"]
    assert record["status"] == "rejected"
    assert "evidence" in record["error_code"]
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


def test_unknown_original_effect_remains_unreplaceable(bridge_setup, monkeypatch):
    setup = bridge_setup
    dispatched = []
    spec = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "customers", "action": "query"}
    )["capability"]

    def uncertain(tool, action, params):
        dispatched.append((tool, action))
        return {
            "success": False,
            "error_code": "timeout",
            "execution": {"outcome": "unknown"},
        }

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", uncertain
    )
    receipt = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {"tool_id": "customers", "action": "query", "params": {}, "call_id": "original"},
    )
    child = setup.store.repository.get(receipt["run_id"])
    revision = {
        "base_version": 0,
        "goal_digest": goal_digest(child),
        "reason": "Try another source",
        "replacements": {"action": ["replacement"]},
        "output_sources": {"action": "replacement"},
        "nodes": [
            {
                "node_id": "replacement",
                "tool_id": "customers",
                "action": "query",
                "params": {"keyword": "alternative"},
                "risk": spec["risk"],
                "idempotent": spec["idempotent"],
            }
        ],
        "contracts": {
            "replacement": copy.deepcopy(
                child.metadata["plan"]["metadata"]["node_contracts"]["action"]
            )
        },
    }
    candidate = _candidate(
        {"revision": revision, "schema_digests": {"replacement": spec["schema_digest"]}}
    )
    with pytest.raises(XiaoxBindingError) as failure:
        _propose(
            setup,
            {
                "call_id": "original",
                "batch": {
                    "batch_id": "unreconciled-alternative",
                    "context_digest": "0" * 64,
                    "candidates": [candidate],
                },
            },
        )
    assert failure.value.code == "reconciliation_required"
    assert dispatched == [("customers", "query")]
    saved = setup.store.repository.get(child.run_id)
    assert saved.metadata["plan"] == child.metadata["plan"]
    assert not saved.metadata.get("strategy_candidates")


def test_parent_spend_within_budget_does_not_expire_review_or_selection(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    setup.store.update(
        setup.run.run_id,
        lambda parent, _metadata: parent.metadata.update(
            ai_cost_budget_units=100, ai_cost_units_total=1
        ),
    )
    arguments = _batch(setup, [_candidate(args)])
    setup.store.update(
        setup.run.run_id, lambda parent, _metadata: parent.metadata.update(ai_cost_units_total=2)
    )
    result = _propose(setup, arguments)
    assert result["candidates"][0]["status"] == "viable"
    setup.store.update(
        setup.run.run_id, lambda parent, _metadata: parent.metadata.update(ai_cost_units_total=3)
    )
    selected = _select(setup, args)
    assert selected["revision_committed"] is True
    assert setup.store.repository.get(setup.run.run_id).metadata["ai_cost_units_total"] == 3
    assert setup.store.repository.get(child.run_id).metadata["plan_revision"]["version"] == 1
    assert dispatched == ["unavailable"] and notifications == [True]


@pytest.mark.parametrize("stage", ["proposal", "selection"])
def test_exhausted_current_parent_budget_still_rejects_candidate(bridge_setup, monkeypatch, stage):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    setup.store.update(
        setup.run.run_id,
        lambda parent, _metadata: parent.metadata.update(
            ai_cost_budget_units=100, ai_cost_units_total=1
        ),
    )
    arguments = _batch(setup, [_candidate(args)])
    if stage == "selection":
        assert _propose(setup, arguments)["candidates"][0]["status"] == "viable"
    setup.store.update(
        setup.run.run_id, lambda parent, _metadata: parent.metadata.update(ai_cost_units_total=100)
    )
    if stage == "proposal":
        [result] = _propose(setup, arguments)["candidates"]
        assert result["status"] == "rejected" and result["error_code"] == "budget_exceeded"
    else:
        with pytest.raises(XiaoxBindingError) as failure:
            _select(setup, args)
        assert failure.value.code == "budget_exceeded"
    assert setup.store.repository.get(child.run_id).metadata["plan"] == child.metadata["plan"]
    assert dispatched == ["unavailable"] and notifications == []


@pytest.mark.parametrize("cause", ["changed_context", "expired"])
def test_interrupted_stale_preview_is_closed_before_fresh_batch_without_refund(
    bridge_setup, monkeypatch, cause
):
    from app.infrastructure.xiaox import strategy_proposals

    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    arguments = _batch(setup, [_candidate(args)])

    def interrupted(*_args, **_kwargs):
        raise RuntimeError("preview process stopped after durable reservation")

    with monkeypatch.context() as interruption:
        interruption.setattr(
            "app.infrastructure.xiaox.plan_revisions.preflight_revision", interrupted
        )
        with pytest.raises(RuntimeError, match="preview process stopped"):
            _propose(setup, arguments)
    [reserved] = _ledger(setup, child)["batches"]
    assert reserved["results"] is None
    if cause == "changed_context":
        setup.store.update(
            setup.run.run_id,
            lambda _parent, metadata: metadata.update(allowed_actions=["customers.query"]),
        )
        error_code = "strategy_context_stale"
    else:
        original_expired = strategy_proposals._expired
        monkeypatch.setattr(
            strategy_proposals,
            "_expired",
            lambda record: record["batch_id"] == "batch-1" or original_expired(record),
        )
        error_code = "strategy_context_expired"
    fresh = _batch(setup, [_candidate(args, "fresh-path")], batch_id="batch-2")
    result = _propose(setup, fresh)
    assert result["candidates"][0]["status"] == "viable"
    ledger = _ledger(setup, child)
    old = ledger["batches"][0]
    assert {key: value for key, value in old.items() if key != "results"} == {
        key: value for key, value in reserved.items() if key != "results"
    }
    [stale] = old["results"]
    assert stale["status"] == "stale" and stale["error_code"] == error_code
    assert stale["fingerprint"] == ""
    replay = _propose(setup, arguments)
    assert replay["replayed"] is True and replay["candidates"] == old["results"]
    recovery = setup.bridge.invoke(
        setup.grant.mcp_token, "task_recovery_context", {"call_id": "original"}
    )["strategies"]
    assert recovery["limits"]["rounds_used"] == 2
    assert recovery["limits"]["candidates_used"] == 2
    assert all(not batch["pending"] for batch in recovery["batches"])
    with pytest.raises(XiaoxBindingError) as failure:
        _propose(
            setup,
            {
                "call_id": "original",
                "batch": {
                    "batch_id": "no-refund",
                    "context_digest": recovery["context_digest"],
                    "candidates": [_candidate(args, "third-path", keyword="third-source")],
                },
            },
        )
    assert failure.value.code == "strategy_no_progress"
    assert _ledger(setup, child) == ledger
    assert dispatched == ["unavailable"] and notifications == []


def test_selected_lost_ack_replay_requires_original_schema_and_attempt(bridge_setup, monkeypatch):
    setup = bridge_setup
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)
    _propose(setup, _batch(setup, [_candidate(args)]))
    previous = setup.store.repository.get(child.run_id)
    reserved = copy.deepcopy(previous)
    reserve_redecomposition_attempt(
        reserved,
        attempt_id=args["attempt_id"],
        expected_version=0,
        proposal=PlanRevision.model_validate(args["revision"]).model_dump(mode="json"),
    )
    assert setup.store.repository.save_if_unchanged(reserved, previous)
    selected_args = {**args, "attempt_id": "committed-alternative"}
    assert _select(setup, selected_args)["revision_committed"] is True
    committed = setup.store.repository.get(child.run_id)
    substituted = copy.deepcopy(selected_args)
    substituted["schema_digests"]["lookup"] = "0" * 64
    with pytest.raises(XiaoxBindingError) as failure:
        _select(setup, substituted)
    assert failure.value.code == "strategy_selection_mismatch"
    with pytest.raises(XiaoxBindingError) as wrong_attempt:
        _select(setup, args)
    assert wrong_attempt.value.code == "strategy_selection_mismatch"
    assert _select(setup, selected_args)["replayed"] is True
    assert setup.store.repository.get(child.run_id).to_dict() == committed.to_dict()
    assert dispatched == ["unavailable"] and notifications == [True]
