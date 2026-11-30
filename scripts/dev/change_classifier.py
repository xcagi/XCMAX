#!/usr/bin/env python3
"""统一 changed-path 分类器（change classifier · SSOT）。

**唯一职责**：把「一次 PR/推送改了哪些路径」翻译成各检查的 run/skip 决策。
所有 workflow（CI / macOS / Windows / mobile / Nightly）必须调用本脚本，**禁止**再在
各 workflow 的 YAML 里各写一套 bash 正则（那正是要消灭的重复与漂移源）。

用法（workflow 内，PR 上下文）::

    - id: paths
      if: github.event_name == 'pull_request'
      working-directory: .            # 视 workflow 默认目录而定
      run: python scripts/dev/change_classifier.py --category backend --base "${{ github.event.pull_request.base.sha }}" --head "${{ github.event.pull_request.head.sha }}"

随后用 ``if: steps.paths.outputs.run != 'false'`` 守卫重活步骤：
- 检测步骤被跳过（push/schedule/dispatch）→ ``run`` 为空 → 步骤照常执行（全量）。
- PR 命中/未命中 → ``run=true|false``。

决策语义（两类）：
  * ``skip_if_all_irrelevant``（backend / frontend / release）：
    仅当**所有**改动都落在该检查的「无关目录」时才 ``run=false``；出现任何
    无法归类或相关的文件即 ``run=true``（**fail-open**，宁多跑不漏跑）。
  * ``run_if_any_relevant``（codeql_python / codeql_javascript / macos /
    windows / mobile / docs / runtime_contract）：仅当**存在**命中相关
    glob 的改动时才 ``run=true``。

任何 spec 都可带 ``exclude_*``（与 ``prefixes`` / ``suffixes`` / ``contains`` 一一对应）：
命中 exclude 的路径**不算**该分类的相关改动。用于「Windows 专属产物不得算作 macOS
改动」这类跨平台互斥——保证 **Windows 改动不会拉起 macOS 重测试**（反之亦然）。
exclude 只影响 ``run_if_any_relevant`` 的相关性判定，不改变 fail-open 口径。

任何异常（取不到 diff、参数缺失、非 PR）一律 ``run=true``，绝不因分类器自身
问题而漏跑检查。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Only a separate, product-unchanged PR can seed the first mainline catalog.
# Catalog contents, workflow inputs and environment variables cannot extend this list.
SCOPE_CATALOG = "FHD/config/ci_test_scopes.json"
CATALOG_BOOTSTRAP_PATHS = frozenset(
    {
        SCOPE_CATALOG,
        "scripts/dev/change_classifier.py",
        "scripts/dev/test_change_classifier.py",
        "FHD/.github/workflows/ci-cd.yml",
        ".github/workflows/fhd-ci-cd.yml",
        "docs/CI_SSOT.md",
        "FHD/CHANGELOG.md",
        "FHD/metrics/line_baseline.json",
    }
)
CATALOG_PRODUCT_CATEGORIES = frozenset(
    {
        "backend",
        "frontend",
        "release",
        "macos",
        "windows",
        "mobile",
        "runtime_contract",
    }
)


def catalog_bootstrap(changed: list[str], head: str) -> dict | None:
    """Validate a first, isolated catalog addition without activating its mappings.

    Required guard tests validate this configuration-only change. Product suites
    are inapplicable only when the actual merge has no product/test/dependency
    changes; the next PR still reads its catalog exclusively from its first parent.
    """
    if SCOPE_CATALOG not in changed:
        return None

    def git(*arguments: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), *arguments], text=True, stderr=subprocess.PIPE
        ).strip()

    parents = [
        line.removeprefix("parent ")
        for line in git("cat-file", "commit", "HEAD").split("\n\n", 1)[0].splitlines()
        if line.startswith("parent ")
    ]
    if len(parents) != 2 or parents[1] != head:
        raise ValueError("catalog bootstrap requires the actual two-parent PR merge")
    base = parents[0]
    base_files = set(git("ls-tree", "-rz", "--name-only", base).split("\0")) - {""}
    if SCOPE_CATALOG in base_files:
        return None  # This one-time route cannot authorize catalog updates.
    actual = set(
        git("diff", "--name-only", "--no-renames", "-z", base, "HEAD").split("\0")
    ) - {""}
    if SCOPE_CATALOG not in actual or not actual <= CATALOG_BOOTSTRAP_PATHS:
        raise ValueError(
            "catalog bootstrap must be isolated from product and dependency changes"
        )
    entries = {}
    for line in git("ls-tree", "-r", "HEAD").splitlines():
        mode, _, blob, path = line.split(maxsplit=3)
        entries[path] = (mode, blob)
    if any(path not in entries or entries[path][0] != "100644" for path in actual):
        raise ValueError(
            "catalog bootstrap cannot delete, redirect or make executable its inputs"
        )
    raw = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "show", f"HEAD:{SCOPE_CATALOG}"]
    )
    catalog = json.loads(raw)
    groups = catalog.get("groups")
    if (
        set(catalog) != {"schema", "groups"}
        or type(catalog.get("schema")) is not int
        or catalog["schema"] != 1
        or not isinstance(groups, list)
        or not groups
    ):
        raise ValueError("invalid bootstrap catalog schema")
    names, mapped = set(), set()
    lane_roots = {
        "backend": "FHD/tests/",
        "frontend": "FHD/frontend/",
        "mobile": "FHD/mobile-flutter-poc/test/",
        "modstore": "成都修茈科技有限公司/MODstore_deploy/tests/",
    }
    for group in groups:
        if (
            not isinstance(group, dict)
            or set(group) - {"name", "reason", "paths", *lane_roots}
            or not isinstance(group.get("name"), str)
            or not group["name"].strip()
            or group["name"] in names
            or not isinstance(group.get("reason"), str)
            or not group["reason"].strip()
        ):
            raise ValueError("invalid or duplicate bootstrap catalog group")
        names.add(group["name"])
        for key in ("paths", *lane_roots):
            patterns = group.get(key, [])
            if not isinstance(patterns, list) or (key == "paths" and not patterns):
                raise ValueError("invalid bootstrap catalog patterns")
            for pattern in patterns:
                if (
                    not isinstance(pattern, str)
                    or not pattern
                    or pattern.startswith("/")
                    or ".." in pattern.split("/")
                    or "\\" in pattern
                    or (key in lane_roots and not pattern.startswith(lane_roots[key]))
                ):
                    raise ValueError("unsafe bootstrap catalog pattern")
            if key in lane_roots:
                mapped.update(
                    path
                    for path in base_files
                    if any(fnmatch.fnmatchcase(path, p) for p in patterns)
                )
    floor = json.loads(git("show", f"{base}:FHD/config/business_contract_floor.json"))
    required = {
        "FHD/" + node.split("::", 1)[0] for node in floor["required_tests"].values()
    }
    if not required <= base_files or not required <= entries.keys():
        raise ValueError("missing original required business contract")
    if not mapped:
        raise ValueError("bootstrap catalog selects no existing contract tests")
    # This receipt describes configuration validation, never a business-suite PASS.
    return {
        "measurement": "catalog-bootstrap",
        "base_sha": base,
        "head_sha": head,
        "catalog_sha256": hashlib.sha256(raw).hexdigest(),
        "mapped_base_test_files": len(mapped),
        "business_floor_files": len(required),
        "product_changes": False,
        "catalog_active": False,
    }


# —— SSOT：目录前缀 / 文件名后缀 规则。改这里即改全局，workflow 无需改动 ——
IRRELEVANT = {
    "backend": {
        "prefixes": [
            "docs/",
            "FHD/docs/",
            "FHD/frontend/",
            "FHD/admin-console/",
            "成都修茈科技有限公司/",
            "FHD/mobile-flutter-poc/",
            "FHD/desktop/",
            "FHD/desktop-shell/",
            "FHD/tools/",
            "FHD/package/",
            "FHD/scripts/package/",
        ],
        "suffixes": [".md"],
        # 只放行经命名规则约束的只读历史快照；其他 metrics 文件仍触发完整测试。
        "regexes": [
            r"FHD/metrics/dora-[0-9]{8}\.json",
            r"FHD/metrics/slo-production/[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9]+\.json",
        ],
    },
    "frontend": {
        "prefixes": [
            "docs/",
            "FHD/docs/",
            "FHD/app/",
            "FHD/tests/",
            "FHD/alembic/",
            "FHD/config/",
            "成都修茈科技有限公司/",
            "FHD/mobile-flutter-poc/",
            "FHD/desktop/",
            "FHD/desktop-shell/",
            "FHD/tools/",
            "FHD/package/",
            "FHD/scripts/package/",
        ],
        "suffixes": [".md"],
        # 只放行经命名规则约束的只读历史快照；其他 metrics 文件仍触发完整测试。
        "regexes": [
            r"FHD/metrics/dora-[0-9]{8}\.json",
            r"FHD/metrics/slo-production/[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9]+\.json",
        ],
    },
}
# release-gate 与 backend 同域（都是 FHD 后端发布契约）。
IRRELEVANT["release"] = IRRELEVANT["backend"]

RELEVANT = {
    "codeql_python": {
        "prefixes": [".github/codeql/"],
        "suffixes": [".py", ".pyi"],
        "exact": [".github/workflows/codeql.yml"],
        "contains": ["requirements", "pyproject.toml"],
    },
    "codeql_javascript": {
        "prefixes": [".github/codeql/", "FHD/frontend/", "FHD/admin-console/"],
        "suffixes": [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue"],
        "exact": [".github/workflows/codeql.yml"],
        "contains": ["package.json", "package-lock.json"],
    },
    # macOS 专项重检查（desktop/runtime、updater、打包脚本、签名/公证、安装包/OTA）。
    # exclude_*：Windows 专属产物（.ps1、windows/win32 命名、Authenticode）不算 macOS 改动。
    "macos": {
        "prefixes": [
            "FHD/desktop/",
            "FHD/desktop-shell/",
            "FHD/package/",
            "FHD/scripts/package/",
            "FHD/scripts/deploy/",
            "FHD/scripts/autonomy/",
            "FHD/tools/",
        ],
        "suffixes": [".entitlements", ".plist"],
        "exact": [
            ".github/workflows/desktop-macos-smoke.yml",
            ".github/workflows/fhd-mac-control-contract.yml",
            ".github/workflows/fhd-release-desktop.yml",
            ".github/workflows/fhd-release-desktop-mac-ota.yml",
            ".github/workflows/fhd-sign-and-publish-testing-feed.yml",
            ".github/workflows/fhd-publish-macos-download-center.yml",
            ".github/workflows/fhd-publish-local-mac-feed.yml",
            ".github/workflows/fhd-desktop-manifest-drift-check.yml",
            ".github/workflows/fhd-release-orchestrator.yml",
        ],
        "contains": ["updater", "notariz", "codesign", "signing"],
        "exclude_contains": ["windows", "win32", "authenticode"],
        "exclude_suffixes": [".ps1"],
    },
    # Windows 专属检查（打包/发布脚本、electron-builder 签名钩子、安装包证据）。
    "windows": {
        "prefixes": ["FHD/desktop/build/"],
        "suffixes": [".ps1"],
        "exact": [
            ".github/workflows/fhd-ci-cd.yml",
            "FHD/.github/workflows/ci-cd.yml",
            "FHD/app/application/employee_runtime/__init__.py",
            "FHD/app/application/employee_runtime/handoff_identity.py",
            "FHD/app/application/employee_runtime/workspace_io.py",
            "FHD/app/application/shipment_excel_elt_security.py",
            "FHD/app/application/shipment_elt/directory_listing.py",
            "FHD/uv.lock",
            "FHD/pyproject.toml",
        ],
        "contains": ["windows", "win32", "authenticode"],
    },
    # 移动端（Flutter 唯一交付主线）。
    "mobile": {
        "prefixes": ["FHD/mobile-flutter-poc/", "FHD/mobile/"],
        "suffixes": [".dart"],
        "exact": [".github/workflows/fhd-ci-mobile-flutter.yml"],
        "contains": ["flutter"],
    },
    # 文档改动（docs-only PR 的显式口径；也可给纯文档检查做正向门）。
    "docs": {
        "prefixes": ["docs/", "FHD/docs/"],
        "suffixes": [".md", ".mdx", ".rst"],
        "exact": [],
        "contains": [],
    },
    "runtime_contract": {
        "prefixes": [
            "FHD/scripts/autonomy/runtime_tools/",
            "FHD/app/infrastructure/codex/",
            "FHD/app/infrastructure/xiaox/",
            # Native workers consume shared receipts, lazy tool dispatch,
            # persisted approvals and leases, not only the executor facade.
            "FHD/app/domain/task_lifecycle/",
            "FHD/app/application/agent_orchestrator/",
            "FHD/app/application/agent_runtime/",
            "FHD/app/application/employee_runtime/",
            "FHD/app/application/approval_workspace/",
            "FHD/app/application/tools/",
            "FHD/app/application/shipment_elt/",
        ],
        "suffixes": [],
        "exclude_suffixes": [".md", ".mdx", ".rst"],
        "regexes": [
            r"FHD/tests/(?:test_application|test_domain|test_infrastructure)/test_"
            r"(?:agent_(?:runtime|tool|result)|approval|business_write|catalog_product|"
            r"codex|xiaox|task_(?:lifecycle|execution|dispatcher)|tool|unified_tool|worker)"
            r"(?:_[^/]+)?\.py",
        ],
        "exact": [
            # The four native runners exercise this process/authority boundary
            # against these installed runtime dependencies.
            "FHD/app/application/agent_task_context.py",
            "FHD/app/application/tool_execution_deadline.py",
            "FHD/app/application/facades/tools_facade.py",
            "FHD/app/domain/shared_services/tools_execution_service.py",
            "FHD/app/domain/shared_services/tools_workflow_common.py",
            "FHD/app/infrastructure/chat_stream_lifetime.py",
            "FHD/app/infrastructure/llm/client.py",
            "FHD/app/infrastructure/llm/retry_policy.py",
            "FHD/app/infrastructure/llm/model_admission.py",
            "FHD/app/infrastructure/tenant_scope.py",
            "FHD/app/infrastructure/auth/agent_mod_scope.py",
            "FHD/app/infrastructure/auth/business_scope_gate.py",
            "FHD/app/application/shipment_excel_elt_security.py",
            "FHD/tests/test_application/test_shipment_excel_etl_production_ready.py",
            "FHD/tests/test_application/test_shipment_etl_component_boundaries.py",
            "FHD/config/risk_actions.registry.json",
            "scripts/dev/change_classifier.py",
            "scripts/dev/test_change_classifier.py",
            "FHD/pyproject.toml",
            "FHD/requirements-server-api.txt",
            "FHD/ops/deploy/requirements-server-api.lock.txt",
            "FHD/uv.lock",
            ".github/workflows/fhd-mac-control-contract.yml",
            "FHD/.github/workflows/mac-control-contract.yml",
            "FHD/scripts/dev/e2e-full.sh",
            "FHD/scripts/dev/e2e_supervise.py",
            "FHD/tests/test_ci/test_isolated_e2e_credentials.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_training_replay.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_training_artifact_verification.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_customer_delivery.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/capability_trainer.py",
            "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_nl_training.py",
            "成都修茈科技有限公司/MODstore_deploy/tests/test_workflow_training_replay.py",
            "成都修茈科技有限公司/MODstore_deploy/tests/test_workflow_training_replay_capture.py",
            "成都修茈科技有限公司/MODstore_deploy/tests/test_workflow_business_promptfoo.py",
            "成都修茈科技有限公司/MODstore_deploy/tests/test_workflow_training_dataset.py",
        ],
        "contains": [],
    },
}

CATEGORY_MODE = {
    "backend": "skip_if_all_irrelevant",
    "frontend": "skip_if_all_irrelevant",
    "release": "skip_if_all_irrelevant",
    "codeql_python": "run_if_any_relevant",
    "codeql_javascript": "run_if_any_relevant",
    "macos": "run_if_any_relevant",
    "windows": "run_if_any_relevant",
    "mobile": "run_if_any_relevant",
    "docs": "run_if_any_relevant",
    "runtime_contract": "run_if_any_relevant",
}


def _changed_files(base: str, head: str) -> list[str]:
    """返回 base..head 间改动文件（仓库根相对路径）。取不到则返回 []。"""
    # 保留重命名的旧路径删除，避免业务文件移入快照白名单后漏跑原所属检查。
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "diff",
            "--no-renames",
            "--name-only",
            base,
            head,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [ln for ln in proc.stdout.splitlines() if ln.strip()]


def _matches(path: str, spec: dict) -> bool:
    if path in spec.get("exact", ()):
        return True
    if any(path.startswith(p) for p in spec.get("prefixes", ())):
        return True
    if any(path.endswith(s) for s in spec.get("suffixes", ())):
        return True
    if any(re.fullmatch(pattern, path) for pattern in spec.get("regexes", ())):
        return True
    return any(c in path for c in spec.get("contains", ()))


def _excluded(path: str, spec: dict) -> bool:
    """命中 exclude_* 的路径不算该分类的相关改动（跨平台互斥）。"""
    if any(path.startswith(p) for p in spec.get("exclude_prefixes", ())):
        return True
    if any(path.endswith(s) for s in spec.get("exclude_suffixes", ())):
        return True
    return any(c in path for c in spec.get("exclude_contains", ()))


def decide(category: str, changed: list[str]) -> bool:
    """返回该检查是否应执行重活。fail-open：无改动/非 PR → True。"""
    mode = CATEGORY_MODE.get(category)
    if mode is None:
        raise SystemExit(f"unknown category: {category}")
    if not changed:
        return True  # 非 PR 或取不到 diff → 跑全量
    if mode == "run_if_any_relevant":
        spec = RELEVANT[category]
        return any(_matches(p, spec) and not _excluded(p, spec) for p in changed)
    spec = IRRELEVANT[category]
    return not all(_matches(p, spec) for p in changed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--category", choices=sorted(CATEGORY_MODE))
    scope.add_argument(
        "--all", action="store_true", help="一次读取 diff 并输出全部分类"
    )
    parser.add_argument("--base", default="", help="base SHA/ref（PR 用 base.sha）")
    parser.add_argument("--head", default="", help="head SHA/ref（PR 用 head.sha）")
    parser.add_argument("--json", action="store_true", help="打印机器可读结果")
    parser.add_argument("--source-sha", default="", help="核对实际 checkout 的源码 SHA")
    parser.add_argument("--report", type=Path, help="保存分类及源码身份 JSON")
    parser.add_argument(
        "--scope-report", type=Path, help="真实 PR 合并树或 push 事件的可复验测试范围"
    )
    args = parser.parse_args(argv)
    if args.source_sha and not args.all:
        parser.error("--source-sha requires --all")
    if args.scope_report is not None and not args.all:
        parser.error("--scope-report requires --all")
    if (
        os.environ.get("GITHUB_EVENT_NAME") == "push"
        and args.scope_report is not None
        and (args.base or args.head)
    ):
        parser.error(
            "push scope uses the original event, not caller-provided base/head"
        )

    changed = _changed_files(args.base, args.head) if args.base and args.head else []
    bootstrap = (
        catalog_bootstrap(changed, args.head)
        if args.base
        and args.head
        and (args.all or args.category in CATALOG_PRODUCT_CATEGORIES)
        else None
    )
    if args.all:
        source = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if args.source_sha and source != args.source_sha:
            parser.error("classification source SHA differs from the tested checkout")
        scope = None
        if args.scope_report is not None and not bootstrap:
            import sys

            sys.path.insert(0, str(REPO_ROOT / "FHD"))
            from scripts.ci.pr_test_scope import build_scope, fingerprint

            scope = build_scope(REPO_ROOT, source, args.head)
            args.scope_report.write_text(json.dumps(scope, sort_keys=True) + "\n")
            changed = list(scope["paths"])
        decisions = {category: decide(category, changed) for category in CATEGORY_MODE}
        if bootstrap:
            decisions.update(dict.fromkeys(CATALOG_PRODUCT_CATEGORIES, False))
        if scope is not None:
            for lane in ("backend", "frontend"):
                decisions[lane] = bool(scope["lanes"][lane]["tests"])
        report = {
            "schema": 1,
            "source_sha": source,
            "base_sha": scope["base_sha"] if scope is not None else args.base,
            "pr_head_sha": args.head,
            "run_id": os.environ.get("GITHUB_RUN_ID", ""),
            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
            "changed_count": len(changed),
            "decisions": decisions,
            "reason": (
                "changed_paths" if changed else "empty_or_unavailable_diff_run_all"
            ),
        }
        if bootstrap:
            report.update(
                reason="catalog_bootstrap_no_product_change",
                catalog_bootstrap=bootstrap,
            )
        outputs = {"valid": "true", "source_sha": source}
        if scope is not None:
            report["pr_scope_sha256"] = fingerprint(scope)
            report["measurement"] = scope["measurement"]
            if "push" in scope:
                report["push"] = scope["push"]
        for category, run in decisions.items():
            outputs[category] = str(run).lower()
            outputs[f"{category}_skip"] = str(not run).lower()
    else:
        run = (
            False
            if bootstrap and args.category in CATALOG_PRODUCT_CATEGORIES
            else decide(args.category, changed)
        )
        report = {"category": args.category, "run": run, "changed_count": len(changed)}
        outputs = {"run": str(run).lower(), "skip": str(not run).lower()}

    encoded = json.dumps(report, ensure_ascii=False, sort_keys=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(encoded + "\n", encoding="utf-8")
    if args.json or args.all:
        print(encoded)

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            for key, value in outputs.items():
                fh.write(f"{key}={value}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
