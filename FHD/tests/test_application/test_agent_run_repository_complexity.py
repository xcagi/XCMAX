from __future__ import annotations

import copy
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import (
    AgentArtifact,
    AgentRun,
    AgentStep,
    LLMCall,
    MemoryReference,
    RetrievalCall,
    SQLAlchemyAgentRunRepository,
    ToolCall,
)


@pytest.fixture
def complexity_repository(tmp_path, monkeypatch):
    from app.application.agent_runtime.task_complexity import initialize_complexity
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract

    monkeypatch.delenv("FHD_TASK_COMPLEXITY_ENABLED", raising=False)
    engine = create_engine(f"sqlite:///{tmp_path / 'complexity-history.db'}")
    repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    run = AgentRun(user_id="owner", message="original task", status="running")
    run.metadata.update(
        runtime_context={"tenant_id": "tenant"},
        ai_cost_budget_units=40,
        ai_cost_units_total=7,
        reserved_cost_units=3,
        xiaox_runtime={"calls": {"effect": {"state": "completed", "receipt_id": "original"}}},
    )
    contract = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    initialize_complexity(run)
    repository.save(run)
    yield repository, run.run_id
    engine.dispose()


def _complexity_candidate(original, level="C2"):
    from app.application.agent_runtime.task_complexity import _persist_assessment
    from app.domain.task_lifecycle.task_complexity import evaluate_complexity

    candidate = copy.deepcopy(original)
    assessed = evaluate_complexity(None, candidate.metadata["runtime_goal_contract"])
    assessed.update(level=level, minimum_level=level, status="assessed", confidence=0.9)
    _persist_assessment(candidate, assessed, source="codex_sdk")
    return candidate


def _resign_complexity(candidate):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    assessed = candidate.metadata["task_complexity"]
    assessed["assessment_id"] = canonical_digest(
        [
            candidate.run_id,
            assessed["goal_digest"],
            assessed["revision"],
            {key: value for key, value in assessed.items() if key != "assessment_id"},
        ]
    )
    candidate.events[-1].data["assessment"] = copy.deepcopy(assessed)


def test_complexity_cas_history_survives_a_stale_ordinary_save(complexity_repository):
    repo, identity = complexity_repository
    first = repo.get(identity)
    one = _complexity_candidate(first)
    assert repo.save_if_unchanged(one, first)
    stale = repo.get(identity)
    two = _complexity_candidate(stale, "C3")
    assert repo.save_if_unchanged(two, stale)
    latest = repo.get(identity)
    expected = copy.deepcopy(latest.to_dict())
    stale.metadata.pop("task_complexity_config")
    stale.metadata["task_complexity_reassessment"] = {"reason": "obsolete"}
    repo.save(stale)
    restored = repo.get(identity)
    assert restored.metadata["task_complexity"] == expected["metadata"]["task_complexity"]
    assert restored.metadata["task_complexity"]["revision"] == 2
    assert (
        restored.metadata["task_complexity_config"]
        == expected["metadata"]["task_complexity_config"]
    )
    assert "task_complexity_reassessment" not in restored.metadata
    assert [event.to_dict() for event in restored.events] == expected["events"]
    for key in (
        "xiaox_runtime",
        "ai_cost_budget_units",
        "ai_cost_units_total",
        "reserved_cost_units",
    ):
        assert restored.metadata[key] == first.metadata[key]


@pytest.mark.parametrize(
    "change",
    ["skip_revision", "wrong_run", "wrong_goal", "missing_event", "wrong_event", "bad_digest"],
)
def test_complexity_cas_rejects_unbound_or_noncontiguous_assessment(complexity_repository, change):
    repo, identity = complexity_repository
    before = repo.get(identity)
    candidate = _complexity_candidate(before)
    if change == "skip_revision":
        candidate.metadata["task_complexity"]["revision"] += 1
    elif change == "wrong_run":
        candidate.metadata["task_complexity"]["run_id"] = "another-run"
    elif change == "wrong_goal":
        candidate.metadata["task_complexity"]["goal_digest"] = "b" * 64
    _resign_complexity(candidate)
    if change == "missing_event":
        candidate.events.pop()
    elif change == "wrong_event":
        candidate.events[-1].data["assessment"]["level"] = "C5"
    elif change == "bad_digest":
        candidate.metadata["task_complexity"]["assessment_id"] = "b" * 64
        candidate.events[-1].data["assessment"] = copy.deepcopy(
            candidate.metadata["task_complexity"]
        )
    with pytest.raises(ValueError, match="task complexity"):
        repo.save_if_unchanged(candidate, before)
    assert repo.get(identity).to_dict() == before.to_dict()


