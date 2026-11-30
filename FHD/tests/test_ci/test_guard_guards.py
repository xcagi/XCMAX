"""Real Git and Python checks; only the remote GitHub/Git transports are replaced."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "trusted_coverage_meta_guard", ROOT / "scripts/ci/guard_guards.py"
)
assert SPEC and SPEC.loader
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)
FLOORS = {
    "backend_lines_floor": 78,
    "backend_branch_floor": 69,
    "behavior_floors": {"lines": 78, "branches": 69},
    "frontend_floors": {"lines": 92, "branches": 81, "functions": 90, "statements": 92},
}


class TrustedCoverageWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="trusted-coverage-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.real_git = guard.git
        self.g("init", "-q")
        self.g("config", "user.name", "Fixture")
        self.g("config", "user.email", "fixture@example.invalid")
        self.g("config", "core.hooksPath", "/dev/null")
        for name in guard.POLICY_FILES:
            self.write(name, (ROOT / name).read_text(encoding="utf-8"))
        self.write("FHD/pyproject.toml", "[tool.coverage.report]\nfail_under = 78\n")
        self.write("FHD/metrics/coverage_ratchet_baseline.json", json.dumps(FLOORS))
        self.main_sha = self.commit("trusted policy")
        # A candidate deliberately contains executable traps. They must remain data.
        trap = (
            "from pathlib import Path\nPath('candidate-executed').touch()\nraise SystemExit(99)\n"
        )
        self.write(guard.GUARD, trap)
        self.write("scripts/ci/guard_guards.py", trap)
        self.head_sha = self.commit("untrusted candidate")
        self.g("checkout", "-q", "--detach", self.main_sha)
        self.base_ref, self.base_sha = "main", self.main_sha
        self.head_repo = {"id": guard.REPOSITORY_ID, "full_name": guard.REPOSITORY}
        self.epoch = 0
        self.calls, self.fetches = [], []
        self.fetch_head_override = None

    def g(self, *args):
        return self.real_git(self.root, *args)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.g("add", ".")  # Only this test's newly created, isolated repository.
        self.g("commit", "-q", "-m", message)
        return self.g("rev-parse", "HEAD")

    def pr(self):
        return {
            "number": 7,
            "state": "open",
            "head": {"sha": self.head_sha, "ref": "candidate", "repo": self.head_repo},
            "base": {
                "sha": self.main_sha,
                "ref": self.base_ref,
                "repo": {"id": guard.REPOSITORY_ID, "full_name": guard.REPOSITORY},
            },
        }

    def event(self):
        return copy.deepcopy(
            {
                "number": 7,
                "action": "synchronize",
                "pull_request": self.pr(),
                "repository": {
                    "id": guard.REPOSITORY_ID,
                    "full_name": guard.REPOSITORY,
                },
            }
        )

    def read(self, path):
        self.calls.append(path)
        if path == "":
            self.epoch += 1
            return {
                "id": guard.REPOSITORY_ID,
                "full_name": guard.REPOSITORY,
                "default_branch": "main",
            }
        if path == "branches/main":
            return {"commit": {"sha": self.main_sha}}
        if path == "pulls/7":
            return copy.deepcopy(self.pr())
        if path == "branches/integration%2Fparent":
            return {"commit": {"sha": self.base_sha}}
        self.fail(f"unexpected API read: {path}")

    def transport(self, root, *args):
        if args[0] == "fetch":
            self.assertEqual(root, self.root)
            self.assertEqual(
                args[:-1],
                (
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--depth=1",
                    "--filter=blob:none",
                    guard.ORIGIN,
                ),
            )
            ref = args[-1]
            self.fetches.append(ref)
            target = self.head_sha if ref == "refs/pull/7/head" else ref
            if ref == "refs/pull/7/head" and self.fetch_head_override:
                target = self.fetch_head_override
            self.write(".git/FETCH_HEAD", target + "\t\tremote transport fixture\n")
            return ""
        return self.real_git(root, *args)

    def verify(self, *, event=None, read=None):
        with patch.object(guard, "git", self.transport):
            return guard.verify(self.root, event or self.event(), self.main_sha, read or self.read)

    def test_original_policy_runs_and_candidate_code_remains_data(self):
        receipt = self.verify()
        self.assertEqual(receipt["result"], "PASS")
        self.assertEqual(receipt["policy_sha"], self.main_sha)
        self.assertEqual(receipt["head_sha"], self.head_sha)
        self.assertEqual(receipt["base_sha"], self.main_sha)
        self.assertEqual(
            receipt["guard_blob"], self.g("rev-parse", f"{self.main_sha}:{guard.GUARD}")
        )
        self.assertEqual(
            receipt["adapter_blob"],
            self.g("rev-parse", f"{self.main_sha}:scripts/ci/guard_guards.py"),
        )
        self.assertFalse((self.root / "candidate-executed").exists())
        self.assertEqual(self.g("rev-parse", "HEAD"), self.main_sha)
        self.assertEqual(self.epoch, 2)

    def test_fork_head_uses_only_base_repository_pull_ref(self):
        self.head_repo = {"id": 7654, "full_name": "external/contribution"}
        self.assertEqual(self.verify()["head_sha"], self.head_sha)
        self.assertIn("refs/pull/7/head", self.fetches)
        self.assertNotIn("candidate", self.fetches)
        self.assertFalse((self.root / "candidate-executed").exists())

    def test_candidate_cannot_use_replaced_guard_to_reduce_threshold(self):
        self.g("checkout", "-q", "--detach", self.head_sha)
        self.write("FHD/pyproject.toml", "[tool.coverage.report]\nfail_under = 1\n")
        self.head_sha = self.commit("reduce floor and supply a fake guard")
        self.g("checkout", "-q", "--detach", self.main_sha)
        with self.assertRaisesRegex(ValueError, "failed"):
            self.verify()
        self.assertFalse((self.root / "candidate-executed").exists())

    def test_unreadable_remote_fails_without_fetch_or_execution(self):
        def forbidden(path):
            raise ValueError("GitHub 403: resource not accessible")

        with self.assertRaisesRegex(ValueError, "403"):
            self.verify(read=forbidden)
        self.assertEqual(self.fetches, [])

    def test_event_head_and_repository_must_match_live_identity(self):
        mutations = [
            lambda event: event["repository"].update(id=3),
            lambda event: event["pull_request"]["head"].update(sha="1" * 40),
            lambda event: event["pull_request"]["base"]["repo"].update(id=4),
            lambda event: event.update(number=True),
            lambda event: event["pull_request"]["head"].update(repo=None),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                event = self.event()
                mutate(event)
                with self.assertRaises((ValueError, KeyError, TypeError)):
                    self.verify(event=event)
        self.assertEqual(self.fetches, [])

    def test_fetch_detects_pull_ref_race(self):
        self.fetch_head_override = self.main_sha
        with self.assertRaisesRegex(ValueError, "fetched PR or base object changed"):
            self.verify()

    def test_second_read_rejects_main_head_base_and_closed_pr_changes(self):
        self.base_ref = "integration/parent"
        for field in ("main", "head", "base", "closed", "repository", "base_ref"):
            with self.subTest(field=field):
                self.epoch = 0

                def changed(path):
                    value = self.read(path)
                    if self.epoch == 2:
                        if (field, path) in {
                            ("main", "branches/main"),
                            ("base", "branches/integration%2Fparent"),
                        }:
                            value["commit"]["sha"] = "f" * 40
                        elif path == "pulls/7":
                            if field == "head":
                                value["head"]["sha"] = "e" * 40
                            elif field == "closed":
                                value["state"] = "closed"
                            elif field == "base_ref":
                                value["base"]["ref"] = "main"
                        elif field == "repository" and path == "":
                            value["id"] = 2
                    return value

                with self.assertRaises(ValueError):
                    self.verify(read=changed)

    def test_actual_stack_base_is_checked_in_addition_to_main(self):
        self.write("FHD/pyproject.toml", "[tool.coverage.report]\nfail_under = 79\n")
        data = copy.deepcopy(FLOORS)
        data["backend_lines_floor"] = 79
        self.write("FHD/metrics/coverage_ratchet_baseline.json", json.dumps(data))
        self.base_sha = self.commit("parent has a stronger floor")
        self.g("checkout", "-q", "--detach", self.main_sha)
        self.base_ref = "integration/parent"
        with self.assertRaisesRegex(ValueError, "failed"):
            self.verify()
        self.assertIn("branches/integration%2Fparent", self.calls)
        self.assertIn(self.base_sha, self.fetches)

    def test_dirty_or_redirected_policy_bytes_are_refused(self):
        self.write(guard.GUARD, "raise SystemExit(0)\n")
        with self.assertRaisesRegex(ValueError, "policy bytes changed"):
            self.verify()
        self.g("checkout", "--", guard.GUARD)
        directory = self.root / "FHD/scripts/dev"
        directory.rename(self.root / "other-dev")
        directory.symlink_to(self.root / "other-dev", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "redirected"):
            self.verify()

    def test_unreleased_adapter_has_no_candidate_fallback(self):
        self.g("rm", "-q", "scripts/ci/guard_guards.py")
        self.main_sha = self.commit("policy has no adapter")
        self.base_sha = self.main_sha
        with self.assertRaisesRegex(ValueError, "absent"):
            self.verify()

    def test_stale_policy_sha_fails_before_candidate_fetch(self):
        def advanced(path):
            value = self.read(path)
            if path == "branches/main":
                value["commit"]["sha"] = "d" * 40
            return value

        with self.assertRaisesRegex(ValueError, "stale"):
            self.verify(read=advanced)
        self.assertEqual(self.fetches, [])

    def test_non_target_event_cannot_emit_success(self):
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}):
            self.assertEqual(guard.main(), 1)


if __name__ == "__main__":
    unittest.main()
