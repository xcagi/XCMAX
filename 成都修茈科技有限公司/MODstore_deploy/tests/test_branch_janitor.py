"""Real Git regressions: discovery cannot destroy unverified engineering work."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from modstore_server import branch_janitor as janitor


class BranchJanitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="branch-janitor-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = {
            **os.environ,
            "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
        }
        self.git("init", "--initial-branch=main")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        )
        self.base = self.git("rev-parse", "HEAD")
        environment = patch.dict(
            os.environ,
            {"MODSTORE_BRANCH_CLEANUP_ENABLED": "1", "MODSTORE_BRANCH_CLEANUP_KEEP_DAYS": "7"},
        )
        environment.start()
        self.addCleanup(environment.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()

    def test_old_unmerged_work_is_retained_even_when_apply_was_requested(self):
        self.git("switch", "-c", "cr/unmerged")
        (self.root / "only-on-branch.txt").write_text("effective work\n", encoding="utf-8")
        self.git("add", "only-on-branch.txt")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "unique work",
        )
        head = self.git("rev-parse", "HEAD")
        self.git("switch", "main")
        with patch.object(janitor, "_git", wraps=janitor._git) as commands:
            result = janitor.prune_stale_branches(str(self.root), base="main", dry_run=False)
        self.assertEqual(self.git("rev-parse", "refs/heads/cr/unmerged"), head)
        self.assertEqual(result["deleted_local"], [])
        self.assertEqual(result["deleted_remote"], [])
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["candidates"][0]["head_sha"], head)
        self.assertFalse(result["candidates"][0]["merged_in_local_base"])
        self.assertTrue(result["read_only"])
        self.assertTrue(all("push" not in call.args[1] for call in commands.call_args_list))

    def test_local_ancestry_is_not_main_verification(self):
        self.git("branch", "cr/locally-merged")
        result = janitor.prune_stale_branches(str(self.root), base="main")
        self.assertEqual(self.git("rev-parse", "refs/heads/cr/locally-merged"), self.base)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertTrue(result["candidates"][0]["merged_in_local_base"])
        self.assertEqual(result["remote_state"], "UNKNOWN")
        self.assertEqual(result["base_sha"], self.base)

    def test_dry_run_does_not_report_candidates_as_deleted(self):
        self.git("branch", "auto/daily-old")
        result = janitor.prune_stale_branches(str(self.root), base="main", dry_run=True)
        self.assertEqual(result["deleted_local"], [])
        self.assertEqual(result["deleted_remote"], [])
        self.assertEqual(result["kept"], ["auto/daily-old"])
        self.assertEqual(len(result["candidates"]), 1)

    def test_current_and_noncandidate_branches_are_preserved(self):
        self.git("branch", "feature/foreign-work")
        self.git("switch", "-c", "cr/current")
        before = self.git("show-ref", "--heads")
        result = janitor.prune_stale_branches(str(self.root), base="main")
        self.assertEqual(self.git("show-ref", "--heads"), before)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["status"], "DISCOVERED")

    def test_unavailable_base_is_explicitly_blocked(self):
        self.git("branch", "cr/old")
        result = janitor.prune_stale_branches(str(self.root), base="missing")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "git_observation_failed")
        self.assertEqual(self.git("rev-parse", "refs/heads/cr/old"), self.base)

    def test_disabled_discovery_does_not_invoke_git(self):
        with patch.dict(os.environ, {"MODSTORE_BRANCH_CLEANUP_ENABLED": "0"}):
            with patch.object(janitor, "_git") as commands:
                result = janitor.prune_stale_branches(str(self.root))
        self.assertTrue(result["skipped"])
        commands.assert_not_called()

    def test_same_named_remote_with_new_work_is_never_deleted(self):
        remote = self.root / "remote.git"
        self.git("init", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("switch", "-c", "cr/reused")
        (self.root / "remote-only.txt").write_text("new effective work\n", encoding="utf-8")
        self.git("add", "remote-only.txt")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "remote work",
        )
        remote_sha = self.git("rev-parse", "HEAD")
        self.git("push", "origin", "cr/reused")
        self.git("switch", "main")
        self.git("branch", "-f", "cr/reused", self.base)
        result = janitor.prune_stale_branches(str(self.root), base="main", push_remote="origin")
        self.assertEqual(self.git("rev-parse", "refs/heads/cr/reused"), self.base)
        self.assertEqual(
            self.git("ls-remote", "origin", "refs/heads/cr/reused").split()[0], remote_sha
        )
        self.assertEqual(result["deleted_remote"], [])
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["remote_state"], "UNKNOWN")

    def test_failed_listing_is_not_successful_empty_inventory(self):
        real_git = janitor._git

        def fail_listing(root, args, **kwargs):
            if args[0] == "for-each-ref":
                return subprocess.CompletedProcess(args, 128, "", "read failed")
            return real_git(root, args, **kwargs)

        with patch.object(janitor, "_git", side_effect=fail_listing):
            result = janitor.prune_stale_branches(str(self.root), base="main")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "git_observation_failed")

    def test_git_timeout_is_an_explicit_blocker(self):
        with patch.object(janitor, "_git", side_effect=subprocess.TimeoutExpired("git", 30)):
            result = janitor.prune_stale_branches(str(self.root), base="main")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["error_type"], "TimeoutExpired")


if __name__ == "__main__":
    unittest.main()
