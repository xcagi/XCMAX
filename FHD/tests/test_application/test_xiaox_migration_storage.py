"""Original SQL evidence and lock-time admission for plan handoffs."""

from __future__ import annotations

import copy
import time

import pytest

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.execution_migration import validate_plan_migration
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.plan_migrations import commit_plan_revision, prepare_plan_revision
from tests.test_application.test_xiaox_binding import make_binding
from tests.test_application.test_xiaox_hierarchy_binding import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_xiaox_hierarchy_binding import hierarchy_actor as hierarchy_actor
from tests.test_application.test_xiaox_hierarchy_binding import node, revision
from tests.test_application.test_xiaox_hierarchy_binding import trusted_actor as trusted_actor


def _unsaved_transition(
    store, run_id, proposal, generation, monkeypatch, *, operation=prepare_plan_revision
):
    """Capture the actual guarded transition, then roll its transaction back."""
    before = store.repository.get(run_id)
    candidates = []

    def interrupt_save(_db, candidate, _previous, **_options):
        candidates.append(copy.deepcopy(candidate))
        raise InterruptedError("before original migration write")

    with monkeypatch.context() as patch:
        patch.setattr(store.repository, "save_if_unchanged_in_session", interrupt_save)
        with pytest.raises(InterruptedError, match="before original migration write"):
            operation(store, run_id, proposal, generation=generation)
    assert len(candidates) == 1
    assert store.repository.get(run_id).to_dict() == before.to_dict()
    return before, candidates[0]


@pytest.mark.parametrize("field, value", [("identity_digest", "f" * 64), ("generation", 999)])
def test_recomputed_preparation_checksum_cannot_forge_sql_source(
    hierarchy_actor, monkeypatch, field, value
):
    store, run, grant = make_binding(hierarchy_actor)
    before, candidate = _unsaved_transition(
        store, run.run_id, revision(node()), grant.binding.metadata["generation"], monkeypatch
    )
    entry = next(iter(candidate.metadata["runtime_migrations"].values()))
    assert entry[field] != value
    entry[field] = value
    phase_fields = {"state", "created_at", "updated_at", "reason_code", "committed_generation"}
    entry["contract_digest"] = canonical_digest(
        {key: item for key, item in entry.items() if key not in phase_fields | {"contract_digest"}}
    )
    for event in candidate.events:
        if event.event_type == "runtime.migration.prepared":
            event.data["record_digest"] = canonical_digest(entry)
    # This is a well-formed, internally consistent record. Only the original
    # SQL snapshot can prove that its claimed identity/generation is false.
    validate_plan_migration(entry)

    with pytest.raises(ValueError):
        store.repository.save_if_unchanged(candidate, before)

    assert store.repository.get(run.run_id).to_dict() == before.to_dict()


def test_plan_cas_cannot_activate_without_consuming_original_prepared_handoff(
    hierarchy_actor, monkeypatch
):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    proposal = revision(node())
    prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    before, candidate = _unsaved_transition(
        store, run.run_id, proposal, generation, monkeypatch, operation=commit_plan_revision
    )
    candidate.metadata["runtime_migrations"] = copy.deepcopy(before.metadata["runtime_migrations"])
    candidate.events = [
        event for event in candidate.events if event.event_type != "runtime.migration.committed"
    ]
    assert candidate.metadata["runtime_hierarchy"]["version"] == 1
    assert next(iter(candidate.metadata["runtime_migrations"].values()))["state"] == "prepared"

    with pytest.raises(ValueError):
        store.repository.save_if_unchanged(candidate, before)

    assert store.repository.get(run.run_id).to_dict() == before.to_dict()


@pytest.mark.parametrize(
    "field, value, message",
    [
        ("created_at", "2000-01-01T00:00:00+00:00", "migration contract or terminal state"),
        ("committed_generation", 999, "migration activation requires"),
    ],
)
def test_commit_receipt_cannot_rewrite_original_time_or_claim_nonexistent_grant(
    hierarchy_actor, monkeypatch, field, value, message
):
    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    proposal = revision(node())
    prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    before, candidate = _unsaved_transition(
        store, run.run_id, proposal, generation, monkeypatch, operation=commit_plan_revision
    )
    entry = next(iter(candidate.metadata["runtime_migrations"].values()))
    assert entry[field] != value
    entry[field] = value
    for event in candidate.events:
        if event.event_type == "runtime.migration.committed":
            event.data["record_digest"] = canonical_digest(entry)
    validate_plan_migration(entry)

    with pytest.raises(ValueError, match=message):
        store.repository.save_if_unchanged(candidate, before)

    assert store.repository.get(run.run_id).to_dict() == before.to_dict()


@pytest.mark.parametrize(
    "deadline, error_code",
    [("expires_at", "token_expired"), ("execution_deadline_at", "runtime_budget_exhausted")],
)
def test_grant_that_expires_after_precheck_cannot_activate_inside_sql_lock(
    hierarchy_actor, monkeypatch, deadline, error_code
):
    from app.infrastructure.xiaox import binding as binding_module

    store, run, grant = make_binding(hierarchy_actor)
    generation = grant.binding.metadata["generation"]
    now = time.time()
    store.update(
        run.run_id,
        lambda _run, metadata: metadata.update(
            active_started_at=now,
            expires_at=now + 900,
            deadline_at=now + 60,
            execution_deadline_at=now + 30,
        ),
    )
    proposal = revision(node())
    before = prepare_plan_revision(store, run.run_id, proposal, generation=generation)
    clock = [now]
    prechecks = []
    original_validate = store._validate_current

    def pass_precheck_then_advance(current, metadata, current_generation):
        original_validate(current, metadata, current_generation)
        prechecks.append(current_generation)
        clock[0] = metadata[deadline] + 1

    with monkeypatch.context() as patch:
        patch.setattr(binding_module.time, "time", lambda: clock[0])
        patch.setattr(store, "_validate_current", pass_precheck_then_advance)
        with pytest.raises(XiaoxBindingError) as error:
            commit_plan_revision(store, run.run_id, proposal, generation=generation)

    assert prechecks == [generation]
    assert error.value.code == error_code
    assert store.repository.get(run.run_id).to_dict() == before.run.to_dict()
