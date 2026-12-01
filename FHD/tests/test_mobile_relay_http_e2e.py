from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.utils.operational_errors import BOUNDARY_ERRORS


def test_mobile_server_desktop_codex_relay_http_round_trip(monkeypatch, tmp_path):
    from app.application.desktop_relay import e2ee
    from app.fastapi_routes import mobile_api
    from app.fastapi_routes import mobile_api_extensions as ext
    from app.services import mobile_relay_service as relay

    notify = Mock()
    monkeypatch.setattr("app.domain.shared_services.mobile_push.notify_user", notify)
    receipt_published = Mock(wraps=relay.MobileRelayService._notify_task_creator)
    monkeypatch.setattr(
        relay.MobileRelayService, "_notify_task_creator", staticmethod(receipt_published)
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'relay-http.db'}")
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def test_db():
        db = session_factory()
        try:
            yield db
            db.commit()
        except BOUNDARY_ERRORS:
            db.rollback()
            raise
        finally:
            db.close()

    monkeypatch.setattr(relay, "get_db", test_db)
    app = FastAPI()
    app.include_router(ext.extension_router, prefix="/api/mobile/v1")
    mobile_user = SimpleNamespace(
        id=7,
        username="admin",
        display_name="管理员",
        role="admin",
        is_active=True,
        account_id="account-7",
        tenant_id="tenant-a",
    )
    app.dependency_overrides[ext.get_mobile_user] = lambda: mobile_user
    client = TestClient(app, client=("127.0.0.1", 50000))

    private_key = e2ee.generate_private_key_b64()
    public_key = e2ee.public_key_b64(private_key)
    registered_response = client.post(
        "/api/mobile/v1/relay/desktop/register",
        json={
            "label": "HTTP 传输测试桌面",
            "device_id": "desktop-1",
            "public_key": public_key,
            "relay_base_url": "https://relay.example.test/api",
            "capabilities": {
                "git": True,
                "host": "192.168.1.8",
                "port": 17500,
            },
        },
    )
    assert registered_response.status_code == 200
    registered = registered_response.json()["data"]

    malformed_response = client.post(
        "/api/mobile/v1/relay/mobile/bind-account", json={"pairing_code": "123"}
    )
    assert malformed_response.status_code == 400

    missing_code_response = client.post(
        "/api/mobile/v1/relay/mobile/bind-account",
        json={"relay_id": registered["relay_id"]},
    )
    assert missing_code_response.status_code == 400

    with monkeypatch.context() as limiter_patch:
        limiter_patch.setattr(
            "app.utils.resilience.rate_limiter.check_rate_limit",
            lambda *args: {"allowed": False},
        )
        throttled_response = client.post(
            "/api/mobile/v1/relay/mobile/bind-account",
            json={"pairing_code": registered["pairing_code"]},
        )
    assert throttled_response.status_code == 429

    invalid_response = client.post(
        "/api/mobile/v1/relay/mobile/bind-account",
        json={"relay_id": registered["relay_id"], "pairing_code": "000000"},
    )
    assert invalid_response.status_code == 404

    confirm_response = client.post(
        "/api/mobile/v1/relay/mobile/bind-account",
        json={"pairing_code": registered["pairing_code"]},
    )
    assert confirm_response.status_code == 200
    binding = confirm_response.json()["data"]
    assert binding["account_id"] == "account-7"
    assert binding["tenant_id"] == "tenant-a"
    assert binding["session_token"]
    assert binding["relay_base_url"] == "https://relay.example.test/api/"
    assert binding["local_base_url"] == "http://192.168.1.8:17500"
    assert binding["paired_at"]

    repeated_response = client.post(
        "/api/mobile/v1/relay/mobile/bind-account",
        json={"relay_id": registered["relay_id"], "pairing_code": registered["pairing_code"]},
    )
    assert repeated_response.status_code == 200

    wrong_renewal = client.post(
        "/api/mobile/v1/relay/desktop/renew",
        json={"relay_id": registered["relay_id"], "desktop_token": "wrong-token-value-123"},
    )
    assert wrong_renewal.status_code == 404
    renewed_response = client.post(
        "/api/mobile/v1/relay/desktop/renew",
        json={
            "relay_id": registered["relay_id"],
            "desktop_token": registered["desktop_token"],
        },
    )
    assert renewed_response.status_code == 200
    renewed = renewed_response.json()["data"]
    assert renewed["relay_id"] == registered["relay_id"]
    assert renewed["pairing_code"] != registered["pairing_code"]
    stale_response = client.post(
        "/api/mobile/v1/relay/mobile/bind-account",
        json={"relay_id": registered["relay_id"], "pairing_code": registered["pairing_code"]},
    )
    assert stale_response.status_code == 404
    assert (
        client.post(
            "/api/mobile/v1/relay/mobile/bind-account",
            json={"relay_id": registered["relay_id"], "pairing_code": renewed["pairing_code"]},
        ).status_code
        == 200
    )

    mobile_user.id = 8
    other_account_response = client.post(
        "/api/mobile/v1/relay/mobile/bind-account",
        json={"pairing_code": registered["pairing_code"]},
    )
    assert other_account_response.status_code == 404
    mobile_user.id = 7

    heartbeat = client.post(
        "/api/mobile/v1/relay/desktop/poll",
        json={
            "relay_id": registered["relay_id"],
            "desktop_token": registered["desktop_token"],
        },
    )
    assert heartbeat.status_code == 200
    envelope, _, _ = e2ee.seal_payload({"message": "Synthetic request"}, public_key)
    create_response = client.post(
        "/api/mobile/v1/relay/tasks",
        json={
            "relay_id": registered["relay_id"],
            "kind": "codex.invoke",
            "payload": envelope,
            "client_request_id": "http-round-trip",
        },
    )
    assert create_response.status_code == 200
    task = create_response.json()["data"]["task"]
    assert task["status"] == "queued"

    poll_response = client.post(
        "/api/mobile/v1/relay/desktop/poll",
        json={
            "relay_id": registered["relay_id"],
            "desktop_token": registered["desktop_token"],
            "max_tasks": 5,
        },
    )
    assert poll_response.status_code == 200
    assert poll_response.json()["data"]["tasks"][0]["status"] == "running"

    _, shared = e2ee.open_envelope(envelope, private_key)
    sealed_result = e2ee.seal_result(
        {"ok": True, "codex": {"assistant_message": {"body": "Synthetic completion"}}},
        shared,
        ref=envelope["ref"],
    )
    complete_response = client.post(
        f"/api/mobile/v1/relay/desktop/tasks/{task['task_id']}/complete",
        json={
            "relay_id": registered["relay_id"],
            "desktop_token": registered["desktop_token"],
            "status": "completed",
            "result": sealed_result,
        },
    )
    assert complete_response.status_code == 200
    completed_task = complete_response.json()["data"]["task"]
    assert completed_task["status"] == "completed"
    assert completed_task["created_by_user_id"] == 7
    assert completed_task["task_id"] == task["task_id"]
    receipt_published.assert_called_once_with(completed_task)
    # Fixed Git operations are synchronous App interactions; the existing push policy
    # only sends external *.invoke notifications (covered by the service tests).
    notify.assert_not_called()

    status_response = client.get(f"/api/mobile/v1/relay/tasks/{task['task_id']}")
    assert status_response.status_code == 200
    final_task = status_response.json()["data"]["task"]
    assert final_task["status"] == "completed"
    assert final_task["result"] == sealed_result
    assert "Synthetic completion" not in status_response.text
