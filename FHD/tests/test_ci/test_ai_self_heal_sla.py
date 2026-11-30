"""ai_self_heal_sla.py 单元测试。

覆盖：
- _extract_login: 从 GitHub user 字段提取 login（None / 缺字段 / 正常）
- load_trusted_authors: yaml 文件缺失 / enabled=false / 字段缺失 / 正常 / 无 PyYAML fallback
- _parse_allowlist_fallback: 极简 yaml 解析（无 PyYAML 时）
- check_regular_pr_gates: 三重门禁（ai-review + ci + author）+ hold-merge veto
- process_regular_pr: 通过/失败/合并失败/dry-run 各路径
- behind PR: update-branch 后等待新 head 全量重检，不直接 merge
- list_regular_prs: 排除 ai-self-heal / ai-generated label 的 PR
- get_workflow_run_conclusion: workflow run 各状态判定
- PRInfo: kind="regular" 字段填充
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest


def _shared_setup_case_0(case_value_1, case_value_2):
    client = _make_real_client()
    mock_http = MagicMock()
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "workflow_runs": [
            {
                "id": 1,
                "name": case_value_1,
                "head_sha": "d" * 40,
                "event": "pull_request",
                "path": sla.AI_REVIEW_WORKFLOW_PATH,
                "status": "completed",
                "conclusion": "success",
                "created_at": "2026-07-20T09:00:00Z",
            },
            {
                "id": 2,
                "name": "AI Review",
                "head_sha": "d" * 40,
                "event": "pull_request",
                "path": sla.AI_REVIEW_WORKFLOW_PATH,
                "status": "completed",
                "conclusion": case_value_2,
                "created_at": "2026-07-20T10:00:00Z",
            },
        ]
    }
    mock_http.get.return_value = resp
    client.client = mock_http

    passed, reason = client.get_workflow_run_conclusion("d" * 40, "AI Review")
    return client, mock_http, resp, passed, reason


# 把 FHD/scripts/ci 加入 sys.path 以便直接 import ai_self_heal_sla 模块
FHD_ROOT = Path(__file__).resolve().parents[2]
CI_SCRIPTS = FHD_ROOT / "scripts" / "ci"
if str(CI_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(CI_SCRIPTS))

import ai_self_heal_sla as sla


def test_script_help_imports_app_from_fhd_working_directory() -> None:
    """The scheduled workflow executes the script by path from ``FHD``."""
    completed = subprocess.run(
        [sys.executable, "-I", "scripts/ci/ai_self_heal_sla.py", "--help"],
        cwd=FHD_ROOT,
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


# =====================================================================
# _extract_login 测试
# =====================================================================


class TestExtractLogin:
    def test_normal_dict_returns_login(self) -> None:
        assert sla._extract_login({"login": "octocat", "id": 1}) == "octocat"

    def test_none_returns_empty(self) -> None:
        assert sla._extract_login(None) == ""

    def test_missing_login_returns_empty(self) -> None:
        assert sla._extract_login({"id": 1}) == ""

    def test_login_none_returns_empty(self) -> None:
        assert sla._extract_login({"login": None}) == ""

    def test_non_dict_returns_empty(self) -> None:
        assert sla._extract_login("octocat") == ""
        assert sla._extract_login(["login"]) == ""


# =====================================================================
# load_trusted_authors / _parse_allowlist_fallback 测试
# =====================================================================


class TestLoadTrustedAuthors:
    def test_file_missing_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "no-such.yaml"
        assert sla.load_trusted_authors(path) == []

    def test_enabled_false_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "allowlist.yaml"
        path.write_text(
            "version: 1\nenabled: false\ntrusted_authors:\n  - octocat\n",
            encoding="utf-8",
        )
        assert sla.load_trusted_authors(path) == []

    def test_missing_trusted_authors_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "allowlist.yaml"
        path.write_text(
            "version: 1\nenabled: true\nlabel_patterns:\n  - '^bug-.*'\n",
            encoding="utf-8",
        )
        assert sla.load_trusted_authors(path) == []

    def test_normal_loads_authors(self, tmp_path: Path) -> None:
        path = tmp_path / "allowlist.yaml"
        path.write_text(
            "version: 1\nenabled: true\n"
            "label_patterns:\n  - '^bug-.*'\n"
            "trusted_authors:\n  - octocat\n  - 'dev-2'\n",
            encoding="utf-8",
        )
        authors = sla.load_trusted_authors(path)
        assert authors == ["octocat", "dev-2"]

    def test_strips_whitespace_and_quotes(self, tmp_path: Path) -> None:
        path = tmp_path / "allowlist.yaml"
        path.write_text(
            "trusted_authors:\n  - '  alice  '\n  - \"bob\"\n",
            encoding="utf-8",
        )
        authors = sla.load_trusted_authors(path)
        # PyYAML 解析会保留 inner 空格（'  alice  '），strip 会去掉
        assert authors == ["alice", "bob"]

    def test_non_list_trusted_authors_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "allowlist.yaml"
        path.write_text(
            "enabled: true\ntrusted_authors: 'not-a-list'\n",
            encoding="utf-8",
        )
        assert sla.load_trusted_authors(path) == []


class TestParseAllowlistFallback:
    def test_parses_trusted_authors_list(self) -> None:
        text = (
            "version: 1\n"
            "enabled: true\n"
            "label_patterns:\n"
            "  - '^bug-.*'\n"
            "trusted_authors:\n"
            "  - octocat\n"
            "  - 'dev-2'\n"
        )
        data = sla._parse_allowlist_fallback(text)
        assert data["enabled"] is True
        assert data["trusted_authors"] == ["octocat", "dev-2"]

    def test_enabled_false(self) -> None:
        text = "enabled: false\ntrusted_authors:\n  - octocat\n"
        data = sla._parse_allowlist_fallback(text)
        assert data["enabled"] is False
        # 解析仍返回 authors，但 load_trusted_authors 会因 enabled=false 拒绝
        assert data["trusted_authors"] == ["octocat"]

    def test_no_trusted_authors_section(self) -> None:
        text = "enabled: true\nlabel_patterns:\n  - '^bug-.*'\n"
        data = sla._parse_allowlist_fallback(text)
        assert data["trusted_authors"] == []

    def test_comments_stripped(self) -> None:
        text = "enabled: true  # 主开关\ntrusted_authors:\n  - octocat  # 主作者\n"
        data = sla._parse_allowlist_fallback(text)
        assert data["enabled"] is True
        assert data["trusted_authors"] == ["octocat"]


# =====================================================================
# check_regular_pr_gates 测试（hold-merge veto / ai-review / ci / author）
# =====================================================================


def _make_pr(
    *,
    number: int = 100,
    labels: list[str] | None = None,
    author: str = "octocat",
    head_sha: str = "d" * 40,
) -> sla.PRInfo:
    return sla.PRInfo(
        number=number,
        title="test pr",
        url=f"https://github.com/test/repo/pull/{number}",
        head_branch="feature/test",
        created_at=time.time(),
        labels=labels or [],
        changed_files=2,
        additions=10,
        deletions=2,
        kind="regular",
        author=author,
        head_sha=head_sha,
    )


def _mock_client(
    *,
    ai_review_ok: bool = True,
    ai_review_reason: str = "ok",
    ci_ok: bool = True,
    ci_reason: str = "ok",
) -> MagicMock:
    """Mock GitHubClient，仅暴露 check_regular_pr_gates 调用到的方法。"""
    client = MagicMock(spec=sla.GitHubClient)
    client.repo = "test/repo"
    client.verify_managed_repository.return_value = (True, "ok")
    client.get_workflow_run_conclusion.return_value = (ai_review_ok, ai_review_reason)
    client.get_pr_check_runs.return_value = (ci_ok, ci_reason)
    client.get_pr_head_sha.return_value = "d" * 40
    client.get_pr_mergeability.return_value = (True, "ok")
    client.check_merge_snapshot.return_value = (True, "ok")
    client.reconcile_delivery.return_value = "pending"
    client.has_issue_comment_containing.return_value = False
    client.merge_pr.return_value = (True, "ok", "a" * 40)
    client.dispatch_workflow.return_value = (True, "ok")
    return client


class TestCheckRegularPrGates:
    def test_hold_merge_label_vetoes(self) -> None:
        pr = _make_pr(labels=["hold-merge"])
        client = _mock_client()
        passed, reason = sla.check_regular_pr_gates(client, pr, ["octocat"])
        assert passed is False
        assert "veto:hold-merge" in reason
        # veto 应在调用任何 API 之前返回
        client.get_workflow_run_conclusion.assert_not_called()
        client.get_pr_check_runs.assert_not_called()

    def test_all_gates_pass_with_ai_review_label(self) -> None:
        pr = _make_pr(labels=["ai-review: passed"], author="octocat")
        client = _mock_client()
        passed, reason = sla.check_regular_pr_gates(client, pr, ["octocat"])
        assert passed is True
        assert reason == "ok"
        # 展示标签仍须由当前 head 的真实审核结果证明。
        client.get_workflow_run_conclusion.assert_called_once_with(
            "d" * 40, sla.AI_REVIEW_WORKFLOW_NAME
        )
        # ci 仍要查
        client.get_pr_check_runs.assert_called_once()

    def test_old_passed_label_cannot_bypass_current_head_review(self) -> None:
        pr = _make_pr(labels=["ai-review: passed"])
        client = _mock_client(ai_review_ok=False, ai_review_reason="no_workflow_run:AI Review")
        assert sla.check_regular_pr_gates(client, pr, ["octocat"])[0] is False
        client.get_pr_check_runs.assert_not_called()

    def test_all_gates_pass_with_workflow_run(self) -> None:
        pr = _make_pr(author="octocat")
        client = _mock_client(ai_review_ok=True)
        passed, reason = sla.check_regular_pr_gates(client, pr, ["octocat"])
        assert passed is True
        assert reason == "ok"
        client.get_workflow_run_conclusion.assert_called_once_with(
            "d" * 40, sla.AI_REVIEW_WORKFLOW_NAME
        )

    def test_ai_review_workflow_fails(self) -> None:
        pr = _make_pr(author="octocat")
        client = _mock_client(
            ai_review_ok=False, ai_review_reason="workflow_failed:AI Review:failure"
        )
        passed, reason = sla.check_regular_pr_gates(client, pr, ["octocat"])
        assert passed is False
        assert "ai_review:" in reason

    def test_ci_not_green_blocks(self) -> None:
        pr = _make_pr(author="octocat")
        client = _mock_client(ci_ok=False, ci_reason="ci_not_green:backend-test")
        passed, reason = sla.check_regular_pr_gates(client, pr, ["octocat"])
        assert passed is False
        assert "ci:" in reason

    def test_author_not_in_trusted_blocks(self) -> None:
        pr = _make_pr(author="untrusted-user")
        client = _mock_client()
        passed, reason = sla.check_regular_pr_gates(client, pr, ["octocat"])
        assert passed is False
        assert "author:not_trusted" in reason
        assert "untrusted-user" in reason

    def test_empty_trusted_authors_blocks(self) -> None:
        pr = _make_pr(author="octocat")
        client = _mock_client()
        passed, reason = sla.check_regular_pr_gates(client, pr, [])
        assert passed is False
        assert "trusted_authors:empty_allowlist" in reason

    def test_unknown_author_blocks(self) -> None:
        # author="" 模拟 user 字段缺失
        pr = _make_pr(author="")
        client = _mock_client()
        passed, reason = sla.check_regular_pr_gates(client, pr, ["octocat"])
        assert passed is False
        assert "author:not_trusted" in reason


# =====================================================================
# process_regular_pr 测试
# =====================================================================


class TestProcessRegularPr:
    def test_dry_run_veto_does_not_write_metrics(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")
        client = _mock_client()
        assert (
            sla.process_regular_pr(
                client, _make_pr(labels=["hold-merge"]), ["octocat"], dry_run=True
            )
            == "skipped"
        )
        assert not (tmp_path / "stale.jsonl").exists()
        client.comment.assert_not_called()
        client.merge_pr.assert_not_called()

    def test_new_veto_after_delivery_prepare_blocks_merge(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")
        pr = _make_pr()
        client = _mock_client()
        client.check_merge_snapshot.side_effect = [(True, "ok"), (False, "veto:draft")]
        assert sla.process_regular_pr(client, pr, ["octocat"]) == "skipped"
        client.prepare_delivery.assert_called_once_with(pr)
        client.merge_pr.assert_not_called()

    def test_delivery_intent_write_failure_prevents_merge(self) -> None:
        client = _mock_client()
        client.prepare_delivery.side_effect = ValueError("delivery_comment_not_persisted")
        with pytest.raises(ValueError, match="not_persisted"):
            sla.process_regular_pr(client, _make_pr(), ["octocat"])
        client.merge_pr.assert_not_called()

    def test_gates_pass_triggers_squash_merge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 把 stale jsonl 重定向到 tmp_path，避免污染真实 metrics
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")

        pr = _make_pr(labels=["ai-review: passed"], author="octocat")
        client = _mock_client()
        client.get_pr_mergeability.return_value = (True, "ok")
        client.merge_pr.return_value = (True, "ok", "a" * 40)
        client.comment.return_value = True

        action = sla.process_regular_pr(client, pr, ["octocat"], dry_run=False)
        assert action == "auto_merged"
        client.merge_pr.assert_called_once_with(100, expected_head_sha="d" * 40, method="squash")
        client.prepare_delivery.assert_called_once_with(pr)
        client.reconcile_delivery.assert_called_once_with(100, expected_merge_sha="a" * 40)
        client.comment.assert_called()

    def test_gates_fail_skips_merge(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")

        pr = _make_pr(labels=["hold-merge"], author="octocat")
        client = _mock_client()
        client.merge_pr.return_value = (True, "ok", "a" * 40)

        action = sla.process_regular_pr(client, pr, ["octocat"], dry_run=False)
        assert action == "skipped"
        client.merge_pr.assert_not_called()

    def test_dry_run_does_not_merge(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")

        pr = _make_pr(labels=["ai-review: passed"], author="octocat")
        client = _mock_client()
        client.merge_pr.return_value = (True, "ok", "a" * 40)

        action = sla.process_regular_pr(client, pr, ["octocat"], dry_run=True)
        assert action == "auto_merged_dry"
        client.merge_pr.assert_not_called()
        client.comment.assert_not_called()

    def test_merge_failure_returns_merge_failed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")

        pr = _make_pr(labels=["ai-review: passed"], author="octocat")
        client = _mock_client()
        client.get_pr_mergeability.return_value = (True, "ok")
        client.merge_pr.return_value = (False, "permission", "")
        client.has_issue_comment_containing.return_value = False
        client.comment.return_value = True
        client.add_labels.return_value = True

        action = sla.process_regular_pr(client, pr, ["octocat"], dry_run=False)
        assert action == "merge_failed"
        client.merge_pr.assert_called_once_with(100, expected_head_sha="d" * 40, method="squash")
        # 失败也要发评论告知（且文案应区分权限）
        client.comment.assert_called()
        body = client.comment.call_args.args[1]
        assert "权限不足" in body
        client.add_labels.assert_called()

    def test_behind_updates_branch_then_waits_for_new_checks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        stale = tmp_path / "stale.jsonl"
        monkeypatch.setattr(sla, "STALE_JSONL", stale)

        pr = _make_pr(
            labels=["ai-review: passed"],
            author="octocat",
            head_sha="d" * 40,
        )
        client = _mock_client()
        client.get_pr_mergeability.return_value = (True, "behind")
        client.update_pr_branch.return_value = (True, "ok")

        action = sla.process_regular_pr(client, pr, ["octocat"], dry_run=False)

        assert action == "branch_updated"
        client.update_pr_branch.assert_called_once_with(100, "d" * 40)
        client.merge_pr.assert_not_called()
        client.comment.assert_not_called()
        client.add_labels.assert_not_called()
        record = __import__("json").loads(stale.read_text(encoding="utf-8"))
        assert record["action"] == "branch_update_requested"
        assert record["previous_head_sha"] == "d" * 40

    def test_behind_update_failure_fails_closed_without_hold(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        stale = tmp_path / "stale.jsonl"
        monkeypatch.setattr(sla, "STALE_JSONL", stale)

        pr = _make_pr(labels=["ai-review: passed"], author="octocat")
        client = _mock_client()
        client.get_pr_mergeability.return_value = (True, "behind")
        client.update_pr_branch.return_value = (
            False,
            "http_422:Head branch was modified",
        )

        action = sla.process_regular_pr(client, pr, ["octocat"], dry_run=False)

        assert action == "skipped"
        client.merge_pr.assert_not_called()
        client.comment.assert_not_called()
        client.add_labels.assert_not_called()
        record = __import__("json").loads(stale.read_text(encoding="utf-8"))
        assert record["action"] == "branch_update_failed"
        assert record["reason"].startswith("http_422")

    def test_post_merge_dispatch_failure_is_not_counted_as_closed_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        stale = tmp_path / "stale.jsonl"
        monkeypatch.setattr(sla, "STALE_JSONL", stale)

        pr = _make_pr(labels=["ai-review: passed"], author="octocat")
        client = _mock_client()
        client.merge_pr.return_value = (True, "ok", "b" * 40)
        client.reconcile_delivery.return_value = "dispatch_failed"

        action = sla.process_regular_pr(client, pr, ["octocat"], dry_run=False)

        assert action == "post_merge_dispatch_failed"
        assert "尚未证明生产发布与运行验收" in client.comment.call_args.args[1]
        record = __import__("json").loads(stale.read_text(encoding="utf-8"))
        assert record["action"] == "post_merge_dispatch_failed"
        assert record["merge_sha"] == "b" * 40
        assert record["ci_delivery"] == "dispatch_failed"
        assert record["deployment_verified"] is False

    def test_conflict_blocks_before_merge_and_dedupes_comment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")

        pr = _make_pr(labels=["ai-review: passed"], author="octocat")
        client = _mock_client()
        client.get_pr_mergeability.return_value = (False, "conflict")
        client.has_issue_comment_containing.return_value = True  # 已通知过
        client.add_labels.return_value = True

        action = sla.process_regular_pr(client, pr, ["octocat"], dry_run=False)
        assert action == "merge_failed"
        client.merge_pr.assert_not_called()
        client.comment.assert_not_called()
        client.add_labels.assert_called()
        labels = client.add_labels.call_args.args[1]
        assert "needs-human" in labels
        assert "hold-merge" in labels

    def test_stale_log_appended_on_skip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        stale = tmp_path / "stale.jsonl"
        monkeypatch.setattr(sla, "STALE_JSONL", stale)

        pr = _make_pr(labels=["hold-merge"], author="octocat")
        client = _mock_client()

        sla.process_regular_pr(client, pr, ["octocat"], dry_run=False)
        assert stale.is_file()
        content = stale.read_text(encoding="utf-8").strip()
        import json

        rec = json.loads(content)
        assert rec["pr"] == 100
        assert rec["kind"] == "regular"
        assert rec["action"] == "regular_skipped"
        assert "veto:hold-merge" in rec["reason"]


class TestProcessAiGeneratedPr:
    def test_missing_risk_label_fails_closed_to_manual_review(self) -> None:
        pr = _make_pr(labels=[])
        pr.kind = "ai_generated"
        pr.created_at = time.time() - 24 * 3600
        client = _mock_client()

        action = sla.process_pr(
            client,
            pr,
            r0_hours=0,
            r1_hours=0,
            r2_stale_days=7,
            r2_close_days=14,
            r3_stale_days=7,
            r3_close_days=30,
        )

        assert action == "skipped"
        client.get_pr_check_runs.assert_not_called()
        client.merge_pr.assert_not_called()

    @pytest.mark.parametrize("risk", ["r2", "r3"])
    @pytest.mark.parametrize("age_days", [8, 31])
    def test_aging_work_stays_open_without_integration_evidence(
        self, monkeypatch, risk, age_days
    ) -> None:
        pr = _make_pr(labels=[f"risk:{risk}"])
        pr.kind = "ai_generated"
        pr.created_at = time.time() - age_days * 86400
        client = _mock_client()
        client.comment.return_value = True
        client.close_pr.return_value = False
        audit = MagicMock()
        monkeypatch.setattr(sla, "_append_stale", audit)

        action = sla.process_pr(
            client,
            pr,
            r0_hours=12,
            r1_hours=48,
            r2_stale_days=7,
            r2_close_days=14,
            r3_stale_days=7,
            r3_close_days=30,
        )

        assert action == "stale_warned"
        client.close_pr.assert_not_called()
        client.merge_pr.assert_not_called()
        assert audit.call_args.args[0]["head_sha"] == pr.head_sha
        assert audit.call_args.args[0]["action"] == "stale_warned_7d"
        assert "自动关闭" not in client.comment.call_args.args[1]

    @pytest.mark.parametrize("response", [False, None])
    def test_failed_or_unknown_backlog_notice_is_not_reported_as_success(
        self, monkeypatch, response
    ) -> None:
        pr = _make_pr(labels=["risk:r2"])
        pr.created_at = time.time() - 31 * 86400
        client = _mock_client()
        client.comment.return_value = response
        audit = MagicMock()
        monkeypatch.setattr(sla, "_append_stale", audit)

        action = sla.process_pr(
            client,
            pr,
            r0_hours=12,
            r1_hours=48,
            r2_stale_days=7,
            r2_close_days=14,
            r3_stale_days=7,
            r3_close_days=30,
        )

        assert action == "stale_warning_failed"
        client.close_pr.assert_not_called()
        assert audit.call_args.args[0]["action"] == "stale_warning_failed"

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_legacy_close_threshold_cannot_authorize_closure(self, monkeypatch, dry_run) -> None:
        pr = _make_pr(labels=["risk:r3"])
        pr.created_at = time.time() - 86400
        client = _mock_client()
        audit = MagicMock()
        monkeypatch.setattr(sla, "_append_stale", audit)

        assert (
            sla.process_pr(
                client,
                pr,
                r0_hours=12,
                r1_hours=48,
                r2_stale_days=7,
                r2_close_days=0,
                r3_stale_days=7,
                r3_close_days=0,
                dry_run=dry_run,
            )
            == "skipped"
        )
        client.close_pr.assert_not_called()
        client.comment.assert_not_called()
        audit.assert_not_called()

    def test_dry_run_does_not_claim_to_have_sent_backlog_notice(self, monkeypatch) -> None:
        pr = _make_pr(labels=["risk:r2"])
        pr.created_at = time.time() - 31 * 86400
        client = _mock_client()
        audit = MagicMock()
        monkeypatch.setattr(sla, "_append_stale", audit)

        assert (
            sla.process_pr(
                client,
                pr,
                r0_hours=12,
                r1_hours=48,
                r2_stale_days=7,
                r2_close_days=14,
                r3_stale_days=7,
                r3_close_days=30,
                dry_run=True,
            )
            == "stale_warning_dry"
        )
        client.comment.assert_not_called()
        client.close_pr.assert_not_called()
        audit.assert_not_called()


class TestBacklogReminderIdempotency:
    @staticmethod
    def process(client, pr):
        return sla.process_pr(
            client,
            pr,
            r0_hours=12,
            r1_hours=48,
            r2_stale_days=7,
            r2_close_days=14,
            r3_stale_days=7,
            r3_close_days=30,
        )

    @pytest.fixture
    def reminder_api(self, monkeypatch):
        import json

        import httpx

        state = {"comments": [], "updated_at": 0, "pages": []}

        def respond(request):
            assert request.url.path == "/repos/test/repo/issues/100/comments"
            if request.method == "GET":
                page = int(request.url.params["page"])
                state["pages"].append(page)
                start = (page - 1) * 100
                return httpx.Response(200, json=state["comments"][start : start + 100])
            assert request.method == "POST"
            state["comments"].append(json.loads(request.content))
            state["updated_at"] += 1
            if state.pop("lose_post_response", False):
                raise httpx.ReadTimeout("response lost after comment creation")
            return httpx.Response(201, json={"id": len(state["comments"])})

        audit = MagicMock()
        monkeypatch.setattr(sla, "_append_stale", audit)
        client = _make_real_client()
        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            client.client = transport
            yield client, state, audit

    @pytest.mark.parametrize("risk", ["r2", "r3"])
    def test_same_head_retry_keeps_comment_count_and_inventory_timestamp(self, reminder_api, risk):
        client, state, audit = reminder_api
        pr = _make_pr(labels=[f"risk:{risk}"])
        pr.created_at = time.time() - 31 * 86400

        assert self.process(client, pr) == "stale_warned"
        snapshot_updated_at = state["updated_at"]
        repeated = self.process(client, pr)

        assert (len(state["comments"]), state["updated_at"]) == (1, snapshot_updated_at)
        assert repeated == "stale_already_warned"
        assert pr.head_sha in state["comments"][0]["body"]
        assert audit.call_args.args[0]["action"] == "stale_already_warned"

    @pytest.mark.parametrize("change", ["head", "risk"])
    def test_old_head_or_other_reminder_type_does_not_suppress_new_notice(
        self, reminder_api, change
    ):
        client, state, _ = reminder_api
        pr = _make_pr(labels=["risk:r2"])
        pr.created_at = time.time() - 31 * 86400
        assert self.process(client, pr) == "stale_warned"
        if change == "head":
            pr.head_sha = "e" * 40
        else:
            pr.labels = ["risk:r3"]
        assert self.process(client, pr) == "stale_warned"
        assert len(state["comments"]) == 2
        assert state["updated_at"] == 2

    def test_matching_notice_beyond_five_pages_is_not_reposted(self, reminder_api):
        client, state, _ = reminder_api
        pr = _make_pr(labels=["risk:r2"])
        pr.created_at = time.time() - 31 * 86400
        assert self.process(client, pr) == "stale_warned"
        state["comments"][:0] = [{"body": "historical review"} for _ in range(500)]
        state["pages"].clear()

        assert self.process(client, pr) == "stale_already_warned"
        assert state["pages"] == [1, 2, 3, 4, 5, 6]
        assert state["updated_at"] == 1

    @pytest.mark.parametrize("failure", [403, 429, 500, "shape", "timeout", "limit"])
    def test_incomplete_comment_lookup_cannot_authorize_another_notice(self, monkeypatch, failure):
        import httpx

        requests = []

        def respond(request):
            requests.append(request)
            assert request.method == "GET"
            if isinstance(failure, int):
                return httpx.Response(failure, json={"message": "read blocked"})
            if failure == "timeout":
                raise httpx.ReadTimeout("read unavailable")
            payload = [{"body": "unrelated"}] * 100 if failure == "limit" else {"invalid": []}
            return httpx.Response(200, json=payload)

        audit = MagicMock()
        monkeypatch.setattr(sla, "_append_stale", audit)
        client = _make_real_client()
        pr = _make_pr(labels=["risk:r2"])
        pr.created_at = time.time() - 31 * 86400
        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            client.client = transport
            assert self.process(client, pr) == "stale_warning_failed"

        assert requests
        assert all(request.method == "GET" for request in requests)
        assert audit.call_args.args[0]["action"] == "stale_warning_failed"

    def test_lost_comment_response_is_reconciled_without_reposting(self, reminder_api):
        client, state, _ = reminder_api
        pr = _make_pr(labels=["risk:r3"])
        pr.created_at = time.time() - 31 * 86400
        state["lose_post_response"] = True

        assert self.process(client, pr) == "stale_warning_failed"
        assert self.process(client, pr) == "stale_already_warned"
        assert (len(state["comments"]), state["updated_at"]) == (1, 1)

    @pytest.mark.parametrize("head", ["", "abbreviated", None])
    def test_missing_head_cannot_send_an_unbound_reminder(self, monkeypatch, head):
        client = _mock_client()
        pr = _make_pr(labels=["risk:r2"], head_sha=head)
        pr.created_at = time.time() - 31 * 86400
        monkeypatch.setattr(sla, "_append_stale", MagicMock())

        assert self.process(client, pr) == "stale_warning_failed"
        client.has_issue_comment_containing.assert_not_called()
        client.comment.assert_not_called()

    @pytest.mark.parametrize("veto", ["draft", "hold-merge"])
    def test_reminder_deduplication_preserves_existing_vetoes(self, reminder_api, veto):
        client, state, _ = reminder_api
        pr = _make_pr(labels=["risk:r2"])
        pr.created_at = time.time() - 31 * 86400
        if veto == "draft":
            pr.draft = True
        else:
            pr.labels.append(veto)

        assert self.process(client, pr) == "skipped"
        assert state["comments"] == state["pages"] == []


class TestMergeFailureHelpers:
    def test_merge_failure_comment_distinguishes_conflict_vs_permission(self) -> None:
        conflict = sla._merge_failure_comment("conflict")
        permission = sla._merge_failure_comment("permission")
        assert "合并冲突" in conflict
        assert "非权限问题" in conflict
        assert "权限不足" in permission
        assert conflict.startswith(sla.MERGE_FAIL_COMMENT_MARKER)
        assert permission.startswith(sla.MERGE_FAIL_COMMENT_MARKER)


# =====================================================================
# list_regular_prs 测试（通过 mock client）
# =====================================================================


class TestListRegularPrs:
    def test_excludes_ai_self_heal_and_ai_generated_labels(self) -> None:
        # 构造真实 GitHubClient（不连网），mock 内部 client.get
        client = sla.GitHubClient.__new__(sla.GitHubClient)
        client.repo = "test/repo"
        client.token = "fake-token"

        # 模拟分页：第一页返回 3 条（含 1 个 ai-self-heal 和 1 个 ai-generated），第二页空
        page1 = [
            {
                "number": 1,
                "title": "regular PR",
                "html_url": "https://github.com/test/repo/pull/1",
                "head": {"ref": "feature/1", "sha": "sha-1"},
                "created_at": "2026-07-20T10:00:00Z",
                "labels": [{"name": "enhancement"}],
                "changed_files": 2,
                "additions": 10,
                "deletions": 1,
                "user": {"login": "octocat"},
            },
            {
                "number": 2,
                "title": "ai-self-heal PR",
                "html_url": "https://github.com/test/repo/pull/2",
                "head": {"ref": "autonomy/self-heal-x", "sha": "sha-2"},
                "created_at": "2026-07-20T11:00:00Z",
                "labels": [{"name": "ai-self-heal"}, {"name": "risk:r0"}],
                "changed_files": 1,
                "additions": 2,
                "deletions": 1,
                "user": {"login": "github-actions[bot]"},
            },
            {
                "number": 3,
                "title": "ai-generated PR",
                "html_url": "https://github.com/test/repo/pull/3",
                "head": {"ref": "ai-impl/x", "sha": "sha-3"},
                "created_at": "2026-07-20T12:00:00Z",
                "labels": [{"name": "ai-generated"}],
                "changed_files": 3,
                "additions": 50,
                "deletions": 0,
                "user": {"login": "github-actions[bot]"},
            },
        ]
        # 第二页空 → 触发 break
        page2: list[dict] = []

        mock_http = MagicMock()
        resp1 = MagicMock()
        resp1.status_code = 200
        resp1.raise_for_status.return_value = None
        resp1.json.return_value = page1
        resp2 = MagicMock()
        resp2.status_code = 200
        resp2.raise_for_status.return_value = None
        resp2.json.return_value = page2
        mock_http.get.side_effect = [resp1, resp2]
        client.client = mock_http

        prs = client.list_regular_prs()
        # 仅保留 #1（普通 PR），排除 #2 #3
        numbers = [p.number for p in prs]
        assert numbers == [1]
        assert prs[0].kind == "regular"
        assert prs[0].author == "octocat"
        assert prs[0].head_sha == "sha-1"

    def test_empty_repo_returns_empty_list(self) -> None:
        client = sla.GitHubClient.__new__(sla.GitHubClient)
        client.repo = "test/repo"
        client.token = "fake-token"

        mock_http = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = []
        mock_http.get.return_value = resp
        client.client = mock_http

        prs = client.list_regular_prs()
        assert prs == []


# =====================================================================
# get_workflow_run_conclusion 测试
# =====================================================================


def _make_real_client() -> sla.GitHubClient:
    """构造真实 GitHubClient（不连网），caller 自行 mock client.client。"""
    client = sla.GitHubClient.__new__(sla.GitHubClient)
    client.repo = "test/repo"
    client.token = "fake-token"
    client.branch_update_client = None
    client.workflow_dispatch_client = None
    client.require_independent_workflow_dispatch = False
    return client


class TestGetWorkflowRunConclusion:
    def test_no_head_sha_returns_false(self) -> None:
        client = _make_real_client()
        client.client = MagicMock()
        passed, reason = client.get_workflow_run_conclusion("", "AI Review")
        assert passed is False
        assert reason == "no_head_sha"
        # 没 head_sha 时不该发 API 请求
        client.client.get.assert_not_called()

    def test_no_workflow_runs_for_sha(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"workflow_runs": []}
        mock_http.get.return_value = resp
        client.client = mock_http

        passed, reason = client.get_workflow_run_conclusion("d" * 40, "AI Review")
        assert passed is False
        assert "no_workflow_run" in reason

    def test_workflow_not_completed(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "workflow_runs": [
                {
                    "id": 1,
                    "name": "AI Review",
                    "head_sha": "d" * 40,
                    "event": "pull_request",
                    "path": sla.AI_REVIEW_WORKFLOW_PATH,
                    "status": "in_progress",
                    "conclusion": None,
                    "created_at": "2026-07-20T10:00:00Z",
                }
            ]
        }
        mock_http.get.return_value = resp
        client.client = mock_http

        passed, reason = client.get_workflow_run_conclusion("d" * 40, "AI Review")
        assert passed is False
        assert "workflow_not_completed" in reason

    def test_workflow_failed(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "workflow_runs": [
                {
                    "id": 1,
                    "name": "AI Review",
                    "head_sha": "d" * 40,
                    "event": "pull_request",
                    "path": sla.AI_REVIEW_WORKFLOW_PATH,
                    "status": "completed",
                    "conclusion": "failure",
                    "created_at": "2026-07-20T10:00:00Z",
                }
            ]
        }
        mock_http.get.return_value = resp
        client.client = mock_http

        passed, reason = client.get_workflow_run_conclusion("d" * 40, "AI Review")
        assert passed is False
        assert "workflow_failed" in reason
        assert "failure" in reason

    def test_workflow_success(self) -> None:
        client, mock_http, resp, passed, reason = _shared_setup_case_0(
            case_value_1="Other Workflow", case_value_2="success"
        )
        assert passed is True
        assert reason == "ok"

    def test_api_error_returns_false(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        resp = MagicMock()
        resp.status_code = 500
        mock_http.get.return_value = resp
        client.client = mock_http

        passed, reason = client.get_workflow_run_conclusion("d" * 40, "AI Review")
        assert passed is False
        assert "workflow_runs_api_error_500" in reason

    def test_picks_latest_run_by_created_at(self) -> None:
        # 新 run failure，旧 run success，应取新的 failure
        client, mock_http, resp, passed, reason = _shared_setup_case_0(
            case_value_1="AI Review", case_value_2="failure"
        )
        assert passed is False
        assert "failure" in reason


# =====================================================================
# merge + workflow_dispatch API contract tests
# =====================================================================


class TestMergeAndDispatchApi:
    @pytest.mark.parametrize("repo", ["xcagi/XCMAX", "42433422/XCMAX", "test/repo"])
    def test_retired_close_api_cannot_write_or_claim_success(self, capsys, repo) -> None:
        client = _make_real_client()
        client.repo = repo
        client.client = MagicMock()
        client.client.patch.return_value.status_code = 200

        assert client.close_pr(42) is False
        assert client.client.mock_calls == []
        assert "BLOCKED PR #42" in capsys.readouterr().err

    def test_current_organization_cannot_merge_outside_ordered_window(self, monkeypatch) -> None:
        client = _make_real_client()
        client.repo = "xcagi/XCMAX"
        client.client = MagicMock()
        monkeypatch.setattr(sla, "integration_window_open", lambda: False)

        assert client.merge_pr(42, expected_head_sha="d" * 40) == (
            False,
            sla.WINDOW_CLOSED,
            "",
        )
        client.client.put.assert_not_called()

    @pytest.mark.parametrize("repo", ["xcagi/XCMAX", "42433422/XCMAX"])
    def test_repository_alias_requires_same_github_id(self, repo) -> None:
        client = _make_real_client()
        client.repo = repo
        client.client = MagicMock()
        response = client.client.get.return_value
        response.status_code = 200
        response.json.return_value = {"id": 1262665373, "full_name": "xcagi/XCMAX"}

        assert client.verify_managed_repository() == (True, "ok")
        assert client.repo == "xcagi/XCMAX"
        client.client.get.assert_called_once_with(f"https://api.github.com/repos/{repo}")

    @pytest.mark.parametrize("repo", ["xcagi/XCMAX", "42433422/XCMAX"])
    @pytest.mark.parametrize(
        "metadata",
        [
            {},
            [],
            {"id": True, "full_name": "xcagi/XCMAX"},
            {"id": 99, "full_name": "xcagi/XCMAX"},
            {"id": 1262665373, "full_name": "other/XCMAX"},
        ],
    )
    def test_reused_or_unproven_repository_name_cannot_authorize_merge(
        self, monkeypatch, repo, metadata
    ) -> None:
        client = _make_real_client()
        client.repo = repo
        client.client = MagicMock()
        response = client.client.get.return_value
        response.status_code = 200
        response.json.return_value = metadata
        monkeypatch.setattr(sla, "integration_window_open", lambda: True)

        assert client.merge_pr(42, expected_head_sha="d" * 40) == (
            False,
            "repository_identity_mismatch",
            "",
        )
        client.client.put.assert_not_called()

    @pytest.mark.parametrize("status", [403, 429, 503])
    def test_repository_lookup_failure_cannot_authorize_merge(self, monkeypatch, status) -> None:
        client = _make_real_client()
        client.repo = "42433422/XCMAX"
        client.client = MagicMock()
        client.client.get.return_value.status_code = status
        monkeypatch.setattr(sla, "integration_window_open", lambda: True)

        assert client.merge_pr(42, expected_head_sha="d" * 40) == (
            False,
            f"repository_identity_unavailable:http_{status}",
            "",
        )
        client.client.put.assert_not_called()

    def test_lost_repository_lookup_response_never_falls_back_to_generic_merge(
        self, monkeypatch
    ) -> None:
        client = _make_real_client()
        client.repo = "42433422/XCMAX"
        client.client = MagicMock()
        client.client.get.side_effect = sla.httpx.ReadTimeout("metadata response lost")
        monkeypatch.setattr(sla, "integration_window_open", lambda: True)

        assert client.merge_pr(42, expected_head_sha="d" * 40) == (
            False,
            "repository_identity_unavailable:ReadTimeout",
            "",
        )
        client.client.put.assert_not_called()

    def test_merge_rechecks_identity_after_previous_success(self, monkeypatch) -> None:
        client = _make_real_client()
        client.repo = "42433422/XCMAX"
        client.client = MagicMock()
        response = client.client.get.return_value
        response.status_code = 200
        response.json.side_effect = [
            {"id": 1262665373, "full_name": "xcagi/XCMAX"},
            {"id": 99, "full_name": "xcagi/XCMAX"},
        ]
        monkeypatch.setattr(sla, "integration_window_open", lambda: True)

        assert client.verify_managed_repository() == (True, "ok")
        assert client.merge_pr(42, expected_head_sha="d" * 40) == (
            False,
            "repository_identity_mismatch",
            "",
        )
        assert client.client.get.call_count == 2
        client.client.put.assert_not_called()

    def test_merge_uses_verified_canonical_endpoint(self, monkeypatch) -> None:
        from scripts.ci import para_pr_integration

        client = _make_real_client()
        client.repo = "42433422/XCMAX"
        client.client = MagicMock()
        client.client.get.return_value.status_code = 200
        client.client.get.return_value.json.return_value = {
            "id": 1262665373,
            "full_name": "xcagi/XCMAX",
        }
        client.client.put.return_value.status_code = 200
        client.client.put.return_value.json.return_value = {"merged": True, "sha": "c" * 40}
        monkeypatch.setattr(sla, "integration_window_open", lambda: True)
        # This test isolates canonical routing; real lease negatives live in
        # test_para_pr_integration.py and remain mandatory for managed writes.
        lease_check = MagicMock(return_value=(True, "ok"))
        monkeypatch.setattr(para_pr_integration, "check_integration_lease", lease_check)

        assert client.merge_pr(42, expected_head_sha="d" * 40) == (True, "ok", "c" * 40)
        lease_check.assert_called_once_with(42, "d" * 40)
        client.client.put.assert_called_once_with(
            "https://api.github.com/repos/xcagi/XCMAX/pulls/42/merge",
            json={"merge_method": "squash", "sha": "d" * 40},
        )

    def test_workflow_requires_independent_post_merge_dispatch_token(self) -> None:
        workflow = (FHD_ROOT / ".github" / "workflows" / "ai-self-heal-auto-merge.yml").read_text(
            encoding="utf-8"
        )

        assert "WORKFLOW_DISPATCH_TOKEN: ${{ secrets.CI_COMMIT_TOKEN }}" in workflow
        assert 'REQUIRE_INDEPENDENT_WORKFLOW_DISPATCH_TOKEN: "1"' in workflow

    def test_mergeability_reports_behind_state(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "mergeable": True,
            "mergeable_state": "behind",
        }
        mock_http.get.return_value = response
        client.client = mock_http

        assert client.get_pr_mergeability(42) == (True, "behind")

    def test_mergeability_retries_transient_unknown_until_behind(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        unknown = MagicMock()
        unknown.status_code = 200
        unknown.json.return_value = {
            "mergeable": None,
            "mergeable_state": "unknown",
        }
        behind = MagicMock()
        behind.status_code = 200
        behind.json.return_value = {
            "mergeable": True,
            "mergeable_state": "behind",
        }
        mock_http.get.side_effect = [unknown, behind]
        client.client = mock_http
        sleep = MagicMock()
        monkeypatch.setattr(sla, "MERGEABILITY_POLL_ATTEMPTS", 3)
        monkeypatch.setattr(sla, "MERGEABILITY_POLL_BASE_SECONDS", 0.25)
        monkeypatch.setattr(sla.time, "sleep", sleep)

        assert client.get_pr_mergeability(42) == (True, "behind")
        assert mock_http.get.call_count == 2
        sleep.assert_called_once_with(0.25)

    def test_mergeability_unknown_retry_is_bounded_and_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        unknown = MagicMock()
        unknown.status_code = 200
        unknown.json.return_value = {
            "mergeable": None,
            "mergeable_state": "unknown",
        }
        mock_http.get.return_value = unknown
        client.client = mock_http
        sleep = MagicMock()
        monkeypatch.setattr(sla, "MERGEABILITY_POLL_ATTEMPTS", 3)
        monkeypatch.setattr(sla, "MERGEABILITY_POLL_BASE_SECONDS", 0.25)
        monkeypatch.setattr(sla.time, "sleep", sleep)

        assert client.get_pr_mergeability(42) == (
            None,
            "unknown_after_3_attempts",
        )
        assert mock_http.get.call_count == 3
        assert [call.args[0] for call in sleep.call_args_list] == [0.25, 0.5]

    def test_update_branch_sends_expected_head_sha(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        response = MagicMock()
        response.status_code = 202
        mock_http.put.return_value = response
        client.client = mock_http
        client.branch_update_client = mock_http

        assert client.update_pr_branch(42, "d" * 40) == (True, "ok")
        mock_http.put.assert_called_once_with(
            "https://api.github.com/repos/test/repo/pulls/42/update-branch",
            json={"expected_head_sha": "d" * 40},
        )

    def test_update_branch_without_dedicated_token_fails_closed(self) -> None:
        client = _make_real_client()
        client.client = MagicMock()

        assert client.update_pr_branch(42, "d" * 40) == (
            False,
            "branch_update_token_missing",
        )
        client.client.put.assert_not_called()

    def test_merge_returns_exact_sha_from_github(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"merged": True, "sha": "c" * 40}
        mock_http.put.return_value = response
        client.client = mock_http

        assert client.merge_pr(42, expected_head_sha="d" * 40, method="squash") == (
            True,
            "ok",
            "c" * 40,
        )
        mock_http.put.assert_called_once_with(
            "https://api.github.com/repos/test/repo/pulls/42/merge",
            json={"merge_method": "squash", "sha": "d" * 40},
        )

    def test_dispatch_posts_ref_and_inputs(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        response = MagicMock()
        response.status_code = 204
        mock_http.post.return_value = response
        client.client = mock_http

        result = client.dispatch_workflow(
            "fhd-ci-cd.yml",
            ref="main",
            inputs={"push_to_cvm": "true"},
        )

        assert result == (True, "accepted", 0)
        mock_http.post.assert_called_once_with(
            "https://api.github.com/repos/test/repo/actions/workflows/fhd-ci-cd.yml/dispatches",
            json={
                "ref": "main",
                "return_run_details": True,
                "inputs": {"push_to_cvm": "true"},
            },
        )

    def test_dispatch_uses_independent_token_client_for_downstream_cd(self) -> None:
        client = _make_real_client()
        primary = MagicMock()
        dispatch = MagicMock()
        response = MagicMock()
        response.status_code = 204
        dispatch.post.return_value = response
        client.client = primary
        client.workflow_dispatch_client = dispatch
        client.require_independent_workflow_dispatch = True

        result = client.dispatch_workflow("modstore-ci-backend-python.yml")

        assert result == (True, "accepted", 0)
        dispatch.post.assert_called_once_with(
            "https://api.github.com/repos/test/repo/actions/workflows/"
            "modstore-ci-backend-python.yml/dispatches",
            json={"ref": "main", "return_run_details": True},
        )
        primary.post.assert_not_called()

    def test_dispatch_fails_closed_when_independent_token_is_required(self) -> None:
        client = _make_real_client()
        client.client = MagicMock()
        client.require_independent_workflow_dispatch = True

        assert client.dispatch_workflow("modstore-ci-backend-python.yml") == (
            False,
            "workflow_dispatch_token_missing",
            0,
        )
        client.client.post.assert_not_called()

    def test_dispatch_failure_preserves_api_reason(self) -> None:
        client = _make_real_client()
        mock_http = MagicMock()
        response = MagicMock()
        response.status_code = 403
        response.json.return_value = {"message": "Resource not accessible by integration"}
        mock_http.post.return_value = response
        client.client = mock_http

        ok, reason, run_id = client.dispatch_workflow("fhd-ci-cd.yml")

        assert ok is False
        assert reason == "http_403:Resource not accessible by integration"


# =====================================================================
# main 测试（端到端，mock GitHubClient）
# =====================================================================


class TestMainScanRegularPrs:
    def test_current_organization_never_falls_back_to_unordered_merge(self, monkeypatch) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "fake")
        monkeypatch.setenv("GITHUB_REPOSITORY", "xcagi/XCMAX")
        monkeypatch.setenv(sla.QUEUE_VARIABLE, "[]")
        monkeypatch.setattr(sla, "load_trusted_authors", lambda _: ["octocat"])
        monkeypatch.setattr(sla, "_append_stale", MagicMock())
        client = _mock_client()
        client.repo = "xcagi/XCMAX"
        client.list_self_heal_prs.return_value = []
        client.list_pending_deliveries.return_value = []
        client.list_regular_prs.return_value = [_make_pr()]
        ordered = MagicMock(return_value=True)
        monkeypatch.setattr(sla, "process_integration_queue", ordered)
        monkeypatch.setattr(sla, "GitHubClient", lambda *_: client)

        assert sla.main(["--scan-regular-prs"]) == 0
        ordered.assert_called_once()
        assert ordered.call_args.args[0] == {}
        client.list_regular_prs.assert_not_called()
        client.merge_pr.assert_not_called()

    @pytest.mark.parametrize("repo", ["xcagi/XCMAX", "42433422/XCMAX"])
    def test_unverified_repository_blocks_before_any_recovery_or_dispatch(
        self, monkeypatch, repo
    ) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "fake")
        monkeypatch.setenv("GITHUB_REPOSITORY", repo)
        client = _mock_client()
        client.repo = repo
        client.verify_managed_repository.return_value = (False, "repository_identity_mismatch")
        monkeypatch.setattr(sla, "GitHubClient", lambda *_: client)

        assert sla.main(["--scan-regular-prs"]) == 1
        client.list_pending_deliveries.assert_not_called()
        client.list_regular_prs.assert_not_called()
        client.list_self_heal_prs.assert_not_called()
        client.merge_pr.assert_not_called()

    def test_scan_regular_prs_disabled_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 不传 --scan-regular-prs 时，不调用 list_regular_prs
        monkeypatch.setenv("GITHUB_TOKEN", "fake")
        monkeypatch.setenv("GITHUB_REPOSITORY", "test/repo")

        created_client = MagicMock(spec=sla.GitHubClient)
        created_client.list_self_heal_prs.return_value = []
        created_client.list_regular_prs.return_value = []
        monkeypatch.setattr(sla, "GitHubClient", lambda repo, token: created_client)

        rc = sla.main([])
        assert rc == 0
        created_client.list_self_heal_prs.assert_called_once()
        created_client.list_regular_prs.assert_not_called()

    def test_scan_regular_prs_enabled_with_empty_allowlist_skips(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "fake")
        monkeypatch.setenv("GITHUB_REPOSITORY", "test/repo")

        # allowlist 文件不存在 → trusted_authors 空 → 跳过普通 PR 扫描
        empty_path = tmp_path / "missing.yaml"

        created_client = MagicMock(spec=sla.GitHubClient)
        created_client.list_self_heal_prs.return_value = []
        created_client.list_regular_prs.return_value = []
        monkeypatch.setattr(sla, "GitHubClient", lambda repo, token: created_client)

        rc = sla.main(["--scan-regular-prs", "--allowlist-path", str(empty_path)])
        assert rc == 0
        # allowlist 为空，不调用 list_regular_prs
        created_client.list_regular_prs.assert_not_called()

    def test_scan_regular_prs_processes_regular_prs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "fake")
        monkeypatch.setenv("GITHUB_REPOSITORY", "test/repo")
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")

        # 构造一个 allowlist 文件
        allowlist = tmp_path / "allowlist.yaml"
        allowlist.write_text(
            "enabled: true\ntrusted_authors:\n  - octocat\n",
            encoding="utf-8",
        )

        pr = sla.PRInfo(
            number=42,
            title="test",
            url="https://github.com/test/repo/pull/42",
            head_branch="feature/x",
            created_at=time.time(),
            labels=["ai-review: passed"],
            changed_files=2,
            additions=10,
            deletions=2,
            kind="regular",
            author="octocat",
            head_sha="e" * 40,
        )

        created_client = _mock_client()
        created_client.list_self_heal_prs.return_value = []
        created_client.list_regular_prs.return_value = [pr]
        created_client.get_pr_check_runs.return_value = (True, "ok")
        created_client.get_workflow_run_conclusion.return_value = (True, "ok")
        created_client.get_pr_head_sha.return_value = "e" * 40
        created_client.merge_pr.return_value = (True, "ok", "a" * 40)
        created_client.get_pr_mergeability.return_value = (True, "ok")
        created_client.check_merge_snapshot.return_value = (True, "ok")
        created_client.reconcile_delivery.return_value = "pending"
        created_client.dispatch_workflow.return_value = (True, "ok")
        created_client.comment.return_value = True
        monkeypatch.setattr(sla, "GitHubClient", lambda repo, token: created_client)

        rc = sla.main(["--scan-regular-prs", "--allowlist-path", str(allowlist)])
        assert rc == 0
        created_client.list_regular_prs.assert_called_once()
        created_client.merge_pr.assert_called_once_with(
            42, expected_head_sha="e" * 40, method="squash"
        )

    def test_post_merge_dispatch_failure_makes_workflow_fail(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "fake")
        monkeypatch.setenv("GITHUB_REPOSITORY", "test/repo")
        monkeypatch.setattr(sla, "METRICS_DIR", tmp_path)
        monkeypatch.setattr(sla, "STALE_JSONL", tmp_path / "stale.jsonl")

        allowlist = tmp_path / "allowlist.yaml"
        allowlist.write_text(
            "enabled: true\ntrusted_authors:\n  - octocat\n",
            encoding="utf-8",
        )
        pr = _make_pr(number=43, labels=["ai-review: passed"], author="octocat")
        created_client = _mock_client()
        created_client.list_self_heal_prs.return_value = []
        created_client.list_regular_prs.return_value = [pr]
        created_client.reconcile_delivery.return_value = "dispatch_failed"
        monkeypatch.setattr(sla, "GitHubClient", lambda repo, token: created_client)

        rc = sla.main(["--scan-regular-prs", "--allowlist-path", str(allowlist)])

        assert rc == 1
