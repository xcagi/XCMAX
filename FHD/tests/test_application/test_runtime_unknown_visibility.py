"""运行时未知结果不能吞掉已完成内容；目录列举不应写拒绝审计。"""

from __future__ import annotations

import app.utils.logging.audit_logger as audit_logger
from app.application.agent_orchestrator import tool_permission as tp
from app.domain.task_lifecycle.agent_runtime_results import classify_runtime_result


def test_catalog_listing_skips_per_tool_denial_audit(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(audit_logger, "audit_log", lambda *args, **kwargs: calls.append(args))
    context = {"user_id": "2", "task_id": "t", "tenant_id": 1}

    def deny() -> None:
        tp._denial(
            "tool_permission_denied",
            "x",
            context=context,
            tool_id="hidden_tool",
            action="run",
            reason="permission_denied",
        )

    deny()
    assert len(calls) == 1
    with tp.catalog_listing():
        deny()
    assert len(calls) == 1


def test_static_tool_catalog_avoids_authorization_and_is_cached(monkeypatch):
    from app.application.agent_orchestrator import tool_spec
    from app.infrastructure.xiaox import tools as xi

    builds: list[int] = []
    original = tool_spec.build_tool_specs_v2

    def counted():
        builds.append(1)
        return original()

    monkeypatch.setattr(tool_spec, "build_tool_specs_v2", counted)
    monkeypatch.setattr(xi, "_STATIC_TOOL_DEFINITIONS", ((), []))

    first = xi._static_tool_definitions()
    second = xi._static_tool_definitions()

    assert first is second
    assert len(first) == 11
    assert builds


def test_unknown_result_keeps_interrupted_reply_visible():
    result = {"output": "16 个文件结构已核对，等待写入确认。"}
    metadata = {"model_requests": {"model_1": {"state": "reserved"}}}

    status = classify_runtime_result(result, [], metadata, "auto", "completed")

    assert status == "blocked"
    assert result["reconciliation_required"] is True
    assert result["output"].startswith("执行或模型计量结果尚未确定")
    assert "中断前模型答复" in result["output"]
    assert "16 个文件结构已核对" in result["output"]
