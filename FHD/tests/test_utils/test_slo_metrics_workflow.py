from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize(
    "case,passed",
    [
        ("merged", True),
        ("open", False),
        ("older_open", False),
        ("closed_unmerged", False),
        ("wrong_repository", False),
        ("missing_merge_sha", False),
        ("stale_checkout", False),
        ("empty_history", False),
        ("api_failure", False),
        ("wrong_branch", False),
    ],
)
def test_daily_publication_guard_executes_against_real_main_history(tmp_path, case, passed):
    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[2] / ".github/workflows/slo-metrics-collect.yml"
        ).read_text()
    )
    steps = workflow["jobs"]["collect"]["steps"]
    guard = next(
        step
        for step in steps
        if step.get("name") == "Require prior metrics publication on main before collecting"
    )
    collect_step = next(step for step in steps if step.get("id") == "slo_collect")
    publish = next(
        step for step in steps if step.get("name") == "Open metrics PR for ordered integration"
    )
    assert steps.index(guard) < steps.index(collect_step) < steps.index(publish)
    assert not guard.get("continue-on-error")
    assert not guard.get("if") and not collect_step.get("if") and not publish.get("if")

    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=checkout,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=15,
        ).strip()

    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "prior main")
    prior_sha = git("rev-parse", "HEAD")
    git("commit", "--allow-empty", "-m", "merged metrics snapshot")
    merge_sha = git("rev-parse", "HEAD")
    git("clone", "--bare", str(checkout), str(tmp_path / "origin.git"))
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    if case == "stale_checkout":
        git("checkout", "--detach", prior_sha)

    record = {
        "number": 123,
        "state": "closed",
        "created_at": "2026-11-22T01:00:00Z",
        "merged_at": "2026-11-22T01:10:00Z",
        "merge_commit_sha": merge_sha,
        "head_ref": "automation/slo-metrics-456",
        "head_repo": "42433422/XCMAX",
        "base_ref": "main",
        "base_repo": "42433422/XCMAX",
    }
    records = [record]
    if case == "open":
        record.update(state="open", merged_at=None)
    elif case == "older_open":
        records.append(
            {
                **record,
                "number": 122,
                "created_at": "2026-11-21T01:00:00Z",
                "state": "open",
                "merged_at": None,
            }
        )
    elif case == "closed_unmerged":
        record["merged_at"] = None
    elif case == "wrong_repository":
        record["head_repo"] = "unknown/XCMAX"
    elif case == "missing_merge_sha":
        record["merge_commit_sha"] = None
    elif case == "empty_history":
        records = []

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "assert args[0] == 'api' and '--paginate' in args and '--jq' in args\n"
        "assert 'state=all&base=main' in args[2]\n"
        "assert 'automation/slo-metrics-' in args[-1] and '@json' in args[-1]\n"
        "if os.environ.get('FIXTURE_API_FAILURE') == '1': sys.exit(77)\n"
        "sys.stdout.write(Path(os.environ['FIXTURE_PR_HISTORY']).read_text())\n"
    )
    gh.chmod(0o755)
    history = tmp_path / "response.jsonl"
    history.write_text("".join(json.dumps(item) + "\n" for item in records))
    result = subprocess.run(
        ["bash", "-c", guard["run"]],
        cwd=checkout,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GH_TOKEN": "fixture-token",
            "GITHUB_REPOSITORY": "42433422/XCMAX",
            "GITHUB_REF_NAME": "feature" if case == "wrong_branch" else "main",
            "RUNNER_TEMP": str(tmp_path),
            "FIXTURE_PR_HISTORY": str(history),
            "FIXTURE_API_FAILURE": "1" if case == "api_failure" else "0",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (result.returncode == 0) is passed, result.stdout + result.stderr
    if passed:
        assert f"Verified metrics PR #123 merged at {merge_sha}" in result.stdout


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
PRODUCERS = [
    ("intent-benchmark.yml", 0),
    ("intent-benchmark.yml", 1),
    ("intent-benchmark.yml", 2),
    ("legacy-usage-weekly.yml", 0),
    ("slo-metrics-collect.yml", 0),
]


def _producer_steps(source):
    workflow = yaml.safe_load((WORKFLOWS / source).read_text())
    return [step for job in workflow["jobs"].values() for step in job.get("steps", [])]


def _publication_steps(source):
    return [step for step in _producer_steps(source) if "gh pr create" in step.get("run", "")]


def _execute_publication(tmp_path, source, index, *, fail_create=False, legacy_observed=True):
    """Run the real publication shell and Git; record the isolated GitHub boundary."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git_binary = shutil.which("git")
    assert git_binary is not None

    def git(*args):
        return subprocess.check_output(
            [
                git_binary,
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=fixture@example.invalid",
                *args,
            ],
            cwd=checkout,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=15,
        ).strip()

    for directory in ("scripts/dev", "docs", "metrics/slo-production", "test_reports"):
        (checkout / directory).mkdir(parents=True)
    # Collection and document generation have their own tests. This fixture
    # represents their output while executing every publication command unchanged.
    (checkout / "scripts/dev/gen_claimed_vs_actual.py").write_text(
        "from pathlib import Path\n"
        "Path('docs/CLAIMED_VS_ACTUAL.md').write_text('fixture metrics collected\\n')\n"
    )
    git("init", "-b", "main")
    git("add", "scripts/dev/gen_claimed_vs_actual.py")
    git("commit", "-m", "original main")
    main_sha = git("rev-parse", "HEAD")
    git("clone", "--bare", str(checkout), str(tmp_path / "origin.git"))
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    for name in (
        "intent_benchmark_latest.json",
        "task_benchmark_report.json",
        "benchmark_run_mode.json",
        "llm_preflight_evidence.json",
        "task_holdout_report.json",
        "task_holdout_run_mode.json",
    ):
        (checkout / "test_reports" / name).write_text('{"fixture": true}\n')
    for name in ("slo-production/sample.json", "dora-week.json", "deploy_events.jsonl"):
        (checkout / "metrics" / name).write_text('{"fixture": true}\n')
    (checkout / "metrics/legacy-usage-168h.json").write_text(
        json.dumps(
            {
                "source_status": "observed_events" if legacy_observed else "missing_source",
                "legacy_ratio": 0.25 if legacy_observed else None,
            }
        )
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    recorder = bin_dir / "recorder.py"
    recorder.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "tool, args = Path(sys.argv[0]).name, sys.argv[1:]\n"
        "entry = {'tool': tool, 'args': args}\n"
        "if tool == 'gh' and '--body-file' in args:\n"
        "    entry['body'] = Path(args[args.index('--body-file') + 1]).read_text()\n"
        "with open(os.environ['FIXTURE_CALLS'], 'a') as log:\n"
        "    log.write(json.dumps(entry) + '\\n')\n"
        "if tool == 'git': os.execv(os.environ['FIXTURE_GIT'], ['git', *args])\n"
        "assert args[:2] == ['pr', 'create'], 'unexpected GitHub write or command'\n"
        "if os.environ['FIXTURE_CREATE_FAILURE'] == '1': sys.exit(77)\n"
        "print('https://github.com/xcagi/XCMAX/pull/123')\n"
    )
    recorder.chmod(0o755)
    for name in ("git", "gh"):
        (bin_dir / name).symlink_to(recorder)
    calls_path = tmp_path / "calls.jsonl"
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        ["bash", "-c", _publication_steps(source)[index]["run"]],
        cwd=checkout,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GH_TOKEN": "fixture-token",
            "GITHUB_REPOSITORY": "xcagi/XCMAX",
            "GITHUB_REF_NAME": "main",
            "GITHUB_RUN_ID": "456",
            "GH_RUN_ID": "456",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(summary),
            "FIXTURE_CALLS": str(calls_path),
            "FIXTURE_GIT": git_binary,
            "FIXTURE_CREATE_FAILURE": "1" if fail_create else "0",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    calls = (
        [json.loads(line) for line in calls_path.read_text().splitlines()]
        if calls_path.exists()
        else []
    )
    return result, calls, summary.read_text() if summary.exists() else "", git, main_sha


@pytest.mark.parametrize("source,index", PRODUCERS)
@pytest.mark.parametrize("fail_create", [False, True])
def test_metrics_publication_only_creates_held_exact_head_candidates(
    tmp_path, source, index, fail_create
):
    result, calls, summary, git, main_sha = _execute_publication(
        tmp_path, source, index, fail_create=fail_create
    )
    assert result.returncode == (77 if fail_create else 0), result.stdout + result.stderr
    github = [call for call in calls if call["tool"] == "gh"]
    assert len(github) == 1
    args, body = github[0]["args"], github[0].get("body", "")
    assert args[:2] == ["pr", "create"]
    assert args[args.index("--repo") + 1] == "xcagi/XCMAX"
    assert args[args.index("--label") + 1] == "hold-merge"
    assert args[args.index("--base") + 1] == "main"
    branch = args[args.index("--head") + 1]
    candidate_sha = git("rev-parse", "HEAD")
    assert re.fullmatch(r"[0-9a-f]{40}", candidate_sha)
    assert candidate_sha != main_sha
    assert candidate_sha in body and "XCMAX_MAIN_MERGE_QUEUE" in body
    assert git("rev-parse", "main") == main_sha
    assert git("ls-remote", "origin", "refs/heads/main").split()[0] == main_sha
    assert git("ls-remote", "origin", f"refs/heads/{branch}").split()[0] == candidate_sha
    assert not any(
        "--delete" in call["args"] or "--delete-branch" in call["args"] for call in calls
    )
    if fail_create:
        assert "https://github.com/xcagi/XCMAX/pull/123" not in summary
        assert not summary.strip()
    else:
        assert "https://github.com/xcagi/XCMAX/pull/123" in summary
        assert candidate_sha in summary


def test_legacy_missing_usage_evidence_never_pushes_or_creates_pr(tmp_path):
    result, calls, summary, git, main_sha = _execute_publication(
        tmp_path, "legacy-usage-weekly.yml", 0, legacy_observed=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not calls and not summary
    assert git("rev-parse", "HEAD") == main_sha
    assert git("ls-remote", "--heads", "origin").split()[0] == main_sha


def test_metrics_workflows_preserve_evidence_gates_and_have_no_merge_side_door():
    assert sum(len(_publication_steps(source)) for source in {item[0] for item in PRODUCERS}) == 5
    for source in {item[0] for item in PRODUCERS}:
        for step in _producer_steps(source):
            shell = step.get("run", "")
            assert not re.search(r"\bgh\s+pr\s+(?:merge|close)\b|--delete-branch", shell)
            assert not re.search(r"\bgh\s+variable\s+(?:set|delete)\b", shell)
            assert not re.search(r"\bgit\s+(?:push\b[^\n]*--delete|branch\s+-[dD])", shell)
            assert not re.search(r"\bXCMAX_MAIN_MERGE_QUEUE=", shell)
    monitoring, acceptance, holdout = _publication_steps("intent-benchmark.yml")
    assert monitoring["if"] == "always()"
    assert acceptance["if"] == "steps.acceptance_evidence.outcome == 'success'"
    assert holdout["if"] == (
        "steps.creds.outputs.available == 'true' && steps.holdout_evidence.outcome == 'success'"
    )
    steps = _producer_steps("intent-benchmark.yml")
    acceptance_guard = next(step for step in steps if step.get("id") == "acceptance_evidence")
    holdout_guard = next(step for step in steps if step.get("id") == "holdout_evidence")
    assert (
        'verify_task_benchmark_evidence.py --set golden --minimum "$TASK_BENCHMARK_MIN_PASS"'
        in acceptance_guard["run"]
    )
    assert "verify_task_benchmark_evidence.py --set holdout" in holdout_guard["run"]
    assert steps.index(acceptance_guard) < steps.index(acceptance)
    assert steps.index(holdout_guard) < steps.index(holdout)
    assert not acceptance_guard.get("continue-on-error")
    assert not holdout_guard.get("continue-on-error")
