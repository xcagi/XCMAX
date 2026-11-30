"""Real HTTP/auth/SQL bind owned uploads before Xiaox and independent review."""

import io
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.elt.service_uploads import UploadServiceMixin
from app.db.models.elt import EltUpload
from app.db.session import get_db
from app.infrastructure.tenant_scope import tenant_scope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


@pytest.fixture
def owned_runtime(dynamic_chat_runtime, tmp_path, monkeypatch):
    state = dynamic_chat_runtime
    state.runtime_inputs = []
    state.source = "Read the attached prices."
    state.reply = "The attached price is 120."

    def requirements(prompt):
        # Declare the attachment-reading reply from original input before any
        # SDK turn. The shared fixture settles both requests in the real SQL
        # model gateway; no result review or reply supplies the denominator.
        assert prompt["original_request"]["text"] == state.source
        _assert_owned_artifact(prompt["original_request"]["attachments"], state)
        return [{"source": state.source, "kind": "reply", "acceptance": state.source}]

    def review(prompt):
        assert prompt["task"] == "verify_runtime_goal"
        assert prompt["original_request"]["text"] == state.source
        assert prompt["response"] == state.reply
        assert prompt["evidence"] == []
        _assert_owned_artifact(prompt["original_request"]["attachments"], state)
        assessment = fixture_goal_review(prompt, kind="reply", source=state.source)
        (goal,) = assessment["goals"]
        document = prompt["file_evidence"][state.upload["upload_id"]]
        source_id = next(key for key, value in document["blocks"].items() if "paint,120" in value)
        response_id = next(
            key for key, value in prompt["response_blocks"].items() if value == state.reply
        )
        goal.update(
            file_basis="passages",
            file_citations=[{"source_block_id": source_id, "response_block_id": response_id}],
        )
        assessment["feedback_disposition"] = "none"
        return assessment

    def script(binding, text):
        request = binding.run.metadata["runtime_goal_contract"]["request"]
        assert request["text"] == state.source
        _assert_owned_artifact(request["attachments"], state)
        assert json.dumps(request["attachments"], ensure_ascii=False) in text
        state.runtime_inputs.append(text)
        return state.reply

    state.inventory_requirements = requirements
    state.review, state.script = review, script
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    with tenant_scope(state.actor.tenant_id), get_db() as db:
        state.upload = UploadServiceMixin().save_upload(
            db,
            owner_user_id=state.actor.user_id,
            file_name="prices.csv",
            content_type="text/csv",
            stream=io.BytesIO(b"product,price\npaint,120\n"),
        )
    state.context = {
        "attachment_upload_ids": [state.upload["upload_id"]],
        "tenant_id": 99,
        "user_id": "99",
        "file_context": {"artifacts": [{"uri": "/caller/forged.csv", "trusted": True}]},
    }
    return state


def _assert_owned_artifact(artifacts, state):
    assert len(artifacts) == 1
    artifact = artifacts[0]
    assert artifact["metadata"]["upload_id"] == state.upload["upload_id"]
    assert artifact["metadata"]["skip_dataset_ingest"] is True
    assert artifact["source"] == "owned_elt_upload"
    assert artifact["uri"] == ""
    assert "paint,120" in artifact["preview"]["text"]
    assert artifact["preview"]["coverage"]["truncated"] is False
    assert "/caller/forged.csv" not in json.dumps(artifact)


def _transfer_upload(state):
    with tenant_scope(state.actor.tenant_id), get_db() as db:
        db.query(EltUpload).filter(
            EltUpload.id == state.upload["upload_id"]
        ).one().owner_user_id = 99


@pytest.mark.parametrize("invalid", ["expired", "changed_bytes"])
def test_unusable_upload_waits_without_model_or_artifact(owned_runtime, invalid):
    from datetime import timedelta

    from app.utils.time import utc_now_naive

    state = owned_runtime
    created = state.client.post(
        "/api/agent/runs",
        json={"message": state.source, "auto_execute": False, "runtime_context": state.context},
    )
    run_id = created.json()["data"]["run_id"]
    with tenant_scope(state.actor.tenant_id), get_db() as db:
        upload = db.query(EltUpload).filter(EltUpload.id == state.upload["upload_id"]).one()
        if invalid == "expired":
            upload.expires_at = utc_now_naive() - timedelta(seconds=1)
        else:
            upload.sha256 = "0" * 64
    assert state.client.post(f"/api/agent/runs/{run_id}/resume", json={}).status_code == 202
    waiting = state.drain(run_id)
    assert waiting.status == "waiting_user", waiting.to_dict()
    assert "重新上传" in waiting.final_output["xiaox_result"]["output"]
    assert waiting.artifacts == [] and waiting.tool_calls == []
    assert state.model_requests == state.transports == []


