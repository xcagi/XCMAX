"""Real SQL proposal recovery; evaluator fakes below are not acceptance evidence."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application import replanning_evolution as evolution
from app.application.agent_runtime.instructions import REPLANNING_STRATEGY_PROMPT
from app.db.models.task_lifecycle import TaskLifecycleRecord
from app.infrastructure.neuro_learning import LearningStore, digest


@pytest.fixture
def configured(tmp_path, monkeypatch):
    optimizer = pytest.importorskip("retort_engine.evolution_optimizer")
    from cryptography.fernet import Fernet
    from retort_engine.secure_artifacts import read_private_json

    monkeypatch.setenv("RETORT_ARTIFACT_MASTER_KEY", Fernet.generate_key().decode())
    engine = create_engine(f"sqlite:///{tmp_path / 'learning.sqlite3'}")
    TaskLifecycleRecord.__table__.create(engine)
    store = LearningStore(sessionmaker(engine))
    protocol = {
        "surface": "replanning_strategy",
        "frozen": {"scope_sha256": "a" * 64, "source_sha": "b" * 40},
        "frozen_sha256": "c" * 64,
        "evidence_dir": str(tmp_path / "evidence"),
        **{
            name: [{"event_id": digest(name), "source_evidence_sha256": digest(name + "source")}]
            for name in ("trainset", "valset", "holdout")
        },
    }
    monkeypatch.setattr(evolution, "_configured_protocol", lambda: ("operator-fixture", protocol))
    monkeypatch.setattr(evolution, "verify_replanning_protocol_sources", lambda _: None)
    monkeypatch.setattr(optimizer, "validate_replanning_protocol", lambda value, _: value["frozen"])
    monkeypatch.setattr(
        optimizer,
        "replanning_seed",
        lambda *a, **kw: {"replanning_strategy": REPLANNING_STRATEGY_PROMPT},
    )
    monkeypatch.setattr("app.build_identity.verified_source_sha", lambda: "b" * 40)
    calls = []

    def measure(path, *, seed, max_seconds):
        assert read_private_json(path, allow_legacy=False) == protocol
        assert seed == {"replanning_strategy": REPLANNING_STRATEGY_PROMPT}
        assert 0 < max_seconds <= 5
        calls.append(path)
        return {
            "status": "proposed",
            "automatically_applied": False,
            "production_acceptance": "BLOCKED",
            "candidate": {"replanning_strategy": "candidate fixture"},
            "source_patch": {
                "path": "FHD/app/application/agent_runtime/instructions.py",
                "symbol": "REPLANNING_STRATEGY_PROMPT",
                "replacement": "candidate fixture",
            },
        }

    monkeypatch.setattr(optimizer, "optimize_protocol", measure)
    yield store, protocol, calls, optimizer
    engine.dispose()


def test_unconfigured_tick_is_cheap_and_never_claims_sql(monkeypatch):
    monkeypatch.delenv("MODSTORE_RETORT_RSI_PROTOCOL", raising=False)
    result = evolution.run_replanning_candidate_tick(store=object())
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "operator_replanning_protocol_unconfigured"


def test_candidate_is_durable_reviewable_and_idempotent_without_activation(configured):
    from retort_engine.secure_artifacts import read_private_json

    store, protocol, calls, _ = configured
    result = evolution.run_replanning_candidate_tick(store=store)
    assert result["stage"] == "candidate_for_review"
    assert result["status"] == "BLOCKED" and not result["automatically_applied"]
    current = store.state(protocol["frozen"]["scope_sha256"])
    assert current["replanning_evolution"]["candidate_id"] == result["candidate_id"]
    assert "active_policy" not in current
    repeated = evolution.run_replanning_candidate_tick(store=store)
    assert repeated["resumed"] is True and len(calls) == 1
    artifact = calls[0].with_name("candidate.json")
    assert read_private_json(artifact, allow_legacy=False) == result["result"]
    assert "candidate fixture" not in artifact.read_text()


def test_crash_or_timeout_is_not_replayed_by_scheduler_retry(configured, monkeypatch):
    store, protocol, calls, optimizer = configured

    def unknown(*args, **kwargs):
        calls.append("started")
        raise TimeoutError("fixture interrupted after worker start")

    monkeypatch.setattr(optimizer, "optimize_protocol", unknown)
    first = evolution.run_replanning_candidate_tick(store=store)
    assert first["stage"] == "interrupted_unknown"
    second = evolution.run_replanning_candidate_tick(store=store)
    assert second["candidate_id"] == first["candidate_id"] and calls == ["started"]
    protocol["frozen_sha256"] = digest("another protocol")
    third = evolution.run_replanning_candidate_tick(store=store)
    assert third["reason"] == "previous_attempt_requires_reconciliation"
    assert calls == ["started"]


def test_in_progress_crash_preserves_attempt_identity(configured):
    store, protocol, calls, _ = configured
    identity = digest(
        {
            "protocol": protocol,
            "seed": {"replanning_strategy": REPLANNING_STRATEGY_PROMPT},
        }
    )
    scope = protocol["frozen"]["scope_sha256"]
    token, state = store.claim(scope)
    state["replanning_evolution"] = {"candidate_id": identity, "stage": "running"}
    store.checkpoint(scope, token, state, release=True)
    result = evolution.run_replanning_candidate_tick(store=store)
    assert result["stage"] == "interrupted_unknown" and result["candidate_id"] == identity
    assert calls == []


def test_source_revoked_during_measurement_cannot_enter_review(configured, monkeypatch):
    store, _, calls, _ = configured
    checks = []

    def source(_):
        checks.append(True)
        if len(checks) == 2:
            raise ValueError("source permission revoked")

    monkeypatch.setattr(evolution, "verify_replanning_protocol_sources", source)
    result = evolution.run_replanning_candidate_tick(store=store)
    assert len(calls) == 1 and result["stage"] == "interrupted_unknown"
    assert "result" not in result and not calls[0].with_name("candidate.json").exists()
