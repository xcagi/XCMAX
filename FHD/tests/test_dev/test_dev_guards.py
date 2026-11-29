"""dev_guards 聚合守卫脚本单测。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def test_guards_include_static_guards():
    """dev-guards 聚合了游离的静态守卫脚本。"""
    from scripts.dev.dev_guards import GUARDS

    names = {g[0] for g in GUARDS}
    for expected in (
        "layer-ratchet",
        "type-debt",
        "raw-sql",
        "coverage-ramp-stubs",
        "test-bloat",
        "requirements-lock",
        "mods-inline-ui",
        "utils-boundary",
    ):
        assert expected in names, f"缺少守卫: {expected}"


def test_every_guard_has_argv_and_blocking():
    """每个守卫都有 argv 与 blocking 标志。"""
    from scripts.dev.dev_guards import GUARDS

    for name, argv, blocking in GUARDS:
        assert argv and argv[0] == "python"
        assert isinstance(blocking, bool)


def test_run_all_returns_int():
    """run_all 返回 (退出码, 结果列表)，退出码为 0/1/2。"""
    from scripts.dev.dev_guards import run_all

    code, results = run_all(verbose=False)
    assert code in (0, 1, 2)
    assert len(results) == len(__import__("scripts.dev.dev_guards", fromlist=["GUARDS"]).GUARDS)
    # 至少 1 个 blocking 守卫通过
    assert any(r["blocking"] and r["status"] == "ok" for r in results)


def test_domain_registered_in_registry():
    """dev-guards 域已在 ssot.yaml 注册且 enabled。"""
    from scripts.dev.ssot_plugins.plugin_base import find_domain, load_registry

    d = find_domain(load_registry(), "dev-guards")
    assert d is not None, "dev-guards 域未注册"
    assert d.get("enabled", True), "dev-guards 域未启用"


def test_ssot_gate_checks_dev_guards():
    """ssot_cli check dev-guards 可执行（返回 0 或 1）。"""
    from scripts.dev.ssot_cli import main

    code = main(["check", "dev-guards"])
    assert code in (0, 1)


@pytest.mark.parametrize(
    "relative,source,broken",
    [
        (
            "application/employee_runtime/agent_runner.py",
            """
from app.application.agent_runtime.gateway import run_runtime_task as submit
def once():
    return submit(task="original")
def run_employee_agent_loop():
    metadata = [str(item) for item in range(3)]
    return once()
""",
            False,
        ),
        (
            "application/employee_runtime/agent_runner.py",
            """
from app.application.agent_runtime.gateway import run_runtime_task as submit
def once():
    return submit(task="original")
def run_employee_agent_loop():
    while True:
        once()
""",
            True,
        ),
        (
            "application/employee_runtime/agent_runner.py",
            """
from app.application.agent_runtime.gateway import run_runtime_task as submit
def run_employee_agent_loop():
    return [submit(task="original") for attempt in range(3)]
""",
            True,
        ),
        (
            "application/employee_runtime/agent_runner.py",
            """
from app.application.agent_runtime.gateway import run_runtime_task
def run_employee_agent_loop():
    run_runtime_task(task="original")
    return run_runtime_task(task="original")
""",
            True,
        ),
        (
            "application/employee_runtime/agent_runner.py",
            """
from app.application.private_runtime import run_runtime_task
def run_employee_agent_loop():
    return run_runtime_task(task="original")
""",
            True,
        ),
        (
            "fastapi_routes/mobile_extensions/backends.py",
            """
def execute_employee():
    from app.application.employee_runtime.executor import execute_employee_task_local as operation
    return operation()
def unrelated():
    from app.db.session import get_db as operation
    return operation()
""",
            False,
        ),
        (
            "fastapi_routes/admin_control/employee_run.py",
            """
class EmployeeRunner:
    def run(self, work):
        while True:
            self._backend.execute(work, 1)
