"""Filesystem boundary regression tests; no provider or production side effects."""

import errno
import json
import os

import pytest

from app.application.employee_runtime.handoff_identity import load_identity_card
from app.application.employee_runtime.task_continuity import (
    TaskContinuityRuntime,
    ledger_path,
    load_employee_task_ledger,
    maybe_continue_employee_task,
)


def runtime(root):
    return TaskContinuityRuntime(ledger_path(root), workspace=root)


def test_tool_claim_rejects_unavailable_platform_lock_before_touching_state(monkeypatch):
    from app.application.employee_runtime import continuity_tool_wait

    monkeypatch.setattr(continuity_tool_wait, "fcntl", None)
    with pytest.raises(OSError, match="Windows workspace ledger writes are unavailable") as error:
        with continuity_tool_wait.unlocked_claim(None, None, None, None, None):
            pytest.fail("unsupported platform must not release a claim without a lock")
    assert error.value.errno == errno.ENOTSUP


def test_legacy_ledger_read_preserves_business_state(tmp_path):
    path = ledger_path(tmp_path)
    path.parent.mkdir()
    path.write_text(
        json.dumps({"tasks": {"t": {"business_data": {"amount": 31, "customer": "hello"}}}})
    )
    original = path.read_bytes()
    r = runtime(tmp_path)
    r._read()
    assert load_employee_task_ledger(tmp_path) == r.state
    assert r.state["tasks"]["t"]["business_data"]["amount"] == 31
    assert path.read_bytes() == original
    assert not hasattr(r, "_write")
    assert not list(path.parent.glob("*.lock"))


@pytest.mark.parametrize("leaf", ["employee_task_ledger.json", "employee_task_ledger.lock"])
def test_legacy_reader_rejects_ledger_links_and_never_opens_lock(tmp_path, leaf):
    directory = tmp_path / ".xcmax"
    directory.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("{}")
    (directory / leaf).symlink_to(outside)
    if leaf.endswith(".json"):
        with pytest.raises(OSError):
            runtime(tmp_path)._read()
    else:
        assert load_employee_task_ledger(tmp_path)["tasks"] == {}
    assert outside.read_text() == "{}"


def test_reject_parent_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / ".xcmax").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        runtime(tmp_path)._read()
    assert not list(outside.iterdir())


