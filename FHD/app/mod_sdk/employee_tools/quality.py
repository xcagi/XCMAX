"""Quality, contract and platform build commands with explicit runner inputs."""

from __future__ import annotations

import shutil

from .employee_tool_ports import Payload, QualityPorts
from .results import _command_result, _err, _ok


async def run_pytest(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """运行 pytest 测试套件。"""
    if "_development_contract" in ctx:
        return await _development_pytest(ports, params, ctx)
    args = params.get("args") or ["tests/", "-q", "--tb=short"]
    if isinstance(args, str):
        args = args.split()
    env = {"XCAGI_SKIP_LEGACY_COMPAT_ROUTES": "1"}
    extra_env = params.get("env") or {}
    if isinstance(extra_env, dict):
        env.update(extra_env)
    r = await ports.run(
        [ports.python, "-m", "pytest", *[str(a) for a in args]],
        cwd=ports.root,
        timeout=int(params.get("timeout", 600)),
        env=env,
    )
    return _command_result("pytest", r, stdout_limit=8000, stderr_limit=4000)


_DEVELOPMENT_PYTEST_HOST = r"""
import json
import sys

import pytest


class OriginalCollection:
    def __init__(self):
        self.cases = []

    def pytest_itemcollected(self, item):
        self.cases.append(item.nodeid)
        item.user_properties.append(("xcagi_development_nodeid", item.nodeid))

    def pytest_collection_finish(self, session):
        if self.cases != [item.nodeid for item in session.items]:
            raise pytest.UsageError("approved development collection was reduced or changed")

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session):
        if not self.cases or self.cases != [item.nodeid for item in session.items]:
            raise pytest.UsageError("approved development collection is incomplete")

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        from _pytest.junitxml import xml_key

        writer = session.config.stash.get(xml_key, None)
        if writer is None:
            raise pytest.UsageError("original JUnit writer is unavailable")
        writer.add_global_property("xcagi_development_cases", json.dumps(self.cases))


raise SystemExit(pytest.main(sys.argv[1:], plugins=[OriginalCollection()]))
"""


async def _development_pytest(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """One approved native pytest process; capture before collection-modifying hooks."""
    import os
    from pathlib import Path

    from app.application.agent_orchestrator.verification_development import (
        development_observation,
        development_pytest_configuration,
        development_report_path,
        specialized_development_context,
    )
    from app.application.shipment_excel_elt_security import _open_directory_under_root
    from app.application.tool_execution_deadline import (
        check_invocation_deadline,
        remaining_invocation_seconds,
    )

    attempted = False
    try:
        ctx = specialized_development_context(
            str(ctx.get("employee_id") or ""),
            {"handler": "specialized", "tool": "run_pytest", "params": params},
            ctx,
        )
        contract = ctx["_development_contract"]
        root = Path(contract["workspace_root"])
        relative = development_report_path(ctx)
        report = root / relative
        if os.path.lexists(report):
            raise ValueError(
                "original pytest report already exists; reconcile instead of replaying"
            )
        timeout = min(300, int(params.get("timeout", 300)))
        timeout = int(remaining_invocation_seconds(timeout))
        if timeout <= 0:
            raise ValueError("original pytest time budget is exhausted")
        descriptor = _open_directory_under_root(root, report.parent, create=True)
        os.close(descriptor)
        check_invocation_deadline()
        configuration = development_pytest_configuration(ctx, create=True)
        attempted = True
        result = await ports.run(
            [
                ports.python,
                "-c",
                _DEVELOPMENT_PYTEST_HOST,
                *contract["test_files"],
                "-q",
                "--tb=short",
                "-o",
                "addopts=",
                "-o",
                "junit_family=xunit1",
                "-p",
                "no:cacheprovider",
                "-c",
                str(configuration),
                "--rootdir",
                str(root),
                "--confcutdir",
                str(root),
                "--junitxml",
                str(report),
            ],
            cwd=root,
            timeout=timeout,
            env={
                "PYTEST_ADDOPTS": "",
                "PYTEST_PLUGINS": "",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": os.pathsep.join((str(root), str(root / "FHD"))),
            },
        )
        if result["returncode"] != 0:
            return _err(
                "原 pytest 未通过，保留原报告待核对",
                returncode=result["returncode"],
                passed=False,
                stdout=result["stdout"][-8000:],
                stderr=result["stderr"][-4000:],
                retryable=False,
            )
        check_invocation_deadline()
        evidence = development_observation(
            ctx, report_path=relative, returncode=result["returncode"]
        )
        return _ok(
            "原 pytest 与完整收集集合已执行，等待独立读回",
            returncode=result["returncode"],
            passed=True,
            stdout=result["stdout"][-8000:],
            stderr=result["stderr"][-4000:],
            development_evidence=evidence,
        )
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return _err(
            str(exc),
            retryable=False,
            outcome_unknown=attempted,
            reconciliation_required=attempted,
            execution={
                "outcome": "unknown" if attempted else "not_executed",
                "committed": False if not attempted else None,
            },
        )


async def run_ruff_check(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """运行 ruff lint 检查。"""
    targets = params.get("targets") or ["app/", "tests/"]
    if isinstance(targets, str):
        targets = targets.split()
    r = await ports.run(
        [ports.python, "-m", "ruff", "check", *[str(t) for t in targets]], cwd=ports.root
    )
    return _command_result("ruff check", r, stdout_limit=6000, stderr_limit=3000)


async def run_ruff_format(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """运行 ruff format 检查。"""
    targets = params.get("targets") or ["app/", "tests/"]
    if isinstance(targets, str):
        targets = targets.split()
    r = await ports.run(
        [ports.python, "-m", "ruff", "format", "--check", *[str(t) for t in targets]],
        cwd=ports.root,
    )
    return _command_result("ruff format", r, stdout_limit=4000, stderr_limit=2000)


async def run_mypy(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """运行 mypy 类型检查。"""
    targets = params.get("targets") or ["app/"]
    if isinstance(targets, str):
        targets = targets.split()
    r = await ports.run(
        [ports.python, "-m", "mypy", *[str(t) for t in targets]], cwd=ports.root, timeout=300
    )
    return _command_result("mypy", r, stdout_limit=8000, stderr_limit=4000)


async def check_coverage(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """检查覆盖率棘轮（只升不降）。"""
    r = await ports.script(ports.scripts / "dev" / "coverage_ratchet.py", "--check", cwd=ports.root)
    return _command_result("coverage ratchet", r, stdout_limit=4000, stderr_limit=2000)


async def count_type_debt(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """统计类型债务。"""
    r = await ports.script(ports.scripts / "dev" / "count_type_debt.py", cwd=ports.root)
    return _command_result("type debt", r, stdout_limit=4000, stderr_limit=2000)


async def count_raw_sql(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """统计 SQL 债务。"""
    r = await ports.script(ports.scripts / "dev" / "count_raw_sql.py", cwd=ports.root)
    return _command_result("raw sql", r, stdout_limit=4000, stderr_limit=2000)


async def run_arch_fitness(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """运行架构适配度检查。"""
    r = await ports.script(ports.root / "scripts" / "arch_fitness.py", cwd=ports.root)
    return _command_result("arch fitness", r, stdout_limit=6000, stderr_limit=3000)


async def verify_version_anchors(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """校验版本锚点。"""
    r = await ports.script(ports.scripts / "dev" / "verify_version_anchors.py", cwd=ports.root)
    return _command_result("version anchors", r, stdout_limit=4000, stderr_limit=2000)


async def verify_employee_contract(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """验证员工契约。"""
    r = await ports.script(ports.scripts / "dev" / "verify_employee_contract.py", cwd=ports.root)
    return _command_result("employee contract", r, stdout_limit=6000, stderr_limit=3000)


async def mutation_kill_report(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """变异测试杀死率报告。"""
    r = await ports.script(
        ports.scripts / "dev" / "mutation_kill_report.py", cwd=ports.root, timeout=600
    )
    return _command_result("mutation kill", r, stdout_limit=6000, stderr_limit=3000)


async def frontend_lint(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """前端 ESLint 检查。"""
    return await _frontend(ports, "lint", "eslint")


async def frontend_typecheck(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """前端 vue-tsc 类型检查。"""
    return await _frontend(ports, "type-check", "type-check")


async def frontend_test(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """前端 Vitest 单元测试。"""
    return await _frontend(ports, "test", "vitest")


async def android_gradle_build(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """Flutter Android debug 构建检查（外部工具名为兼容既有调用保留）。"""
    if not params.get("confirm"):
        return _err("android_gradle_build 需 confirm=true 确认", requires_confirm=True)
    flutter_dir = ports.root / "mobile-flutter-poc"
    if not (flutter_dir / "pubspec.yaml").is_file():
        return _err("mobile-flutter-poc/pubspec.yaml 不存在")
    flutter = shutil.which("flutter")
    if not flutter:
        return _ok("flutter 未安装（跳过）", skipped=True)
    r = await ports.run([flutter, "build", "apk", "--debug"], cwd=flutter_dir, timeout=900)
    return _command_result("flutter build apk", r, stdout_limit=6000, stderr_limit=3000)


async def sandbox_python(ports: QualityPorts, params: Payload, ctx: Payload) -> Payload:
    """执行受确认门禁的项目 Python 检查（30 秒超时）；不提供操作系统沙箱。"""
    code = str(params.get("code") or "").strip()
    if not code:
        return _err("缺少 code 参数")
    if len(code) > 20000:
        return _err("代码过长（>20KB）")
    for forbidden in ("import os", "import subprocess", "import shutil", "open(", "__import__"):
        if forbidden in code and (not params.get("confirm")):
            return _err(f"检测到受限操作 {forbidden!r}，需 confirm=true", requires_confirm=True)
    r = await ports.run(
        [ports.python, "-c", code], cwd=ports.root, timeout=30, env={"XCAGI_SANDBOX": "1"}
    )
    return _command_result("sandbox", r, stdout_limit=4000, stderr_limit=2000)


async def _frontend(ports: QualityPorts, command: str, label: str) -> Payload:
    directory = ports.root / "frontend"
    if not (directory / "package.json").is_file():
        return _err("frontend/package.json 不存在")
    npm = shutil.which("npm")
    if not npm:
        return _ok("npm 未安装（跳过）", skipped=True)
    result = await ports.run([npm, "run", command], cwd=directory, timeout=300)
    return _command_result(label, result, stdout_limit=6000, stderr_limit=3000)
