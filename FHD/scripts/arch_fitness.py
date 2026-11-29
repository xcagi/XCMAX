#!/usr/bin/env python3
"""
Architecture Fitness Function

Validates architectural invariants that should hold true across all commits.
Run: python scripts/arch_fitness.py
Exit code: 0 = all checks pass, 1 = violations found
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"
MODSTORE_SERVER_DIR = (
    REPO_ROOT.parent / "成都修茈科技有限公司" / "MODstore_deploy" / "modstore_server"
)

MAX_FILE_LINES = 800
BASELINE_FILE = Path(__file__).resolve().parent / "arch_fitness_baseline.txt"

VIOLATIONS: list[str] = []
WARNINGS: list[str] = []

# Only admission/delegation seams: vendor I/O and fixed workflow iteration are
# intentionally outside this contract. Include both sides of the admin move.
_AGENT_ADAPTERS = {
    "application/ai_chat_app_service.py": {
        "AIChatApplicationService._process_chat_impl": "app.application.agent_runtime.chat.run_runtime_chat",
    },
    "application/employee_runtime/agent_runner.py": {
        "run_employee_agent_loop": "app.application.agent_runtime.gateway.run_runtime_task"
    },
    "application/group_chat/employee_registry.py": {
        "_default_completion": "app.application.agent_runtime.gateway.run_runtime_task_async"
    },
    "fastapi_routes/mobile_extensions/backends.py": {
        "execute_employee": "app.application.employee_runtime.executor.execute_employee_task_local"
    },
    "application/attachment_evidence.py": {"collect_evidence": ""},
    "application/super_employee/development.py": {
        "DevelopmentWorkflow.run_dev_task_loop_locked": "self._coding.run_once",
    },
    "application/super_employee_service.py": {
        "SuperEmployeeService.invoke": "app.application.super_employee.canonical.submit",
        "SuperEmployeeService.invoke_stream": "app.application.super_employee.canonical.submit",
    },
    "application/employee_runtime/task_continuity.py": {
        "TaskContinuityRuntime.dispatch": "orchestrator.start_run_from_plan",
    },
    **{
        f"{root}/employee_run.py": {
            "EmployeeRunner.run": "self._backend.execute",
            "execute_admitted_employee": "execute",
        }
        for root in ("fastapi_routes/admin_control", "application/admin_control")
    },
    **{
        f"{root}/employee_backend.py": {
            "CanonicalEmployeeBackend.execute": "app.application.agent_orchestrator.tool_executor.execute_with_tool_deadline",
        }
        for root in ("fastapi_routes/admin_control", "application/admin_control")
    },
}
_RAW_AGENT_CALLS = {
    "chat_completion",
    "chat_completion_openai_format",
    "mod_employee_complete",
    "execute_tool",
    "AgentToolExecutor",
    "_invoke_native",
    "_invoke_native_stream",
}


def _agent_body_nodes(node: ast.AST):
    """Inspect executed syntax; a nested helper is visited only when called."""
    yield node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            yield from _agent_body_nodes(child)


def _agent_call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_agent_call_name(node.value)}.{node.attr}"
    return ""


def check_agent_entrypoints() -> None:
    """A01: adapters delegate once and cannot grow a private model/tool loop."""
    for relative, contracts in _AGENT_ADAPTERS.items():
        path = APP_DIR / relative
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        functions = {}
        aliases = {}
        for node in ast.walk(tree):
            scope = parents.get(node)
            while scope is not None and not isinstance(
                scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                scope = parents.get(scope)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names, parent = [node.name], parents.get(node)
                while parent is not None:
                    if isinstance(parent, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        names.insert(0, parent.name)
                    parent = parents.get(parent)
                functions[".".join(names)] = node
            elif isinstance(node, ast.ImportFrom):
                package = ["app", *Path(relative).parts[:-1]]
                module = node.module or ""
                if node.level:
                    module = ".".join(package[: len(package) + 1 - node.level] + module.split("."))
                aliases.setdefault(scope, {}).update(
                    {a.asname or a.name: f"{module}.{a.name}" for a in node.names}
                )
            elif isinstance(node, ast.Import):
                aliases.setdefault(scope, {}).update(
                    {
                        a.asname or a.name.split(".")[0]: a.name
                        if a.asname
                        else a.name.split(".")[0]
                        for a in node.names
                    }
                )

        def call_name(node):
            name = _agent_call_name(node.func)
            if name == "asyncio.to_thread" and node.args:
                name = _agent_call_name(node.args[0])
            first, *rest = name.split(".")
            scope = node
            while scope is not None:
                if first in aliases.get(scope, {}):
                    first = aliases[scope][first]
                    break
                scope = parents.get(scope)
            return ".".join([first, *rest])

        def local_target(name, caller):
            candidates = [name, f"{caller}.{name}"]
            if name.startswith("self."):
                candidates.append(f"{caller.rsplit('.', 1)[0]}.{name[5:]}")
            return next((candidate for candidate in candidates if candidate in functions), "")

        calls = {
            name: [node for node in _agent_body_nodes(body) if isinstance(node, ast.Call)]
            for name, body in functions.items()
        }
        for entry, delegate in contracts.items():
            if entry not in functions:
                continue  # A moved entry may remain only as a compatibility import.
            reachable, pending = set(), [entry]
            while pending:
                current = pending.pop()
                if not current or current in reachable:
                    continue
                reachable.add(current)
                pending.extend(local_target(call_name(node), current) for node in calls[current])
            dispatching = {
                name
                for name in reachable
                if delegate and any(call_name(c) == delegate for c in calls[name])
            }
            while expanded := {
                name
                for name in reachable - dispatching
                if any(local_target(call_name(c), name) in dispatching for c in calls[name])
            }:
                dispatching.update(expanded)
            errors = []
            if delegate and entry not in dispatching:
                errors.append(f"{entry} must delegate to {delegate}")
            elif (
                delegate
                and delegate != "self._coding.run_once"
                and sum(call_name(node) == delegate for name in reachable for node in calls[name])
                != 1
            ):
                errors.append(f"{entry} must contain exactly one {delegate} dispatch")
            for name in reachable:
                for node in calls[name]:
                    target = call_name(node)
                    if (
                        target.rsplit(".", 1)[-1] in _RAW_AGENT_CALLS
                        or target in {"subprocess.run", "subprocess.Popen"}
                        or target.endswith((".chat.completions.create", ".responses.create"))
                    ):
                        errors.append(f"{name}:{node.lineno} bypasses the kernel via {target}")
                for loop in _agent_body_nodes(functions[name]):
                    if not isinstance(
                        loop,
                        (
                            ast.For,
                            ast.AsyncFor,
                            ast.While,
                            ast.ListComp,
                            ast.SetComp,
                            ast.DictComp,
                            ast.GeneratorExp,
                        ),
                    ):
                        continue
                    if any(
                        isinstance(node, ast.Call)
                        and (
                            call_name(node) == delegate
                            and bool(delegate)
                            or local_target(call_name(node), name) in dispatching
                        )
                        for node in _agent_body_nodes(loop)
                    ):
                        errors.append(f"{name}:{loop.lineno} repeats admitted execution")
            if errors:
                VIOLATIONS.append(
                    f"[agent-kernel] {path.relative_to(REPO_ROOT)} — " + "; ".join(errors)
                )


def _violation_key(violation: str) -> str:
    """基线键：`[check-type] path`（不含行号与行数后缀）。"""
    key = violation.split(" — ", 1)[0].strip() if " — " in violation else violation.strip()
    if "] " in key:
        prefix, path_part = key.split("] ", 1)
        path_part = path_part.replace("\\", "/")
        return f"{prefix}] {path_part}"
    return key.replace("\\", "/")


def _load_baseline_keys() -> set[str]:
    if not BASELINE_FILE.is_file():
        return set()
    keys: set[str] = set()
    for raw in BASELINE_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        keys.add(_violation_key(line))
    return keys


def _is_excluded_path(path: Path) -> bool:
    parts = path.parts
    if "__pycache__" in parts:
        return True
    if any(".v1_backup" in p for p in parts):
        return True
    name = path.name
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    return False


def _count_lines(path: Path) -> int:
    try:
        with path.open(encoding="utf-8", errors="replace") as source:
            return sum(1 for _ in source)
    except (OSError, UnicodeDecodeError):
        return 0


def check_no_v1_backup_files() -> None:
    for path in APP_DIR.rglob("*.v1_backup"):
        rel = path.relative_to(REPO_ROOT)
        VIOLATIONS.append(f"[v1_backup] {rel} — backup file must be removed")


def check_routes_not_import_services() -> None:
    routes_dirs = [APP_DIR / "routes", APP_DIR / "fastapi_routes"]
    for routes_dir in routes_dirs:
        if not routes_dir.is_dir():
            continue
        for py in routes_dir.rglob("*.py"):
            rel = py.relative_to(REPO_ROOT)
            try:
                tree = ast.parse(py.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom):
                    continue
                if node.module and "app.services" in node.module:
                    names = ", ".join(a.name for a in node.names)
                    VIOLATIONS.append(
                        f"[routes->services] {rel}:{node.lineno} — "
                        f"from {node.module} import {names} "
                        f"(routes should use app.application, not app.services)"
                    )


def check_domain_not_depend_on_infrastructure() -> None:
    domain_dir = APP_DIR / "domain"
    if not domain_dir.is_dir():
        return
    for py in domain_dir.rglob("*.py"):
        rel = py.relative_to(REPO_ROOT)
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.module and "app.infrastructure" in node.module:
                names = ", ".join(a.name for a in node.names)
                VIOLATIONS.append(
                    f"[domain->infrastructure] {rel}:{node.lineno} — "
                    f"from {node.module} import {names} "
                    f"(domain must not depend on infrastructure)"
                )


def check_no_giant_files_in_app() -> None:
    if not APP_DIR.is_dir():
        return
    for py in APP_DIR.rglob("*.py"):
        if _is_excluded_path(py):
            continue
        line_count = _count_lines(py)
        if line_count > MAX_FILE_LINES:
            rel = py.relative_to(REPO_ROOT)
            WARNINGS.append(
                f"[giant-file] {rel} — {line_count} lines (advisory cap {MAX_FILE_LINES} in app/)"
            )


def check_no_giant_files_in_modstore_server() -> None:
    if not MODSTORE_SERVER_DIR.is_dir():
        print(f"  [skip] modstore_server not found at {MODSTORE_SERVER_DIR}")
        return
    for py in MODSTORE_SERVER_DIR.rglob("*.py"):
        if _is_excluded_path(py):
            continue
        line_count = _count_lines(py)
        if line_count > MAX_FILE_LINES:
            rel = py.relative_to(REPO_ROOT.parent)
            WARNINGS.append(
                f"[giant-file] {rel} — {line_count} lines "
                f"(advisory cap {MAX_FILE_LINES} in modstore_server/)"
            )


def check_legacy_boundary() -> None:
    """legacy_* / *_compat / compat_* 文件必须收容在 app/legacy/ 下，禁止散落。

    P1-4 双轨治理：``*_compat`` / ``compat_*`` 命名的过渡实现与 ``legacy_*`` 一样，
    必须统一收容到 ``app/legacy/``，防止同一功能双套实现散落各子目录。
    """
    legacy_root = APP_DIR / "legacy"
    stable_compat_roots = (APP_DIR / "mod_sdk",)
    patterns = ("legacy_*.py", "*_compat.py", "compat_*.py")
    for glob in patterns:
        for py in APP_DIR.rglob(glob):
            if _is_excluded_path(py):
                continue
            if any(py.is_relative_to(root) for root in stable_compat_roots):
                # ``mod_sdk`` is the public compatibility contract for bundled
                # Mods, not a legacy implementation directory.
                continue
            try:
                py.relative_to(legacy_root)
                continue
            except ValueError:
                pass
            rel = py.relative_to(REPO_ROOT)
            VIOLATIONS.append(
                f"[legacy-boundary] {rel} — legacy_*/compat_* file must live under app/legacy/"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Replace the debt baseline with the exact current violation keys.",
    )
    args = parser.parse_args(argv)
    print("=== Architecture Fitness Check ===\n")

    VIOLATIONS.clear()
    WARNINGS.clear()
    check_no_v1_backup_files()
    check_routes_not_import_services()
    check_domain_not_depend_on_infrastructure()
    check_no_giant_files_in_app()
    check_no_giant_files_in_modstore_server()
    check_legacy_boundary()
    check_agent_entrypoints()

    for warning in WARNINGS:
        print(f"  WARNING: {warning}")

    if args.update_baseline:
        if any(v.startswith("[agent-kernel]") for v in VIOLATIONS):
            print("FAIL: agent entrypoint regressions cannot become architecture debt.")
            return 1
        keys = sorted({_violation_key(v) for v in VIOLATIONS})
        body = (
            "# Architecture debt snapshot. New keys fail the gate; remove keys as files are split.\n"
            + "\n".join(keys)
            + "\n"
        )
        BASELINE_FILE.write_text(body, encoding="utf-8")
        print(f"Updated {BASELINE_FILE.name}: {len(keys)} exact violation key(s).")
        return 0

    baseline = _load_baseline_keys()
    new_violations = [
        v for v in VIOLATIONS if v.startswith("[agent-kernel]") or _violation_key(v) not in baseline
    ]
    baselined = len(VIOLATIONS) - len(new_violations)

    if baselined:
        print(
            f"  [baseline] {baselined} known violation(s) suppressed (see arch_fitness_baseline.txt)"
        )

    if new_violations:
        print(f"FAIL {len(new_violations)} new violation(s) (total found {len(VIOLATIONS)}):\n")
        for v in new_violations:
            print(f"  {v}")
        print()
        return 1

    if VIOLATIONS:
        print("PASS: no new violations (baseline only).")
        return 0

    print("PASS: all architecture fitness checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
