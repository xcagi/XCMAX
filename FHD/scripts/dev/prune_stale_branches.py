#!/usr/bin/env python3
"""Report stale branches from live GitHub/Git facts.

Age alone never authorizes deletion. Open PR heads and bases, protected branches
and worktrees are retained. --apply is blocked until the shared PR lifecycle can
provide a current construction lease and verified main receipt. The low-level
deletion entry points are blocked by the same requirement. Missing or changing
evidence blocks the report. Reads never fetch or change local or remote refs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

# 脚本位于 FHD/scripts/dev/ → 仓库根（FHD）为 parents[2]
REPO_ROOT = Path(__file__).resolve().parents[2]

# 分类
ACTIVE = "active"
STALE = "stale"
DELETABLE = "deletable"
PROTECTED = "protected"

# 硬保护：永不删除
_PROTECTED_NAMES = {"main", "develop"}
_PROTECTED_PREFIXES = ("release/",)

# 默认阈值
DEFAULT_STALE_DAYS = 30
DEFAULT_BEHIND = 0
MAX_PAGES = 100


class PruneBlocked(RuntimeError):
    """The evidence is incomplete, changed, or cannot authorize this deletion."""


@dataclass
class BranchInfo:
    """单个分支的元数据与决策结果。"""

    name: str
    last_commit_iso: str  # YYYY-MM-DD
    ahead: int = 0  # 分支领先 main 的提交数
    behind: int = 0  # main 领先分支的提交数
    merged: bool = False  # 是否已合并进 main
    open_pr: bool = False
    protected: bool = False
    category: str = ACTIVE
    deletable: bool = False
    head_sha: str = ""
    main_sha: str = ""
    repository: str = ""


# --------------------------------------------------------------------------- #
# 纯函数：决策逻辑（与 git 解耦，便于单测）
# --------------------------------------------------------------------------- #


def _parse_date(s: str) -> dt.date:
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid date: {s!r} (expected YYYY-MM-DD)")


def is_protected_branch(name: str, current_branch: str) -> bool:
    """硬保护：main / develop / release/* / 当前分支。"""
    if name in _PROTECTED_NAMES:
        return True
    if name.startswith(_PROTECTED_PREFIXES):
        return True
    return name == current_branch


def resolve_protection(
    name: str, current_branch: str, open_pr: bool, include_open_pr: bool
) -> bool:
    """综合是否受保护。

    开放 PR 分支默认受保护（跳过）；``--also-open-pr`` 时不再因 open PR 受保护
    而进入候选清单，但删除仍被 ``classify`` 通过 ``deletable = not open_pr`` 拦截。
    """
    if is_protected_branch(name, current_branch):
        return True
    return open_pr and not include_open_pr


def classify(
    info: BranchInfo,
    *,
    today: dt.date,
    stale_days: int,
    behind_threshold: int,
    only_before: dt.date | None = None,
) -> BranchInfo:
    """按分类规则给 ``info`` 打上 category + deletable（原地修改并返回）。

    - protected → 不处理。
    - ``only_before`` 之后仍有提交 → active（不纳入清理范围）。
    - 超过 ``stale_days`` 无提交 + 已合并 + behind >= 阈值 → deletable。
    - 仅超过陈旧阈值 → stale；否则 active。
    - 开放 PR 分支永不 ``deletable``（即使落入 deletable 分类也只提示不删除）。
    """
    if info.protected:
        info.category = PROTECTED
        info.deletable = False
        return info

    last = _parse_date(info.last_commit_iso)
    if only_before is not None and last > only_before:
        info.category = ACTIVE
        info.deletable = False
        return info

    stale = last <= today - dt.timedelta(days=stale_days)
    if not stale:
        info.category = ACTIVE
        info.deletable = False
        return info

    if info.merged and info.behind >= behind_threshold:
        info.category = DELETABLE
        info.deletable = not info.open_pr  # 开放 PR 分支永不删除
        return info

    info.category = STALE
    info.deletable = False
    return info


# --------------------------------------------------------------------------- #
# git 执行层
# --------------------------------------------------------------------------- #


def run_git(args: list[str], *, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "--no-replace-objects", "--no-lazy-fetch", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        raise PruneBlocked(f"git {args[0]} unavailable") from exc


def _checked_git(args: list[str], cwd: Path) -> str:
    result = run_git(args, cwd=cwd)
    if result.returncode:
        raise PruneBlocked(f"git {args[0]} failed ({result.returncode})")
    return result.stdout.strip()


def _sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise PruneBlocked("missing or invalid full commit SHA")
    return value


def _branch_name(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith(("-", "/"))
        or value.endswith(("/", "."))
        or value == "@"
        or any(part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
        or any(part in value for part in ("..", "//", "@{"))
        or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", value)
    ):
        raise PruneBlocked("missing or invalid branch name")
    return value


def _origin_repository(cwd: Path) -> str:
    """Pin API reads to the repository that both origin transports address."""
    repositories = []
    for mode in ([], ["--push"]):
        urls = _checked_git(["remote", "get-url", *mode, "--all", "origin"], cwd).splitlines()
        if len(urls) != 1:
            raise PruneBlocked("origin must have exactly one fetch and push URL")
        match = re.fullmatch(
            r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
            r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?",
            urls[0],
        )
        if not match or any(part in {".", ".."} for part in match[1].split("/")):
            raise PruneBlocked("origin repository cannot be verified as GitHub")
        repositories.append(match[1])
    if repositories[0].casefold() != repositories[1].casefold():
        raise PruneBlocked("origin fetch and push repositories differ")
    return repositories[0]


def _github_json(args: list[str], cwd: Path):
    try:
        result = subprocess.run(
            ["gh", "api", *args], capture_output=True, text=True, cwd=str(cwd), timeout=60
        )
        if result.returncode:
            raise PruneBlocked(f"GitHub read failed ({result.returncode})")
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PruneBlocked("GitHub read unavailable or invalid") from exc
    if isinstance(data, dict) and data.get("errors"):
        raise PruneBlocked("GitHub GraphQL returned errors")
    return data


def current_branch(cwd: Path = REPO_ROOT) -> str:
    return _checked_git(["branch", "--show-current"], cwd)


def list_open_pr_branches(cwd: Path = REPO_ROOT) -> set[str]:
    """Read every open PR (including drafts); incomplete reads never mean empty."""
    repository = _origin_repository(cwd)
    owner, name = repository.split("/")
    query = """query($owner:String!,$name:String!,$after:String) {
      repository(owner:$owner,name:$name) { nameWithOwner
        pullRequests(first:100,after:$after,states:OPEN,
          orderBy:{field:CREATED_AT,direction:ASC}) {
          totalCount pageInfo { hasNextPage endCursor }
          nodes { number state isDraft headRefName headRefOid baseRefName baseRefOid
            headRepository { nameWithOwner } baseRepository { nameWithOwner } }
        }
      }
    }"""
    cursor, total = "", None
    seen, cursors, branches = set(), set(), set()
    for _ in range(MAX_PAGES):
        args = ["graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
        if cursor:
            args += ["-f", f"after={cursor}"]
        data = _github_json(args, cwd)
        try:
            repo = data["data"]["repository"]
            connection = repo["pullRequests"]
            rows, count, page = (
                connection["nodes"],
                connection["totalCount"],
                connection["pageInfo"],
            )
            more, cursor = page["hasNextPage"], page["endCursor"]
            if (
                repo["nameWithOwner"].casefold() != repository.casefold()
                or not isinstance(rows, list)
                or len(rows) > 100
                or type(count) is not int
                or count < 0
                or (total is not None and count != total)
                or type(more) is not bool
                or (cursor is not None and not isinstance(cursor, str))
            ):
                raise PruneBlocked("PR inventory identity or pagination changed")
            total = count
            for row in rows:
                number = row["number"]
                if (
                    type(number) is not int
                    or number < 1
                    or number in seen
                    or row["state"] != "OPEN"
                    or type(row["isDraft"]) is not bool
                ):
                    raise PruneBlocked("invalid or duplicate open PR")
                seen.add(number)
                for side in ("head", "base"):
                    ref = _branch_name(row[f"{side}RefName"])
                    _sha(row[f"{side}RefOid"])
                    source = row[f"{side}Repository"]["nameWithOwner"]
                    if not isinstance(source, str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", source):
                        raise PruneBlocked("PR repository identity missing")
                    if side == "base" and source.casefold() != repository.casefold():
                        raise PruneBlocked("PR base repository differs")
                    if source.casefold() == repository.casefold():
                        branches.add(ref)
            if len(seen) > total:
                raise PruneBlocked("PR inventory exceeds reported count")
            if not more:
                if len(seen) != total:
                    raise PruneBlocked("PR inventory truncated")
                return branches
            if not rows or not cursor or cursor in cursors or len(seen) >= total:
                raise PruneBlocked("PR pagination did not advance")
            cursors.add(cursor)
        except (KeyError, TypeError, AttributeError) as exc:
            raise PruneBlocked("PR inventory fields missing") from exc
    raise PruneBlocked("PR pagination limit reached")


def remote_heads(cwd: Path = REPO_ROOT) -> dict[str, str]:
    result = {}
    for line in _checked_git(["ls-remote", "--refs", "origin", "refs/heads/*"], cwd).splitlines():
        fields = line.split()
        if len(fields) != 2 or not fields[1].startswith("refs/heads/"):
            raise PruneBlocked("remote branch inventory malformed")
        name = _branch_name(fields[1].removeprefix("refs/heads/"))
        if name in result:
            raise PruneBlocked("remote branch inventory duplicated")
        result[name] = _sha(fields[0])
    return result


def _branch_fields(row: dict) -> tuple[str, str, bool]:
    try:
        name, sha, protected = (
            _branch_name(row["name"]),
            _sha(row["commit"]["sha"]),
            row["protected"],
        )
        if type(protected) is not bool:
            raise PruneBlocked("branch protection unavailable")
        return name, sha, protected
    except (KeyError, TypeError) as exc:
        raise PruneBlocked("branch fields missing") from exc


def _default_branch(repository: str, cwd: Path) -> str:
    data = _github_json([f"repos/{repository}"], cwd)
    if (
        not isinstance(data, dict)
        or str(data.get("full_name", "")).casefold() != repository.casefold()
    ):
        raise PruneBlocked("GitHub repository identity changed")
    return _branch_name(data.get("default_branch"))


def _fresh_branches(cwd: Path) -> tuple[str, str, str, dict[str, tuple[str, bool]]]:
    repository = _origin_repository(cwd)
    default = _default_branch(repository, cwd)
    before = remote_heads(cwd)
    main = _sha(before.get("main"))
    branches = {}
    for page in range(1, MAX_PAGES + 1):
        rows = _github_json([f"repos/{repository}/branches?per_page=100&page={page}"], cwd)
        if not isinstance(rows, list) or len(rows) > 100:
            raise PruneBlocked("branch inventory unavailable")
        for row in rows:
            name, sha, protected = _branch_fields(row)
            if name in branches:
                raise PruneBlocked("branch pagination repeated a branch")
            branches[name] = (sha, protected)
        if len(rows) < 100:
            break
    else:
        raise PruneBlocked("branch pagination limit reached")
    if (
        before != remote_heads(cwd)
        or before != {name: row[0] for name, row in branches.items()}
        or _origin_repository(cwd).casefold() != repository.casefold()
    ):
        raise PruneBlocked("branch inventory changed during read")
    if _checked_git(["rev-parse", "--is-shallow-repository"], cwd) != "false":
        raise PruneBlocked("local history is shallow; synchronize separately before reporting")
    for sha in {row[0] for row in branches.values()}:
        if run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=cwd).returncode:
            raise PruneBlocked(
                f"live commit {sha} unavailable locally; synchronize separately before reporting"
            )
    return repository, default, main, branches


def list_remote_branches(cwd: Path = REPO_ROOT) -> list[tuple[str, str]]:
    """Retain the report helper without treating old local refs as live facts."""
    return [
        (name, _checked_git(["show", "-s", "--format=%cs", sha], cwd))
        for name, (sha, _) in _fresh_branches(cwd)[3].items()
    ]


def ahead_behind(head_sha: str, main_sha: str, cwd: Path = REPO_ROOT) -> tuple[int, int]:
    parts = _checked_git(
        ["rev-list", "--left-right", "--count", f"{_sha(main_sha)}...{_sha(head_sha)}"], cwd
    ).split()
    if len(parts) != 2 or any(not part.isdecimal() for part in parts):
        raise PruneBlocked("ancestry counts unavailable")
    behind, ahead = int(parts[0]), int(parts[1])
    return ahead, behind


def is_merged(head_sha: str, main_sha: str, cwd: Path = REPO_ROOT) -> bool:
    r = run_git(["merge-base", "--is-ancestor", _sha(head_sha), _sha(main_sha)], cwd=cwd)
    if r.returncode not in (0, 1):
        raise PruneBlocked("ancestry check failed")
    return r.returncode == 0


def local_branch_exists(name: str, cwd: Path = REPO_ROOT) -> bool:
    return local_branch_sha(name, cwd) is not None


def local_branch_sha(name: str, cwd: Path = REPO_ROOT) -> str | None:
    r = run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{_branch_name(name)}"], cwd=cwd)
    if r.returncode == 1:
        return None
    if r.returncode:
        raise PruneBlocked("local branch read failed")
    return _sha(r.stdout.strip())


def checked_out_branches(cwd: Path = REPO_ROOT) -> set[str]:
    rows = _checked_git(["worktree", "list", "--porcelain", "-z"], cwd).split("\0")
    if not any(row.startswith("worktree ") for row in rows):
        raise PruneBlocked("worktree inventory unavailable")
    return {
        _branch_name(row.removeprefix("branch refs/heads/"))
        for row in rows
        if row.startswith("branch refs/heads/")
    }


# Retain the public entry points, but do not expose an uncoordinated executor.
def delete_remote(
    name: str, cwd: Path = REPO_ROOT, *, expected_sha: str
) -> subprocess.CompletedProcess[str]:
    raise PruneBlocked(
        "remote retirement requires the shared lifecycle lease and verified-main receipt"
    )


def delete_local(
    name: str, cwd: Path = REPO_ROOT, *, expected_sha: str, main_sha: str
) -> subprocess.CompletedProcess[str] | None:
    raise PruneBlocked(
        "local retirement requires the shared lifecycle and exclusive worktree ownership"
    )


def revalidate_candidate(info: BranchInfo, cwd: Path = REPO_ROOT) -> None:
    """Read-only Git eligibility; this does not grant lifecycle authorization."""
    name = _branch_name(info.name)
    head, main = _sha(info.head_sha), _sha(info.main_sha)
    repository = _origin_repository(cwd)
    if not info.repository or repository.casefold() != info.repository.casefold():
        raise PruneBlocked("candidate repository changed")
    if (
        info.protected
        or info.open_pr
        or is_protected_branch(name, current_branch(cwd))
        or name in checked_out_branches(cwd)
        or name == _default_branch(repository, cwd)
    ):
        raise PruneBlocked("candidate is a protected branch or worktree")
    before = remote_heads(cwd)
    if before.get(name) != head or before.get("main") != main:
        raise PruneBlocked("candidate HEAD or main changed; create a fresh report")
    row = _github_json([f"repos/{repository}/branches/{quote(name, safe='')}"], cwd)
    if _branch_fields(row) != (name, head, False):
        raise PruneBlocked("candidate branch identity or protection changed")
    if _checked_git(["rev-parse", "--is-shallow-repository"], cwd) != "false":
        raise PruneBlocked("local history is shallow; synchronize separately before validation")
    if not is_merged(head, main, cwd):
        raise PruneBlocked("candidate is not contained in main")
    comparison = _github_json([f"repos/{repository}/compare/{head}...{main}"], cwd)
    try:
        included = (
            comparison["status"] in {"ahead", "identical"}
            and comparison["base_commit"]["sha"] == head
            and comparison["merge_base_commit"]["sha"] == head
            and type(comparison["behind_by"]) is int
            and comparison["behind_by"] == 0
        )
    except (KeyError, TypeError) as exc:
        raise PruneBlocked("server ancestry evidence unavailable") from exc
    if not included:
        raise PruneBlocked("server did not confirm the complete HEAD in main")
    if name in list_open_pr_branches(cwd):
        raise PruneBlocked("open PR still depends on candidate head or base")
    after = remote_heads(cwd)
    if (
        after.get(name) != head
        or after.get("main") != main
        or _origin_repository(cwd).casefold() != repository.casefold()
    ):
        raise PruneBlocked("candidate identity changed during validation")


# --------------------------------------------------------------------------- #
# 组装与报告
# --------------------------------------------------------------------------- #


def build_report(
    *,
    before: dt.date | None,
    behind: int,
    stale_days: int,
    include_open_pr: bool,
    cwd: Path = REPO_ROOT,
) -> list[BranchInfo]:
    repository, default, main_sha, branches = _fresh_branches(cwd)
    cur = current_branch(cwd)
    open_pr_names = list_open_pr_branches(cwd)
    worktrees = checked_out_branches(cwd)
    if remote_heads(cwd) != {name: row[0] for name, row in branches.items()}:
        raise PruneBlocked("branch inventory changed while reading PRs")
    infos: list[BranchInfo] = []
    for name, (head_sha, server_protected) in branches.items():
        date = _checked_git(["show", "-s", "--format=%cs", head_sha], cwd)
        try:
            dt.date.fromisoformat(date)
        except ValueError as exc:
            raise PruneBlocked("commit date unavailable") from exc
        info = BranchInfo(
            name=name,
            last_commit_iso=date,
            head_sha=head_sha,
            main_sha=main_sha,
            repository=repository,
        )
        info.open_pr = name in open_pr_names
        info.protected = (
            server_protected
            or name == default
            or name in worktrees
            or resolve_protection(name, cur, info.open_pr, include_open_pr)
        )
        if not info.protected:
            info.ahead, info.behind = ahead_behind(head_sha, main_sha, cwd=cwd)
            info.merged = is_merged(head_sha, main_sha, cwd=cwd)
        classify(
            info,
            today=dt.date.today(),
            stale_days=stale_days,
            behind_threshold=behind,
            only_before=before,
        )
        infos.append(info)
    return infos


def _action_label(info: BranchInfo, apply: bool) -> str:
    if info.category == DELETABLE and info.deletable:
        return "[BLOCKED - lifecycle evidence]" if apply else "[candidate - no authorization]"
    if info.category == DELETABLE and info.open_pr:
        return "[skipped - open PR]"
    return "[keep]"


def print_report(
    infos: list[BranchInfo], *, apply: bool, prune_local: bool, list_all: bool
) -> None:
    order = {DELETABLE: 0, STALE: 1, ACTIVE: 2, PROTECTED: 3}
    rows = sorted(infos, key=lambda i: (order[i.category], i.name))

    mode = "apply" if apply else "dry-run"
    print(f"Branch report (mode={mode}, prune_local={prune_local}, stale_days filter on)")
    print(f"{'CLASS':<11}{'BRANCH':<46}{'LAST':<12}{'BEHIND':>7}{'AHEAD':>6}  ACTION")
    print("-" * 112)

    for info in rows:
        # 默认只突出 stale / deletable；--list-all 才展示 active / protected
        if info.category in (ACTIVE, PROTECTED) and not list_all:
            continue
        action = _action_label(info, apply)
        print(
            f"{info.category:<11}{info.name:<46}{info.last_commit_iso:<12}"
            f"{info.behind:>7}{info.ahead:>6}  {action}"
        )

    counts = Counter(i.category for i in infos)
    deletable = [i for i in infos if i.category == DELETABLE and i.deletable]
    pr_candidates = [i for i in infos if i.category == DELETABLE and i.open_pr]

    print("-" * 112)
    print(
        f"Summary: protected={counts[PROTECTED]} active={counts[ACTIVE]} "
        f"stale={counts[STALE]} deletable={len(deletable)}"
    )
    if pr_candidates:
        print(
            f"  note: {len(pr_candidates)} open-PR branches shown as candidates "
            "but will NOT be deleted"
        )
    print(
        f"  {len(deletable)} remote deletion candidate(s); "
        "shared lifecycle authorization and main verification still required"
    )


def apply_deletions(
    infos: list[BranchInfo], *, prune_local: bool, cwd: Path = REPO_ROOT
) -> tuple[int, int]:
    """Deny retirement until the shared lifecycle supplies its original receipt.

    A Git ancestor and a PR-free snapshot do not establish an expired work lease,
    completed parent integration, or a verified main. Do not invent a parallel
    receipt format or an override flag while that authoritative contract is absent.
    """
    blocked = 0
    for info in infos:
        if info.category != DELETABLE or not info.deletable or info.open_pr or info.protected:
            continue
        blocked += 1
        print(
            f"  BLOCKED retirement {info.name}: shared lifecycle lease and "
            "verified-main receipt unavailable; remote and local refs retained"
        )
    return 0, blocked


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="请求退役；共享施工租约与主线复验回执尚未接入时拒绝删除",
    )
    p.add_argument(
        "--prune-local",
        action="store_true",
        help="请求同时清理本地分支；同样受共享生命周期授权阻断",
    )
    p.add_argument(
        "--list-all",
        action="store_true",
        help="输出全量清单（含 active/protected），默认只突出 stale/deletable",
    )
    p.add_argument(
        "--also-open-pr", action="store_true", help="把有开放 PR 的分支纳入候选提示（但绝不删除）"
    )
    p.add_argument(
        "--before",
        type=_parse_date,
        default=None,
        help="只处理该日期（YYYY-MM-DD）之前无提交的分支；更近的视为 active",
    )
    p.add_argument(
        "--behind",
        type=int,
        default=DEFAULT_BEHIND,
        help=f"deletable 的 behind main 阈值（默认 {DEFAULT_BEHIND}）",
    )
    p.add_argument(
        "--stale-days",
        type=int,
        default=DEFAULT_STALE_DAYS,
        help=f"陈旧天数阈值，超过该天数无提交视为 stale/deletable（默认 {DEFAULT_STALE_DAYS}）",
    )
    p.add_argument("--repo", type=Path, default=None, help="git 仓库根目录（默认自动探测为 FHD）")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    project_root = args.repo or REPO_ROOT
    try:
        infos = build_report(
            before=args.before,
            behind=args.behind,
            stale_days=args.stale_days,
            include_open_pr=args.also_open_pr,
            cwd=project_root,
        )
    except PruneBlocked as exc:
        print(f"BLOCKED: {exc}")
        return 2
    print_report(
        infos,
        apply=args.apply,
        prune_local=args.prune_local,
        list_all=args.list_all,
    )
    if args.apply:
        print("\nChecking retirement authorization...")
        deleted, failed = apply_deletions(infos, prune_local=args.prune_local, cwd=project_root)
        print(f"Retirement result: deleted={deleted} blocked={failed}")
        return 1 if failed else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
