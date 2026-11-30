"""Bounded clarification revisions through the original run compare-and-swap.

An answer event is evidence to replay, never authority by itself. Replaying the
existing clarification validator against the original waiting run determines
the only permitted input change; all other contract boundaries stay frozen.
"""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any

from app.application.agent_orchestrator.subtask_contracts import CONTRACT_KEY, _plan_input
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.subtask_contract import (
    SubtaskContractError,
    freeze_contract,
    validate_contract,
    validate_contract_input,
)

HISTORY_KEY = "subtask_contract_history"


def _invalid() -> SubtaskContractError:
    return SubtaskContractError(
        "subtask_revision_invalid", "合同修订必须重放原待回答问题，并保留原任务边界及历史"
    )


def _history(run: Any) -> list[dict[str, Any]]:
    history = run.metadata.get(HISTORY_KEY, [])
    if not isinstance(history, list):
        raise _invalid()
    current = validate_contract(run.metadata[CONTRACT_KEY])
    if len(history) != current.revision - 1:
        raise _invalid()
    prior = None
    for raw in [*history, run.metadata[CONTRACT_KEY]]:
        contract = validate_contract(raw)
        if (
            contract.run_id != current.run_id
            or contract.task_id != current.task_id
            or contract.revision != (prior.revision + 1 if prior else 1)
            or contract.previous_digest != (prior.digest if prior else None)
        ):
            raise _invalid()
        prior = contract
    return copy.deepcopy(history)


