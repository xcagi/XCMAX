"""Direct-execution smoke tests for the online update daemon."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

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


@pytest.mark.parametrize(
    "marker",
    [
        {"outcome": "complexity_observed"},
        {"extra": {"source": "task_complexity"}},
        {"extra": {"training_eligible": False}},
    ],
)
def test_complexity_observations_cannot_train_or_change_canary_even_with_full_features(
    tmp_path, monkeypatch, marker
):
    from app.neuro_bus.routing.online_learner import OnlineLearner
    from scripts.deploy import online_update_daemon as daemon

    row = {"action": "conscious", "features": [0.1] * 16, "reward": 1.0, **marker}
    assert daemon._extract_reward(row) == (None, None, None)
    log = tmp_path / "routing.jsonl"
    log.write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.setattr(daemon, "STATE_FILE", tmp_path / "offset.json")
    monkeypatch.setattr(daemon, "CANARY_STATE_FILE", tmp_path / "canary.json")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("observation affected a learner or canary decision")

    monkeypatch.setattr(OnlineLearner, "record_decision", forbidden)
    monkeypatch.setattr(OnlineLearner, "update_policy", forbidden)
    monkeypatch.setattr("app.neuro_bus.routing.policy_nn.predict_with_confidence", forbidden)
    assert daemon._evaluate_nn_accuracy([row]) == 0
    result = daemon.run_once(
        argparse.Namespace(
            log_path=str(log), window_size=10, epsilon=0.1, lr=0.01, update_threshold=1
        )
    )
    assert result["fed_to_learner"] == 0 and result["skipped"] == 1
    assert result["updated"] is False and result["canary_mode"] is None
    assert not (tmp_path / "canary.json").exists()
    assert json.loads((tmp_path / "offset.json").read_text())["offset"] == log.stat().st_size


def test_existing_rewarded_samples_still_feed_original_learner(tmp_path, monkeypatch):
    from scripts.deploy import online_update_daemon as daemon

    log = tmp_path / "routing.jsonl"
    log.write_text(json.dumps({"action": "reflex", "features": [0.1] * 16, "reward": 0.6}) + "\n")
    monkeypatch.setattr(daemon, "STATE_FILE", tmp_path / "offset.json")
    monkeypatch.setattr(daemon, "CANARY_STATE_FILE", tmp_path / "canary.json")
    monkeypatch.setattr(
        "app.neuro_bus.routing.policy_nn.predict_with_confidence", lambda _: (0, 1.0)
    )
    result = daemon.run_once(
        argparse.Namespace(
            log_path=str(log), window_size=10, epsilon=0.1, lr=0.01, update_threshold=10
        )
    )
    assert result["fed_to_learner"] == 1 and result["skipped"] == 0
    assert result["window_size"] == 1


def test_offline_training_excludes_observations_without_creating_policy(tmp_path):
    from scripts import train_routing_policy as offline

    path, output = tmp_path / "observations.jsonl", tmp_path / "policy.pt"
    observation = {
        "action": "conscious",
        "features": [0.1] * 16,
        "reward": None,
        "outcome": "complexity_observed",
        "extra": {"training_eligible": False},
    }
    path.write_text(json.dumps(observation) + "\n")
    assert offline.load_rows(path) == []
    assert offline.train(path, output, epochs=1, lr=0.01) is False
    assert not output.exists()
    valid = {"action": "reflex", "features": [0.2] * 16, "reward": 0.6}
    path.write_text(json.dumps(observation) + "\n" + json.dumps(valid) + "\n")
    assert offline.load_rows(path) == [valid]
