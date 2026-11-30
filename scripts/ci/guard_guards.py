"""Read candidate coverage thresholds as Git data using the current main policy."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

REPOSITORY = "xcagi/XCMAX"
REPOSITORY_ID = 1262665373
ORIGIN = "https://github.com/xcagi/XCMAX.git"
GUARD = "FHD/scripts/dev/guard_coverage_floor.py"
POLICY_FILES = (
    ".github/workflows/guard-guards.yml",
    "scripts/ci/guard_guards.py",
    GUARD,
)
ROOT = Path(__file__).resolve().parents[2]


def run(command: list[str], root: Path | None = None) -> str:
    result = subprocess.run(
        command, cwd=root, text=True, capture_output=True, timeout=45
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[:600]
        raise ValueError(f"{command[0]} failed ({result.returncode}): {detail}")
    return result.stdout.strip()


def git(root: Path, *args: str) -> str:
    return run(["git", *args], root)


def github(path: str) -> dict:
    endpoint = f"repos/{REPOSITORY}/{path}".rstrip("/")
    return json.loads(
        run(["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint])
    )


def sha(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ValueError("a complete immutable commit SHA is required")
    return value


def repository(row: dict, *, managed: bool = False) -> tuple[int, str]:
    identity = row["id"], row["full_name"]
    if (
        type(identity[0]) is not int
        or identity[0] <= 0
        or not isinstance(identity[1], str)
    ):
        raise ValueError("invalid repository identity")
    if managed and identity != (REPOSITORY_ID, REPOSITORY):
        raise ValueError("repository identity changed")
    return identity


def identity(pr: dict) -> tuple:
    if type(pr["number"]) is not int or pr["number"] <= 0 or pr["state"] != "open":
        raise ValueError("an open, identified PR is required")
    for side in ("head", "base"):
        if not isinstance(pr[side]["ref"], str) or not pr[side]["ref"]:
            raise ValueError("PR branch identity missing")
    return (
        pr["number"],
        sha(pr["head"]["sha"]),
        pr["head"]["ref"],
        repository(pr["head"]["repo"]),
        pr["base"]["ref"],
        repository(pr["base"]["repo"], managed=True),
    )


def observe(number: int, read) -> dict:
    repo = read("")
    repository(repo, managed=True)
    if repo["default_branch"] != "main":
        raise ValueError("the trusted default branch changed")
    main = sha(read("branches/main")["commit"]["sha"])
    pr = identity(read(f"pulls/{number}"))
    if pr[0] != number:
        raise ValueError("PR number changed")
    # A PR payload's historical base.sha is not the current base branch head.
    base = (
        main
        if pr[4] == "main"
        else sha(read(f"branches/{quote(pr[4], safe='')}")["commit"]["sha"])
    )
    return {"main_sha": main, "base_sha": base, "pr": pr}


def policy_blobs(root: Path, policy: str) -> dict[str, str]:
    if git(root, "rev-parse", "HEAD^{commit}") != policy:
        raise ValueError("checkout is not the trusted workflow commit")
    result = {}
    for name in POLICY_FILES:
        entry = git(root, "ls-tree", policy, "--", name).split()
        path = root / name
        if len(entry) != 4 or entry[:2] != ["100644", "blob"] or entry[3] != name:
            raise ValueError(
                f"trusted policy file is absent or not a regular blob: {name}"
            )
        if (
            any(item.is_symlink() for item in (path, *path.parents))
            or not path.is_file()
            or not path.resolve().is_relative_to(root)
        ):
            raise ValueError(f"trusted policy path is redirected: {name}")
        raw = path.read_bytes()
        digest = hashlib.sha1(
            b"blob " + str(len(raw)).encode() + b"\0" + raw
        ).hexdigest()
        if digest != entry[2]:
            raise ValueError(f"trusted policy bytes changed: {name}")
        result[name] = digest
    return result


def verify(root: Path, event: dict, policy: str, read=github) -> dict:
    policy = sha(policy)
    repository(event["repository"], managed=True)
    expected = identity(event["pull_request"])
    if type(event["number"]) is not int or event["number"] != expected[0]:
        raise ValueError("event PR number mismatch")
    before = observe(expected[0], read)
    if before["pr"] != expected or before["main_sha"] != policy:
        raise ValueError("event or trusted main is stale")
    blobs = policy_blobs(root, policy)
    references = [
        f"refs/pull/{expected[0]}/head",
        before["main_sha"],
        before["base_sha"],
    ]
    expected_shas = [expected[1], before["main_sha"], before["base_sha"]]
    for ref, commit in dict(zip(references, expected_shas, strict=True)).items():
        git(
            root,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--depth=1",
            "--filter=blob:none",
            ORIGIN,
            ref,
        )
        if git(root, "rev-parse", "FETCH_HEAD^{commit}") != commit:
            raise ValueError("fetched PR or base object changed")
    for base in dict.fromkeys((before["main_sha"], before["base_sha"])):
        run(
            [
                sys.executable,
                "-I",
                str(root / GUARD),
                "--base",
                base,
                "--head",
                expected[1],
            ],
            root,
        )
    if observe(expected[0], read) != before or policy_blobs(root, policy) != blobs:
        raise ValueError("repository, PR, base or policy changed during verification")
    return {
        "measurement": "coverage-threshold-fields",
        "result": "PASS",
        "pr": expected[0],
        "policy_sha": policy,
        "main_sha": before["main_sha"],
        "base_sha": before["base_sha"],
        "head_sha": expected[1],
        "guard_blob": blobs[GUARD],
        "adapter_blob": blobs["scripts/ci/guard_guards.py"],
    }


def main() -> int:
    try:
        if os.environ.get("GITHUB_EVENT_NAME") != "pull_request_target":
            raise ValueError(
                "only the trusted pull_request_target workflow may report this check"
            )
        event = json.loads(
            Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")
        )
        if event["action"] not in {"opened", "synchronize", "reopened", "edited"}:
            raise ValueError("unsupported PR event action")
        receipt = verify(ROOT, event, os.environ["TRUSTED_WORKFLOW_SHA"])
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