def test_complexity_plain_save_cannot_add_or_rewrite_history(complexity_repository):
    repo, identity = complexity_repository
    original = repo.get(identity)
    candidate = _complexity_candidate(original)
    with pytest.raises(ValueError, match="original run CAS"):
        repo.save(candidate)
    assert repo.get(identity).to_dict() == original.to_dict()
    assert repo.save_if_unchanged(candidate, original)
    current = repo.get(identity)
    for cas in (False, True):
        changed = copy.deepcopy(current)
        changed.events[-1].data["assessment"]["level"] = "C5"
        with pytest.raises(ValueError, match="history cannot change"):
            if cas:
                repo.save_if_unchanged(changed, current)
            else:
                repo.save(changed)
        assert repo.get(identity).to_dict() == current.to_dict()


def test_complexity_assessment_cannot_rebind_the_frozen_goal(complexity_repository):
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract

    repo, identity = complexity_repository
    before = repo.get(identity)
    candidate = _complexity_candidate(before)
    candidate.message = "changed goal"
    contract = build_goal_contract(candidate)
    candidate.metadata.update(
        runtime_goal_contract=contract, runtime_goal_digest=contract["digest"]
    )
    candidate.metadata["task_complexity"]["goal_digest"] = contract["digest"]
    _resign_complexity(candidate)
    with pytest.raises(ValueError, match="assessment identity"):
        repo.save_if_unchanged(candidate, before)
    assert repo.get(identity).to_dict() == before.to_dict()


def test_complexity_cas_cannot_change_configuration_or_reuse_stale_revision(complexity_repository):
    repo, identity = complexity_repository
    current = repo.get(identity)
    disabled = copy.deepcopy(current)
    disabled.metadata["task_complexity_config"]["enabled"] = False
    with pytest.raises(ValueError, match="configuration is frozen"):
        repo.save_if_unchanged(disabled, current)
    first, second = _complexity_candidate(current, "C3"), _complexity_candidate(current, "C1")
    assert repo.save_if_unchanged(first, current)
    assert repo.save_if_unchanged(second, current) is False
    assert repo.get(identity).metadata["task_complexity"] == first.metadata["task_complexity"]


def test_complexity_reassessment_marker_and_feedback_survive_stale_save(complexity_repository):
    from app.application.agent_orchestrator.run_events import RunEvent
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    repo, identity = complexity_repository
    before = repo.get(identity)
    candidate = _complexity_candidate(before)
    assert repo.save_if_unchanged(candidate, before)
    before = repo.get(identity)
    candidate = copy.deepcopy(before)
    assessment = candidate.metadata["task_complexity"]
    feedback = {
        "status": "observed",
        "sample_id": "sample",
        **{key: assessment[key] for key in ("run_id", "goal_digest", "assessment_id")},
    }
    candidate.metadata["task_complexity_feedback"] = {**feedback, "exported": True}
    candidate.events.append(
        RunEvent(
            run_id=identity,
            event_type="runtime.complexity.feedback",
            data={"sample_id": "sample", "evidence_digest": canonical_digest(feedback)},
        )
    )
    candidate.metadata["task_complexity_reassessment"] = {"reason": "environment_changed"}
    assert repo.save_if_unchanged(candidate, before)
    expected = copy.deepcopy(repo.get(identity).metadata)
    repo.save(before)
    restored = repo.get(identity)
    for key in (
        "task_complexity",
        "task_complexity_config",
        "task_complexity_feedback",
        "task_complexity_reassessment",
    ):
        assert restored.metadata[key] == expected[key]


def test_retry_reuses_saved_chat_plan_without_another_model_request(monkeypatch):
    from app.application.agent_orchestrator import AgentOrchestrator, InMemoryAgentRunRepository
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
