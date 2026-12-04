"""Owned attachment preparation stays a fixed preview before the single runtime."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.application import attachment_evidence as module
from app.application.attachment_artifacts.models import ArtifactRecord, ArtifactScope, SheetInfo
from app.application.attachment_artifacts.store import ArtifactStore
from app.application.attachment_artifacts.tools import execute_tool as real_execute_tool

ARTIFACT_ID = "a1b2c3d4e5f6a7b8"
SCOPE = ArtifactScope(owner_user_id="101", tenant_id="7")


@pytest.fixture()
def store(tmp_path: Path) -> ArtifactStore:
    artifact_store = ArtifactStore(tmp_path, scope=SCOPE)
    artifact_store.save(
        ArtifactRecord(
            id=ARTIFACT_ID,
            name="订单.xlsx",
            suffix=".xlsx",
            size=128,
            sha1=ARTIFACT_ID,
            created_at="2026-11-15T10:00:00",
            sheets=[
                SheetInfo(
                    name="订单",
                    columns=["单号", "客户", "金额"],
                    row_count=2,
                    rows_preview=[["A001", "张三", "120"]],
                    rows=[["A001", "张三", "120"], ["A002", "李四", "80"]],
                )
            ],
        )
    )
    return artifact_store


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XCAGI_ATTACHMENT_EVIDENCE", "1")


async def test_attachment_preview_does_not_plan_or_dispatch_tools(monkeypatch, store):
    calls = []

    async def plan(*args, **kwargs):
        calls.append("model")
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "calls": [
                                    {
                                        "tool": "describe_attachment",
                                        "args": {"artifact_id": ARTIFACT_ID},
                                    }
                                ]
                            }
                        )
                    }
                }
            ]
        }

    def dispatch(name, args, artifact_store):
        calls.append("tool")
        return real_execute_tool(name, args, artifact_store)

    # Patch both provider boundaries and the former local aliases. Restoring the
    # old pre-planner must fail this test even though its exceptions are swallowed.
    monkeypatch.setattr("app.infrastructure.llm.invoke.chat_completion_openai_format", plan)
    monkeypatch.setattr("app.application.attachment_artifacts.tools.execute_tool", dispatch)
    monkeypatch.setattr(module, "chat_completion_openai_format", plan, raising=False)
    monkeypatch.setattr(module, "execute_tool", dispatch, raising=False)
    first = await module.collect_evidence("显示概览", [ARTIFACT_ID], store=store)
    second = await module.collect_evidence(
        '统计"金额"合计并搜索120至200', [ARTIFACT_ID], store=store
    )
    assert calls == [], "attachment preparation must not select or execute tools before the kernel"
    assert first == second
    assert first["manifest"] == [{"id": ARTIFACT_ID, "name": "订单.xlsx", "suffix": ".xlsx"}]
    assert first["trace"] == []


async def test_no_artifact_ids_returns_empty(store) -> None:
    assert await module.collect_evidence("看表", [], store=store) == {
        "evidence": "",
        "trace": [],
        "artifacts": [],
    }
    assert await module.collect_evidence("看表", [ARTIFACT_ID], store=None) == {
        "evidence": "",
        "trace": [],
        "artifacts": [],
    }


async def test_fixed_preview_keeps_owned_rows_and_explicit_partial_coverage(store) -> None:
    result = await module.collect_evidence("这个表里有什么", [ARTIFACT_ID], store=store)
    assert "【工件 订单.xlsx / 预览】" in result["evidence"]
    preview = json.loads(result["evidence"].split("\n", 1)[1])
    assert preview["sheets"] == [
        {
            "name": "订单",
            "columns": ["单号", "客户", "金额"],
            "row_count": 2,
            "rows_preview": [["A001", "张三", "120"]],
            "truncated": True,
        }
    ]
    assert "A002" not in result["evidence"]
    assert result["artifacts"] == [ARTIFACT_ID]
    assert result["trace"] == []


async def test_unreadable_record_keeps_other_owned_previews(monkeypatch, store) -> None:
    original = store.get

    def read(artifact_id):
        if artifact_id == "broken":
            raise OSError("unavailable record")
        return original(artifact_id)

    monkeypatch.setattr(store, "get", read)
    result = await module.collect_evidence("看看数据", ["broken", ARTIFACT_ID], store=store)
    assert result["artifacts"] == [ARTIFACT_ID]
    assert "A001" in result["evidence"]


async def test_evidence_truncated_to_max_chars(store) -> None:
    result = await module.collect_evidence("看看数据", [ARTIFACT_ID], store=store, max_chars=30)
    assert result["evidence"]
    assert len(result["evidence"]) <= 30


async def test_switch_off_keeps_only_owned_attachment_manifest(monkeypatch, store) -> None:
    monkeypatch.setenv("XCAGI_ATTACHMENT_EVIDENCE", "off")
    result = await module.collect_evidence("看看数据", [ARTIFACT_ID], store=store)
    assert result == {
        "evidence": "",
        "trace": [],
        "artifacts": [],
        "manifest": [{"id": ARTIFACT_ID, "name": "订单.xlsx", "suffix": ".xlsx"}],
    }
    assert module.evidence_enabled() is False


@pytest.mark.parametrize(
    "scope",
    [
        ArtifactScope(owner_user_id="202", tenant_id="7"),
        ArtifactScope(owner_user_id="101", tenant_id="8"),
        ArtifactScope(owner_user_id="101", tenant_id="7", mod_id="other-mod"),
        ArtifactScope(owner_user_id="101", tenant_id="7", conversation_id="other-turn"),
    ],
)
async def test_foreign_artifact_id_is_never_read(tmp_path, scope) -> None:
    foreign = ArtifactStore(tmp_path, scope=scope)
    foreign.save(
        ArtifactRecord(
            id=ARTIFACT_ID,
            name="别人的订单.xlsx",
            suffix=".xlsx",
            size=128,
            sha1=ARTIFACT_ID,
            created_at="2026-11-15T10:00:00",
        )
    )
    current = ArtifactStore(tmp_path, scope=SCOPE)
    result = await module.collect_evidence("看看这个表", [ARTIFACT_ID], store=current)
    assert result == {"evidence": "", "trace": [], "artifacts": []}


def test_evidence_system_block_text() -> None:
    assert module.evidence_system_block("") == ""
    block = module.evidence_system_block("【工件 订单.xlsx / 预览】金额 120")
    assert "不要编造" in block
    assert "只依据该证据中的数字作答" in block
    assert "不代表已读取完整文件" in block
    assert "不能据预览作全量统计" in block


async def test_list_evidence_only_includes_this_turns_artifacts(store):
    old_id = "a" * 40
    store.save(
        ArtifactRecord(
            id=old_id,
            name="上一轮.xlsx",
            suffix=".xlsx",
            size=1,
            sha1=old_id,
            created_at="2026-11-15T10:00:00",
        )
    )
    result = await module.collect_evidence("导入", [ARTIFACT_ID, ARTIFACT_ID], store=store)
    assert [item["id"] for item in result["manifest"]] == [ARTIFACT_ID]
    assert result["artifacts"] == [ARTIFACT_ID]
    assert "订单.xlsx" in result["evidence"]
    assert "上一轮.xlsx" not in result["evidence"]
