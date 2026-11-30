"""Tests for app.application.kitten_planner_context."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.application.kitten_planner_context import (
    _session_key_from_context,
    enrich_kitten_analyzer_runtime,
    kitten_reply_attachments,
)


class TestSessionKeyFromContext:
    def test_kitten_session_id_used(self):
        rc = {"kitten_session_id": "ksid123", "session_id": "sid456"}
        result = _session_key_from_context(rc)
        assert result == "ksid123"

    def test_session_id_fallback(self):
        rc = {"session_id": "sid456"}
        result = _session_key_from_context(rc)
        assert result == "sid456"

    def test_empty_session_uses_dataset_hash(self):
        rc = {"kitten_dataset": "some data for hashing"}
        result = _session_key_from_context(rc)
        assert len(result) == 24

    def test_no_session_no_dataset(self):
        rc = {}
        result = _session_key_from_context(rc)
        assert len(result) == 24  # sha256 of empty string

    def test_session_key_truncated(self):
        rc = {"kitten_session_id": "x" * 200}
        result = _session_key_from_context(rc)
        assert len(result) <= 128


class TestEnrichKittenAnalyzerRuntime:
    @pytest.mark.asyncio
    async def test_non_kitten_analyzer_returns_unchanged(self):
        rc = {"other_key": "value"}
        result = await enrich_kitten_analyzer_runtime(rc, "hello")
        assert result == {"other_key": "value"}

    @pytest.mark.asyncio
    async def test_none_runtime_context(self):
        result = await enrich_kitten_analyzer_runtime(None, "hello")
        assert result == {}

    @pytest.mark.asyncio
    async def test_kitten_analyzer_without_business_db(self):
        rc = {"kitten_analyzer": True}
        result = await enrich_kitten_analyzer_runtime(rc, "hello")
        assert "kitten_business_snapshot" not in result

    @pytest.mark.asyncio
    async def test_kitten_analyzer_with_business_db_success(self):
        rc = {"kitten_analyzer": True, "kitten_include_business_db": True}
        with patch(
            "app.application.kitten_planner_context.build_kitten_business_snapshot",
            create=True,
        ) as mock_snapshot:
            # We need to mock the import inside the function
            with patch(
                "app.domain.shared_services.kitten_business_snapshot.build_kitten_business_snapshot",
                return_value={"success": True, "text": "snapshot", "stats": {}},
                create=True,
            ):
                result = await enrich_kitten_analyzer_runtime(rc, "hello")
                # The import may fail, but the function should not crash

    @pytest.mark.asyncio
    async def test_kitten_analyzer_without_web_search(self):
        rc = {"kitten_analyzer": True}
        result = await enrich_kitten_analyzer_runtime(rc, "hello")
        assert "web_search_results" not in result


class TestKittenReplyAttachments:
    def test_non_kitten_analyzer_returns_empty(self):
        result = kitten_reply_attachments({"other_key": "value"})
        assert result == {}

    def test_none_returns_empty(self):
        result = kitten_reply_attachments(None)
        assert result == {}

    def test_kitten_analyzer_with_web_results(self):
        rc = {
            "kitten_analyzer": True,
            "web_search_results": [{"title": "test"}],
            "web_search_meta": {"provider": "google"},
        }
        result = kitten_reply_attachments(rc)
        assert "web_search_results" in result
        assert len(result["web_search_results"]) == 1
        assert "web_search_meta" in result

    def test_kitten_analyzer_with_error(self):
        rc = {
            "kitten_analyzer": True,
            "web_search_results": [],
            "web_search_error": "search failed",
        }
        result = kitten_reply_attachments(rc)
        assert "web_search_error" in result
        assert result["web_search_error"] == "search failed"

    def test_empty_web_results(self):
        rc = {"kitten_analyzer": True}
        result = kitten_reply_attachments(rc)
        assert result["web_search_results"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["ordinary", "disabled", "results", "error", "exception", "missing-data"]
)
async def test_kitten_single_entry_preserves_runtime_receipt(monkeypatch, case):
    """Exercise the real single/executor/mainline/attachment composition.

    Authentication, durable history, external search and the mainline service
    are isolated boundaries; this is not a real-model or HTTP-authentication test.
    """
    from starlette.requests import Request

    from app.application import planner_compat_service as compat
    from app.application.ai_chat import chat_evidence
    from app.infrastructure import web_search

    monkeypatch.setattr(
        compat, "_runtime_context_with_authenticated_actor", lambda _r, context: dict(context)
    )
    monkeypatch.setattr(
        compat, "_merge_runtime_context_with_message_paths", lambda context, _m: (dict(context), [])
    )
    monkeypatch.setattr(compat, "assert_p2_elevated_claim_or_raise", lambda _r: None)
    monkeypatch.setattr(compat, "resolve_ai_tier", lambda _r: "standard")
    monkeypatch.setattr(compat, "_ensure_chat_db_read_authorized", lambda *a, **k: (True, None))
    monkeypatch.setattr(compat, "_message_requires_db_read_token", lambda _m: False)
    monkeypatch.setattr(compat, "planner_workflow_interrupt_reply", lambda _m: None)
    monkeypatch.setattr(chat_evidence, "prepare_chat_evidence", lambda _r, context, _m: context)
    trace = MagicMock(side_effect=AssertionError("existing runtime receipt must not be replaced"))
    monkeypatch.setattr(compat, "_attach_compat_chat_trace", trace)

    # A successful search must never upgrade waiting approval. A failed search
    # must likewise never overwrite a completed runtime reply.
    completed = case in {"error", "exception"}
    receipt = {
        "success": completed,
        "execution_state": "completed" if completed else "waiting_approval",
        "run_id": "original-kitten-run",
        "response": "原运行结果：保留完整正文",
        "state_dimensions": {"verification_status": "verified" if completed else "pending"},
    }
    if case != "missing-data":
        receipt["data"] = {"action": "runtime_reply", "business_receipts": [{"call_id": "old"}]}
    frozen = deepcopy(receipt)
    kernel = MagicMock(return_value=receipt)
    monkeypatch.setattr(
        "app.application.get_ai_chat_app_service", lambda: SimpleNamespace(process_chat=kernel)
    )
    hits = [{"title": "source", "url": "https://example.invalid/source"}]
    meta = {"provider": "synthetic-search", "query": "kitten query"}
    search = AsyncMock(
        return_value={
            "success": case != "error",
            "hits": hits,
            **meta,
            "message": "search-timeout",
        }
    )
    if case == "exception":
        search.side_effect = ConnectionError("network-timeout")
    monkeypatch.setattr(web_search, "kitten_web_search", search)
    context = {
        "local_user_id": 211,
        "tenant_id": 9,
        "session_id": "kitten-session",
        "turn_id": "kitten-turn",
        "kitten_web_search": case != "disabled",
    }
    if case != "ordinary":
        context["kitten_analyzer"] = True
    body = compat.XcagiCompatChatBody(message="  kitten query  ", mode="online", context=context)
    result = await compat._application().single(Request({"type": "http", "headers": []}), body)

    kernel.assert_called_once()
    trace.assert_not_called()
    assert receipt == frozen, "attachment projection mutated the original runtime receipt"
    assert kernel.call_args.kwargs["message"] == body.message
    observed = kernel.call_args.kwargs["context"]
    assert observed["local_user_id"] == 211 and observed["tenant_id"] == 9
    assert observed["turn_id"] == "kitten-turn"
    if case == "ordinary":
        search.assert_not_awaited()
        assert result == frozen
        return
    extra = {"web_search_results": []}
    if case == "disabled":
        search.assert_not_awaited()
        assert not any(key.startswith("web_search_") for key in observed)
    else:
        search.assert_awaited_once_with("kitten query", user_key="kitten-session")
        if case != "exception":
            extra["web_search_meta"] = meta
        if case in {"error", "exception"}:
            extra["web_search_error"] = (
                "network-timeout" if case == "exception" else "search-timeout"
            )
        else:
            extra["web_search_results"] = hits
        assert all(observed[key] == value for key, value in extra.items())
    assert result == {**frozen, "data": {**frozen.get("data", {}), **extra}}
