"""Untrusted alternatives cannot refill search budgets or rewrite original evidence."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.application.agent_orchestrator.redecomposition import reserve_redecomposition_attempt
from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.strategy_candidates import (
    CANDIDATE_TTL_SECONDS,
    StrategyBatch,
    StrategyCandidate,
    StrategyCandidateError,
    batch_expired,
    candidate_limits,
    complete_batch,
    find_candidate,
    load_candidate_state,
    protect_candidate_evidence,
    reserve_batch,
    strategy_selection_for_revision,
    validate_strategy_selection,
)
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

CONTEXT, PROGRESS = "a" * 64, "b" * 64


def original():
    run = AgentRun("owner", "Find the requested customer", status="failed")
    run.steps = [AgentStep("source", "customers", "query", status="failed")]
    run.metadata["plan"] = {"nodes": [{"node_id": "source"}]}
    return run


def proposal(identity="first", *, parent="", version=0):
    return {
        "candidate_id": identity,
        "parent_candidate_id": parent,
        "approach": "Use another authorized source",
        "revision": {
            "base_version": version,
            "goal_digest": "c" * 64,
            "reason": "The original source is unavailable",
            "replacements": {"source": [identity]},
            "output_sources": {"source": identity},
            "nodes": [{"node_id": identity, "tool_id": "customers", "action": "query"}],
            "contracts": {
                identity: {"goal_refs": ["source"], "acceptance": ["original"], "output_schema": {}}
            },
        },
        "schema_digests": {identity: "d" * 64},
    }


def batch(identity="batch-1", *, candidates=None, context=CONTEXT, finish=False):
    return StrategyBatch.model_validate(
        {
            "batch_id": identity,
            "context_digest": context,
            "candidates": candidates or [proposal()],
            "finish": finish,
        }
    )


def settle(run, item=None, *, context=CONTEXT, progress=PROGRESS):
    item = item or batch()
    reserve_batch(run, item, context, progress)
    return complete_batch(
        run,
        item.batch_id,
        [
            {"candidate_id": candidate.candidate_id, "status": "eligible"}
            for candidate in item.candidates
        ],
    )


def blocked(code, action):
    with pytest.raises(StrategyCandidateError) as exc:
        action()
    assert exc.value.code == code


@pytest.mark.parametrize(
    "defect", ["extra", "nan", "infinity", "coercion", "schema", "blank", "duplicates"]
)
def test_untrusted_proposals_are_strict_finite_and_bound(defect):
    value = proposal()
    if defect == "extra":
        value["approved"] = True
    elif defect in {"nan", "infinity"}:
        value["revision"]["nodes"][0].setdefault("params", {})["nested"] = [
            float("nan" if defect == "nan" else "inf")
        ]
    elif defect == "coercion":
        value["success_probability"] = "0.9"
    elif defect == "schema":
        value["schema_digests"] = {"another-node": "d" * 64}
    elif defect == "blank":
        value["approach"] = "  "
    else:
        value["evidence_call_ids"] = ["call", "call"]
    with pytest.raises(ValidationError):
        StrategyCandidate.model_validate(value)


def test_reservation_replays_after_later_plan_generation_without_new_work():
    run = original()
    completed = settle(run)
    snapshot = copy.deepcopy(run.to_dict())
    run.metadata["plan_revision"] = {"version": 1, "attempts": [{"attempt_id": "actual"}]}
    replay, repeated = reserve_batch(run, batch(), "e" * 64, "f" * 64)
    assert repeated and replay == completed
    assert run.metadata["strategy_candidates"] == snapshot["metadata"]["strategy_candidates"]
    changed = batch(candidates=[{**proposal(), "approach": "replace same proposal ID"}])
    blocked("strategy_batch_conflict", lambda: reserve_batch(run, changed, CONTEXT, PROGRESS))


def test_reservation_and_evaluation_do_not_execute_or_consume_revision_attempts():
    run = original()
    original_steps = copy.deepcopy(run.steps)
    pending, replay = reserve_batch(run, batch(), CONTEXT, PROGRESS)
    assert pending["results"] is None and not replay
    assert find_candidate(run, "first")["result"] is None
    assert run.steps == original_steps and run.tool_calls == []
    assert "plan_revision" not in run.metadata
    blocked("strategy_batch_pending", lambda: reserve_batch(run, batch("other"), CONTEXT, PROGRESS))
    result = complete_batch(run, "batch-1", [{"candidate_id": "first", "status": "pruned"}])
    assert result["results"][0]["status"] == "pruned"
    assert find_candidate(run, "first")["proposal"] == StrategyCandidate.model_validate(
        proposal()
    ).model_dump(mode="json")
    assert run.steps == original_steps and run.tool_calls == []


def test_context_and_plan_version_changes_require_new_evidence():
    run = original()
    before = run.to_dict()
    blocked("strategy_context_stale", lambda: reserve_batch(run, batch(), "f" * 64, PROGRESS))
    stale = batch(candidates=[proposal(version=1)])
    blocked("strategy_context_stale", lambda: reserve_batch(run, stale, CONTEXT, PROGRESS))
    assert run.to_dict() == before


@pytest.mark.parametrize(
    "status", ["completed", "succeeded", "cancelled", "paused", "rejected", "timed_out"]
)
def test_inactive_task_never_opens_a_search(status):
    run = original()
    run.status = status
    blocked("strategy_run_inactive", lambda: reserve_batch(run, batch(), CONTEXT, PROGRESS))
    assert "strategy_candidates" not in run.metadata


def test_no_progress_cap_survives_plan_version_and_context_changes():
    run = original()
    settle(run)
    run.metadata["plan_revision"] = {"version": 1}
    settle(
        run,
        batch("second", candidates=[proposal("second", version=1)], context="e" * 64),
        context="e" * 64,
    )
    run.metadata["plan_revision"] = {"version": 2}
    blocked(
        "strategy_no_progress",
        lambda: reserve_batch(
            run,
            batch("third", candidates=[proposal("third", version=2)], context="f" * 64),
            "f" * 64,
            PROGRESS,
        ),
    )
    assert candidate_limits(run)["candidates_used"] == 2


def test_lifetime_caps_do_not_reset_with_verified_progress():
    run = original()
    for index in range(4):
        settle(run, batch(str(index), candidates=[proposal(str(index))]), progress=str(index) * 64)
    assert candidate_limits(run)["remaining_rounds"] == 0
    blocked(
        "strategy_budget_exhausted", lambda: reserve_batch(run, batch("fifth"), CONTEXT, "e" * 64)
    )


@pytest.mark.parametrize("kind", ["spent", "attempts", "width"])
def test_dynamic_width_respects_original_money_and_attempt_envelopes(kind):
    run = original()
    assert candidate_limits(run)["max_candidates_per_batch"] == 3
    if kind == "spent":
        run.metadata.update(ai_cost_budget_units=10, ai_cost_units_total=10)
    elif kind == "attempts":
        run.metadata["plan_revision"] = {
            "attempts": [{"attempt_id": str(index)} for index in range(4)]
        }
    candidates = [proposal(str(index)) for index in range(4)] if kind == "width" else None
    blocked(
        "strategy_budget_exhausted",
        lambda: reserve_batch(run, batch(candidates=candidates), CONTEXT, PROGRESS),
    )


def test_lineage_refines_a_pruned_parent_but_cannot_bind_unknown_or_future_nodes():
    run = original()
    reserve_batch(run, batch(), CONTEXT, PROGRESS)
    complete_batch(
        run,
        "batch-1",
        [{"candidate_id": "first", "status": "pruned", "error_code": "insufficient_evidence"}],
    )
    next_batch = batch("refinement", candidates=[proposal("refined", parent="first")])
    settle(run, next_batch, progress="e" * 64)
    assert find_candidate(run, "refined")["depth"] == 1
    future = batch(
        "future", candidates=[proposal("child", parent="future-parent"), proposal("future-parent")]
    )
    blocked("strategy_parent_invalid", lambda: reserve_batch(run, future, CONTEXT, "f" * 64))
    duplicate = batch("reuse", candidates=[proposal("first")])
    blocked("strategy_candidate_reused", lambda: reserve_batch(run, duplicate, CONTEXT, "f" * 64))


def test_finish_stops_same_context_but_changed_environment_can_regenerate():
    run = original()
    settle(run, batch(finish=True))
    next_batch = batch("second", candidates=[proposal("second")])
    blocked("strategy_search_finished", lambda: reserve_batch(run, next_batch, CONTEXT, "e" * 64))
    next_batch.context_digest = "f" * 64
    reserve_batch(run, next_batch, "f" * 64, "e" * 64)
    assert candidate_limits(run)["rounds_used"] == 2


def test_preview_receipts_are_once_only_finite_and_exactly_bind_candidates():
    run = original()
    reserve_batch(run, batch(), CONTEXT, PROGRESS)
    for values in (
        [],
        [{"candidate_id": "other"}],
        [{"candidate_id": "first", "score": float("nan")}],
    ):
        blocked(
            "strategy_results_invalid", lambda values=values: complete_batch(run, "batch-1", values)
        )
    result = complete_batch(run, "batch-1", [{"candidate_id": "first", "status": "pruned"}])
    assert complete_batch(run, "batch-1", result["results"]) == result
    blocked(
        "strategy_result_conflict",
        lambda: complete_batch(run, "batch-1", [{"candidate_id": "first", "status": "eligible"}]),
    )


def test_only_cas_can_reserve_or_settle_and_stale_writers_preserve_completed_history():
    original_run = original()
    reserved = copy.deepcopy(original_run)
    reserve_batch(reserved, batch(), CONTEXT, PROGRESS)
    blocked(
        "strategy_cas_required",
        lambda: protect_candidate_evidence(copy.deepcopy(reserved), original_run),
    )
    protect_candidate_evidence(reserved, original_run, allow_cas=True)
    completed = copy.deepcopy(reserved)
    complete_batch(completed, "batch-1", [{"candidate_id": "first", "status": "eligible"}])
    blocked(
        "strategy_cas_required",
        lambda: protect_candidate_evidence(copy.deepcopy(completed), reserved),
    )
    protect_candidate_evidence(completed, reserved, allow_cas=True)
    for stale in (original_run, reserved):
        protect_candidate_evidence(stale, completed)
        assert stale.metadata["strategy_candidates"] == completed.metadata["strategy_candidates"]
    forged = copy.deepcopy(completed)
    forged.metadata["strategy_candidates"]["batches"][0]["results"][0]["status"] = "authorized"
    blocked(
        "strategy_history_changed",
        lambda: protect_candidate_evidence(forged, completed, allow_cas=True),
    )
    blocked(
        "strategy_cas_required",
        lambda: protect_candidate_evidence(copy.deepcopy(completed), original(), allow_cas=True),
    )


@pytest.mark.parametrize("defect", ["digest", "depth", "limits", "missing", "proposal"])
def test_persisted_corruption_never_replenishes_search_capacity(defect):
    run = original()
    settle(run)
    state = run.metadata["strategy_candidates"]
    if defect == "digest":
        state["batches"][0]["proposal_digest"] = "f" * 64
    elif defect == "depth":
        state["batches"][0]["depths"]["first"] = True
    elif defect == "limits":
        state["limits"]["max_candidates"] = 25
    elif defect == "missing":
        state["batches"][0].pop("created_at")
    else:
        state["batches"][0]["candidates"][0]["approach"] = "replace history"
    blocked("strategy_state_invalid", lambda: load_candidate_state(run))


@pytest.mark.parametrize(
    "identities",
    [["probe", "probe"], [f"probe-{index}" for index in range(33)], [" "], ["p" * 161]],
)
def test_original_parent_probe_references_are_bounded_and_unique(identities):
    with pytest.raises(ValidationError):
        StrategyCandidate.model_validate({**proposal(), "probe_call_ids": identities})
    assert StrategyCandidate.model_validate(proposal()).probe_call_ids == []
    assert StrategyCandidate.model_validate(
        {**proposal(), "probe_call_ids": ["p/" * 80]}
    ).probe_call_ids == ["p/" * 80]


def selection_fixture():
    run = original()
    item = batch()
    reserve_batch(run, item, CONTEXT, PROGRESS)
    complete_batch(run, item.batch_id, [{"candidate_id": "first", "status": "viable"}])
    previous = copy.deepcopy(run)
    revision = item.candidates[0].revision
    reserve_redecomposition_attempt(
        run, attempt_id="attempt-1", expected_version=0, proposal=revision.model_dump(mode="json")
    )
    selected = {
        "candidate_id": "first",
        "batch_id": item.batch_id,
        "candidate_digest": find_candidate(run, "first")["proposal_digest"],
        "context_digest": CONTEXT,
        "selection_reason": "Preserves the original goal using an available source.",
        "attempt_id": "attempt-1",
        "revision_digest": canonical_digest(revision.model_dump(mode="json")),
    }
    return previous, run, revision, selected


def test_selection_is_bound_to_original_preview_and_reserved_attempt():
    previous, run, revision, selected = selection_fixture()
    assert validate_strategy_selection(run, selected, revision=revision) == selected
    assert strategy_selection_for_revision(run, revision) is None
    event = run.add_event("strategy.selected", "selected", selected)
    assert event.data != selected  # Existing trace envelope must not break ACK replay.
    assert validate_strategy_selection(run, event.data) == selected
    assert strategy_selection_for_revision(run, revision) == selected
    protect_candidate_evidence(run, previous, allow_cas=True)
    replay = copy.deepcopy(run)
    protect_candidate_evidence(replay, run, allow_cas=True)
    assert replay.to_dict() == run.to_dict()
    run.metadata["plan_revision"]["version"] = 1
    assert strategy_selection_for_revision(run, revision) == selected


@pytest.mark.parametrize(
    "field,value",
    [
        ("candidate_id", "foreign"),
        ("batch_id", "foreign"),
        ("candidate_digest", "0" * 64),
        ("context_digest", "0" * 64),
        ("revision_digest", "0" * 64),
        ("attempt_id", "unreserved"),
        ("run_id", "foreign"),
    ],
)
def test_selection_cannot_forge_original_provenance(field, value):
    _, run, revision, selected = selection_fixture()
    blocked(
        "strategy_selection_mismatch",
        lambda: validate_strategy_selection(run, {**selected, field: value}, revision=revision),
    )


@pytest.mark.parametrize(
    "defect", ["unreserved", "base_version", "attempt_digest", "rejected", "revision"]
)
def test_selection_cannot_substitute_unreserved_or_unreviewed_revision(defect):
    _, run, revision, selected = selection_fixture()
    if defect == "unreserved":
        run.metadata.pop("plan_revision")
    elif defect == "base_version":
        run.metadata["plan_revision"]["attempts"][0]["base_version"] = 1
    elif defect == "attempt_digest":
        run.metadata["plan_revision"]["attempts"][0]["proposal_digest"] = "0" * 64
    elif defect == "rejected":
        run.metadata["strategy_candidates"]["batches"][0]["results"][0]["status"] = "rejected"
    else:
        revision = revision.model_copy(update={"reason": "substituted revision"})
    blocked(
        "strategy_selection_mismatch",
        lambda: validate_strategy_selection(run, selected, revision=revision),
    )


def test_selection_event_append_requires_cas_and_never_replaces_attempt_choice():
    previous, run, revision, selected = selection_fixture()
    run.add_event("strategy.selected", "selected", selected)
    blocked("strategy_cas_required", lambda: protect_candidate_evidence(run, previous))
    protect_candidate_evidence(run, previous, allow_cas=True)
    changed = copy.deepcopy(run)
    changed.add_event("strategy.selected", "changed", {**selected, "selection_reason": "Different"})
    blocked(
        "strategy_selection_changed",
        lambda: protect_candidate_evidence(changed, run, allow_cas=True),
    )
    blocked(
        "strategy_selection_changed", lambda: strategy_selection_for_revision(changed, revision)
    )


def test_stale_saves_restore_selection_events_but_cas_cannot_delete_or_edit_them():
    previous, run, _, selected = selection_fixture()
    event = run.add_event("strategy.selected", "selected", selected)
    stale = copy.deepcopy(previous)
    protect_candidate_evidence(stale, run)
    assert [item.to_dict() for item in stale.events] == [event.to_dict()]
    removed = copy.deepcopy(run)
    removed.events.clear()
    blocked(
        "strategy_selection_changed",
        lambda: protect_candidate_evidence(removed, run, allow_cas=True),
    )
    for field, value in (("event_type", "unrelated"), ("message", "replaced")):
        changed = copy.deepcopy(run)
        setattr(changed.events[0], field, value)
        blocked("strategy_selection_changed", lambda: protect_candidate_evidence(changed, run))


def test_latest_reserved_selection_is_explicit_for_identical_revision_retries():
    _, run, revision, first = selection_fixture()
    run.add_event("strategy.selected", "first", first)
    reserve_redecomposition_attempt(
        run, attempt_id="attempt-2", expected_version=0, proposal=revision.model_dump(mode="json")
    )
    second = {**first, "attempt_id": "attempt-2", "selection_reason": "More recent comparison"}
    run.add_event("strategy.selected", "second", second)
    assert strategy_selection_for_revision(run, revision) == second
    assert validate_strategy_selection(run, first) == first


def test_prepare_derives_only_validated_selection_and_preview_needs_no_selection():
    from app.application.agent_orchestrator.plan_revision_storage import prepare_plan_revision
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from tests.test_application.test_plan_revision_storage import _failed_run, _proposal

    run = _failed_run(InMemoryAgentRunRepository())
    revision = _proposal(run)
    item = batch(
        candidates=[
            {
                "candidate_id": "reviewed",
                "approach": "A different authorized source",
                "revision": revision.model_dump(mode="json"),
                "schema_digests": {node.node_id: "d" * 64 for node in revision.nodes},
            }
        ]
    )
    reserve_batch(run, item, CONTEXT, PROGRESS)
    complete_batch(run, item.batch_id, [{"candidate_id": "reviewed", "status": "viable"}])
    assert (
        "selected_strategy"
        not in prepare_plan_revision(run, revision).metadata["plan_revision"]["history"][-1]
    )
    selected = {
        "candidate_id": "reviewed",
        "batch_id": item.batch_id,
        "candidate_digest": find_candidate(run, "reviewed")["proposal_digest"],
        "context_digest": CONTEXT,
        "selection_reason": "Verified contract and goal coverage",
        "attempt_id": "attempt-replacement",
        "revision_digest": canonical_digest(revision.model_dump(mode="json")),
    }
    run.add_event("strategy.selected", "selected", selected)
    prepared = prepare_plan_revision(run, revision)
    assert prepared.metadata["plan_revision"]["history"][-1]["selected_strategy"] == selected
    run.events[-1].data["attempt_id"] = "unreserved"
    blocked("strategy_selection_mismatch", lambda: prepare_plan_revision(run, revision))


def test_expiration_uses_one_aware_clock_and_rejects_unknown_or_future_time():
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    current = now.isoformat()
    assert not batch_expired({"created_at": current}, now=now)
    assert not batch_expired(
        {"created_at": (now - timedelta(seconds=CANDIDATE_TTL_SECONDS)).isoformat()}, now=now
    )
    for created in (
        None,
        0,
        "unknown",
        now.replace(tzinfo=None).isoformat(),
        (now + timedelta(seconds=1)).isoformat(),
        (now - timedelta(seconds=CANDIDATE_TTL_SECONDS + 1)).isoformat(),
    ):
        assert batch_expired({"created_at": created}, now=now)
    assert batch_expired({"created_at": current}, now=now.replace(tzinfo=None))


@pytest.mark.parametrize("state", ["invalidated_pending", "expired_completed"])
def test_stale_finished_search_can_reopen_without_refunding_original_budget(state):
    run = original()
    reserve_batch(run, batch(finish=True), CONTEXT, PROGRESS)
    complete_batch(
        run,
        "batch-1",
        [
            {
                "candidate_id": "first",
                "status": "stale" if state == "invalidated_pending" else "viable",
            }
        ],
    )
    if state == "expired_completed":
        run.metadata["strategy_candidates"]["batches"][0]["created_at"] = (
            datetime.now(UTC) - timedelta(seconds=CANDIDATE_TTL_SECONDS + 1)
        ).isoformat()
    frozen = copy.deepcopy(run.metadata["strategy_candidates"]["batches"][0])
    fresh = batch("new-batch", candidates=[proposal("fresh")])
    _, replayed = reserve_batch(run, fresh, CONTEXT, PROGRESS)
    assert not replayed
    complete_batch(run, "new-batch", [{"candidate_id": "fresh", "status": "viable"}])
    assert run.metadata["strategy_candidates"]["batches"][0] == frozen
    limits = candidate_limits(run)
    assert (limits["candidates_used"], limits["rounds_used"]) == (2, 2)
    blocked(
        "strategy_no_progress",
        lambda: reserve_batch(
            run, batch("third", candidates=[proposal("third")]), CONTEXT, PROGRESS
        ),
    )
