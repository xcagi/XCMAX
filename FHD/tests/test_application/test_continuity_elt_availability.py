"""Legacy ELT script tasks are read-only; the core owns live execution controls.

The retained process-cleanup check covers the shared process primitive still
used by canonical workbook recalculation. It does not revive JSON task dispatch.
"""

import json
import multiprocessing
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.employee_runtime.task_continuity import TaskContinuityRuntime, ledger_path


def dispatch(root, op, task_id="task_original", **extra):
    runtime = TaskContinuityRuntime(ledger_path(root), workspace=root)
    return runtime.dispatch("clerk", "", {"op": op, "task_id": task_id, **extra})


def historical_elt(root, status="running"):
    (root / "tools").mkdir()
    (root / "tools/elt_hold.py").write_text(
        "import pathlib,time\npathlib.Path('entered').write_text('started')\ntime.sleep(30)"
    )
    path = ledger_path(root)
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "tasks": {
                    "task_original": {
                        "task_id": "task_original",
                        "status": "recovering",
                        "steps": [
                            {
                                "step_id": "one",
                                "tool": "elt_hold",
                                "status": status,
                                "idempotency_key": "original-effect",
                            }
                        ],
                    }
                },
                "tool_calls": {
                    "original-call": {
                        "tool_call_id": "original-call",
                        "task_id": "task_original",
                        "status": status,
                    }
                },
                "side_effects": {
                    "original-effect": {"invocations": 1, "result": {"outcome": "unknown"}}
                },
            }
        )
    )
    return path.read_bytes()


@pytest.mark.parametrize("operation", ["run_tools", "pause", "resume", "restart", "retry_step"])
@pytest.mark.parametrize("status", ["running", "unknown", "success"])
def test_historical_elt_never_spawns_or_replays(tmp_path, monkeypatch, operation, status):
    original = historical_elt(tmp_path, status)

    def forbidden_spawn(*args, **kwargs):
        pytest.fail("retired JSON task spawned a subprocess")

    monkeypatch.setattr(subprocess, "Popen", forbidden_spawn)
    result = dispatch(tmp_path, operation)
    assert result["error_code"] == "legacy_continuity_reconciliation_required"
    assert result["success"] is False and result["business_success"] is False
    assert result["requires_reconciliation"] is True and result["retryable"] is False
    assert ledger_path(tmp_path).read_bytes() == original
    assert not (tmp_path / "entered").exists()


def _return_retirement(root, queue):
    queue.put(dispatch(root, "run_tools"))


def test_cross_process_retirement_never_waits_on_historical_ledger_lock(tmp_path):
    import fcntl

    original = historical_elt(tmp_path)
    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    with (tmp_path / ".xcmax/employee_task_ledger.lock").open("w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        process = ctx.Process(target=_return_retirement, args=(tmp_path, queue))
        process.start()
        try:
            result = queue.get(timeout=3)
            assert result["error_code"] == "legacy_continuity_reconciliation_required"
        finally:
            process.join(3)
            if process.is_alive():
                process.kill()
                process.join()
            queue.close()
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    assert process.exitcode == 0
    assert ledger_path(tmp_path).read_bytes() == original
    assert not (tmp_path / "entered").exists()


def test_concurrent_retired_commands_cannot_overwrite_late_receipt(tmp_path):
    original = historical_elt(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        commands = [
            pool.submit(dispatch, tmp_path, op)
            for op in ("run_tools", "retry_step", "pause", "restart")
        ]
        assert all(command.result(timeout=3)["requires_reconciliation"] for command in commands)
    assert ledger_path(tmp_path).read_bytes() == original
    assert not (tmp_path / "entered").exists()


def test_expired_or_renewed_budget_cannot_revive_legacy_script(tmp_path):
    from app.application.tool_execution_deadline import invocation_deadline

    original = historical_elt(tmp_path)
    for budget in (-1, 5):
        with invocation_deadline(time.monotonic() + budget):
            result = dispatch(tmp_path, "retry_step", step_id="one")
        assert result["error_code"] == "legacy_continuity_reconciliation_required"
    assert ledger_path(tmp_path).read_bytes() == original
    assert not (tmp_path / "entered").exists()


def test_timeout_reaps_descendants_even_after_parent_exits(tmp_path):
    from app.application.employee_runtime.continuity_tool_wait import run_process

    child = "import time,pathlib;time.sleep(.5);pathlib.Path('escaped').write_text('bad')"
    script = f"import subprocess,sys;subprocess.Popen([sys.executable,'-c',{child!r}])"
    with pytest.raises(subprocess.TimeoutExpired):
        run_process([sys.executable, "-c", script], input="", cwd=tmp_path, timeout=0.15)
    time.sleep(0.6)
    assert not (tmp_path / "escaped").exists()