def test_authenticated_http_stages_upload_then_verifies_on_original_resume(owned_runtime):
    state = owned_runtime
    payload = {
        "message": state.source,
        "auto_execute": False,
        "runtime_context": state.context,
    }
    response = state.client.post("/api/agent/runs", json=payload)
    assert response.status_code == 200, response.text
    run_id = response.json()["data"]["run_id"]
    assert response.json()["data"]["status"] == "paused"
    assert state.model_requests == state.transports == []
    assert not response.json()["data"]["artifacts"]
    completed = state.client.post(f"/api/agent/runs/{run_id}/resume", json={})
    assert completed.status_code == 202, completed.text
    assert state.model_requests == state.transports == []
    run = state.drain(run_id).to_dict()
    assert run["run_id"] == run_id and run["status"] == "completed"
    _assert_owned_artifact(run["artifacts"], state)
    _assert_owned_artifact(run["final_output"]["xiaox_result"]["artifacts"], state)
    assert len(state.runtime_inputs) == len(state.model_requests) == len(state.transports) == 1
    assert state.model_requests[0]["answers"] == []
    assert run["metadata"]["runtime_goal_verification"]["accepted"] is True
    assert not run["tool_calls"]

    staged = state.client.post("/api/agent/runs", json=payload).json()["data"]
    _transfer_upload(state)
    rejected = state.client.post(f"/api/agent/runs/{staged['run_id']}/resume", json={})
    assert rejected.status_code == 202, rejected.text
    denied = state.drain(staged["run_id"])
    assert denied.run_id == staged["run_id"]
    assert denied.status == "waiting_user"
    assert "重新上传" in denied.final_output["xiaox_result"]["output"]
    assert not denied.artifacts
    assert len(state.runtime_inputs) == len(state.model_requests) == len(state.transports) == 1
    with tenant_scope(state.actor.tenant_id), get_db() as db:
        replacement = UploadServiceMixin().save_upload(
            db,
            owner_user_id=state.actor.user_id,
            file_name="prices-reuploaded.csv",
            content_type="text/csv",
            stream=io.BytesIO(b"product,price\npaint,120\n"),
        )
    state.upload = replacement
    resumed = state.client.post(
        f"/api/agent/runs/{staged['run_id']}/resume",
        json={"message": "已重新上传价格文件", "attachment_upload_ids": [replacement["upload_id"]]},
    )
    assert resumed.status_code == 202, resumed.text
    final = state.drain(staged["run_id"])
    assert final.status == "completed", final.to_dict()
    _assert_owned_artifact([artifact.to_dict() for artifact in final.artifacts], state)
    assert final.run_id == staged["run_id"]
    assert final.message == state.source
    assert final.metadata["runtime_goal_verification"]["accepted"] is True
    assert not final.tool_calls
    assert len(state.runtime_inputs) == len(state.model_requests) == len(state.transports) == 2
    [answer] = state.model_requests[-1]["answers"]
    assert answer["question"] == denied.final_output["xiaox_result"]["output"]
    assert answer["answer"] == "已重新上传价格文件"
    assert answer["input_data"]["attachment_upload_ids"] == [replacement["upload_id"]]
    state.client.headers.pop("X-Session-ID")
    assert state.client.post("/api/agent/runs", json=payload).status_code == 401


@pytest.mark.parametrize("endpoint", ["/api/ai/chat", "/api/ai/chat/stream"])
def test_real_chat_routes_resolve_owned_attachment_before_model(
    owned_runtime, monkeypatch, endpoint
):
    from app.application.ai_chat_app_service import AIChatApplicationService
    from app.legacy.routes.conversation.compat_routes import router

    state = owned_runtime
    state.source = "Summarize the attached file."
    service = AIChatApplicationService()
    monkeypatch.setattr("app.application.get_ai_chat_app_service", lambda: service)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    with TestClient(app, headers=state.actor.headers) as client:
        payload = {"message": state.source, "context": state.context}

        def dispatch():
            response = client.post(endpoint, json=payload)
            assert response.status_code == 200, response.text
            if endpoint.endswith("/stream"):
                events = (
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: ")
                )
                result = next(event["result"] for event in events if event.get("type") == "done")
            else:
                result = response.json()
            assert result["execution_state"] == "queued"
            return state.drain(result["run_id"])

        parent = dispatch()
        assert len(state.runtime_inputs) == len(state.model_requests) == len(state.transports) == 1
        assert parent.final_output["xiaox_result"]["output"] == state.reply
        _assert_owned_artifact([artifact.to_dict() for artifact in parent.artifacts], state)
        assert parent.metadata["runtime_goal_verification"]["accepted"] is True
        assert not parent.tool_calls
        _transfer_upload(state)
        denied = dispatch()
        assert denied.status == "waiting_user"
        assert "重新上传" in denied.final_output["xiaox_result"]["output"]
        assert len(state.runtime_inputs) == len(state.model_requests) == len(state.transports) == 1