def test_reject_workspace_ancestor_symlink(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(OSError):
        runtime(alias)._read()


def test_ledger_read_stays_on_pinned_directory_after_rename(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from app.application.employee_runtime import task_continuity

    path = ledger_path(tmp_path)
    path.parent.mkdir()
    path.write_text(json.dumps({"tasks": {"original": {"result": "original-receipt"}}}))
    original_open = task_continuity.workspace_file

    @contextmanager
    def replace_after_directory_open(fd, name, flags, mode):
        path.parent.rename(tmp_path / "old")
        path.parent.mkdir()
        path.write_text(json.dumps({"tasks": {"replacement": {"result": "foreign"}}}))
        with original_open(fd, name, flags, mode) as handle:
            yield handle

    monkeypatch.setattr(task_continuity, "workspace_file", replace_after_directory_open)
    state = load_employee_task_ledger(tmp_path)
    assert state["tasks"] == {"original": {"result": "original-receipt"}}
    assert json.loads(path.read_text())["tasks"] == {"replacement": {"result": "foreign"}}


def test_reject_hardlinked_ledger(tmp_path):
    d = tmp_path / ".xcmax"
    d.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("{}")
    os.link(outside, ledger_path(tmp_path))
    with pytest.raises(ValueError):
        runtime(tmp_path)._read()


def test_reject_ledger_outside_explicit_workspace(tmp_path):
    with pytest.raises(ValueError):
        TaskContinuityRuntime(tmp_path.parent / "outside.json", workspace=tmp_path)


def test_body_cannot_supply_authority(tmp_path):
    result = maybe_continue_employee_task(
        "clerk", "", {"continuity_action": "start", "workspace_root": str(tmp_path)}
    )
    assert result["error_code"] == "continuity_workspace_missing"
    assert not (tmp_path / ".xcmax").exists()


@pytest.mark.parametrize("name", ["../outside", "/absolute", r"a\b", "a:b", ".."])
def test_retired_tools_cannot_execute_a_path(tmp_path, name):
    result = runtime(tmp_path).dispatch(
        "clerk", "", {"op": "run_tools", "task_id": "task_original", "tool": name}
    )
    assert result["error_code"] == "legacy_continuity_reconciliation_required"
    assert not hasattr(runtime(tmp_path), "_execute_named_tool")
    assert not ledger_path(tmp_path).exists()


def test_identity_roundtrip_and_link_rejection(tmp_path):
    d = tmp_path / "employees"
    d.mkdir()
    p = d / "clerk.json"
    p.write_text(json.dumps({"employee_id": "clerk", "tenant_id": "t1"}))
    assert load_identity_card(tmp_path, "clerk")[0]["tenant_id"] == "t1"
    outside = tmp_path / "outside.json"
    p.rename(outside)
    p.symlink_to(outside)
    assert load_identity_card(tmp_path, "clerk") == (None, "handoff_identity_unverified")


def test_identity_parent_link_rejected(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "clerk.json").write_text('{"employee_id":"clerk","tenant_id":"t1"}')
    (tmp_path / "employees").symlink_to(real, target_is_directory=True)
    assert load_identity_card(tmp_path, "clerk") == (None, "handoff_identity_unverified")


def test_shared_runtime_retirement_never_creates_mutable_ledger(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    r = runtime(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [
            pool.submit(r.dispatch, "clerk", "", {"op": op, "task_id": "task_original"})
            for op in ("run_tools", "restart")
        ]
        assert all(
            request.result(timeout=3)["error_code"] == "legacy_continuity_reconciliation_required"
            for request in requests
        )
    assert not (tmp_path / ".xcmax").exists()
    assert not hasattr(r, "_ledger_fd")


@pytest.mark.parametrize("capability", ["O_DIRECTORY", "supports_dir_fd", "supports_fd"])
def test_identity_fails_closed_when_secure_handles_unavailable(tmp_path, monkeypatch, capability):
    d = tmp_path / "employees"
    d.mkdir()
    (d / "clerk.json").write_text('{"employee_id":"clerk","tenant_id":"t1"}')
    monkeypatch.delattr(os, capability)
    assert load_identity_card(tmp_path, "clerk") == (None, "handoff_identity_unverified")
    with pytest.raises(OSError, match="secure workspace handles are unavailable"):
        runtime(tmp_path)._read()


def test_restart_and_metrics_do_not_expose_or_mutate_other_tenants(tmp_path):
    path = ledger_path(tmp_path)
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "tasks": {"private-task": {"goal": "private-owner-data", "tenant_id": "foreign"}},
                "side_effects": {"foreign-private-key": {"invocations": 2}},
            }
        )
    )
    original = path.read_bytes()
    r = runtime(tmp_path)
    for operation in ("restart", "metrics"):
        result = r.dispatch(
            "clerk",
            "",
            {
                "op": operation,
                "task_id": "private-task",
                "tenant_id": "claimed",
                "user_id": "claimed",
            },
        )
        assert result["success"] is False
        assert result["error_code"] == "legacy_continuity_reconciliation_required"
        assert "private-owner-data" not in json.dumps(result)
        assert "foreign-private-key" not in json.dumps(result)
    r._read()
    assert r.duplicate_side_effects() == ["foreign-private-key"]
    assert path.read_bytes() == original


def test_windows_identity_adapter_uses_pinned_native_read_contract(tmp_path, monkeypatch):
    from app.application import shipment_excel_elt_security as security
    from app.application.employee_runtime import workspace_io
    from app.application.shipment_elt import directory_listing

    folder = tmp_path / "employees"
    folder.mkdir()
    (folder / "clerk.json").write_text('{"employee_id":"clerk","tenant_id":"t1"}')
    calls = []

    def relative(parent_fd, name, **kwargs):
        calls.append((name, kwargs))
        flags = os.O_RDONLY | os.O_NOFOLLOW
        if kwargs["directory"]:
            flags |= os.O_DIRECTORY
        return os.open(name, flags, dir_fd=parent_fd)

    monkeypatch.setattr(workspace_io, "_WINDOWS", True)
    monkeypatch.setattr(
        security,
        "_windows_open_anchor",
        lambda anchor, **kw: os.open(anchor, os.O_RDONLY | os.O_DIRECTORY),
    )
    monkeypatch.setattr(security, "_windows_open_relative", relative)
    monkeypatch.setattr(directory_listing, "list_directory_names", os.listdir)
    assert load_identity_card(tmp_path, "clerk")[0]["tenant_id"] == "t1"
    assert calls[-1] == ("clerk.json", {"directory": False, "create": False, "for_input": True})
    assert all(not args["create"] for _, args in calls)
    (folder / "clerk.json").unlink()
    (folder / "clerk.json").symlink_to(tmp_path / "outside")
    assert load_identity_card(tmp_path, "clerk") == (None, "handoff_identity_unverified")


@pytest.fixture
def windows_continuity_wait(monkeypatch):
    """Exercise the real module with Windows imports, without changing global os.name."""
    import builtins
    import sys
    from importlib.util import module_from_spec, spec_from_file_location
    from types import SimpleNamespace

    from app.application.employee_runtime import continuity_tool_wait

    spec = spec_from_file_location(
        "continuity_tool_wait_windows_probe", continuity_tool_wait.__file__
    )
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    windows_os = SimpleNamespace(**{**vars(os), "name": "nt"})

    def import_module(name, *args, **kwargs):
        if name == "fcntl":
            raise ModuleNotFoundError("fcntl is unavailable on Windows")
        if name == "os":
            return windows_os
        return builtins.__import__(name, *args, **kwargs)

    module.__dict__["__builtins__"] = {**vars(builtins), "__import__": import_module}
    monkeypatch.setitem(sys.modules, module.__name__, module)
    spec.loader.exec_module(module)
    return module


def test_windows_continuity_wait_imports_without_fcntl(windows_continuity_wait):
    assert windows_continuity_wait.fcntl is None
    assert windows_continuity_wait.ContinuityRequestContext().state == {}


def test_windows_claim_rejects_before_ledger_or_lock_access(windows_continuity_wait):
    import errno

    class NoAccess:
        def __getattribute__(self, name):
            pytest.fail(f"Windows claim must reject before accessing {name}")

    with pytest.raises(OSError) as rejected:
        with windows_continuity_wait.unlocked_claim(NoAccess(), {}, {}, {}, NoAccess()):
            pytest.fail("Windows claim must not enter the unlocked body")
    assert rejected.value.errno == errno.ENOTSUP


def test_untrusted_body_cannot_create_continuity_ledger(tmp_path):
    foreign = tmp_path / "foreign"
    result = maybe_continue_employee_task(
        "clerk",
        "start",
        {
            "continuity_action": "start",
            "workspace_root": str(foreign),
            "tenant_id": "t1",
            "user_id": "u1",
        },
        workspace_root=tmp_path,
    )
    assert result["success"] is False and result["error_code"] == "tool_identity_required"
    assert not ledger_path(tmp_path).exists()
    assert not foreign.exists()