""",
            True,
        ),
        (
            "application/admin_control/employee_run.py",
            """
def execute_admitted_employee(work, execute):
    for attempt in range(3):
        execute(work)
""",
            True,
        ),
        (
            "application/super_employee/development.py",
            """
class DevelopmentWorkflow:
    def run_dev_task_loop_locked(self):
        while True:
            self._coding.run_once("repair again")
""",
            True,
        ),
        (
            "application/group_chat/employee_registry.py",
            """
from app.mod_sdk.mod_employee_llm import mod_employee_complete as complete
async def _default_completion(messages):
    return await complete(messages)
""",
            True,
        ),
        (
            "application/super_employee_service.py",
            """
import asyncio
class SuperEmployeeService:
    async def invoke_stream(self):
        from .super_employee.canonical import submit
        return await asyncio.to_thread(submit, self)
""",
            False,
        ),
        (
            "application/super_employee_service.py",
            # Source data written to tmp_path for static AST inspection, never executed.
            (
                "\n"
                "import asyncio\n"
                "class SuperEmployeeService:\n"
                "    async def invoke_stream(self):\n"
                "        from .super_employee.canonical import submit\n"
                "        while True:\n"
                "            await asyncio.to_thread(submit, self)\n"
            ),
            True,
        ),
        (
            "application/super_employee_service.py",
            """
class SuperEmployeeService:
    def invoke(self):
        from .super_employee.canonical import submit
        submit(self)
        return self._invoke_native()
""",
            True,
        ),
        (
            "application/attachment_evidence.py",
            """
from app.infrastructure.llm.invoke import chat_completion_openai_format as complete
from app.application.attachment_artifacts.tools import execute_tool as dispatch
async def plan(message):
    return await complete(message)
async def collect_evidence(message, artifacts):
    calls = await plan(message)
    return [dispatch(call) for call in calls]
""",
            True,
        ),
        (
            "application/attachment_evidence.py",
            """
async def collect_evidence(message, artifacts):
    # execute_tool and chat_completion in documentation are not executions.
    return [store.get(artifact) for artifact in artifacts]
""",
            False,
        ),
        (
            "application/super_employee/cli.py",
            """
async def read_stream(proc):
    while True:
        yield await proc.stdout.readline()
""",
            False,
        ),
        (
            "application/agent_orchestrator/fixed_workflow.py",
            """
def execute(plan):
    for step in plan:
        execute_step(step)
""",
            False,
        ),
    ],
    ids=[
        "delegated-helper",
        "helper-retry",
        "comprehension-retry",
        "double-dispatch",
        "wrong-runtime-import",
        "scoped-mobile-alias",
        "admin-retry",
        "moved-admin-retry",
        "cli-repair-loop",
        "group-native-model",
        "super-thread-delegate",
        "super-thread-retry",
        "super-native-bypass",
        "attachment-private-plan",
        "fixed-preview",
        "vendor-stream",
        "fixed-workflow",
    ],
)
def test_agent_kernel_guard_rejects_real_bypasses(tmp_path, monkeypatch, relative, source, broken):
    from scripts import arch_fitness as guard

    app = tmp_path / "app"
    path = app / relative
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "APP_DIR", app)
    monkeypatch.setattr(guard, "MODSTORE_SERVER_DIR", tmp_path / "absent")
    monkeypatch.setattr(guard, "BASELINE_FILE", tmp_path / "baseline.txt")
    monkeypatch.setattr(guard, "VIOLATIONS", [])
    monkeypatch.setattr(guard, "WARNINGS", [])
    assert guard.main([]) == int(broken)
    if broken:
        assert any(v.startswith("[agent-kernel]") for v in guard.VIOLATIONS)
        guard.BASELINE_FILE.write_text("\n".join(map(guard._violation_key, guard.VIOLATIONS)))
        assert guard.main([]) == 1
        assert guard.main(["--update-baseline"]) == 1
