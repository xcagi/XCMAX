#!/usr/bin/env python3
"""change_classifier.py 的单元测试（SSOT：scripts/dev/change_classifier.py）。

约定：分类器是唯一 changed-path 判断入口，所以它的三种 PR 形态必须可回归：
docs-only / frontend-only / backend-only，外加跨平台互斥（Windows 不算 macOS、
macOS 不算 Windows）与 fail-open 口径。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.dev.change_classifier import (
    CATEGORY_MODE,
    RELEVANT,
    _changed_files,
    catalog_bootstrap,
    decide,
)
from scripts.dev.change_classifier import main as classifier_main

DOCS_ONLY = ["docs/CI_SSOT.md", "FHD/docs/WINDOWS_RELEASE_SSOT.md"]
FRONTEND_ONLY = [
    "FHD/frontend/src/views/ApprovalHubView.vue",
    "FHD/frontend/package-lock.json",
]
BACKEND_ONLY = [
    "FHD/app/application/rbac_app_service.py",
    "FHD/app/fastapi_routes/desktop_runtime.py",
]
WINDOWS_ONLY = [
    "FHD/scripts/package/acceptance-windows.ps1",
    "FHD/desktop/build/windows-sign.cjs",
]
MACOS_ONLY = [
    "FHD/desktop/autonomy/controller.ts",
    "FHD/scripts/package/build-installer.sh",
]
MOBILE_ONLY = ["FHD/mobile-flutter-poc/lib/main.dart"]
ELT_OUTPUT_SECURITY = ["FHD/app/application/shipment_excel_elt_security.py"]
METRIC_SNAPSHOTS = [
    "FHD/metrics/dora-20261029.json",
    "FHD/metrics/slo-production/20261029T150013Z-40896990546-1.json",
]


class CatalogBootstrapTests(unittest.TestCase):
    """The initial catalog is independently reviewable, never its own authority."""

    def setUp(self) -> None:
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.root = Path(self.workspace.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Catalog contract")
        self.git("config", "user.email", "catalog@example.invalid")
        self.catalog_path = "FHD/config/ci_test_scopes.json"
        self.catalog = {
            "schema": 1,
            "groups": [
                {
                    "name": "example",
                    "reason": "original example contracts",
                    "paths": ["FHD/app/example.py"],
                    "backend": ["FHD/tests/test_example.py"],
                }
            ],
        }
        for path, content in {
            "FHD/app/example.py": "value = 1\n",
            "FHD/tests/test_example.py": "def test_example(): assert True\n",
            "FHD/config/business_contract_floor.json": json.dumps(
                {
                    "required_tests": {
                        "example": "tests/test_example.py::test_example"
                    },
                }
            ),
            "scripts/dev/change_classifier.py": "# old classifier\n",
            "docs/CI_SSOT.md": "# existing CI policy\n",
        }.items():
            self.write(path, content)
        self.git("add", ".")
        self.git("commit", "-qm", "base without catalog")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "bootstrap")
        self.write(self.catalog_path, json.dumps(self.catalog) + "\n")
        root_patch = patch("scripts.dev.change_classifier.REPO_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def git(self, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(self.root), *args], text=True, stderr=subprocess.PIPE
        ).strip()

    def write(self, path: str, content: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    def merge(self) -> str:
        self.git("add", ".")
        self.git("commit", "-qm", "candidate")
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "candidate merge", "bootstrap")
        return head

    def test_initial_configuration_reports_no_product_validation(self) -> None:
        head = self.merge()
        receipt = catalog_bootstrap([self.catalog_path], head)
        self.assertEqual(receipt["base_sha"], self.base)
        self.assertEqual(receipt["head_sha"], head)
        self.assertEqual(receipt["mapped_base_test_files"], 1)
        self.assertEqual(receipt["business_floor_files"], 1)
        self.assertFalse(receipt["catalog_active"])
        self.assertFalse(receipt["product_changes"])

    def test_product_change_hidden_by_input_list_still_blocks_bootstrap(self) -> None:
        self.write("FHD/app/example.py", "value = 2\n")
        head = self.merge()
        with self.assertRaisesRegex(ValueError, "isolated"):
            catalog_bootstrap([self.catalog_path], head)

    def test_catalog_and_workflow_cannot_authorize_a_product_change(self) -> None:
        self.catalog["groups"][0]["paths"] = ["*"]
        self.write(self.catalog_path, json.dumps(self.catalog))
        self.write("FHD/.github/workflows/ci-cd.yml", "env: {BOOTSTRAP_ALLOW: '*'}\n")
        self.write("FHD/tests/test_example.py", "def test_example(): pass\n")
        head = self.merge()
        with self.assertRaisesRegex(ValueError, "isolated"):
            catalog_bootstrap([self.catalog_path], head)

    def test_dependency_or_coverage_floor_cannot_enter_bootstrap(self) -> None:
        self.write("FHD/requirements-server-api.txt", "unrelated==1\n")
        self.write("FHD/metrics/coverage_ratchet_baseline.json", "{}\n")
        head = self.merge()
        with self.assertRaisesRegex(ValueError, "isolated"):
            catalog_bootstrap([self.catalog_path], head)

    def test_catalog_cannot_extend_the_isolated_path_allowlist(self) -> None:
        self.catalog["allowed_paths"] = ["*"]
        self.write(self.catalog_path, json.dumps(self.catalog))
        head = self.merge()
        with self.assertRaisesRegex(ValueError, "schema"):
            catalog_bootstrap([self.catalog_path], head)

    def test_later_catalog_update_does_not_reopen_bootstrap(self) -> None:
        self.merge()
        self.git("checkout", "-q", "bootstrap")
        self.git("merge", "--ff-only", "main")
        self.catalog["groups"][0]["reason"] = "updated reason"
        self.write(self.catalog_path, json.dumps(self.catalog))
        head = self.merge()
        self.assertIsNone(catalog_bootstrap([self.catalog_path], head))
        self.assertTrue(decide("backend", [self.catalog_path]))

    def test_wrong_head_and_non_merge_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "two-parent"):
            catalog_bootstrap([self.catalog_path], self.base)
        self.merge()
        with self.assertRaisesRegex(ValueError, "two-parent"):
            catalog_bootstrap([self.catalog_path], self.base)

    def test_deleting_an_allowed_governance_file_is_rejected(self) -> None:
        (self.root / "docs/CI_SSOT.md").unlink()
        head = self.merge()
        with self.assertRaisesRegex(ValueError, "delete, redirect"):
            catalog_bootstrap([self.catalog_path], head)

    def test_redirecting_catalog_to_other_bytes_is_rejected(self) -> None:
        target = self.root / self.catalog_path
        target.unlink()
        target.symlink_to("../business_contract_floor.json")
        head = self.merge()
        with self.assertRaisesRegex(ValueError, "delete, redirect"):
            catalog_bootstrap([self.catalog_path], head)

    def test_invalid_patterns_are_rejected_before_classification(self) -> None:
        for pattern in ("../outside.py", "/tmp/test.py", "FHD/app/example.py"):
            with self.subTest(pattern=pattern):
                catalog = copy.deepcopy(self.catalog)
                catalog["groups"][0]["backend"] = [pattern]
                self.write(self.catalog_path, json.dumps(catalog))
                # Commit separately so validation reads exactly the merge tree.
                head = self.merge()
                with self.assertRaisesRegex(ValueError, "unsafe"):
                    catalog_bootstrap([self.catalog_path], head)
                self.git("checkout", "-q", "bootstrap")
                self.git("reset", "--hard", self.base)
                self.git("branch", "-f", "main", self.base)

    def test_missing_original_business_test_is_rejected(self) -> None:
        (self.root / "FHD/tests/test_example.py").unlink()
        head = self.merge()
        with self.assertRaisesRegex(ValueError, "isolated"):
            catalog_bootstrap([self.catalog_path], head)

    def test_cli_runs_configuration_only_and_preserves_security_selection(self) -> None:
        self.write(
            "scripts/dev/change_classifier.py", "# reviewed configuration validator\n"
        )
        head = self.merge()
        report = self.root / "report.json"
        with patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.root / "outputs")}):
            self.assertEqual(
                classifier_main(
                    [
                        "--all",
                        "--base",
                        self.base,
                        "--head",
                        head,
                        "--source-sha",
                        self.git("rev-parse", "HEAD"),
                        "--report",
                        str(report),
                    ]
                ),
                0,
            )
        data = json.loads(report.read_text())
        self.assertFalse(data["decisions"]["backend"])
        self.assertFalse(data["decisions"]["frontend"])
        self.assertTrue(data["decisions"]["codeql_python"])
        self.assertEqual(data["reason"], "catalog_bootstrap_no_product_change")
        self.assertFalse(data["catalog_bootstrap"]["catalog_active"])

    def test_malformed_catalog_cannot_write_success_report(self) -> None:
        self.write(self.catalog_path, "{}\n")
        head = self.merge()
        report = self.root / "report.json"
        with self.assertRaisesRegex(ValueError, "schema"):
            classifier_main(
                ["--all", "--base", self.base, "--head", head, "--report", str(report)]
            )
        self.assertFalse(report.exists())

    def test_trusted_security_controller_does_not_use_candidate_bootstrap(self) -> None:
        self.git("add", ".")
        self.git("commit", "-qm", "candidate catalog")
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        # CodeQL intentionally runs the original classifier from its base checkout.
        self.assertEqual(
            classifier_main(
                [
                    "--category",
                    "codeql_python",
                    "--base",
                    self.base,
                    "--head",
                    head,
                ]
            ),
            0,
        )


class SkipIfAllIrrelevantTests(unittest.TestCase):
    """backend / frontend / release：只在「全都不相关」时才跳过。"""

    def test_docs_only_is_skipped_everywhere(self) -> None:
        for category in ("backend", "frontend", "release"):
            with self.subTest(category=category):
                self.assertFalse(decide(category, DOCS_ONLY))

    def test_frontend_only_skips_backend_and_release(self) -> None:
        self.assertFalse(decide("backend", FRONTEND_ONLY))
        self.assertFalse(decide("release", FRONTEND_ONLY))
        self.assertTrue(decide("frontend", FRONTEND_ONLY))

    def test_backend_only_skips_frontend(self) -> None:
        self.assertFalse(decide("frontend", BACKEND_ONLY))
        self.assertTrue(decide("backend", BACKEND_ONLY))
        self.assertTrue(decide("release", BACKEND_ONLY))

    def test_alembic_only_counts_as_backend(self) -> None:
        self.assertTrue(decide("backend", ["FHD/alembic/versions/abc123_add_col.py"]))

    def test_docs_plus_frontend_only_skips_backend(self) -> None:
        mixed = DOCS_ONLY + FRONTEND_ONLY
        self.assertFalse(decide("backend", mixed))
        self.assertFalse(decide("release", mixed))
        self.assertTrue(decide("frontend", mixed))

    def test_unknown_path_is_fail_open(self) -> None:
        self.assertTrue(decide("backend", ["some/new/area/file.bin"]))
        self.assertTrue(decide("frontend", ["some/new/area/file.bin"]))


class MetricSnapshotFastPathTests(unittest.TestCase):
    """快照精确放行；配置、代码及形似路径不得绕过完整 CI。"""

    def test_pr_2775_snapshot_plus_docs_skips_heavy_runtime_suites(self) -> None:
        changed = DOCS_ONLY + METRIC_SNAPSHOTS
        for category in ("backend", "frontend", "release"):
            with self.subTest(category=category):
                self.assertFalse(decide(category, changed))
        self.assertTrue(decide("docs", changed))

    def test_snapshot_files_without_docs_skip_runtime_suites(self) -> None:
        for path in METRIC_SNAPSHOTS:
            for category in ("backend", "frontend", "release"):
                with self.subTest(path=path, category=category):
                    self.assertFalse(decide(category, [path]))

    def test_operational_inputs_and_near_misses_remain_fail_open(self) -> None:
        unsafe = [
            "FHD/metrics/backend_test_timings.json",
            "FHD/metrics/intent_benchmark_latest.json",
            "FHD/metrics/slo-production/config.json",
            "FHD/metrics/dora-20261029.json.bak",
            "FHD/metrics/dora-2026102x.json",
            "FHD/metrics/dora-20261029.json/extra",
            "FHD/metrics/slo-production/20261029T150013Z-40896990546.json",
            "FHD/metrics/slo-production/20261029T150013Z-run-1.json",
            "FHD/scripts/ci/backend_shards.py",
            "FHD/requirements-server-api.txt",
        ]
        for path in unsafe:
            for category in ("backend", "frontend", "release"):
                with self.subTest(path=path, category=category):
                    self.assertTrue(decide(category, [path]))

    def test_snapshot_plus_backend_change_runs_backend(self) -> None:
        changed = METRIC_SNAPSHOTS + BACKEND_ONLY
        self.assertTrue(decide("backend", changed))
        self.assertTrue(decide("release", changed))

    def test_snapshot_plus_frontend_change_runs_frontend(self) -> None:
        changed = METRIC_SNAPSHOTS + FRONTEND_ONLY
        self.assertTrue(decide("frontend", changed))


class MetricSnapshotRenameTests(unittest.TestCase):
    RUNTIME_PATHS = (
        ("FHD/app/runtime.py", ("backend", "release")),
        ("FHD/config/runtime.json", ("backend", "release")),
        ("FHD/requirements-server-api.txt", ("backend", "frontend", "release")),
        ("FHD/frontend/package-lock.json", ("frontend",)),
    )

    def renamed_paths(self, old: str, new: str) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
                ).strip()

            git("init", "--quiet")
            git("config", "user.email", "classifier-test@example.invalid")
            git("config", "user.name", "Classifier regression")
            git("config", "diff.renames", "true")
            source = repo / old
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text('{"same_bytes": "rename regression"}\n', encoding="utf-8")
            git("add", "--", old)
            git("commit", "--quiet", "-m", "before rename")
            before = git("rev-parse", "HEAD")
            (repo / new).parent.mkdir(parents=True, exist_ok=True)
            git("mv", "--", old, new)
            git("commit", "--quiet", "-m", "after rename")
            after = git("rev-parse", "HEAD")
            self.assertEqual(
                git("diff", "--name-status", "--find-renames=100%", before, after),
                f"R100\t{old}\t{new}",
            )
            with patch("scripts.dev.change_classifier.REPO_ROOT", repo):
                return _changed_files(before, after)

    def test_runtime_rename_into_snapshot_runs_affected_suites(self) -> None:
        for path, categories in self.RUNTIME_PATHS:
            changed = self.renamed_paths(path, METRIC_SNAPSHOTS[0])
            for category in categories:
                with self.subTest(path=path, category=category):
                    self.assertTrue(decide(category, changed))

    def test_snapshot_rename_to_runtime_runs_affected_suites(self) -> None:
        for path, categories in self.RUNTIME_PATHS:
            changed = self.renamed_paths(METRIC_SNAPSHOTS[1], path)
            for category in categories:
                with self.subTest(path=path, category=category):
                    self.assertTrue(decide(category, changed))

    def test_snapshot_to_snapshot_rename_keeps_fast_path(self) -> None:
        changed = self.renamed_paths(*METRIC_SNAPSHOTS)
        for category in ("backend", "frontend", "release"):
            with self.subTest(category=category):
                self.assertFalse(decide(category, changed))


class RunIfAnyRelevantTests(unittest.TestCase):
    """codeql / macos / windows / mobile / docs：只在命中相关文件时才跑。"""

    def test_docs_category(self) -> None:
        self.assertTrue(decide("docs", DOCS_ONLY))
        self.assertFalse(decide("docs", BACKEND_ONLY))

    def test_mobile_category(self) -> None:
        self.assertTrue(decide("mobile", MOBILE_ONLY))
        self.assertFalse(decide("mobile", BACKEND_ONLY))

    def test_codeql_splits_by_language(self) -> None:
        self.assertTrue(decide("codeql_python", BACKEND_ONLY))
        self.assertFalse(decide("codeql_javascript", BACKEND_ONLY))
        self.assertTrue(decide("codeql_javascript", FRONTEND_ONLY))
        self.assertFalse(decide("codeql_python", FRONTEND_ONLY))

    def test_windows_only_change_runs_windows_not_macos(self) -> None:
        self.assertTrue(decide("windows", WINDOWS_ONLY))
        # Windows 专属产物不得算作 macOS 改动（item：Windows 改动不拉起 macOS 重测试）。
        self.assertFalse(decide("macos", WINDOWS_ONLY))

    def test_employee_identity_native_dependencies_trigger_windows(self) -> None:
        for path in (
            "FHD/tests/test_desktop/test_windows_employee_identity_native.py",
            "FHD/app/application/employee_runtime/__init__.py",
            "FHD/app/application/employee_runtime/handoff_identity.py",
            "FHD/app/application/employee_runtime/workspace_io.py",
            "FHD/app/application/shipment_excel_elt_security.py",
            "FHD/app/application/shipment_elt/directory_listing.py",
            "FHD/.github/workflows/ci-cd.yml",
            "FHD/uv.lock",
            "FHD/pyproject.toml",
        ):
            with self.subTest(path=path):
                self.assertTrue(decide("windows", [path]))

    def test_macos_only_change_runs_macos_not_windows(self) -> None:
        self.assertTrue(decide("macos", MACOS_ONLY))
        self.assertFalse(decide("windows", MACOS_ONLY))

    def test_unrelated_change_runs_nothing(self) -> None:
        for category in ("macos", "windows", "mobile", "docs", "runtime_contract"):
            with self.subTest(category=category):
                self.assertFalse(decide(category, BACKEND_ONLY))

    def test_shipment_elt_native_sources_and_tests_run_cross_platform_contract(
        self,
    ) -> None:
        for path in (
            *ELT_OUTPUT_SECURITY,
            "FHD/app/application/shipment_elt/directory_listing.py",
            "FHD/app/application/shipment_elt/batching.py",
            "FHD/tests/test_application/test_shipment_etl_component_boundaries.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(decide("runtime_contract", [path]))

    def test_shared_receipts_authority_and_persisted_workers_run_native_contract(
        self,
    ) -> None:
        for path in (
            "FHD/app/domain/task_lifecycle/results.py",
            "FHD/app/domain/task_lifecycle/agent_runtime_results.py",
            "FHD/app/application/agent_orchestrator/approval_grant.py",
            "FHD/app/application/agent_orchestrator/business_write_guard.py",
            "FHD/app/application/agent_orchestrator/catalog_product_worker.py",
            "FHD/app/application/agent_orchestrator/worker_repository.py",
            "FHD/app/application/agent_orchestrator/task_execution_sql_repository.py",
            "FHD/app/application/agent_runtime/pipeline.py",
            "FHD/app/application/employee_runtime/result_verifier.py",
            "FHD/app/application/approval_workspace/decisions.py",
            "FHD/app/application/tool_execution_deadline.py",
            "FHD/app/application/agent_task_context.py",
            "FHD/app/application/facades/tools_facade.py",
            "FHD/app/application/tools/surface_authority.py",
            "FHD/app/domain/shared_services/tools_execution_service.py",
            "FHD/app/domain/shared_services/tools_workflow_common.py",
            "FHD/app/infrastructure/llm/client.py",
            "FHD/app/infrastructure/chat_stream_lifetime.py",
            "FHD/app/infrastructure/tenant_scope.py",
            "FHD/app/infrastructure/auth/agent_mod_scope.py",
            "FHD/tests/test_domain/test_task_lifecycle_acceptance.py",
            "FHD/tests/test_application/test_approval_scope_binding.py",
            "FHD/tests/test_application/test_worker_claim_boundary.py",
            "FHD/tests/test_application/test_tool_process_streaming.py",
            "FHD/tests/test_infrastructure/test_xiaox_transport_contract.py",
            "scripts/dev/change_classifier.py",
            "scripts/dev/test_change_classifier.py",
        ):
            with self.subTest(path=path):
                self.assertTrue((Path(__file__).resolve().parents[2] / path).is_file())
                self.assertTrue(decide("runtime_contract", [path]))

    def test_codex_process_authority_and_dependencies_run_cross_platform_contract(
        self,
    ) -> None:
        for path in (
            "FHD/app/infrastructure/codex/launcher.py",
            "FHD/app/infrastructure/codex/transport.py",
            "FHD/app/infrastructure/codex/tools.py",
            "FHD/app/application/agent_orchestrator/tool_process.py",
            "FHD/app/application/agent_orchestrator/tool_executor.py",
            "FHD/app/application/agent_orchestrator/tool_permission.py",
            "FHD/tests/test_application/test_tool_process.py",
            "FHD/pyproject.toml",
            "FHD/requirements-server-api.txt",
            "FHD/ops/deploy/requirements-server-api.lock.txt",
            "FHD/uv.lock",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_training_replay.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_training_artifact_verification.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_customer_delivery.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/capability_trainer.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_nl_training.py",
            "成都修茈科技有限公司/MODstore_deploy/tests/test_workflow_training_replay.py",
            "成都修茈科技有限公司/MODstore_deploy/tests/test_workflow_training_replay_capture.py",
            "成都修茈科技有限公司/MODstore_deploy/tests/test_workflow_business_promptfoo.py",
            "成都修茈科技有限公司/MODstore_deploy/tests/test_workflow_training_dataset.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(decide("runtime_contract", [path]))

    def test_runtime_contract_scope_does_not_match_documentation_or_similar_names(
        self,
    ) -> None:
        for path in (
            "FHD/docs/codex-runtime.md",
            "FHD/app/infrastructure/codex_notes.py",
            "FHD/app/infrastructure/codex_other/launcher.py",
            "FHD/app/application/agent_orchestrator/tool_process_notes.md",
            "FHD/app/domain/task_lifecycle_notes.py",
            "FHD/app/application/agent_orchestrator_other/worker.py",
            "FHD/tests/test_application/test_worker_claim_boundary.py.bak",
            "FHD/tests/test_application/test_tool_process.md",
            "FHD/tests/test_domain/test_task_lifecycle_notes.md",
            *FRONTEND_ONLY,
        ):
            with self.subTest(path=path):
                self.assertFalse(decide("runtime_contract", [path]))


class FailOpenTests(unittest.TestCase):
    def test_no_changed_files_runs_full(self) -> None:
        for category in sorted(CATEGORY_MODE):
            with self.subTest(category=category):
                self.assertTrue(decide(category, []))

    def test_every_category_has_a_spec(self) -> None:
        for category, mode in CATEGORY_MODE.items():
            with self.subTest(category=category):
                if mode == "run_if_any_relevant":
                    self.assertIn(category, RELEVANT)
                    self.assertTrue(
                        any(
                            RELEVANT[category].get(key)
                            for key in ("prefixes", "suffixes", "exact", "contains")
                        ),
                        f"{category} 的相关 glob 不能为空",
                    )


class CliContractTests(unittest.TestCase):
    """workflow 依赖 GITHUB_OUTPUT 同时产出 run / skip 两个口径。"""

    def test_cli_writes_run_and_skip_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "github_output")
            old = os.environ.get("GITHUB_OUTPUT")
            os.environ["GITHUB_OUTPUT"] = out
            try:
                code = classifier_main(["--category", "backend", "--json"])
            finally:
                if old is None:
                    os.environ.pop("GITHUB_OUTPUT", None)
                else:
                    os.environ["GITHUB_OUTPUT"] = old
            self.assertEqual(code, 0)
            with open(out, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        # 无 base/head → 取不到 diff → fail-open 全量。
        self.assertIn("run=true", lines)
        self.assertIn("skip=false", lines)

    def test_all_categories_share_one_diff_and_bind_checkout(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {
                    "GITHUB_OUTPUT": str(Path(tmp) / "outputs"),
                    "GITHUB_RUN_ID": "123",
                    "GITHUB_RUN_ATTEMPT": "2",
                },
            ),
            patch(
                "scripts.dev.change_classifier._changed_files",
                return_value=FRONTEND_ONLY,
            ) as diff,
        ):
            report = Path(tmp) / "classification.json"
            source = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip()
            self.assertEqual(
                classifier_main(
                    [
                        "--all",
                        "--base",
                        "base",
                        "--head",
                        "head",
                        "--source-sha",
                        source,
                        "--report",
                        str(report),
                    ]
                ),
                0,
            )
            data = json.loads(report.read_text())
            diff.assert_called_once_with("base", "head")
            self.assertEqual(set(data["decisions"]), set(CATEGORY_MODE))
            self.assertFalse(data["decisions"]["backend"])
            self.assertTrue(data["decisions"]["frontend"])
            self.assertEqual(data["source_sha"], source)
            self.assertNotEqual(data["source_sha"], data["pr_head_sha"])
            self.assertEqual(data["run_attempt"], "2")
            outputs = (Path(tmp) / "outputs").read_text()
            self.assertIn("backend_skip=true\n", outputs)
            self.assertIn("frontend_skip=false\n", outputs)
            self.assertIn("valid=true\n", outputs)

    def test_unavailable_diff_runs_every_category(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "classification.json"
            self.assertEqual(
                classifier_main(
                    [
                        "--all",
                        "--base",
                        "missing-base-ref",
                        "--head",
                        "missing-head-ref",
                        "--report",
                        str(report),
                    ]
                ),
                0,
            )
            data = json.loads(report.read_text())
            self.assertTrue(all(data["decisions"].values()))
            self.assertEqual(data["reason"], "empty_or_unavailable_diff_run_all")

    def test_wrong_source_cannot_emit_valid_skip(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {
                    "GITHUB_OUTPUT": str(Path(tmp) / "outputs"),
                },
            ),
        ):
            with self.assertRaises(SystemExit):
                classifier_main(["--all", "--source-sha", "0" * 40])
            self.assertFalse((Path(tmp) / "outputs").exists())

    def test_source_binding_is_not_silently_ignored_by_legacy_mode(self) -> None:
        with self.assertRaises(SystemExit):
            classifier_main(["--category", "backend", "--source-sha", "a" * 40])

    def test_push_scope_rejects_caller_selected_base_or_pr_head(self) -> None:
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "push"}):
            for argument in ("--base", "--head"):
                with self.subTest(argument=argument), self.assertRaises(SystemExit):
                    classifier_main(
                        ["--all", "--scope-report", "scope.json", argument, "a" * 40]
                    )


# —— CI 加速专项 2026-10-12 清单回归测试（计划 Task 6，TDD）——


class BackendScope(unittest.TestCase):
    def test_desktop_and_installer_changes_skip_backend_suite(self):
        # Windows/桌面专项 PR（PR #2300 形态）不再触发 27 分钟后端全量。
        changed = [
            "FHD/desktop/main.ts",
            "FHD/desktop/backend-process.ts",
            "FHD/tools/XcagiInstaller/MainWindow.cs",
            "FHD/scripts/package/build-installer.ps1",
            "FHD/docs/MIGRATION_REGISTRY.md",
        ]
        self.assertFalse(decide("backend", changed))

    def test_app_code_change_still_runs_backend(self):
        self.assertTrue(decide("backend", ["FHD/app/fastapi_routes/app.py"]))

    def test_requirements_and_pyproject_still_run_backend(self):
        self.assertTrue(decide("backend", ["FHD/requirements-server-api.txt"]))

    def test_unknown_path_fails_open(self):
        # 无法归类 → 扩大范围，绝不漏测（分类器铁律）。
        self.assertTrue(decide("backend", ["some/new/dir/file.bin"]))

    def test_empty_diff_fails_open(self):
        self.assertTrue(decide("backend", []))


class FrontendScope(unittest.TestCase):
    def test_desktop_changes_skip_frontend_suite(self):
        self.assertFalse(decide("frontend", ["FHD/desktop/updater.ts"]))

    def test_frontend_source_change_runs_frontend(self):
        self.assertTrue(decide("frontend", ["FHD/frontend/src/App.vue"]))


class MacosScope(unittest.TestCase):
    def test_installer_cs_change_triggers_desktop_windows_checks(self):
        # 补漏测：纯安装器改动此前不跑 desktop/windows 专项检查。
        self.assertTrue(decide("macos", ["FHD/tools/XcagiInstaller/App.xaml.cs"]))

    def test_pure_doc_change_stays_off(self):
        self.assertFalse(decide("macos", ["FHD/docs/some-guide.md"]))


if __name__ == "__main__":
    unittest.main()
