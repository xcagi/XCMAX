#!/usr/bin/env python3
"""Reject coverage threshold reductions against an immutable Git baseline.

Local usage compares the working tree with HEAD; the trusted meta-guard passes
--base and --head to read both configurations directly from Git objects. Neither
candidate code nor build configuration is executed. An ADR records a decision;
it cannot authorize its own candidate to lower an acceptance threshold.

Exit codes: 0 unchanged/increased; 1 reduced; 2 missing/invalid evidence.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

FHD_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = FHD_ROOT.parent
MAX_CONFIG_BYTES = 2 * 1024 * 1024
CONFIG_PATHS = ("FHD/pyproject.toml", "FHD/metrics/coverage_ratchet_baseline.json")
BASELINE_SCALAR_KEYS = ("backend_lines_floor", "backend_branch_floor")
FRONTEND_FLOOR_KEYS = ("lines", "branches", "functions", "statements")


class EvidenceError(ValueError):
    """A missing or malformed input must never be interpreted as approval."""


def _git(args: list[str]) -> str:
    try:
        return subprocess.check_output(
            ["git", *args], cwd=REPO_ROOT, text=True, encoding="utf-8", stderr=subprocess.PIPE
        )
    except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
        raise EvidenceError("required Git evidence is unavailable") from exc


def _commit(ref: str) -> str:
    value = _git(["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"]).strip()
    if re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise EvidenceError("expected one full Git commit SHA")
    return value


def _read_ref_file(ref: str, rel: str) -> str:
    entries = _git(["ls-tree", "-z", ref, "--", rel]).split("\0")
    if len(entries) != 2 or entries[-1]:
        raise EvidenceError(f"missing or ambiguous configuration: {rel}")
    metadata, separator, path = entries[0].partition("\t")
    parts = metadata.split()
    if (
        not separator
        or path != rel
        or len(parts) != 3
        or parts[0] not in {"100644", "100755"}
        or parts[1] != "blob"
        or re.fullmatch(r"[0-9a-f]{40}", parts[2]) is None
    ):
        raise EvidenceError(f"configuration must be a regular Git blob: {rel}")
    size = int(_git(["cat-file", "-s", parts[2]]))
    if size > MAX_CONFIG_BYTES:
        raise EvidenceError(f"configuration exceeds size limit: {rel}")
    return _git(["cat-file", "blob", parts[2]])


def _read_work_file(rel: str) -> str:
    path = REPO_ROOT / rel
    if any(parent.is_symlink() for parent in (path, *path.parents) if parent != REPO_ROOT):
        raise EvidenceError(f"configuration path contains a symlink: {rel}")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
        raise EvidenceError(f"configuration is not a bounded regular file: {rel}")
    return path.read_text(encoding="utf-8")


def _number(value: object, label: str) -> float:
    if type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 100:
        raise EvidenceError(f"{label} must be a finite number between 0 and 100")
    return float(value)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise EvidenceError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _fail_under_from(text: str) -> float:
    data = tomllib.loads(text)
    return _number(data["tool"]["coverage"]["report"]["fail_under"], "pyproject fail_under")


def _baseline_floors(data: dict) -> dict[str, float]:
    if not isinstance(data, dict):
        raise EvidenceError("coverage baseline must be a JSON object")
    out = {key: _number(data[key], key) for key in BASELINE_SCALAR_KEYS}
    for group, keys in (
        ("frontend_floors", FRONTEND_FLOOR_KEYS),
        ("behavior_floors", ("lines", "branches")),
    ):
        if not isinstance(data.get(group), dict):
            raise EvidenceError(f"missing or malformed coverage group: {group}")
        for key in keys:
            label = f"{group}.{key}"
            out[label] = _number(data[group][key], label)
    return out


def _floors(pyproject: str, baseline: str) -> dict[str, float]:
    return {
        "pyproject fail_under": _fail_under_from(pyproject),
        **_baseline_floors(json.loads(baseline, object_pairs_hook=_unique_object)),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD", help="trusted baseline Git commit/ref")
    parser.add_argument("--head", help="candidate Git commit/ref; otherwise read the working tree")
    args = parser.parse_args(argv)
    try:
        base = _commit(args.base)
        head = _commit(args.head) if args.head else None
        old = _floors(*(_read_ref_file(base, path) for path in CONFIG_PATHS))
        new = _floors(
            *(
                _read_ref_file(head, path) if head else _read_work_file(path)
                for path in CONFIG_PATHS
            )
        )
    except (
        EvidenceError,
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
    ) as exc:
        print(f"[guard-floor] BLOCKED: {exc}", file=sys.stderr)
        return 2

    lowered = [
        f"{key}: {value:g} -> {new[key]:g}" for key, value in old.items() if new[key] < value
    ]
    identity = f"base={base} head={head or 'WORKTREE'}"
    if lowered:
        print(f"[guard-floor] FAIL: coverage thresholds decreased ({identity})", file=sys.stderr)
        for item in lowered:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(f"[guard-floor] PASS: all {len(old)} thresholds unchanged or increased ({identity})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
