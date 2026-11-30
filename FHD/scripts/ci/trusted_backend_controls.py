"""Run original mandatory backend controls against the candidate product tree."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

SUPPORT_ROOTS = (
    "FHD/tests",
    "conftest.py",
    "FHD/conftest.py",
    "FHD/pytest.ini",
    "FHD/.pytest.ini",
    "FHD/pyproject.toml",
    "FHD/tox.ini",
    "FHD/setup.cfg",
)
CONTROL_ENV = "CI_TRUSTED_BACKEND_CONTROLS"
CONFIG_ENV = "CI_TRUSTED_PYTEST_CONFIG_ROOT"
CONFIG_PATHS = set(SUPPORT_ROOTS) - {"FHD/tests", "conftest.py", "FHD/conftest.py"}


def is_control_support(name: str) -> bool:
    return name.startswith("FHD/tests/") or name in {"conftest.py", "FHD/conftest.py"}


def _support_tree(root: Path, revision: str) -> dict[str, str]:
    from scripts.ci.pr_test_scope import git

    result = {}
    for entry in git(root, "ls-tree", "-rz", revision, "--", *SUPPORT_ROOTS).split(b"\0"):
        if not entry:
            continue
        meta, name = entry.decode().split("\t", 1)
        mode, kind, blob = meta.split()
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise ValueError("Indirect trusted test support: " + name)
        result[name] = blob
    return result


def control_plan(root, base, source, selected, required_nodes, catalog, lane="backend"):
    if not selected:
        return {"tests": [], "required_nodes": [], "source_files": {}, "reusable": True}
    explicit = catalog.get("mandatory_controls", {}).get(lane, [])
    if not isinstance(explicit, list) or any(
        not isinstance(name, str)
        or not name.startswith("FHD/tests/")
        or not name.endswith(".py")
        or ".." in Path(name).parts
        for name in explicit
    ):
        raise ValueError("Invalid trusted mandatory backend controls")
    support = _support_tree(root, base)
    if missing := set(explicit) - support.keys():
        raise ValueError("Missing original mandatory controls: " + ", ".join(sorted(missing)))
    files = set(explicit) & selected
    files.update("FHD/" + node.split("::", 1)[0] for node in required_nodes)
    return {
        "tests": sorted(name.removeprefix("FHD/") for name in files),
        "required_nodes": sorted(required_nodes),
        "source_files": support,
        "reusable": lane == "backend" and support == _support_tree(root, source),
    }


def active_controls(scope):
    return scope[
        "trusted_postgres_controls"
        if os.environ.get(CONTROL_ENV, "").startswith("postgresql")
        else "trusted_backend_controls"
    ]


def execution_selection(scope):
    lane = os.environ.get(CONTROL_ENV)
    if lane not in {"1", "postgresql", "postgresql-candidate"}:
        return scope["lanes"]["backend"]["tests"], scope["required_backend_nodes"], {}
    controls = active_controls(scope)
    configuration = {
        "mandatory_control_base_sha": scope["base_sha"],
        "mandatory_control_lane": lane,
    }
    if lane != "postgresql-candidate":
        configuration["trusted_control_base_sha"] = scope["base_sha"]
        configuration["trusted_control_sources"] = controls["source_files"]
    return controls["tests"], controls["required_nodes"], configuration


def validate_control_sources(root: Path, controls: dict) -> None:
    for name, expected in controls["source_files"].items():
        path = (
            Path(os.environ[CONFIG_ENV]) / Path(name).name if name in CONFIG_PATHS else root / name
        )
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing original control source: " + name)
        raw = path.read_bytes()
        actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        if actual != expected:
            raise ValueError("Original control source changed: " + name)


@contextmanager
def original_controls(root: Path, scope: dict, lane="backend"):
    """Swap only test support, restoring every candidate byte even after failure."""
    from scripts.ci.pr_test_scope import git

    with tempfile.TemporaryDirectory(prefix=".trusted-controls-", dir=root) as temporary:
        workspace = Path(temporary)
        original = workspace / "original"
        original.mkdir()
        controls = scope[
            "trusted_postgres_controls" if lane == "postgresql" else "trusted_backend_controls"
        ]
        names = controls["source_files"]
        paths = [
            path
            for path in SUPPORT_ROOTS
            if path in names or any(name.startswith(path + "/") for name in names)
        ]
        archive = git(root, "archive", scope["base_sha"], "--", *paths)
        with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
            stream.extractall(original, filter="data")
        swapped = []
        previous = os.environ.get(CONTROL_ENV)
        previous_config = os.environ.get(CONFIG_ENV)
        try:
            for index, name in enumerate(SUPPORT_ROOTS):
                if name in CONFIG_PATHS:
                    continue  # Candidate product metadata/dependencies stay untouched.
                target, source = root / name, original / name
                backup = workspace / f"saved-{index}"
                if target.exists() or target.is_symlink():
                    target.rename(backup)
                swapped.append((target, backup))
                if source.exists():
                    source.rename(target)
            os.environ[CONTROL_ENV] = "postgresql" if lane == "postgresql" else "1"
            os.environ[CONFIG_ENV] = str(original / "FHD")
            validate_control_sources(root, controls)
            yield
        finally:
            if previous is None:
                os.environ.pop(CONTROL_ENV, None)
            else:
                os.environ[CONTROL_ENV] = previous
            if previous_config is None:
                os.environ.pop(CONFIG_ENV, None)
            else:
                os.environ[CONFIG_ENV] = previous_config
            for target, backup in reversed(swapped):
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                elif target.exists() or target.is_symlink():
                    target.unlink()
                if backup.exists() or backup.is_symlink():
                    backup.rename(target)


@contextmanager
def candidate_postgres_controls():
    previous = os.environ.get(CONTROL_ENV)
    try:
        os.environ[CONTROL_ENV] = "postgresql-candidate"
        yield
    finally:
        if previous is None:
            os.environ.pop(CONTROL_ENV, None)
        else:
            os.environ[CONTROL_ENV] = previous


def _receipt(scope, expected, total, index, lane="backend"):
    from scripts.ci.pr_test_scope import fingerprint

    controls = scope[
        "trusted_postgres_controls" if lane == "postgresql" else "trusted_backend_controls"
    ]
    count = min(total, len(controls["tests"]))
    status = "reused" if controls["reusable"] else "executed"
    if not count or index > count and status != "reused":
        status = "not_assigned"
    return {
        **expected,
        "schema": 1,
        "base_sha": scope["base_sha"],
        "scope_sha256": fingerprint(scope),
        "measurement": scope["measurement"],
        "index": index,
        "total": total,
        "control_total": count,
        "status": status,
        "lane": lane,
        "phase": "original",
    }


def _execute_controls(root, output, scope, receipt, *, original=True):
    from scripts.ci.backend_shards import identity, seal, suite_configuration, verify

    lane = receipt["lane"]
    output.mkdir(parents=True, exist_ok=True)
    (output / "receipt.json").write_text(json.dumps(receipt, sort_keys=True))
    if receipt["status"] != "executed":
        return 0
    context = original_controls(root, scope, lane) if original else candidate_postgres_controls()
    with context:
        config_root = Path(os.environ[CONFIG_ENV]) if original else root / "FHD"
        configuration = suite_configuration(root / "FHD", config_root)
        config_args = (
            ["-c", str(config_root / configuration["config"]["path"])]
            if original and configuration["config"]
            else []
        )
        environment = {
            **os.environ,
            "BACKEND_SHARD_TOTAL": str(receipt["control_total"]),
            "BACKEND_SHARD_MODE": "full",
            "BACKEND_SHARD_MANIFEST": str(output / "full.json"),
            "COVERAGE_FILE": str(output / ".coverage.full"),
        }
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/",
                "-q",
                "-p",
                "scripts.ci.backend_shards",
                "--cov",
                "--cov-branch",
                "--cov-fail-under=0",
                "--cov-report=",
                f"--junitxml={output / 'full.xml'}",
                "--rootdir",
                str(root / "FHD"),
                *config_args,
            ],
            cwd=root / "FHD",
            env=environment,
            check=False,
        )
        if all((output / name).is_file() for name in ("full.json", "full.xml", ".coverage.full")):
            seal(output, ("full",))
        if lane == "postgresql" and result.returncode == 0:
            summary = verify(
                output.parent, 1, "full", identity(), "shard-", source_root=root / "FHD"
            )
            if summary["collection_skips"] or set(summary["outcomes"]) != {"passed"}:
                raise ValueError("Every mandatory PostgreSQL control must actually pass")
            if json.loads((output / "receipt.json").read_text()) != receipt:
                raise ValueError("PostgreSQL control receipt changed during execution")
        return result.returncode


def run_controls(root: Path, directory: Path, lane="backend") -> int:
    from scripts.ci.backend_shards import configured_total, identity
    from scripts.ci.pr_test_scope import read_scope

    scope = read_scope(root)
    if scope is None:
        return 0  # Explicit full-suite events retain their existing complete suite.
    receipt = _receipt(
        scope, identity(), configured_total(), int(os.environ["BACKEND_SHARD_INDEX"]), lane
    )
    directory = directory.resolve()
    if lane == "postgresql":
        candidate = _execute_controls(
            root,
            directory / "candidate/shard-1",
            scope,
            {**receipt, "phase": "candidate"},
            original=False,
        )
        if candidate:
            return candidate
        output = directory / "original/shard-1"
    else:
        output = directory / "trusted"
    return _execute_controls(root, output, scope, receipt)


def _assert_controls_passed(path: Path, modules: set[str]) -> None:
    data = json.loads(path.read_text())
    if any(node.split("::", 1)[0] in modules for node in data["collection_skips"]):
        raise ValueError("Mandatory control module skipped during collection")
    for node in data["selected"]:
        if node.split("::", 1)[0] in modules and any(
            report["outcome"] != "passed" for report in data["reports"][node]
        ):
            raise ValueError("Mandatory control skipped or failed: " + node)


def verify_controls(directory, total, expected, artifact_prefix="shard-", *, source_root=None):
    from scripts.ci.backend_shards import verify
    from scripts.ci.pr_test_scope import read_scope

    fhd = (source_root or Path.cwd()).resolve()
    scope = read_scope(fhd.parent)
    if scope is None:
        return
    # Original controls never cover a failed candidate execution.
    verify(directory, total, "full", expected, artifact_prefix, source_root=fhd)
    controls = scope["trusted_backend_controls"]
    modules = set(controls["tests"])
    for index in range(1, total + 1):
        shard = directory / f"{artifact_prefix}{index}"
        _assert_controls_passed(shard / "full.json", modules)
        path = shard / "trusted/receipt.json"
        receipt = _receipt(scope, expected, total, index)
        if path.is_symlink() or not path.is_file() or json.loads(path.read_text()) != receipt:
            raise ValueError("Missing or foreign original-control receipt")
        if receipt["status"] != "executed" and set((shard / "trusted").iterdir()) != {path}:
            raise ValueError("Unexpected original-control execution artifact")
    if not modules or controls["reusable"]:
        return
    with tempfile.TemporaryDirectory(prefix="trusted-evidence-") as temporary:
        collected = Path(temporary)
        control_total = min(total, len(modules))
        for index in range(1, control_total + 1):
            source = directory / f"{artifact_prefix}{index}/trusted"
            target = collected / f"shard-{index}"
            target.mkdir()
            for name in ("full.json", "full.xml", ".coverage.full", "report-toolchain.json"):
                path = source / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError("Missing original-control execution artifact: " + name)
                shutil.copyfile(path, target / name)
        with original_controls(fhd.parent, scope):
            summary = verify(collected, control_total, "full", expected, source_root=fhd)
        if summary["collection_skips"] or set(summary["outcomes"]) != {"passed"}:
            raise ValueError("Every original mandatory control must actually pass")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "postgresql"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    raise SystemExit(
        run_controls(
            Path.cwd().parent,
            args.directory,
            "postgresql" if args.command == "postgresql" else "backend",
        )
    )


if __name__ == "__main__":
    main()
