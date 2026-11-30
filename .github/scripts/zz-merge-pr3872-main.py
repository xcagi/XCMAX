from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import subprocess


SOURCE_HEAD = os.environ["SOURCE_HEAD"]
BASE_SHA = os.environ["BASE_SHA"]
EXPECTED_MAIN = os.environ["EXPECTED_MAIN"]
CHANGELOG = "FHD/CHANGELOG.md"
BASELINE = "FHD/metrics/line_baseline.json"
ALLOWED_CONFLICTS = {CHANGELOG, BASELINE}


def git_text(ref: str, path: str) -> str:
    return subprocess.check_output(
        ["git", "show", f"{ref}:{path}"], text=True, encoding="utf-8"
    )


def unresolved_paths() -> list[str]:
    output = subprocess.check_output(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        text=True,
        encoding="utf-8",
    )
    return [line for line in output.splitlines() if line]


actual_conflicts = unresolved_paths()
unexpected = sorted(set(actual_conflicts) - ALLOWED_CONFLICTS)
if unexpected:
    raise SystemExit(f"unexpected merge conflicts: {unexpected}")
if not actual_conflicts:
    raise SystemExit("expected a dirty merge, but no conflict was produced")

base_lines = git_text(BASE_SHA, CHANGELOG).splitlines()
source_lines = git_text(SOURCE_HEAD, CHANGELOG).splitlines()
main_lines = git_text(EXPECTED_MAIN, CHANGELOG).splitlines()

remaining = Counter(base_lines)
source_additions: list[str] = []
for line in source_lines:
    if remaining[line]:
        remaining[line] -= 1
    else:
        source_additions.append(line)

if len(source_additions) != 3 or not all(line.startswith("- ") for line in source_additions):
    raise SystemExit(
        "PR 3872 changelog delta drifted: "
        f"expected exactly three added entries, got {source_additions!r}"
    )
required_markers = ("关闭证明窗口", "动态重拆", "后台恢复建议")
for marker in required_markers:
    if not any(marker in line for line in source_additions):
        raise SystemExit(f"missing expected PR 3872 changelog marker: {marker}")

if not main_lines or main_lines[0] != "## Unreleased":
    raise SystemExit("current main changelog no longer starts with the Unreleased section")
merged_lines = list(main_lines)
insert_at = 1
for line in source_additions:
    if line not in merged_lines:
        merged_lines.insert(insert_at, line)
        insert_at += 1
Path(CHANGELOG).write_text("\n".join(merged_lines) + "\n", encoding="utf-8")

# Use current main as the temporary baseline. The repository-owned counter rewrites
# it from the complete merged worktree before the merge commit is created.
Path(BASELINE).write_text(git_text(EXPECTED_MAIN, BASELINE), encoding="utf-8")

subprocess.run(["git", "add", CHANGELOG, BASELINE], check=True)
left = unresolved_paths()
if left:
    raise SystemExit(f"conflicts remain after bounded resolution: {left}")
