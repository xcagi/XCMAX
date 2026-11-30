"""Owned development files and native pytest evidence on the original SQL call.

This adapter selects no planner or executor. Git, the existing safe file ports,
pytest and the original approval/run ledgers retain their normal ownership.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException

from defusedxml.ElementTree import fromstring

from app.application.agent_orchestrator.business_action_ledger import canonical_hash

_ACTIONS = {
    ("fhd-core-maintainer", "write_file"),
    ("fhd-core-maintainer", "run_pytest"),
    ("vibe-coding-maintainer", "read_file"),
}
_MAX_BYTES = 2 * 1024 * 1024
_CONFIG_NAMES = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py")
_CONTEXT_FLAGS = (
    "_development_contract",
    "employee_collaboration_skip",
    "human_approved",
    "approved_by",
    "approved",
    "auto_approve",
    "skip_approval",
)


def development_action(params: dict) -> tuple[str, str]:
    employee = str(
        next((params[k] for k in ("employee_id", "pack_id", "tool_name", "id") if params.get(k)), "")
    ).strip()
    payload = params.get("input")
    if not isinstance(payload, dict) or payload.get("handler") != "specialized":
        return "", ""
    tool = str(payload.get("tool") or "").strip()
    return (employee, tool) if (employee, tool) in _ACTIONS else ("", "")


def _pack(employee: str) -> dict:
    from app.application.employee_runtime.loader import (
        load_employee_pack_from_disk,
        verify_direct_python_pack_trust,
    )
    from app.mod_sdk.employee_specialized_tools import get_employee_tools

    pack = load_employee_pack_from_disk(employee)
    if (
        pack.get("pack_id") != employee
        or not verify_direct_python_pack_trust(pack["pack_dir"])[0]
        or not any(owner == employee and tool in get_employee_tools(employee) for owner, tool in _ACTIONS)
    ):
        raise PermissionError("development employee is not a trusted installed capability")
    return pack


def trusted_development_reader(params: dict) -> bool:
    if development_action(params) != ("vibe-coding-maintainer", "read_file"):
        return False
    try:
        _pack("vibe-coding-maintainer")
        return True
    except (OSError, TypeError, ValueError, KeyError):
        return False


def development_execution_policy(params: dict) -> tuple[str, bool] | None:
    _, tool = development_action(params)
    if tool == "read_file" and trusted_development_reader(params):
        return "low", True
    return ("high", False) if tool in {"write_file", "run_pytest"} else None


def _root() -> Path:
    from app.infrastructure.workspace import workspace_root

    root = workspace_root()
    if not root.is_dir():
        raise ValueError("development workspace is unavailable")
    return root


def _path(root: Path, value: Any) -> Path:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("development path must be a nonempty relative path")
    relative = Path(value)
    if (
        relative.is_absolute()
        or relative.drive
        or any(part in {"", ".", "..", ".git"} for part in value.split("/"))
        or any(char in value for char in ("\\", "\0", ":"))
    ):
        raise ValueError("development path escapes the approved workspace")
    path = root.joinpath(relative)
    cursor = root
    for part in relative.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError("development paths cannot traverse symbolic links")
    return path


def development_file(root: Path, value: str, *, missing: bool = False) -> dict:
    from app.application.shipment_excel_elt_security import open_elt_input_file

    path = _path(root, value)
    if missing and not os.path.lexists(path):
        return {"path": value, "exists": False}
    with open_elt_input_file(path, workspace_root=root) as stream:
        content = stream.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise ValueError("development file exceeds the evidence budget")
    return {
        "path": value,
        "exists": True,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size_bytes": len(content),
    }


def read_development_file(root: Path, value: str) -> bytes:
    from app.application.shipment_excel_elt_security import open_elt_input_file

    with open_elt_input_file(_path(root, value), workspace_root=root) as stream:
        content = stream.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise ValueError("development file exceeds the evidence budget")
    return content


def _git(root: Path, *args: str) -> str:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=root,
            env={**environment, "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            check=True,
            timeout=10,
        )
    except subprocess.SubprocessError as exc:
        raise ValueError("original Git project evidence is unavailable") from exc
    if len(result.stdout) > _MAX_BYTES:
        raise ValueError("Git evidence exceeds its budget")
    return result.stdout.decode("utf-8").strip()


def _git_identity(root: Path) -> dict:
    top = Path(_git(root, "rev-parse", "--show-toplevel")).resolve()
    if top != root:
        raise ValueError("WORKSPACE_ROOT must identify the approved Git project")
    return {
        "workspace_root": str(root),
        "git_dir": _git(root, "rev-parse", "--absolute-git-dir"),
        "head": _git(root, "rev-parse", "--verify", "HEAD"),
    }


def _params(params: dict) -> dict:
    payload = params.get("input")
    value = payload.get("params") if isinstance(payload, dict) else None
    if not isinstance(value, dict):
        raise ValueError("development tool params must be an object")
    return value


def _pytest_files(params: dict, root: Path) -> list[str]:
    args = params.get("args")
    if not isinstance(args, list) or not args or len(args) > 32:
        raise ValueError("pytest requires an explicit bounded list of original test files")
    files = []
    for value in args:
        if value in ("-q", "--tb=short"):
            continue
        path = _path(root, value)
        if path.suffix != ".py" or not path.is_file():
            raise ValueError("pytest targets must be explicit Python files without selectors")
        files.append(value)
    if not files or len(files) != len(set(files)) or params.get("env"):
        raise ValueError("pytest scope or environment is not an approved file set")
    return sorted(files)


def _config_files(root: Path, files: list[str]) -> list[str]:
    directories = {root}
    for name in files:
        directory = _path(root, name).parent
        while directory != root:
            directories.add(directory)
            directory = directory.parent
    paths = {
        (directory / name).relative_to(root).as_posix()
        for directory in directories
        for name in _CONFIG_NAMES
    }
    if len(paths) > 192:
        raise ValueError("pytest configuration exceeds the evidence budget")
    return sorted(paths)


def development_approval_scope(run: Any, step: Any) -> dict:
    """Freeze bytes/configuration, never import or collect project tests pre-approval."""
    _, tool = development_action(step.params)
    if (step.tool_id, step.action) != ("employee", "execute") or not tool:
        return {}
    root = _root()
    params = _params(step.params)
    scope = {"protocol": "xcagi.development.v1", "tool": tool, **_git_identity(root)}
    if tool in {"read_file", "write_file"}:
        if set(params) - {"path", "content", "confirm"}:
            raise ValueError("development file operation contains unapproved controls")
        path = params.get("path")
        scope["files"] = [development_file(root, path, missing=tool == "write_file")]
        if tool == "write_file":
            content = params.get("content")
            if not isinstance(content, str) or len(content.encode()) > _MAX_BYTES:
                raise ValueError("development write content is unavailable or too large")
            if Path(path).suffix != ".py":
                raise ValueError("controlled development writes require a Python source file")
            scope["expected_sha256"] = hashlib.sha256(content.encode()).hexdigest()
    else:
        if set(params) - {"args", "timeout"}:
            raise ValueError("pytest contains unapproved controls")
        files = _pytest_files(params, root)
        scope["test_files"] = files
        scope["files"] = [development_file(root, name) for name in files]
        scope["configuration"] = [
            development_file(root, name, missing=True) for name in _config_files(root, files)
        ]
        from app.application.agent_orchestrator.result_verification import _accepted_report_valid

        source_files = {}
        for call in run.tool_calls:
            contract = (call.metadata.get("verification_contract") or {}).get("development") or {}
            if (
                contract.get("tool") == "write_file"
                and call.output.get("success") is True
                and (call.metadata.get("verification") or {}).get("status") == "verified"
            ):
                owner_step = next((item for item in run.steps if item.step_id == call.step_id), None)
                if owner_step is None or not _accepted_report_valid(run, owner_step, call):
                    raise ValueError("previous development write has no valid original verification")
                for original in contract.get("files") or []:
                    observed = development_file(root, original["path"])
                    if observed["sha256"] != contract.get("expected_sha256"):
                        raise ValueError("previously verified development source changed")
                    source_files[original["path"]] = observed
        scope["source_files"] = [source_files[name] for name in sorted(source_files)]
    return scope


def capture_development(run: Any, step: Any, context: dict) -> dict:
    try:
        return development_approval_scope(run, step)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return {"protocol": "xcagi.development.v1", "error": "development_scope_unavailable"}


def _actor(context: dict, employee: str) -> None:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.mod_sdk.product_plane import is_enterprise_client_plane

    actor = _bound_actor(context)
    if actor.role != "admin" or actor.tier != "admin" or actor.tenant_id is not None:
        raise PermissionError("development operations require the original host administrator")
    if is_enterprise_client_plane() or context.get("_mod_authorization"):
        raise PermissionError("development operations are unavailable in a customer execution plane")
    authorization = {key: value for key, value in context.items() if key != "_tool_approval_scope"}
    if actor_tool_denial("employee", "execute", authorization) is not None:
        raise PermissionError("development employee permission was revoked")
    _pack(employee)


def development_context(params: dict, context: dict) -> dict:
    """Rebuild execution evidence from the original durable call, not input flags."""
    from app.application.agent_orchestrator.approval_grant import approval_scope_matches
    from app.application.agent_orchestrator.result_verification import _scope
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_background import task_execution_context

    employee, tool = development_action(params)
    if not tool:
        raise PermissionError("unsupported controlled development operation")
    clean = {key: value for key, value in context.items() if key not in _CONTEXT_FLAGS}
    _actor(clean, employee)
    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        raise PermissionError("development execution requires the original SQL ledger")
    run = repository.get(str(clean.get("run_id") or ""))
    step = next((s for s in run.steps if s.step_id == clean.get("step_id")), None) if run else None
    call = (
        next((c for c in run.tool_calls if c.call_id == clean.get("call_id")), None)
        if run
        else None
    )
    if (
        run is None
        or step is None
        or call is None
        or run.status != "running"
        or step.status != "running"
        or call.status != "running"
        or (step.tool_id, step.action) != ("employee", "execute")
        or step.params != params
        or call.params != params
        or clean.get("node_id") != step.node_id
        or clean.get("input_sha256") != canonical_hash(params)
        or clean.get("idempotency_key") != task_execution_context(run, step)["idempotency_key"]
    ):
        raise PermissionError("development operation is not the original active SQL call")
    contract = call.metadata.get("verification_contract") or {}
    from app.application.agent_orchestrator.run_models import active_plan_steps

    original = run.metadata.get("runtime_context") or {}
    if (
        contract.get("protocol") != "xcagi.result-verification.v1"
        or contract.get("contract_sha256") != canonical_hash(
            {key: value for key, value in contract.items() if key != "contract_sha256"}
        )
        or contract.get("scope") != _scope(run, clean)
        or (contract.get("step_id"), contract.get("node_id"), contract.get("call_id"))
        != (step.step_id, step.node_id, call.call_id)
        or (call.step_id, call.node_id, call.tool_id, call.action)
        != (step.step_id, step.node_id, "employee", "execute")
        or contract.get("input_sha256") != canonical_hash(params)
        or contract.get("attempt") != step.attempt_count
        or not any(item.step_id == step.step_id for item in active_plan_steps(run))
        or any(clean.get(key) != original.get(key) for key in (
            "employee_tool_allowlist", "_credential_authorization", "mutation_policy",
        ))
    ):
        raise PermissionError("development call scope changed")
    frozen = contract.get("development") or {}
    current = development_approval_scope(run, step)
    if frozen != current or frozen.get("error"):
        raise PermissionError("development files or configuration changed after admission")
    if tool != "read_file":
        if not approval_scope_matches(run, step):
            raise PermissionError("development operation requires its original SQL approval")
        receipt = run.metadata.get("approval_receipt") or {}
        approver = str(receipt.get("approved_by") or "")
        if not approver:
            raise PermissionError("development approval has no original approver")
        clean.update(human_approved=True, approved_by=approver)
    clean.update(
        workspace_root=str(_root()),
        _development_contract=copy.deepcopy(frozen),
        employee_collaboration_skip=True,
    )
    return clean


def development_preflight(step: Any, context: dict) -> tuple[dict, dict | None]:
    clean = {key: value for key, value in context.items() if key not in _CONTEXT_FLAGS}
    if (step.tool_id, step.action) != ("employee", "execute") or not development_action(step.params)[1]:
        return clean, None
    try:
        return development_context(step.params, clean), None
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        return clean, {
            "success": False,
            "error_code": "development_execution_denied",
            "message": str(exc),
            "retryable": False,
            "execution": {"outcome": "not_executed", "committed": False},
        }


def specialized_development_context(employee: str, payload: dict, context: dict) -> dict:
    """Preserve legacy local tool ports; signed/SQL calls must rebind their real scope."""
    params = {"employee_id": employee, "input": payload}
    if not development_action(params)[1] or not any(
        key in context for key in ("_actor_authorization", "_development_contract", "run_id")
    ):
        return context
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository

    run = get_agent_run_repository().get(str(context.get("run_id") or ""))
    step = next((s for s in run.steps if s.step_id == context.get("step_id")), None) if run else None
    if step is None or any(
        (step.params.get("input") or {}).get(key) != payload.get(key)
        for key in ("handler", "tool", "params")
    ):
        raise PermissionError("development employee payload differs from its original SQL call")
    return development_context(step.params, context)


def development_diff(root: Path, files: list[str]) -> str:
    return _git(root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--", *files)


def development_report_path(context: dict) -> str:
    return ".xcagi/development/" + canonical_hash([context["run_id"], context["call_id"]]) + ".xml"


def _junit(root: Path, report: str, test_files: list[str]) -> dict:
    document = fromstring(read_development_file(root, report))
    cases = document.findall(".//testcase")
    if not cases or any(case.find(tag) is not None for case in cases for tag in ("failure", "error", "skipped")):
        raise ValueError("native pytest did not pass every collected case")
    properties = document.findall(".//testsuite/properties/property")
    manifests = [item.get("value", "") for item in properties if item.get("name") == "xcagi_development_cases"]
    if len(manifests) != 1:
        raise ValueError("native pytest collection evidence is unavailable")
    collected = json.loads(manifests[0])
    actual = []
    for case in cases:
        identities = [
            p.get("value")
            for p in case.findall("./properties/property")
            if p.get("name") == "xcagi_development_nodeid"
        ]
        if len(identities) != 1:
            raise ValueError("native pytest case identity is unavailable")
        actual.append(identities[0])
    if (
        not isinstance(collected, list)
        or sorted(actual) != sorted(collected)
        or len(actual) != len(set(actual))
        or {node.split("::", 1)[0] for node in actual} != set(test_files)
    ):
        raise ValueError("native pytest collection was reduced or changed")
    return {"cases": actual, "tests": len(actual), "failures": 0, "errors": 0, "skipped": 0}


def development_observation(context: dict, *, report_path: str = "", returncode: int = 0) -> dict:
    frozen = context["_development_contract"]
    root = _root()
    names = [item["path"] for item in frozen["files"] + frozen.get("source_files", [])]
    result = {
        "protocol": "xcagi.development.v1",
        "tool": frozen["tool"],
        **_git_identity(root),
        "files": [development_file(root, name) for name in names],
        "git_diff_sha256": hashlib.sha256(development_diff(root, names).encode()).hexdigest(),
    }
    if frozen["tool"] == "run_pytest":
        result.update(
            returncode=returncode,
            report=development_file(root, report_path),
            junit=_junit(root, report_path, frozen["test_files"]) if returncode == 0 else {},
        )
    return result


def publish_development_result(result: dict, context: dict) -> dict:
    from app.application.agent_orchestrator.artifact_files import store_scoped_run_file

    outputs = (result.get("result") or {}).get("outputs") or []
    candidates = [
        item["output"]["development_evidence"]
        for item in outputs
        if isinstance(item, dict)
        and isinstance(item.get("output"), dict)
        and isinstance(item["output"].get("development_evidence"), dict)
    ]
    if result.get("success") is not True or len(candidates) != 1:
        return result
    evidence = candidates[0]
    artifact = store_scoped_run_file(
        json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode(),
        name="development-evidence.json",
        context=context,
    )
    return {**result, "development_evidence": evidence, "file_path": artifact["uri"], "artifacts": [artifact]}



def _development_artifact(run, step, call, output, context, evidence) -> dict:
    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.application.agent_orchestrator.verification_readback import _report

    artifacts = output.get("artifacts")
    if not isinstance(artifacts, list) or len(artifacts) != 1:
        raise ValueError("development operation has no unique original artifact")
    artifact = artifacts[0]
    metadata = artifact.get("metadata") or {}
    if artifact.get("artifact_type") != "file" or any(
        str(metadata.get(key)) != str(value)
        for key, value in {
            "run_id": run.run_id, "step_id": step.step_id, "node_id": step.node_id,
            "call_id": call.call_id, "params_sha256": canonical_hash(step.params),
            "owner_user_id": context["user_id"], "tenant_id": context["tenant_id"],
        }.items()
    ):
        raise ValueError("development artifact is not bound to the original invocation")
    content = read_verified_run_file(run.run_id, artifact)
    if len(content) > _MAX_BYTES or json.loads(content) != evidence:
        raise ValueError("development artifact differs from its original evidence")
    return _report(
        "verified", "result_verified", "run_artifact",
        artifact_id=artifact["artifact_id"], sha256=metadata["sha256"],
        size_bytes=len(content), run_id=run.run_id, tenant_id=str(context["tenant_id"]),
        owner_user_id=str(context["user_id"]), verification_scope="artifact_integrity",
        format="json",
    )


def verify_development(run: Any, step: Any, call: Any, output: dict, context: dict) -> dict:
    """Reopen actual Git, source/config and JUnit; a result bundle alone never passes."""
    from app.application.agent_orchestrator.verification_readback import _report

    employee, tool = development_action(step.params)
    try:
        _actor(context, employee)
        frozen = (call.metadata.get("verification_contract") or {}).get("development") or {}
        evidence = output.get("development_evidence") or (output.get("data") or {}).get("development_evidence") or {}
        root = _root()
        if not frozen or frozen.get("error") or frozen.get("tool") != tool:
            raise ValueError("development acceptance contract is missing")
        identity = _git_identity(root)
        if any(frozen.get(key) != value or evidence.get(key) != value for key, value in identity.items()):
            raise ValueError("development Git identity changed")
        expected = {
            item["path"]: item for item in frozen["files"] + frozen.get("source_files", [])
        }
        if tool == "write_file":
            [name] = expected
            expected[name] = {
                "path": name, "exists": True,
                "sha256": frozen["expected_sha256"],
                "size_bytes": len(_params(step.params)["content"].encode()),
            }
        observed = [development_file(root, name) for name in expected]
        if observed != list(expected.values()) or evidence.get("files") != observed:
            return _report(
                "failed", "development_source_changed", "development_readback",
                expected=list(expected.values()), observed=observed,
            )
        for original in frozen.get("configuration", []):
            if development_file(root, original["path"], missing=True) != original:
                raise ValueError("approved pytest configuration changed")
        diff_digest = hashlib.sha256(development_diff(root, list(expected)).encode()).hexdigest()
        if evidence.get("git_diff_sha256") != diff_digest:
            raise ValueError("development Git diff changed")
        if tool == "run_pytest":
            if evidence.get("returncode") != 0:
                raise ValueError("native pytest did not exit successfully")
            report = evidence.get("report") or {}
            if report.get("path") != development_report_path({"run_id": run.run_id, "call_id": call.call_id}):
                raise ValueError("native JUnit does not belong to the original call")
            if development_file(root, report["path"]) != report:
                raise ValueError("native JUnit bytes changed")
            if _junit(root, report["path"], frozen["test_files"]) != evidence.get("junit"):
                raise ValueError("native JUnit collection changed")
        files = _development_artifact(run, step, call, output, context, evidence)
        checked = _report(
            "verified", "result_verified", "development_readback",
            workspace_root=str(root), head=identity["head"], files=observed,
            git_diff_sha256=diff_digest, junit=evidence.get("junit", {}),
        )
        checked["checks"] = files["checks"] + checked["checks"]
        return checked
    except (OSError, ValueError, TypeError, KeyError, ParseError, DefusedXmlException, subprocess.SubprocessError) as exc:
        return _report(
            "failed", "development_evidence_mismatch", "development_readback", reason=str(exc)
        )
