"""CR Git preservation contracts using real isolated repositories.

Only repository discovery and the GitHub CLI response are replaced. Git object,
index, ref, concurrency and push operations run against real temporary repos.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from modstore_server import cr_git_pipeline as pipeline


class TestCRGitPipeline(unittest.TestCase):
    branch = "employees/worker-a/cr-7"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cr_git_contract_")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / "repo"
        self.root.mkdir()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "CR fixture",
                    "GIT_AUTHOR_EMAIL": "cr@example.invalid",
                    "GIT_COMMITTER_NAME": "CR fixture",
                    "GIT_COMMITTER_EMAIL": "cr@example.invalid",
                    "MODSTORE_CR_GIT_BRANCH_ENABLED": "1",
                    "MODSTORE_CR_BRANCH_PREFIX": "employees",
                    "MODSTORE_CR_GIT_AUTO_PR": "1",
                    "MODSTORE_AUTO_PR_BASE_BRANCH": "main",
                    "MODSTORE_DEPLOY_PUSH_REMOTE": "origin",
                },
            )
        )
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
            os.environ.pop(key, None)
        self.git("init", "-b", "main")
        self.git("config", "commit.gpgsign", "false")
        for name in ("source.txt", "other.txt"):
            (self.root / name).write_text("baseline\n", encoding="utf-8")
        self.git("add", "--", "source.txt", "other.txt")
        self.git("commit", "-m", "fixture baseline")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        # Importing the production action registry would start unrelated DB
        # dependencies. This adapter supplies only the repo_root import used here.
        resolver = types.ModuleType("modstore_server.integrations.ops_action_handlers")
        resolver.repo_root = lambda: self.root
        self.enterContext(patch.dict(sys.modules, {resolver.__name__: resolver}))

    def git(self, *args, check=True):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=check,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def stage(self, content="approved\n"):
        return pipeline.stage_file_to_employee_branch(7, "worker-a", "source.txt", content)

    def workspace(self):
        return {
            "head": self.git("rev-parse", "HEAD").stdout,
            "branch": self.git("symbolic-ref", "HEAD").stdout,
            "index": (self.root / ".git/index").read_bytes(),
            "files": {
                name: (self.root / name).read_bytes()
                for name in ("source.txt", "other.txt", "untracked.txt")
                if (self.root / name).exists()
            },
        }

    def test_first_stage_preserves_head_worktree_and_default_index(self):
        (self.root / "source.txt").write_text("unapproved local work\n")
        (self.root / "other.txt").write_text("other staged change\n")
        self.git("add", "--", "other.txt")
        (self.root / "other.txt").write_text("later unstaged work\n")
        (self.root / "untracked.txt").write_text("untracked work\n")
        before = self.workspace()

        result = self.stage()

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["branch"], self.branch)
        self.assertEqual(result["base_commit"], self.base)
        self.assertEqual(self.git("show", f"{self.branch}:source.txt").stdout, "approved\n")
        self.assertEqual(self.git("show", f"{self.branch}:other.txt").stdout, "baseline\n")
        self.assertEqual(self.workspace(), before)

    def test_same_request_reuses_original_commit_despite_later_git_timestamp(self):
        first = self.stage()
        self.assertTrue(first["ok"], first)
        with patch.dict(
            os.environ,
            {
                "GIT_AUTHOR_DATE": "2040-01-01T00:00:00+0000",
                "GIT_COMMITTER_DATE": "2040-01-01T00:00:00+0000",
            },
        ):
            repeated = self.stage()
        self.assertTrue(repeated["ok"], repeated)
        self.assertEqual(repeated["staged_commit"], first["staged_commit"])
        self.assertEqual(self.git("rev-parse", self.branch).stdout.strip(), first["staged_commit"])

    def test_same_request_with_different_content_cannot_replace_existing_ref(self):
        first = self.stage()
        self.assertTrue(first["ok"], first)
        result = self.stage("different request content\n")
        self.assertFalse(result["ok"], result)
        self.assertEqual(self.git("rev-parse", self.branch).stdout.strip(), first["staged_commit"])

    def test_retry_preserves_subsequent_effective_work_on_employee_branch(self):
        self.assertTrue(self.stage()["ok"])
        self.git("switch", self.branch)
        (self.root / "independent.txt").write_text("another effective contribution\n")
        self.git("add", "--", "independent.txt")
        self.git("commit", "-m", "preserve other worker contribution")
        contribution = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("switch", "main")
        before = self.workspace()

        result = self.stage()

        self.assertFalse(result["ok"], result)
        self.assertEqual(self.git("rev-parse", self.branch).stdout.strip(), contribution)
        self.assertEqual(
            self.git("show", f"{self.branch}:independent.txt").stdout,
            "another effective contribution\n",
        )
        self.assertEqual(self.workspace(), before)

    def test_same_tree_on_new_main_requires_reanalysis_not_ref_replacement(self):
        first = self.stage()
        self.assertTrue(first["ok"], first)
        self.git("commit", "--allow-empty", "-m", "new main baseline")
        before = self.workspace()
        result = self.stage()
        self.assertFalse(result["ok"], result)
        self.assertEqual(self.git("rev-parse", self.branch).stdout.strip(), first["staged_commit"])
        self.assertEqual(self.workspace(), before)

    def test_matching_tree_without_original_request_identity_is_not_idempotent(self):
        first = self.stage()
        self.assertTrue(first["ok"], first)
        tree = self.git("rev-parse", f"{self.branch}^{{tree}}").stdout.strip()
        foreign = self.git(
            "commit-tree", tree, "-p", self.base, "-m", "unrelated request"
        ).stdout.strip()
        self.git("update-ref", f"refs/heads/{self.branch}", foreign, first["staged_commit"])
        result = self.stage()
        self.assertFalse(result["ok"], result)
        self.assertEqual(self.git("rev-parse", self.branch).stdout.strip(), foreign)

    def test_concurrent_different_requests_have_one_winner_without_overwrite(self):
        barrier = threading.Barrier(2)
        before = self.workspace()

        def submit(content):
            barrier.wait(timeout=10)
            return content, self.stage(content)

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(submit, ("candidate A\n", "candidate B\n")))
        accepted = [(content, result) for content, result in results if result["ok"]]
        self.assertEqual(len(accepted), 1, results)
        content, winner = accepted[0]
        self.assertEqual(self.git("rev-parse", self.branch).stdout.strip(), winner["staged_commit"])
        self.assertEqual(self.git("show", f"{self.branch}:source.txt").stdout, content)
        self.assertEqual(self.workspace(), before)

    def test_git_replacement_cannot_forge_original_request_identity(self):
        first = self.stage()
        self.assertTrue(first["ok"], first)
        tree = self.git("rev-parse", f"{self.branch}^{{tree}}").stdout.strip()
        foreign = self.git(
            "commit-tree", tree, "-p", self.base, "-m", "different request"
        ).stdout.strip()
        self.git("update-ref", f"refs/heads/{self.branch}", foreign, first["staged_commit"])
        self.git("replace", foreign, first["staged_commit"])
        result = self.stage()
        self.assertFalse(result["ok"], result)
        self.assertEqual(self.git("rev-parse", self.branch).stdout.strip(), foreign)

    def test_symbolic_ref_never_grants_permission_to_replace_its_target(self):
        ref = f"refs/heads/{self.branch}"
        for target in ("refs/heads/main", "refs/heads/nonexistent"):
            with self.subTest(target=target):
                self.git("symbolic-ref", ref, target)
                before = self.workspace()
                result = self.stage()
                self.assertFalse(result["ok"], result)
                self.assertEqual(self.git("symbolic-ref", ref).stdout.strip(), target)
                self.assertEqual(self.workspace(), before)

    def test_unreadable_ref_identity_is_preserved_and_blocks_staging(self):
        ref_file = self.root / ".git/refs/heads" / self.branch
        ref_file.parent.mkdir(parents=True, exist_ok=True)
        ref_file.write_bytes(b"invalid-existing-ref\n")
        before = self.workspace()
        result = self.stage()
        self.assertFalse(result["ok"], result)
        self.assertEqual(ref_file.read_bytes(), b"invalid-existing-ref\n")
        self.assertEqual(self.workspace(), before)

    def test_other_process_ref_lock_is_not_removed_or_reported_as_success(self):
        lock = self.root / ".git/refs/heads" / f"{self.branch}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_bytes(b"another writer owns this lock\n")
        result = self.stage()
        self.assertFalse(result["ok"], result)
        self.assertEqual(lock.read_bytes(), b"another writer owns this lock\n")
        self.assertNotEqual(
            self.git("rev-parse", "--verify", self.branch, check=False).returncode, 0
        )

    def test_tag_object_in_corrupt_branch_is_not_reported_as_staged_commit(self):
        first = self.stage()
        self.assertTrue(first["ok"], first)
        self.git("tag", "-a", "corrupt-branch", "-m", "tag", first["staged_commit"])
        tag = self.git("rev-parse", "refs/tags/corrupt-branch").stdout.strip()
        ref_file = self.root / ".git/refs/heads" / self.branch
        ref_file.write_text(tag + "\n")
        result = self.stage()
        self.assertFalse(result["ok"], result)
        self.assertEqual(ref_file.read_text(), tag + "\n")

    def test_legacy_environment_cannot_commit_the_shared_head(self):
        (self.root / "source.txt").write_text("changed after approval\n")
        (self.root / "other.txt").write_text("another worker staged this\n")
        self.git("add", "--", "other.txt")
        for setting in (None, "1", "true", "yes", "on", "0"):
            with self.subTest(setting=setting), patch.dict(os.environ):
                if setting is None:
                    os.environ.pop("MODSTORE_CR_GIT_APPLY_COMMIT", None)
                else:
                    os.environ["MODSTORE_CR_GIT_APPLY_COMMIT"] = setting
                before = self.workspace()
                result = pipeline.commit_cr_apply(7, "worker-a", "source.txt")
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["reason"], "unified_integration_required")
                self.assertEqual(self.workspace(), before)

    def open_candidate(self, gh_exit):
        staged = self.stage()
        self.assertTrue(staged["ok"], staged)
        remote = self.directory / "remote.git"
        self.git("init", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        gh_calls = []
        real_run = subprocess.run

        def github_only(command, *args, **kwargs):
            if command[0] == "gh":
                gh_calls.append(command)
                self.assertEqual(command[:3], ["gh", "pr", "create"])
                return subprocess.CompletedProcess(
                    command,
                    gh_exit,
                    "https://github.com/xcagi/XCMAX/pull/999999\n" if gh_exit == 0 else "",
                    "" if gh_exit == 0 else "GitHub unavailable",
                )
            return real_run(command, *args, **kwargs)

        before = self.workspace()
        with patch.object(subprocess, "run", side_effect=github_only):
            result = pipeline.maybe_open_pr_for_cr(7, self.branch, "fixture", risk_level="low")
        self.assertEqual(self.workspace(), before)
        remote_head = self.git("--git-dir", str(remote), "rev-parse", self.branch).stdout.strip()
        self.assertEqual(remote_head, staged["staged_commit"])
        self.assertEqual(len(gh_calls), 1)
        return result, gh_calls[0]

    def test_low_risk_pr_is_held_candidate_and_not_an_auto_merge_receipt(self):
        result, command = self.open_candidate(gh_exit=0)
        self.assertTrue(result["ok"], result)
        self.assertIs(result["auto_merge"], False)
        labels = {
            label
            for i, arg in enumerate(command[:-1])
            if arg == "--label"
            for label in command[i + 1].split(",")
        }
        self.assertIn("hold-merge", labels)
        self.assertNotIn("auto-merge", labels)
        self.assertIsNot(result.get("merged"), True)
        self.assertIsNot(result.get("queued"), True)

    def test_failed_pr_creation_preserves_pushed_candidate_without_success_claim(self):
        result, _ = self.open_candidate(gh_exit=1)
        self.assertFalse(result["ok"], result)
        self.assertIsNot(result.get("auto_merge"), True)
        self.assertIsNot(result.get("merged"), True)


if __name__ == "__main__":
    unittest.main()
