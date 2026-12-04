"""Single-pass maintenance CLI and retirement of its former owned scheduler."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

FHD_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = FHD_ROOT / "scripts/deploy/online_update_daemon.py"
RETIRE = FHD_ROOT / "scripts/deploy/fhd-install-online-update-cron.sh"


def test_script_help_imports_app_from_fhd_working_directory() -> None:
    """An explicit maintenance command works from the deployed release root."""
    completed = subprocess.run(
        [sys.executable, "-I", "scripts/deploy/online_update_daemon.py", "--help"],
        cwd=FHD_ROOT,
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("arguments", [[], ["--once", "--interval", "1"]])
def test_implicit_or_interval_scheduler_is_rejected(arguments):
    completed = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *arguments],
        cwd=FHD_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 2


def test_explicit_once_invokes_existing_sql_consumer_exactly_once(monkeypatch, capsys):
    from app.application import neuro_learning

    calls = []

    def tick(**kwargs):
        calls.append(kwargs)
        return {
            "updated": False,
            "window_size": 0,
            "reason": "missing_routing_decision",
            "source_recovery": {"inserted": 1, "eligible": 0},
        }

    monkeypatch.setattr(neuro_learning, "run_learning_tick", tick)
    spec = importlib.util.spec_from_file_location("online_update_maintenance", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(["--once", "--window-size", "256", "--update-threshold", "64"]) == 0
    assert len(calls) == 1 and calls[0]["window_size"] == 256
    assert calls[0]["update_threshold"] == 64
    assert "missing_routing_decision" in capsys.readouterr().out


@pytest.fixture
def cron_environment(tmp_path):
    commands = tmp_path / "commands"
    commands.mkdir()
    state = tmp_path / "crontab"
    calls = tmp_path / "calls"
    script = commands / "crontab"
    script.write_text(
        f"#!{sys.executable}\n"
        + """import os
import sys
from pathlib import Path
state = Path(os.environ["TEST_CRON_STATE"])
calls = Path(os.environ["TEST_CRON_CALLS"])
mode = os.environ.get("TEST_CRON_MODE", "")
previous = calls.read_text() if calls.exists() else ""
with calls.open("a") as stream:
    stream.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["-l"]:
    if mode == "read_error":
        print("permission denied", file=sys.stderr)
        sys.exit(1)
    if not state.exists():
        print("no crontab for fixture", file=sys.stderr)
        sys.exit(1)
    if mode == "concurrent_change" and previous.count("-l\\n") == 1:
        with state.open("a") as stream:
            stream.write("0 * * * * /another-owner/job\\n")
    sys.stdout.write(state.read_text())
else:
    if mode == "write_error":
        print("write denied", file=sys.stderr)
        sys.exit(2)
    state.write_text(Path(sys.argv[1]).read_text())
"""
    )
    script.chmod(0o755)
    root = tmp_path / "runtime"
    environment = {
        **os.environ,
        "PATH": str(commands) + os.pathsep + os.environ["PATH"],
        "FHD_INSTALL_VIA_SSH": "0",
        "FHD_DEPLOY_ROOT": str(root),
        "FHD_ONLINE_UPDATE_SCRIPT": str(root / "scripts/deploy/online_update_daemon.py"),
        "FHD_ONLINE_CRON_BACKUP_DIR": str(tmp_path / "backups"),
        "FHD_PYTHON": sys.executable,
        "TEST_CRON_STATE": str(state),
        "TEST_CRON_CALLS": str(calls),
    }
    return state, calls, environment


def _managed(root: str, schedule: str = "*/5 * * * *") -> str:
    return (
        f"{schedule} flock -n /tmp/fhd-online-update.lock -c 'cd {root} && "
        f"/venv/bin/python {root}/scripts/deploy/online_update_daemon.py --once "
        ">> /var/log/fhd-online-update.log 2>&1'\n"
    )


def _retire(environment):
    return subprocess.run(
        ["bash", str(RETIRE)], env=environment, capture_output=True, text=True, timeout=10
    )


def test_retirement_removes_only_owned_commands_and_is_idempotent(cron_environment):
    state, calls, environment = cron_environment
    preserved = (
        "# online_update_daemon.py fhd-online-update.log\n"
        "SHELL=/bin/bash\n\n0 1 * * * /backup/run\n"
        "0 * * * * echo 'fhd-online-update.lock online_update_daemon.py'\n"
        + _managed("/another/deployment")
        + _managed(environment["FHD_DEPLOY_ROOT"]).replace("online_update_daemon.py", "other.py")
    )
    original = (
        _managed(environment["FHD_DEPLOY_ROOT"])
        + preserved
        + _managed(environment["FHD_DEPLOY_ROOT"], "@reboot")
    )
    state.write_text(original)
    result = _retire(environment)
    assert result.returncode == 0, result.stderr
    assert state.read_text() == preserved
    backups = list(Path(environment["FHD_ONLINE_CRON_BACKUP_DIR"]).glob("*.bak"))
    assert len(backups) == 1 and backups[0].read_text() == original
    result = _retire(environment)
    assert result.returncode == 0, result.stderr
    assert state.read_text() == preserved
    assert len([call for call in calls.read_text().splitlines() if call != "-l"]) == 1
    assert len(list(backups[0].parent.glob("*.bak"))) == 1


def test_no_existing_crontab_never_creates_a_scheduler(cron_environment):
    state, calls, environment = cron_environment
    result = _retire(environment)
    assert result.returncode == 0, result.stderr
    assert not state.exists()
    assert calls.read_text() == "-l\n"


@pytest.mark.parametrize("mode", ["read_error", "write_error", "concurrent_change"])
def test_retirement_failure_preserves_current_crontab(cron_environment, mode):
    state, _, environment = cron_environment
    original = _managed(environment["FHD_DEPLOY_ROOT"])
    state.write_text(original)
    result = _retire({**environment, "TEST_CRON_MODE": mode})
    assert result.returncode != 0
    assert state.read_text() == original + (
        "0 * * * * /another-owner/job\n" if mode == "concurrent_change" else ""
    )


@pytest.mark.parametrize(
    "name,commit_marker",
    [
        ("fhd-apply-release.sh", "fhd_complete_release_identity"),
        ("fhd-bootstrap-staging-cvm.sh", 'verify_release_identity_payload "$PUBLIC_HEALTH"'),
    ],
)
def test_cleanup_failure_after_verified_deploy_does_not_retry_release(
    tmp_path, name, commit_marker
):
    source = (FHD_ROOT / "scripts/deploy" / name).read_text()
    start = source.index("# Retire only this deployment's")
    assert start > source.index(commit_marker)
    block = source[start : source.index("\nfi\n", start) + len("\nfi\n")]
    deploy = tmp_path / "runtime"
    installer = deploy / "scripts/deploy/fhd-install-online-update-cron.sh"
    installer.parent.mkdir(parents=True)
    installer.write_text(
        'test "$FHD_DEPLOY_ROOT" = "$TEST_EXPECTED_DEPLOY_ROOT" || exit 99\nexit 7\n'
    )
    completed = subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail\nlog() { echo "$*"; }\nDEPLOY_ROOT='
            + shlex.quote(str(deploy))
            + "\n"
            + block
            + "printf 'release remains committed\\n'\n",
        ],
        env={**os.environ, "FHD_INSTALL_VIA_SSH": "1", "TEST_EXPECTED_DEPLOY_ROOT": str(deploy)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    assert "release remains committed" in completed.stdout
    assert "旧学习 cron 清理失败" in completed.stdout + completed.stderr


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