def _answer_transition(run: Any, previous: Any) -> Any:
    from app.application.agent_orchestrator.clarification import apply_clarification_answer
    from app.application.agent_orchestrator.observation_contract import record_user_feedback

    if previous.status != "waiting_user" or run.status not in {"waiting_user", "queued"}:
        raise _invalid()
    prefix = [event.to_dict() for event in previous.events]
    if [event.to_dict() for event in run.events[: len(prefix)]] != prefix:
        raise _invalid()
    additions = run.events[len(prefix) :]
    answers = [event for event in additions if event.event_type == "step.clarification_answered"]
    if len(answers) != 1 or not additions or answers[0] is not additions[0]:
        raise _invalid()
    event = answers[0]
    answer = event.data.get("answer")
    if (
        event.run_id != previous.run_id
        or event.data.get("answered_by") != previous.user_id
        or not isinstance(answer, dict)
        or set(answer) != {"parameters", "confirmed", "allowed_fields"}
        or not isinstance(answer["parameters"], dict)
        or type(answer["confirmed"]) is not bool
        or not isinstance(answer["allowed_fields"], list)
        or any(type(value) is not str for value in answer["allowed_fields"])
    ):
        raise _invalid()
    waiting = next(
        (step for step in previous.steps if step.step_id == event.data.get("step_id")), None
    )
    declared_fields = {
        row["key"]
        for row in ((waiting.output if waiting else {}).get("fields") or [])
        if isinstance(row, dict) and isinstance(row.get("key"), str)
    }
    if not set(answer["allowed_fields"]) <= declared_fields:
        raise _invalid()
    replay = copy.deepcopy(previous)
    try:
        apply_clarification_answer(
            replay,
            step_id=event.data["step_id"],
            parameters=copy.deepcopy(answer["parameters"]),
            confirmed=answer["confirmed"],
            allowed_fields=set(answer["allowed_fields"]),
            answered_by=previous.user_id,
            _prepare_contract_revision=False,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise _invalid() from exc
    reproduced = replay.events[-1]
    for key in (
        "step_id",
        "target_node_id",
        "fields",
        "plan_sha256",
        "answered_by",
        "control_receipts",
        "answer",
    ):
        if event.data.get(key) != reproduced.data.get(key):
            raise _invalid()
    # Reproduce 009's observation from the already validated original answer.
    # A fresh event UUID/time would otherwise change the source proof and every
    # step observation on each SQL CAS replay. No caller-authored observation
    # grants authority or replaces the original answer validator.
    if event.data != reproduced.data or event.sequence not in (0, len(prefix) + 1):
        raise _invalid()
    reproduced.event_id = event.event_id
    reproduced.created_at = event.created_at
    reproduced.sequence = event.sequence
    answered_step = next(step for step in replay.steps if step.step_id == event.data["step_id"])
    try:
        record_user_feedback(replay, reproduced, step=answered_step)
    except (KeyError, TypeError, ValueError) as exc:
        raise _invalid() from exc
    expected_observation = replay.events[-1]
    observations = [row for row in additions if row.event_id == expected_observation.event_id]
    if len(observations) != 1 or len(additions) < 2 or observations[0] is not additions[1]:
        raise _invalid()
    observation = observations[0]
    try:
        recorded_at = observation.data["recorded_at"]
        if datetime.fromisoformat(recorded_at).tzinfo is None:
            raise _invalid()
    except (KeyError, TypeError, ValueError) as exc:
        raise _invalid() from exc
    # Only the host recording clock differs when projecting the same source
    # again. Retain it after checking the complete freshly derived projection;
    # all step fields and all observation content remain compared below.
    expected_observation.data["recorded_at"] = recorded_at
    answered_step.observations[-1]["recorded_at"] = recorded_at
    if (
        observation.run_id != expected_observation.run_id
        or observation.event_type != expected_observation.event_type
        or observation.message != expected_observation.message
        or observation.data != expected_observation.data
        or observation.sequence not in (0, len(prefix) + 2)
    ):
        raise _invalid()
    if observation.sequence:
        answered_step.observations[-1]["sequence"] = observation.sequence
    # Host queue/status fields and resume notes are handled by their existing
    # repository guards. A clarification cannot add tools, replace results or
    # alter any original step beyond what the original answer validator allows.
    excluded = {"metadata", "events", "updated_at", "status"}
    if {key: value for key, value in run.to_dict().items() if key not in excluded} != {
        key: value for key, value in replay.to_dict().items() if key not in excluded
    } or any(
        run.metadata.get(key) != replay.metadata.get(key)
        for key in ("plan", "reference_clarifications", "observation_count")
    ):
        raise _invalid()
    return replay


def _revised_contract(replay: Any, previous: Any) -> dict[str, Any]:
    original = validate_contract(previous.metadata[CONTRACT_KEY])
    payload = original.model_dump(mode="json", exclude={"digest"})
    payload["input_data"] = _plan_input(replay)
    payload["revision"] = original.revision + 1
    payload["previous_digest"] = original.digest
    for source in payload["input_sources"]:
        if source["kind"] == "host_context" and source["ref"] == previous.run_id:
            source["digest"] = canonical_digest(payload["input_data"])
    frozen = freeze_contract(payload, previous=previous.metadata[CONTRACT_KEY])
    validate_contract_input(frozen)
    return frozen


def prepare_clarification_revision(run: Any, previous: Any) -> None:
    """Prepare only the validated answer revision; the caller still needs SQL CAS."""
    if not previous.metadata.get(CONTRACT_KEY):
        return
    if run.metadata.get(CONTRACT_KEY) != previous.metadata[CONTRACT_KEY]:
        raise _invalid()
    history = _history(previous)
    replay = _answer_transition(run, previous)
    revised = _revised_contract(replay, previous)
    run.metadata[HISTORY_KEY] = [*history, copy.deepcopy(previous.metadata[CONTRACT_KEY])]
    run.metadata[CONTRACT_KEY] = revised
    run.add_event(
        "task.contract_revised",
        "原澄清答复已形成待持久化的子任务合同修订",
        {
            "reason": "clarification_answer",
            "revision": revised["revision"],
            "previous_digest": revised["previous_digest"],
            "contract_digest": revised["digest"],
            "source_event_id": run.events[len(previous.events)].event_id,
        },
    )


def validate_contract_revision(run: Any, previous: Any) -> bool:
    """Reproduce a revision against the stored original; this does not permit save."""
    original = previous.metadata.get(CONTRACT_KEY)
    incoming = run.metadata.get(CONTRACT_KEY)
    if incoming == original:
        if run.metadata.get(HISTORY_KEY, []) != previous.metadata.get(HISTORY_KEY, []):
            raise _invalid()
        return False
    if not original or not incoming:
        raise _invalid()
    history = _history(previous)
    replay = _answer_transition(run, previous)
    if incoming != _revised_contract(replay, previous) or run.metadata.get(HISTORY_KEY) != [
        *history,
        original,
    ]:
        raise _invalid()
    revisions = [
        event
        for event in run.events[len(previous.events) :]
        if event.event_type == "task.contract_revised"
    ]
    if len(revisions) != 1:
        raise _invalid()
    event = revisions[0]
    if event.run_id != run.run_id or any(
        event.data.get(key) != value
        for key, value in {
            "reason": "clarification_answer",
            "revision": incoming["revision"],
            "previous_digest": original["digest"],
            "contract_digest": incoming["digest"],
            "source_event_id": run.events[len(previous.events)].event_id,
        }.items()
    ):
        raise _invalid()
    return True
