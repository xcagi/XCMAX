"""统一 Agent Runtime 主链路收口测试：编排 / 计费 / 记忆 / RAG 四接缝。

覆盖：
- pipeline 内核：hooks 开关、usage 提取、计量入账、知识召回、终态记忆回写
- agent_orchestrator 接线：memory_recall → run.memory_references、
  知识召回 RetrievalCall、终态 runtime.memory_writeback 事件
- planner_llm_gateway 计量（source=agent_planner）
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.application.agent_runtime.pipeline import (
    agent_runtime_hooks_enabled,
    completion_usage,
    meter_llm_call,
    recall_knowledge_context,
    remember_run_outcome,
)
from app.mod_sdk import mod_employee_llm
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture(autouse=True)
def _isolated_agent_usage_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "model_usage_ledger.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.delenv("MODEL_USAGE_WALLET_REQUIRED", raising=False)
    monkeypatch.delenv("XCAGI_AGENT_RUNTIME_HOOKS", raising=False)
    monkeypatch.delenv("XCAGI_RAG_ENABLED", raising=False)


def _read_ledger(tmp_path):
    from app.infrastructure.billing.model_usage import list_model_usage_entries

    return list_model_usage_entries(limit=1000)


class TestAgentRuntimeHooksSwitch:
    def test_default_off(self):
        assert agent_runtime_hooks_enabled() is False

    @pytest.mark.parametrize("raw", ["1", "true", "YES", "on"])
    def test_explicit_on(self, monkeypatch, raw):
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", raw)
        assert agent_runtime_hooks_enabled() is True

    @pytest.mark.parametrize("raw", ["0", "false", "off", "", "garbage"])
    def test_explicit_off_or_garbage(self, monkeypatch, raw):
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", raw)
        assert agent_runtime_hooks_enabled() is False

    @pytest.mark.parametrize("raw", [" 1 ", "TRUE", "On", "True"])
    def test_on_tolerates_whitespace_and_case(self, monkeypatch, raw):
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", raw)
        assert agent_runtime_hooks_enabled() is True

    @pytest.mark.parametrize("raw", [" 0 ", "enabled", "2", "OFF"])
    def test_off_rejects_lookalike_values(self, monkeypatch, raw):
        # 仅精确匹配 on 集合才放行，形近值一律关闭（fail-closed）
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", raw)
        assert agent_runtime_hooks_enabled() is False

    def test_gate_is_read_live_not_cached(self, monkeypatch):
        # 灰度切换无需重启进程：每次调用都实时读 env
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
        assert agent_runtime_hooks_enabled() is True
        monkeypatch.delenv("XCAGI_AGENT_RUNTIME_HOOKS")
        assert agent_runtime_hooks_enabled() is False
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
        assert agent_runtime_hooks_enabled() is True


class TestHooksGatePipelineContracts:
    """门控边界契约：pipeline 原语自身不读开关，灰度决策只存在于接缝调用方。"""

    def test_recall_primitive_does_not_self_gate(self, monkeypatch):
        monkeypatch.delenv("XCAGI_AGENT_RUNTIME_HOOKS", raising=False)
        result = recall_knowledge_context(query="q", dataset_id="")
        assert result["status"] == "skipped"

    def test_remember_primitive_does_not_self_gate(self, monkeypatch):
        monkeypatch.delenv("XCAGI_AGENT_RUNTIME_HOOKS", raising=False)
        with (
            patch(
                "app.domain.shared_services.conversation_service.ConversationService",
                lambda: MagicMock(),
            ),
            patch(
                "app.application.user_memory_vector_app_service."
                "get_user_memory_vector_ingest_app_service",
                lambda: MagicMock(
                    **{"ingest_chunks.return_value": {"success": True, "written": 1}}
                ),
            ),
        ):
            assert (
                remember_run_outcome(user_id="u1", task="t", summary="s", session_id="s1") is True
            )


class TestCompletionUsage:
    def test_object_form(self):
        completion = MagicMock()
        completion.usage.prompt_tokens = 11
        completion.usage.completion_tokens = 7
        completion.usage.total_tokens = 18
        assert completion_usage(completion) == {
            "prompt_tokens": 11,
            "completion_tokens": 7,
            "total_tokens": 18,
        }

    def test_dict_form_and_total_fallback(self):
        payload = {"usage": {"prompt_tokens": 3, "completion_tokens": 4}}
        assert completion_usage(payload) == {
            "prompt_tokens": 3,
            "completion_tokens": 4,
            "total_tokens": 7,
        }

    def test_missing_usage(self):
        assert sum(completion_usage(MagicMock(spec=[])).values()) == 0
        assert sum(completion_usage({"model": "x"}).values()) == 0


class TestMeterLlmCall:
    def test_records_into_ledger(self, tmp_path):
        entry = meter_llm_call(
            source="employee_agent_loop",
            model="test-model",
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            metadata={"employee_id": "emp1"},
        )
        assert entry is not None
        assert entry["source"] == "employee_agent_loop"
        assert entry["total_tokens"] == 15
        entries = _read_ledger(tmp_path)
        assert len(entries) == 1
        assert entries[0]["usage_id"] == entry["usage_id"]

    def test_metering_not_gated_by_hooks_switch(self, tmp_path):
        # hooks 默认关，但计费必须始终生效（主链路硬接缝）
        assert agent_runtime_hooks_enabled() is False
        entry = meter_llm_call(
            source="agent_planner", model="m", usage={"prompt_tokens": 1, "completion_tokens": 1}
        )
        assert entry is not None
        assert len(_read_ledger(tmp_path)) == 1

    def test_failure_returns_none(self, monkeypatch):
        def _boom(**kwargs):
            raise OSError("ledger unavailable")

        monkeypatch.setattr("app.infrastructure.billing.model_usage.record_model_usage", _boom)
        assert meter_llm_call(source="agent_planner", model="m", usage={"total_tokens": 3}) is None


class TestRecallKnowledgeContext:
    def test_without_dataset_skipped(self):
        result = recall_knowledge_context(query="如何退货")
        assert result["status"] == "skipped"
        assert result["chunks"] == []

    def test_with_dataset_returns_chunks(self, monkeypatch):
        svc = MagicMock()
        svc.query.return_value = {
            "success": True,
            "chunks": [{"text": "7 天无理由退货", "score": 0.9}],
            "citations": [{"index": 1, "text": "7 天无理由退货"}],
        }
        monkeypatch.setattr(
            "app.application.dataset_rag_app_service.get_dataset_rag_app_service",
            lambda: svc,
        )
        result = recall_knowledge_context(query="退货政策", dataset_id="ds1", top_k=3)
        assert result["status"] == "completed"
        assert result["retriever"] == "dataset_rag"
        assert result["source"] == "ds1"
        assert result["chunks"] and result["citations"]
        svc.query.assert_called_once()

    def test_backend_failure_degrades(self, monkeypatch):
        def _boom():
            raise ConnectionError("dataset backend down")

        monkeypatch.setattr(
            "app.application.dataset_rag_app_service.get_dataset_rag_app_service",
            _boom,
        )
        result = recall_knowledge_context(query="q", dataset_id="ds1")
        assert result["status"] == "failed"
        assert result["chunks"] == []


class TestRememberRunOutcome:
    def test_writes_short_term_and_long_term(self, monkeypatch):
        saved = []
        ingested = []

        svc = MagicMock()
        svc.save_message.side_effect = lambda *a, **k: saved.append(a)
        monkeypatch.setattr(
            "app.domain.shared_services.conversation_service.ConversationService", lambda: svc
        )

        from app.application.user_memory_vector_app_service import UserMemoryVectorChunk

        ingest = MagicMock()
        ingest.ingest_chunks.side_effect = lambda user_id, chunks: (
            ingested.append((user_id, chunks)) or {"success": True, "written": len(chunks)}
        )
        monkeypatch.setattr(
            "app.application.user_memory_vector_app_service."
            "get_user_memory_vector_ingest_app_service",
            lambda: ingest,
        )

        ok = remember_run_outcome(
            user_id="u1",
            task="查产品库存",
            summary="查询完成，共 3 条",
            success=True,
            session_id="s1",
            metadata={"run_id": "run-1"},
        )
        assert ok is True
        assert len(saved) == 2  # user task + assistant summary
        assert ingested and ingested[0][0] == "u1"
        chunk: UserMemoryVectorChunk = ingested[0][1][0]
        assert chunk.content.startswith("[agent_run]")
        assert chunk.metadata["source"] == "agent_runtime"

    def test_empty_payload_returns_false(self):
        assert remember_run_outcome(user_id="u1", task="", summary="") is False

    def test_backend_failure_degrades_false(self, monkeypatch):
        svc = MagicMock()
        svc.save_message.side_effect = ConnectionError("db down")
        monkeypatch.setattr(
            "app.domain.shared_services.conversation_service.ConversationService", lambda: svc
        )
        monkeypatch.setattr(
            "app.application.user_memory_vector_app_service."
            "get_user_memory_vector_ingest_app_service",
            MagicMock(side_effect=ConnectionError("vector down")),
        )
        assert remember_run_outcome(user_id="u1", task="t", summary="s", session_id="s1") is False


class TestOrchestratorMainLinkWiring:
    def _build_orchestrator(self):
        from app.application.agent_orchestrator import AgentOrchestrator
        from app.application.agent_orchestrator.run_repository import (
            InMemoryAgentRunRepository,
        )

        return AgentOrchestrator(repository=InMemoryAgentRunRepository())

    def test_terminal_writeback_event_on_completed_run(self, monkeypatch):
        from tests.test_application.test_verified_result_feedback import verified_run

        orch = self._build_orchestrator()
        run = verified_run(monkeypatch)
        orch._repo.save(run)
        with (
            patch(
                "app.application.agent_runtime.pipeline.agent_runtime_hooks_enabled",
                return_value=True,
            ),
            patch(
                "app.application.agent_runtime.pipeline.remember_run_outcome",
                return_value=True,
            ) as mock_remember,
        ):
            orch._remember_run_outcome_for(run)

        mock_remember.assert_called_once()
        assert mock_remember.call_args.kwargs["success"] is True
        assert mock_remember.call_args.kwargs["summary"] == "Created A"
        assert mock_remember.call_args.kwargs["metadata"]["task_id"] == "task-original"
        assert mock_remember.call_args.kwargs["metadata"]["root_run_id"] == "root-original"
        assert any(e.event_type == "runtime.memory_writeback" for e in run.events)

    @pytest.mark.parametrize("caller_fills_root", [False, True])
    def test_partial_committed_task_skips_memory_without_changing_business_result(
        self, monkeypatch, caller_fills_root
    ):
        from tests.test_application.test_verified_result_feedback import verified_run

        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
        orch = self._build_orchestrator()
        run = verified_run(monkeypatch)
        run.metadata["task_context"].pop("root_run_id")
        orch._repo.save(run)
        before = orch._repo.get(run.run_id).to_dict()
        if caller_fills_root:
            run.metadata["task_context"]["root_run_id"] = "uncommitted-root"
        with patch(
            "app.application.agent_runtime.pipeline.remember_run_outcome", return_value=True
        ) as mock_remember:
            orch._remember_run_outcome_for(run)
        mock_remember.assert_not_called()
        assert run.events[-1].event_type == "runtime.memory_writeback"
        assert run.events[-1].data["remembered"] is False
        assert run.events[-1].data["reason"] == "source_task_identity_unavailable"
        assert "memory_feedback" not in run.metadata
        after = run.to_dict()
        for key in ("status", "error", "steps", "tool_calls", "final_output", "artifacts"):
            assert after[key] == before[key]
        assert orch._repo.get(run.run_id).to_dict() == before

    @pytest.mark.parametrize(
        "field,reason",
        [
            ("task_id", "result_not_verified"),
            ("root_run_id", "source_task_identity_changed"),
        ],
    )
    def test_uncommitted_task_identity_cannot_redirect_memory(self, monkeypatch, field, reason):
        from tests.test_application.test_verified_result_feedback import verified_run

        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
        orch = self._build_orchestrator()
        run = verified_run(monkeypatch)
        orch._repo.save(run)
        before = orch._repo.get(run.run_id).to_dict()
        run.metadata["task_context"][field] = "uncommitted-identity"
        with patch(
            "app.application.agent_runtime.pipeline.remember_run_outcome", return_value=True
        ) as mock_remember:
            orch._remember_run_outcome_for(run)
        mock_remember.assert_not_called()
        assert run.events[-1].data["reason"] == reason
        assert run.events[-1].data["remembered"] is False
        assert "memory_feedback" not in run.metadata
        after = run.to_dict()
        for key in ("status", "error", "steps", "tool_calls", "final_output", "artifacts"):
            assert after[key] == before[key]
        assert orch._repo.get(run.run_id).to_dict() == before

    def test_writeback_skipped_when_hooks_off(self):
        orch = self._build_orchestrator()
        from app.application.agent_orchestrator.run_models import AgentRun

        run = AgentRun(user_id="u1", message="查库存")
        run.status = "completed"
        with patch("app.application.agent_runtime.pipeline.remember_run_outcome") as mock_remember:
            orch._remember_run_outcome_for(run)
        mock_remember.assert_not_called()

    def test_writeback_failure_still_traced_when_gate_on(self, monkeypatch):
        # hooks 开 + 回写后端失败 → 事件仍上账且 remembered=False（降级可观测）
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
        orch = self._build_orchestrator()
        from app.application.agent_orchestrator.run_models import AgentRun

        run = AgentRun(user_id="u1", message="查库存")
        run.status = "completed"
        run.final_output = {"node_outputs": {"n1": {"message": "库存充足"}}}
        with patch(
            "app.application.agent_runtime.pipeline.remember_run_outcome",
            return_value=False,
        ):
            orch._remember_run_outcome_for(run)
        events = [e for e in run.events if e.event_type == "runtime.memory_writeback"]
        assert len(events) == 1
        assert events[0].data["remembered"] is False

    def test_full_run_records_writeback_event(self, monkeypatch, trusted_actor):
        """端到端：start_run_from_plan 全流程 → completed + runtime.memory_writeback。"""
        monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "1")
        from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

        plan = PlanGraph(
            plan_id="p1",
            intent="business_db_read",
            nodes=[
                WorkflowNode(
                    node_id="read_db",
                    tool_id="business_db",
                    action="read",
                    params={"entity": "customers", "keyword": "XG"},
                    risk="low",
                    idempotent=True,
                )
            ],
        )
        actor = trusted_actor(role="admin")
        orch = self._build_orchestrator()
        with (
            patch(
                "app.application.facades.tools_facade.execute_registered_workflow_tool",
                return_value={"success": True, "data": [{"model_number": "XG-5003"}]},
            ),
            patch(
                "app.application.agent_runtime.pipeline.remember_run_outcome",
                return_value=True,
            ) as mock_remember,
        ):
            run = orch.start_run_from_plan(
                user_id=str(actor.user_id),
                message="查数据库产品 XG-5003",
                plan=plan,
                runtime_context=actor.context,
            )

        assert run.status == "completed"
        mock_remember.assert_called_once()
        assert any(e.event_type == "runtime.memory_writeback" for e in run.events)


class TestEmployeeModLlmMetering:
    """mod 直连通道（httpx）绕过宿主 chat_completion，必须显式计量。"""

    @staticmethod
    def _direct_override() -> dict:
        return {
            "use_direct": True,
            "api_key": "k",
            "chat_url": "http://llm.test/v1/chat/completions",
            "model": "deepseek-chat",
            "provider": "deepseek",
        }

    @staticmethod
    def _raw_response() -> dict:
        return {
            "model": "deepseek-chat",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        }

    def _run_complete(self, raw: dict) -> dict:
        import asyncio

        from app.mod_sdk import mod_employee_llm

        async def _fake_call(*args, **kwargs):
            return raw

        with (
            patch.object(
                mod_employee_llm,
                "_resolve_provider_override",
                return_value=self._direct_override(),
            ),
            patch.object(mod_employee_llm, "_resolve_fallback_overrides", return_value=[]),
            patch.object(mod_employee_llm, "_call_openai_compatible_chat", _fake_call),
        ):
            return asyncio.run(
                mod_employee_llm.mod_employee_complete([{"role": "user", "content": "hi"}])
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure",
        [
            "read_timeout",
            "read_error",
            "invalid_json",
            "duplicate_key",
            "nan",
            "infinity",
            "missing_usage",
        ],
    )
    async def test_unknown_direct_result_never_replays_or_falls_back(self, failure):
        import httpx

        candidate = {
            "use_direct": True,
            "provider": "primary",
            "model": "model",
            "api_key": "fixture-key",
            "chat_url": "https://model.invalid/v1/chat/completions",
        }
        bodies = {
            "invalid_json": b'{"choices":',
            "duplicate_key": b'{"choices":[],"choices":[{"message":{"content":"claim"}}]}',
            "nan": b'{"choices":[{"message":{"content":"claim"}}],"usage":{"total_tokens":NaN}}',
            "infinity": b'{"choices":[{"message":{"content":"claim"}}],"usage":{"total_tokens":Infinity}}',
            "missing_usage": b'{"choices":[{"message":{"content":"claim"}}]}',
        }
        client = AsyncMock()
        client.__aenter__.return_value = client
        if failure in {"read_timeout", "read_error"}:
            kind = httpx.ReadTimeout if failure == "read_timeout" else httpx.ReadError
            client.post.side_effect = kind("injected after dispatch")
        else:
            client.post.return_value = httpx.Response(
                200,
                content=bodies[failure],
                request=httpx.Request("POST", candidate["chat_url"]),
            )
        with (
            patch.object(mod_employee_llm, "_resolve_provider_override", return_value=candidate),
            patch.object(
                mod_employee_llm,
                "_resolve_fallback_overrides",
                return_value=[{**candidate, "provider": "backup"}],
            ),
            patch("httpx.AsyncClient", return_value=client),
            patch(
                "app.infrastructure.llm.invoke.chat_completion_openai_format",
                new_callable=AsyncMock,
            ) as host,
            patch.object(mod_employee_llm, "_meter_direct_completion") as meter,
        ):
            result = await mod_employee_llm.mod_employee_complete(
                [{"role": "user", "content": "fixture"}]
            )
        assert result["success"] is False
        assert result["outcome"] == "unknown"
        assert result["retryable"] is False and result["reconciliation_required"] is True
        assert "run_id" not in result and "request_id" not in result
        client.post.assert_awaited_once()
        host.assert_not_awaited()
        meter.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failed", [False, True])
    async def test_original_request_scope_precedes_every_environment_route(self, failed):
        import httpx

        from app.infrastructure.llm.client import llm_client_scope

        provider = object()
        host = AsyncMock(
            side_effect=httpx.ReadTimeout("original request unknown") if failed else None,
            return_value={
                "choices": [{"message": {"content": "owner response"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )
        with (
            llm_client_scope(object(), "owner-model"),
            patch.object(mod_employee_llm, "_resolve_provider_override") as override,
            patch.object(mod_employee_llm, "_resolve_fallback_overrides") as fallbacks,
            patch.object(mod_employee_llm, "_call_openai_compatible_chat") as direct,
            patch(
                "app.infrastructure.llm.providers.registry.get_active_provider",
                return_value=provider,
            ),
            patch("app.infrastructure.llm.invoke.chat_completion_openai_format", host),
        ):
            result = await mod_employee_llm.mod_employee_complete(
                [{"role": "user", "content": "fixture"}]
            )
        assert result["success"] is not failed
        assert host.await_args.kwargs["provider"] is provider
        host.assert_awaited_once()
        override.assert_not_called()
        fallbacks.assert_not_called()
        direct.assert_not_called()
        if failed:
            assert result["retryable"] is False and result["reconciliation_required"] is True

    def test_direct_channel_meters_usage(self, tmp_path):
        result = self._run_complete(self._raw_response())
        assert result["success"] is True
        entries = _read_ledger(tmp_path)
        assert len(entries) == 1
        assert entries[0]["source"] == "employee_mod_llm"
        assert entries[0]["model"] == "deepseek-chat"
        assert entries[0]["provider"] == "deepseek"
        assert entries[0]["metadata"]["channel"] == "mod_direct"
        assert entries[0]["total_tokens"] == 10

    @pytest.mark.parametrize("content", [None, 42, ""])
    def test_received_usage_is_metered_once_even_when_content_is_invalid(self, tmp_path, content):
        raw = self._raw_response()
        raw["choices"][0]["message"]["content"] = content
        result = self._run_complete(raw)
        assert result["success"] is False and result["retryable"] is False
        entries = _read_ledger(tmp_path)
        assert len(entries) == 1 and entries[0]["total_tokens"] == 10

    def test_missing_usage_is_unknown_and_not_fabricated(self, tmp_path):
        raw = {"model": "m", "choices": [{"message": {"content": "ok"}}]}
        result = self._run_complete(raw)
        assert result["success"] is False
        assert result["outcome"] == "unknown"
        assert result["retryable"] is False and result["reconciliation_required"] is True
        assert _read_ledger(tmp_path) == []

    def test_explicit_zero_usage_still_records_the_received_call(self, tmp_path):
        raw = self._raw_response()
        raw["usage"] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        result = self._run_complete(raw)
        assert result["success"] is True
        entries = _read_ledger(tmp_path)
        assert len(entries) == 1 and entries[0]["total_tokens"] == 0

    def test_metering_failure_does_not_break_completion(self, tmp_path):
        with patch(
            "app.application.agent_runtime.pipeline.meter_llm_call",
            side_effect=OSError("ledger exploded"),
        ):
            result = self._run_complete(self._raw_response())
        assert result["success"] is True
        assert _read_ledger(tmp_path) == []
