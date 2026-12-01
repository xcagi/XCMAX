"""Project reads and target-scoped writes; each patch owns its temporary artifact."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from .employee_tool_ports import Payload, WorkspacePorts
from .results import _err, _ok
from .write_preview import _MAX_SNAPSHOT_BYTES, restore_snapshot, save_snapshot, snapshot_payload


async def tail_logs(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """读取最近 N 行日志。"""
    log_dir = ports.root / "logs"
    if not log_dir.is_dir():
        return _ok("logs 目录不存在", lines=[])
    n = int(params.get("lines", 100))
    log_file = params.get("file") or "app.log"
    target = _within(log_dir, str(log_file))
    if target is None:
        return _err("路径越界（仅限日志目录）")
    if not target.is_file():
        files = sorted(p.name for p in log_dir.glob("*.log"))
        return _ok(f"{log_file} 不存在", available_files=files)
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError as exc:
        return _err(f"读取日志失败: {exc}")
    return _ok(f"{len(lines)} 行", lines=lines)


async def list_docs(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """列出项目文档。"""
    doc_dirs = [ports.root / "docs", ports.root.parent / "docs"]
    docs: list[str] = []
    for d in doc_dirs:
        if d.is_dir():
            docs.extend(str(p.relative_to(ports.root.parent)) for p in d.rglob("*.md"))
    docs = sorted(set(docs))
    return _ok(f"{len(docs)} 个文档", docs=docs)


async def read_file(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """读取文件内容（限项目内、限 50KB）。"""
    if "_development_contract" in ctx:
        return await _development_file(ports, params, ctx, writing=False)
    rel = str(params.get("path") or "").strip()
    if not rel:
        return _err("缺少 path 参数")
    target = (ports.root / rel).resolve()
    try:
        target.relative_to(ports.root)
    except ValueError:
        return _err("路径越界（仅限项目内）")
    if not target.is_file():
        return _err(f"文件不存在: {rel}")
    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return _err(f"读取失败: {exc}")
    return _ok(
        f"{len(content)} 字符", content=content[:50000], path=rel, truncated=len(content) > 50000
    )


async def list_scripts(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """列出项目脚本。"""
    scripts_dir = ports.root / "scripts"
    if not scripts_dir.is_dir():
        return _ok("scripts 目录不存在", scripts=[])
    category = str(params.get("category") or "").strip()
    search_dir = _within(scripts_dir, category)
    if search_dir is None:
        return _err("路径越界（仅限 scripts 目录）")
    if not search_dir.is_dir():
        return _err(f"目录不存在: scripts/{category}")
    pys = sorted(str(p.relative_to(ports.root.resolve())) for p in search_dir.rglob("*.py"))
    shs = sorted(str(p.relative_to(ports.root.resolve())) for p in search_dir.rglob("*.sh"))
    return _ok(f"{len(pys)} py + {len(shs)} sh", python=pys, shell=shs)


async def list_workbench_sessions(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """列出 workbench 会话。"""
    ws_root = Path(ctx.get("workspace_root") or ports.root)
    sessions_dir = ws_root / "workbench" / "sessions"
    if not sessions_dir.is_dir():
        return _ok("workbench/sessions 不存在", sessions=[])
    sessions = sorted(p.name for p in sessions_dir.iterdir() if p.is_dir())
    return _ok(f"{len(sessions)} 个会话", sessions=sessions)


async def write_file(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """写入文件内容（受 scope_globs 约束，需 confirm=True 二次确认）。

    传入 ``undo_snapshot_id`` 时撤销该次写入；否则返回 diff 与快照编号。
    """
    if "_development_contract" in ctx:
        return await _development_file(ports, params, ctx, writing=True)
    if not params.get("confirm"):
        return _err("write_file 需 params.confirm=True 二次确认")
    rel_path = str(params.get("path") or "").strip()
    content = str(params.get("content") or "")
    if not rel_path:
        return _err("缺少 params.path")
    workspace_root = str(ctx.get("workspace_root") or os.getcwd())
    root = Path(workspace_root).resolve()
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return _err(f"路径 {rel_path} 越出 workspace_root")
    undo_id = str(params.get("undo_snapshot_id") or "").strip()
    if undo_id:
        restored = restore_snapshot(undo_id, target, context=ctx)
        if not restored.get("ok"):
            return _err(str(restored.get("error") or "撤销失败"))
        return _ok(f"已撤销 {rel_path} 的本次写入", path=rel_path, undo_snapshot_id=undo_id)
    try:
        before = target.read_bytes() if target.is_file() else None
        preview = snapshot_payload(
            rel_path, before, content.encode("utf-8"), target=target, context=ctx
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    except OSError as exc:
        return _err(f"写入失败: {exc!r}")
    return _ok(
        f"已写入 {rel_path}（{len(content)} 字符）",
        path=rel_path,
        bytes_written=len(content.encode()),
        **preview,
    )


async def _development_file(
    ports: WorkspacePorts, params: Payload, ctx: Payload, *, writing: bool
) -> Payload:
    from filelock import FileLock

    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.business_write_guard import recheck_worker_claim
    from app.application.agent_orchestrator.verification_development import (
        development_observation,
        read_development_file,
        specialized_development_context,
    )
    from app.application.employee_runtime.loader import load_employee_pack_from_disk
    from app.application.employee_runtime.workspace_guard import build_employee_gate
    from app.application.shipment_excel_elt_security import _open_elt_output_under_root
    from app.application.tool_execution_deadline import check_invocation_deadline
    from app.utils.path_io.path_utils import get_app_data_dir

    attempted = False
    try:
        employee = str(ctx.get("employee_id") or "")
        action = "write_file" if writing else "read_file"
        payload = {"handler": "specialized", "tool": action, "params": params}
        bound = specialized_development_context(employee, payload, ctx)
        contract = bound["_development_contract"]
        root = Path(contract["workspace_root"])
        [original] = contract["files"]
        rel = original["path"]
        target = root / rel
        pack = load_employee_pack_from_disk(employee)
        gate = build_employee_gate(employee, pack["manifest"], {}, str(root))
        if gate is not None and gate(action, params).get("ok") is not True:
            raise PermissionError(
                "development path is outside the original employee workspace scope"
            )
        if not writing:
            content = read_development_file(root, rel).decode("utf-8")
            return _ok(
                f"{len(content)} 字符",
                content=content,
                path=rel,
                truncated=False,
                development_evidence=development_observation(bound),
            )
        lock_root = Path(get_app_data_dir()) / "development-file-locks"
        lock_root.mkdir(parents=True, exist_ok=True)
        with FileLock(str(lock_root / (canonical_hash([str(root), rel]) + ".lock")), timeout=5):
            bound = specialized_development_context(employee, payload, ctx)
            content = params["content"].encode()
            before = read_development_file(root, rel) if original["exists"] else None
            preview = snapshot_payload(rel, before, content, target=target, context=bound)
            recheck_worker_claim()
            check_invocation_deadline()
            attempted = True
            with _open_elt_output_under_root(target, root) as stream:
                stream.write(content)
            return _ok(
                f"已写入 {rel}",
                path=rel,
                bytes_written=len(content),
                **preview,
                development_evidence=development_observation(bound),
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


async def patch_file(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """应用 unified diff patch 到文件（受 scope_globs 约束，需 confirm=True）。"""
    if params.get("undo_snapshot_id"):
        return await write_file(ports, params, ctx)
    if not params.get("confirm"):
        return _err("patch_file 需 params.confirm=True 二次确认")
    rel_path = str(params.get("path") or "").strip()
    patch = str(params.get("patch") or "")
    if not rel_path or not patch:
        return _err("缺少 params.path 或 params.patch")
    workspace_root = str(ctx.get("workspace_root") or os.getcwd())
    root = Path(workspace_root).resolve()
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return _err(f"路径 {rel_path} 越出 workspace_root")
    if not target.is_file():
        return _err(f"目标文件不存在: {rel_path}")
    try:
        before = target.read_bytes()
    except OSError as exc:
        return _err(f"读取原文件失败: {exc}")
    patch_tmp: Path | None = None
    after = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".tmp-patch-",
            suffix=".diff",
            dir=root,
            delete=False,
        ) as stream:
            patch_tmp = Path(stream.name)
            stream.write(patch)
        check = await ports.run(
            ["git", "apply", "--check", "--numstat", "-z", str(patch_tmp)], cwd=root, timeout=15
        )
        if not check.get("ok"):
            return _err(f"patch 校验失败: {check.get('stderr', '')[:500]}")
        if not _patch_targets_requested_file(str(check.get("stdout") or ""), root, target):
            return _err("patch 只能修改 params.path 指定的单个文件")
        prepared = (
            save_snapshot(rel_path, before, None, target=target, context=ctx, pending=True)
            if len(before) <= _MAX_SNAPSHOT_BYTES
            else None
        )
        apply = await ports.run(["git", "apply", str(patch_tmp)], cwd=root, timeout=15)
        if not apply.get("ok"):
            return _err(f"patch 应用失败: {apply.get('stderr', '')[:500]}")
        after = target.read_bytes() if target.is_file() else None
        preview = snapshot_payload(
            rel_path, before, after, target=target, context=ctx, prepared=prepared
        )
    except OSError as exc:
        return _err(f"patch 快照或文件操作失败: {exc}")
    finally:
        if patch_tmp is not None:
            try:
                patch_tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return _ok(f"已应用 patch 到 {rel_path}", path=rel_path, **preview)


def _within(root: Path, name: str) -> Path | None:
    try:
        base = root.resolve()
        target = (base / name).resolve()
        target.relative_to(base)
        return target
    except (OSError, RuntimeError, ValueError):
        return None


def _patch_targets_requested_file(stat: str, root: Path, target: Path) -> bool:
    """Git's NUL-delimited dry-run names, including quoted/unicode paths, are authoritative."""
    records = [record for record in stat.split("\0") if record]
    if len(records) != 1:
        return False
    fields = records[0].split("\t", 2)
    if len(fields) != 3 or any(value != "-" and not value.isdigit() for value in fields[:2]):
        return False
    return _within(root, fields[2]) == target
