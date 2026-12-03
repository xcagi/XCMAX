"""A committed verdict cannot override control arriving before final delivery.

These faults use the original SQL review and business receipt. SDK/upstream
fixtures provide local regression evidence, not real-model acceptance.
"""

from __future__ import annotations

import copy
import time

import pytest

from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime import goal_verification_task as checkpoint
from app.application.agent_runtime import xiaox_runtime
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.db.models.user import User
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from tests.fixtures import xiaox_http_runtime
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_goal_verification_recovery import (
    _forbid_execution,
    _make_due,
)
from tests.test_application.test_goal_verification_recovery import (
    pending_business_review as pending_business_review,
)

base_dynamic_chat_runtime = xiaox_http_runtime.dynamic_chat_runtime


@pytest.fixture
def dynamic_chat_runtime(base_dynamic_chat_runtime, request, monkeypatch, tmp_path):
    state = base_dynamic_chat_runtime
    if request.node.callspec.params.get("control") not in {"revoke_key", "key_retained"}:
        return state
    from app.application.aiopen import service
    from app.application.aiopen.runtime import ApiKeyRegistry, RuntimeState
    from app.domain.aiopen.principal import ScreenPrincipal

    path = tmp_path / "publication-keys.json"

    def registry():
        return ApiKeyRegistry(
            RuntimeState({}),
            lambda: "",
            lambda _count: "publication-test-credential",
            time.time,
            lambda: path,
        )

    issuer = registry()
    verifier = registry()
    monkeypatch.setattr(service, "_keys", verifier)
    issued = issuer.generate(
        principal=ScreenPrincipal.from_ids(state.actor.user_id, state.actor.tenant_id),
        scopes=["*"],
        expires_at=time.time() + 600,
        execution_context=state.actor.context,
    )
    context = service.resolve_api_key_execution_context(issued["key"])
    assert context is not None
    state.actor.context = context
    state.publication_key = issued["key"]
    state.publication_issuer = issuer
    return state


@pytest.mark.parametrize(
    "control", ["cancel", "pause", "revoke_actor", "revoke_key", "key_retained"]
)
def test_control_after_committed_review_prevents_successful_finalization(
    pending_business_review, monkeypatch, control
):
    state = pending_business_review
    _forbid_execution(monkeypatch)
    _make_due(state)
    finish_verification = xiaox_runtime.finish_verification
    committed_reports = []

    def commit_then_control(store, run_id, **kwargs):
        result = finish_verification(store, run_id, **kwargs)
        committed = state.repository.get(run_id)
        assert committed.metadata[JOB_KEY]["state"] == "verified"
        committed_reports.append(copy.deepcopy(committed.metadata["runtime_goal_verification"]))
        if control in {"cancel", "pause"}:
            state.repository.request_task_control(
                run_id, control, requested_by=str(state.actor.user_id)
            )
        elif control == "revoke_actor":
            with state.actor.factory.begin() as db:
                db.get(User, state.actor.user_id).is_active = False
        elif control == "revoke_key":
            from app.application.aiopen import service

            assert state.publication_issuer.revoke(state.publication_key)
            assert not service.api_key_execution_context_current(state.actor.context)
            with state.actor.factory() as db:
                assert db.get(User, state.actor.user_id).is_active
        return result

    monkeypatch.setattr(xiaox_runtime, "finish_verification", commit_then_control)
    reopened = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory)
    assert checkpoint.enqueue_pending_goal_verifications(repository=reopened) == 1
    saved = state.drain(state.parent_id)

    assert len(committed_reports) == 1
    assert saved.metadata[JOB_KEY]["state"] == "verified"
    assert saved.metadata[JOB_KEY]["attempts"] == 2
    assert saved.metadata["runtime_goal_verification"] == committed_reports[0]
    assert len(state.transports) == len(state.model_requests) == len(state.dispatches) == 1
    assert state.names() == ["verification-only-customer"]
    receipt_store = XiaoxBindingStore(reopened)
    if control in {"revoke_actor", "revoke_key"}:
        with pytest.raises(XiaoxBindingError, match="当前授权不足"):
            receipt_store.receipt_snapshot(state.parent_id)
        calls = reopened.get(state.parent_id).metadata["xiaox_runtime"]["calls"]
        assert [
            {"call_id": identity, **row} for identity, row in calls.items()
        ] == state.original_rows
    else:
        assert receipt_store.receipt_snapshot(state.parent_id) == state.original_rows
    assert (
        saved.metadata["runtime_goal_contract"]
        == state.original_parent.metadata["runtime_goal_contract"]
    )
    result = saved.final_output["xiaox_result"]
    if control == "key_retained":
        assert result["ok"] is True and result["business_completed"] is True, result
        assert saved.status == "completed"
        assert state.queue.get(state.parent_id).state == "succeeded"
        return
    assert result["ok"] is False, result
    assert result["business_completed"] is False, result
    assert saved.status != "completed"
    assert state.queue.get(state.parent_id).state != "succeeded"
