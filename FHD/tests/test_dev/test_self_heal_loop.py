import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/dev"))
import self_heal_loop as loop

BASE = {
    "wo": "WO-123456789abc",
    "stage": "repro_red",
    "cmd": "pytest -q tests/test_regression.py",
    "cwd": "",
    "timeout": 10,
    "expected_signature": "expected failure signature",
    "note": "",
    "artifact_sha256": "",
    "release_sha": "",
}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    receipts = {"diagnosis": {"gate_status": "DIAGNOSED"}}
    monkeypatch.setattr(loop, "_LOOP_DIR", tmp_path)
    monkeypatch.setattr(loop, "gate_receipts", lambda _: receipts)
    monkeypatch.setattr(loop, "record_gate", lambda *_, **__: {"ok": True})
    return receipts


def args(**changes):
    return Namespace(**(BASE | changes))


@pytest.mark.parametrize("output", ["other", "expected failure signature"])
def test_red_requires_signature(setup, output):
    with patch.object(
        loop.subprocess, "run", return_value=subprocess.CompletedProcess("pytest", 1, output, "")
    ):
        assert loop.cmd_run(args()) == (output != "expected failure signature")


def test_green_repeats_red_command_and_directory(setup):
    setup["repro"] = {
        "gate_status": "RED",
        "evidence": {"command": BASE["cmd"], "cwd": str(loop._FHD_ROOT)},
    }
    with (
        patch.object(loop.subprocess, "run") as run,
        pytest.raises(SystemExit, match="相同的命令和工作目录"),
    ):
        loop.cmd_run(args(stage="fix_green", expected_signature="", cmd="pytest -q other.py"))
    run.assert_not_called()


@pytest.mark.parametrize("stage", ["repro_red", "fix_green", "customer_retest"])
@pytest.mark.parametrize(
    "failure", ["unavailable", "empty", "no_token", "empty_gate", "bad_ref", "conflicting_status"]
)
def test_shared_gate_blocks_before_subprocess(tmp_path, monkeypatch, stage, failure):
    from app.domain.shared_services import gate, ssot

    for key in (
        "WORK_ORDER_MARKET_BASE",
        "WORK_ORDER_MARKET_URL",
        "WORK_ORDER_MARKET_TOKEN",
        "MARKET_ADMIN_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(ssot, "_STORE_DIR", tmp_path)
    monkeypatch.setattr(ssot, "_EVENTS_FILE", tmp_path / "work_orders.jsonl")
    wo_id = ssot.upsert_candidate(source="loop-test", dedup_key="cached-pass", reason="r")["wo_id"]
    name, _, _ = loop._STAGES[stage]
    dependent = {
        "repro_red": ("diagnosis", "DIAGNOSED"),
        "fix_green": ("repro", "RED"),
        "customer_retest": ("release", "RELEASED"),
    }[stage]
    assert gate.record_gate(
        wo_id, *dependent, evidence={"command": BASE["cmd"], "cwd": str(loop._FHD_ROOT)}
    )["ok"]
    original = ssot._EVENTS_FILE.read_bytes()
    monkeypatch.setenv("WORK_ORDER_MARKET_BASE", "https://market.test")
    if failure != "no_token":
        monkeypatch.setenv("WORK_ORDER_MARKET_TOKEN", "test-only-token")

    def request(*_args, **_kwargs):
        if failure == "unavailable":
            raise ssot._RemoteUnavailable()
        if failure in {"empty_gate", "bad_ref", "conflicting_status"}:
            receipt = {
                "event": "gate",
                "ref": {
                    "gate": dependent[0],
                    "gate_status": dependent[1],
                    "evidence": {"command": BASE["cmd"], "cwd": str(loop._FHD_ROOT)},
                },
            }
            invalid = {"event": "gate", "ref": {} if failure == "empty_gate" else []}
            if failure == "conflicting_status":
                invalid = {**receipt, "gate_status": "rejected"}
            return {"wo_id": wo_id, "history": [receipt, invalid]}
        return {}

    monkeypatch.setattr(ssot, "_remote_request", request)
    with (
        patch.object(loop.subprocess, "run", side_effect=AssertionError("must not execute")) as run,
        pytest.raises(SystemExit, match="门禁阻断"),
    ):
        if stage == "customer_retest":
            loop.cmd_retest(
                Namespace(
                    wo=wo_id,
                    spec="not-run.json",
                    base_url="https://customer.test",
                    expect_version="",
                    issue_comment="",
                )
            )
        else:
            loop.cmd_run(args(wo=wo_id, stage=stage))
    run.assert_not_called()
    assert name not in gate.gate_receipts(wo_id)
    assert ssot._EVENTS_FILE.read_bytes() == original
