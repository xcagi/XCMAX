"""Direct-execution smoke tests for the online update daemon."""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.application.agent_orchestrator.run_trace_quality import freeze_trace_rules, grade_trace
from app.neuro_bus.routing import online_learner
from scripts.deploy import online_update_daemon as daemon
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier

FHD_ROOT = Path(__file__).resolve().parents[2]


def test_script_help_imports_app_from_fhd_working_directory() -> None:
    """The production cron executes the daemon by path from the deploy root."""
    completed = subprocess.run(
        [sys.executable, "-I", "scripts/deploy/online_update_daemon.py", "--help"],
        cwd=FHD_ROOT,
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


@pytest.fixture(params=["completed", "succeeded"])
def verified_sql_sample(tmp_path, monkeypatch, verifier, request):
    """Real local SQL readback and controlled verifier transport, not a live exam."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator import run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'quality.sqlite'}")
    repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: repository)
    run = verifier.run
    run.intent = "xiaox.runtime"
    freeze_trace_rules(run)
    run.add_event("run.started")
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    report = verifier.verify()
    run.metadata["runtime_goal_verification"] = report
    run.metadata["xiaox_runtime"]["calls"] = {row["call_id"]: row for row in verifier.rows}
    run.status, result = verifier.classify(report)
    run.status = request.param
    run.final_output["xiaox_result"] = result
    run.metadata["active_duration_ms"] = 50
    run.add_event("run.completed")
    run.metadata["trace_quality"] = grade_trace(run)
    repository.save(run)
    rows, digest = daemon._discover_verified_samples(100)
    assert len(rows) == 1 and len(digest) == 64
    yield rows[0], repository
    engine.dispose()


def test_sql_readback_binds_original_action_features_reward_and_goal(verified_sql_sample):
    sample, repository = verified_sql_sample
    assert daemon._verified_training_sample(sample)
    for field, value in (
        ("action", "reflex"),
        ("features", [0.0] * 16),
        ("trace_id", "forged"),
        ("sla_hit", True),
        ("reward", 1.0),
    ):
        changed = {**sample, field: value}
        assert not daemon._verified_training_sample(changed), field
    changed = copy.deepcopy(sample)
    changed["extra"]["trace_quality_ref"]["sha256"] = "f" * 64
    assert not daemon._verified_training_sample(changed)
    run = repository.get(sample["extra"]["trace_quality_ref"]["run_id"])
    run.metadata["xiaox_runtime"]["calls"]["call-first"]["receipt"]["verified"] = False
    # Readback of changed original evidence must invalidate the old projection.
    assert grade_trace(run)["status"] != "PASS"


@pytest.mark.parametrize("status", ["failed", "timed_out"])
def test_non_successful_sql_run_is_not_discovered_or_used_for_training(verified_sql_sample, status):
    from app.db.models.agent import AgentRunRecord

    sample, repository = verified_sql_sample
    run_id = sample["extra"]["trace_quality_ref"]["run_id"]
    # Change this test-owned original SQL row, retaining positive cached evidence.
    # A stale success projection must not override the current lifecycle state.
    with repository._session_factory.begin() as db:
        record = db.get(AgentRunRecord, run_id)
        payload = json.loads(record.payload_json)
        payload["status"] = record.status = status
        record.payload_json = json.dumps(payload)
    assert not daemon._verified_training_sample(sample)
    assert daemon._discover_verified_samples(100)[0] == []
    assert grade_trace(repository.get(run_id))["status"] != "PASS"


def test_discovery_combines_success_aliases_under_one_ordered_limit(
    verified_sql_sample, monkeypatch
):
    from app.application.agent_orchestrator import run_trace_quality
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.db.models.agent import AgentRunRecord

    _sample, repository = verified_sql_sample
    run_ids = []
    for index, status in enumerate(("completed", "succeeded", "failed", "timed_out")):
        run = AgentRun("u", "fixture", status=status, intent="xiaox.runtime")
        run.metadata.update(trace_quality={}, active_duration_ms=1)
        repository.save(run)
        with repository._session_factory.begin() as db:
            record = db.get(AgentRunRecord, run.run_id)
            record.updated_at = f"2026-12-01T00:00:0{index}+00:00"
        run_ids.append(run.run_id)
    # This test isolates SQL selection/order; the fixture above separately proves
    # actual independent result readback for both success spellings.
    monkeypatch.setattr(
        run_trace_quality, "grade_trace", lambda run: {"status": "PASS", "sha256": run.run_id}
    )
    rows, _ = daemon._discover_verified_samples(2)
    assert [row["extra"]["trace_quality_ref"]["run_id"] for row in rows] == [run_ids[1], run_ids[0]]
    assert len({row["extra"]["trace_quality_ref"]["run_id"] for row in rows}) == 2
    assert len(daemon._discover_verified_samples(1)[0]) == 1


def test_jsonl_cursor_waits_for_complete_record_and_utf8(tmp_path):
    log = tmp_path / "samples.jsonl"
    first = json.dumps({"kind": "first"}).encode() + b"\n"
    second = json.dumps({"kind": "中文"}, ensure_ascii=False).encode() + b"\n"
    cut = second.index("中".encode()) + 1
    log.write_bytes(first + second[:cut])
    rows, offset = daemon._read_new_samples(log, 0)
    assert rows == [{"kind": "first"}] and offset == len(first)
    with log.open("ab") as output:
        output.write(second[cut:])
    assert daemon._read_new_samples(log, offset) == ([{"kind": "中文"}], len(first + second))


def test_unknown_and_nonfinite_rewards_never_become_success():
    for row in (
        {},
        {"success": True},
        {"success": "true", "sla_hit": True},
        {"success": True, "sla_hit": True, "reward": float("nan")},
        {"success": True, "sla_hit": True, "reward": True},
    ):
        assert daemon._extract_reward(row) == (None, None, None)


def test_cursor_retains_subthreshold_and_failed_candidates_then_dedupes_idle_ticks(
    tmp_path, monkeypatch, verified_sql_sample
):
    sample, _repository = verified_sql_sample
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"offset": 0, "unrelated_checkpoint": "preserved"}))
    monkeypatch.setattr(daemon, "STATE_FILE", state)
    log = tmp_path / "samples.jsonl"
    log.write_text(json.dumps(sample) + "\n")
    args = argparse.Namespace(
        log_path=str(log), window_size=100, epsilon=0.1, lr=0.001, update_threshold=2
    )
    calls = []

    def candidate(self, *, dataset_sha256):
        calls.append(dataset_sha256)
        return None if len(calls) == 1 else "candidate-5"

    monkeypatch.setattr(online_learner.OnlineLearner, "update_policy", candidate)
    assert not daemon.run_once(args)["updated"]
    assert json.loads(state.read_text())["offset"] == 0  # deduped one sample, below two
    args.update_threshold = 1
    assert not daemon.run_once(args)["updated"]  # controlled candidate save failure
    assert json.loads(state.read_text())["offset"] == 0
    assert daemon.run_once(args)["updated"]
    saved = json.loads(state.read_text())
    assert saved["offset"] == log.stat().st_size
    assert saved["unrelated_checkpoint"] == "preserved"
    assert saved["quality_dataset_sha256"]
    for _ in range(3):
        assert daemon.run_once(args)["new_samples"] == 0
        assert json.loads(state.read_text()) == saved
    assert len(calls) == 2 and calls[0] == calls[1]
    assert not (tmp_path / "canary_state.json").exists()
