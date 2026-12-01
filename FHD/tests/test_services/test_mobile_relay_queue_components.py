"""Relay completion stays within the authenticated desktop's persisted task ownership."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from contextlib import contextmanager
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from app.services import mobile_relay_service as relay


@pytest.fixture
def relay_queue(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'synthetic-relay.db'}")
    sessions = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def database():
        with sessions.begin() as db:
            yield db

    monkeypatch.setattr(relay, "get_db", database)
    notifications = Mock()
    service = relay.MobileRelayService()
    monkeypatch.setattr(service, "_notify_task_creator", notifications)
    try:
        yield SimpleNamespace(
            service=service, database=database, engine=engine, notifications=notifications
        )
    finally:
        engine.dispose()


def _paired(context, user_id, label):
    desktop = context.service.register_desktop(label=label, device_id=label)
    paired = context.service.bind_mobile_by_account(
        user_id=user_id, username=label, pairing_code=desktop["pairing_code"]
    )
    assert paired is not None
    assert (
        context.service.poll_desktop(
            relay_id=desktop["relay_id"], desktop_token=desktop["desktop_token"]
        )
        is not None
    )
    return desktop


def _legacy_task(context, *, user_id, relay_id, kind, payload=None):
    """Seed a pre-upgrade in-flight row; retired plaintext enqueue stays closed."""
    from app.domain.shared_services.mobile_relay_utils import _utc_now

    task_id = uuid.uuid4().hex
    with context.database() as db:
        db.execute(
            text("""
            INSERT INTO mobile_relay_tasks
              (task_id, relay_id, kind, payload_json, created_by_user_id, created_at, updated_at)
            VALUES (:task_id, :relay_id, :kind, :payload, :user_id, :now, :now)
        """),
            {
                "task_id": task_id,
                "relay_id": relay_id,
                "kind": kind,
                "payload": json.dumps(payload or {}),
                "user_id": user_id,
                "now": _utc_now(),
            },
        )
    return context.service.get_task(user_id=user_id, task_id=task_id)


@pytest.mark.parametrize("second_user", [7401, 7402])
def test_completion_cannot_read_or_notify_another_desktop(relay_queue, second_user):
    own = _paired(relay_queue, 7401, "Synthetic device A")
    other = _paired(relay_queue, second_user, "Synthetic device B")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue,
        user_id=second_user,
        relay_id=other["relay_id"],
        kind="git.diff",
        payload={"owner": "synthetic-b"},
    )

    response = service.complete_desktop_task(
        relay_id=own["relay_id"],
        desktop_token=own["desktop_token"],
        task_id=task["task_id"],
        status="completed",
        result={"source": "synthetic-a"},
    )

    assert service.get_task(user_id=second_user, task_id=task["task_id"]) == task
    assert response is None
    relay_queue.notifications.assert_not_called()


def test_completion_does_not_publish_a_task_when_the_update_was_not_applied(relay_queue):
    desktop = _paired(relay_queue, 7403, "Synthetic device")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue, user_id=7403, relay_id=desktop["relay_id"], kind="synthetic.invoke"
    )
    with relay_queue.database() as db:
        # A real zero-row update models the optimistic-write failure boundary.
        db.execute(
            text(
                "CREATE TRIGGER synthetic_reject_completion BEFORE UPDATE OF status "
                "ON mobile_relay_tasks WHEN NEW.status = 'completed' "
                "BEGIN SELECT RAISE(IGNORE); END"
            )
        )

    response = service.complete_desktop_task(
        relay_id=desktop["relay_id"],
        desktop_token=desktop["desktop_token"],
        task_id=task["task_id"],
        status="completed",
    )

    assert service.get_task(user_id=7403, task_id=task["task_id"]) == task
    assert response is None
    relay_queue.notifications.assert_not_called()


@pytest.mark.parametrize(
    ("initial_status", "phase", "current_owner", "pairing_status"),
    [
        ("running", "before_auth", 7421, "paired"),
        ("completed", "before_auth", 7421, "paired"),
        ("running", "before_update", 7421, "paired"),
        ("running", "before_update", 7420, "pending"),
        ("completed", "before_final_read", 7421, "paired"),
        ("completed", "before_final_read", 7420, "pending"),
    ],
)
def test_completion_rechecks_current_owner_at_sql_write_and_read(
    relay_queue, initial_status, phase, current_owner, pairing_status
):
    desktop = _paired(relay_queue, 7420, "Original completion owner")
    service = relay_queue.service
    task = service.create_task(user_id=7420, relay_id=desktop["relay_id"], kind="git.diff")
    auth = {"relay_id": desktop["relay_id"], "desktop_token": desktop["desktop_token"]}
    assert service.poll_desktop(**auth)["task_count"] == 1
    if initial_status == "completed":
        service.complete_desktop_task(
            **auth,
            task_id=task["task_id"],
            status="completed",
            result={"private_receipt": "original-owner-only"},
        )
    relay_queue.notifications.reset_mock()
    with relay_queue.database() as db:
        original = dict(
            db.execute(
                text("SELECT * FROM mobile_relay_tasks WHERE task_id = :task_id"),
                {"task_id": task["task_id"]},
            )
            .mappings()
            .one()
        )

    changed = False
    completion_update_seen = False

    def rebind(connection):
        nonlocal changed
        changed = True
        connection.execute(
            text(
                "UPDATE mobile_relay_desktops SET mobile_user_id = :owner, status = :status "
                "WHERE relay_id = :relay_id"
            ),
            {"owner": current_owner, "status": pairing_status, "relay_id": desktop["relay_id"]},
        )

    def before_sql(connection, _cursor, statement, _parameters, _context, _many):
        nonlocal completion_update_seen
        sql = statement.lstrip().upper()
        is_completion = sql.startswith("UPDATE MOBILE_RELAY_TASKS") and "RESULT_JSON" in sql
        if changed:
            return
        if (phase == "before_update" and is_completion) or (
            phase == "before_final_read"
            and completion_update_seen
            and sql.startswith("SELECT")
            and "MOBILE_RELAY_TASKS" in sql
        ):
            rebind(connection)
        completion_update_seen = completion_update_seen or is_completion

    if phase == "before_auth":
        with relay_queue.database() as db:
            rebind(db)
    # Execute the persisted rebind at the SQL boundary, after Python authenticated the
    # original desktop. This avoids a timing-dependent thread test and exercises the
    # actual UPDATE/SELECT predicates against the changed database state.
    event.listen(relay_queue.engine, "before_cursor_execute", before_sql)
    try:
        response = service.complete_desktop_task(
            **auth,
            task_id=task["task_id"],
            status="completed",
            result={"late_receipt": "must-not-write-or-read"},
        )
    finally:
        event.remove(relay_queue.engine, "before_cursor_execute", before_sql)

    assert changed
    assert response is None
    relay_queue.notifications.assert_not_called()
    with relay_queue.database() as db:
        stored = dict(
            db.execute(
                text("SELECT * FROM mobile_relay_tasks WHERE task_id = :task_id"),
                {"task_id": task["task_id"]},
            )
            .mappings()
            .one()
        )
    assert stored == original


def test_http_completion_rejects_a_task_owned_by_another_desktop(relay_queue, monkeypatch):
    from app.fastapi_routes import mobile_api_extensions as extensions

    own = _paired(relay_queue, 7404, "Synthetic HTTP A")
    other = _paired(relay_queue, 7405, "Synthetic HTTP B")
    task = _legacy_task(
        relay_queue,
        user_id=7405,
        relay_id=other["relay_id"],
        kind="git.diff",
        payload={"private_marker": "synthetic-device-b-payload"},
    )
    monkeypatch.setattr(extensions, "MobileRelayService", lambda: relay_queue.service)
    app = FastAPI()
    app.include_router(extensions.extension_router, prefix="/api/mobile/v1")
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.post(
            f"/api/mobile/v1/relay/desktop/tasks/{task['task_id']}/complete",
            json={
                "relay_id": own["relay_id"],
                "desktop_token": own["desktop_token"],
                "status": "completed",
            },
        )

    assert response.status_code == 404, response.text
    assert "synthetic-device-b-payload" not in response.text
    relay_queue.notifications.assert_not_called()


def test_completion_notifies_only_after_the_result_is_committed(relay_queue, monkeypatch):
    desktop = _paired(relay_queue, 7406, "Synthetic committed result")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue, user_id=7406, relay_id=desktop["relay_id"], kind="synthetic.invoke"
    )
    observed = []

    def after_commit(completed):
        # A separate connection must already see the row at the callback boundary.
        with relay_queue.database() as db:
            status = db.execute(
                text("SELECT status FROM mobile_relay_tasks WHERE task_id = :task_id"),
                {"task_id": task["task_id"]},
            ).scalar_one()
        observed.append((completed, status))

    monkeypatch.setattr(service, "_notify_task_creator", after_commit)
    response = service.complete_desktop_task(
        relay_id=desktop["relay_id"],
        desktop_token=desktop["desktop_token"],
        task_id=task["task_id"],
        status="done",
        result={"summary": "Synthetic completion"},
    )

    assert response["status"] == "completed"
    assert response["result"] == {"summary": "Synthetic completion"}
    assert observed == [(response, "completed")]
    assert service.get_task(user_id=7406, task_id=task["task_id"]) == response


def test_expired_running_task_is_read_only_until_original_desktop_receipt(relay_queue):
    desktop = _paired(relay_queue, 7410, "Original desktop")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue, user_id=7410, relay_id=desktop["relay_id"], kind="codex.invoke"
    )
    auth = {"relay_id": desktop["relay_id"], "desktop_token": desktop["desktop_token"]}
    assert service.poll_desktop(**auth)["task_count"] == 1
    with relay_queue.database() as db:
        db.execute(
            text("UPDATE mobile_relay_tasks SET claimed_at = '2000-01-01' WHERE task_id = :task"),
            {"task": task["task_id"]},
        )
    assert service.poll_desktop(**auth)["tasks"] == []
    original = service.get_task(user_id=7410, task_id=task["task_id"])
    assert original["status"] == "unknown"
    assert not original["completed_at"]
    assert service.poll_desktop(**auth)["tasks"] == []
    completed = service.complete_desktop_task(
        **auth, task_id=task["task_id"], status="completed", result={"original": True}
    )
    assert completed["task_id"] == task["task_id"]
    assert completed["status"] == "completed"


def test_poll_never_dispatches_a_task_when_claim_compare_and_set_loses(relay_queue):
    desktop = _paired(relay_queue, 7411, "Concurrent desktop")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue, user_id=7411, relay_id=desktop["relay_id"], kind="codex.invoke"
    )
    with relay_queue.database() as db:
        db.execute(
            text(
                "CREATE TRIGGER reject_claim BEFORE UPDATE OF status ON mobile_relay_tasks WHEN NEW.status = 'running' BEGIN SELECT RAISE(IGNORE); END"
            )
        )
    assert (
        service.poll_desktop(relay_id=desktop["relay_id"], desktop_token=desktop["desktop_token"])[
            "tasks"
        ]
        == []
    )
    assert service.get_task(user_id=7411, task_id=task["task_id"])["status"] == "queued"


@pytest.mark.parametrize("state", ["blocked", "unknown", "future_unrecognized_status", ""])
def test_unfinished_relay_receipt_never_has_completion_timestamp(relay_queue, state):
    desktop = _paired(relay_queue, 7412, "Unfinished desktop")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue, user_id=7412, relay_id=desktop["relay_id"], kind="codex.invoke"
    )
    result = service.complete_desktop_task(
        relay_id=desktop["relay_id"],
        desktop_token=desktop["desktop_token"],
        task_id=task["task_id"],
        status=state,
    )
    assert result["status"] == ("blocked" if state == "blocked" else "unknown")
    assert not result["completed_at"]


def test_retention_erases_expired_ciphertext_but_keeps_unresolved_task_identity(relay_queue):
    desktop = _paired(relay_queue, 7415, "Retention desktop")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue,
        user_id=7415,
        relay_id=desktop["relay_id"],
        kind="git.diff",
        payload={"expired": "business data"},
    )
    auth = {"relay_id": desktop["relay_id"], "desktop_token": desktop["desktop_token"]}
    service.poll_desktop(**auth)
    with relay_queue.database() as db:
        db.execute(
            text("UPDATE mobile_relay_tasks SET updated_at = '2000-01-01' WHERE task_id = :task"),
            {"task": task["task_id"]},
        )
    assert service.poll_desktop(**auth)["tasks"] == []
    original = service.get_task(user_id=7415, task_id=task["task_id"])
    assert original["status"] == "unknown"
    assert original["payload"] == original["result"] == {}
    assert not original["completed_at"]


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
def test_terminal_relay_receipt_cannot_be_overwritten_or_notified_twice(relay_queue, terminal):
    desktop = _paired(relay_queue, 7413, "Terminal desktop")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue, user_id=7413, relay_id=desktop["relay_id"], kind="codex.invoke"
    )
    auth = {
        "relay_id": desktop["relay_id"],
        "desktop_token": desktop["desktop_token"],
        "task_id": task["task_id"],
    }
    original = service.complete_desktop_task(**auth, status=terminal, result={"original": True})
    late = service.complete_desktop_task(**auth, status="completed", result={"late": True})
    assert late == original
    relay_queue.notifications.assert_called_once_with(original)


@pytest.mark.parametrize("claimed", [False, True])
def test_cancel_only_reports_cancelled_when_task_was_not_claimed(relay_queue, claimed):
    desktop = _paired(relay_queue, 7414, "Cancellation desktop")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue, user_id=7414, relay_id=desktop["relay_id"], kind="codex.invoke"
    )
    if claimed:
        service.poll_desktop(relay_id=desktop["relay_id"], desktop_token=desktop["desktop_token"])
    result = service.cancel_task(user_id=7414, task_id=task["task_id"])
    assert result["status"] == ("unknown" if claimed else "cancelled")
    assert bool(result["completed_at"]) is not claimed


def test_failed_transaction_neither_changes_the_task_nor_notifies(relay_queue, monkeypatch):
    desktop = _paired(relay_queue, 7407, "Synthetic failed commit")
    service = relay_queue.service
    task = _legacy_task(
        relay_queue, user_id=7407, relay_id=desktop["relay_id"], kind="synthetic.invoke"
    )

    @contextmanager
    def failed_commit():
        with relay_queue.database() as db:
            yield db
            raise OSError("synthetic transaction failure")

    with monkeypatch.context() as transaction:
        # Resolving the existing DB patch point must remain lazy after construction.
        transaction.setattr(relay, "get_db", failed_commit)
        with pytest.raises(OSError, match="synthetic transaction failure"):
            service.complete_desktop_task(
                relay_id=desktop["relay_id"],
                desktop_token=desktop["desktop_token"],
                task_id=task["task_id"],
                status="completed",
            )

    assert service.get_task(user_id=7407, task_id=task["task_id"]) == task
    relay_queue.notifications.assert_not_called()


def test_pairing_and_queue_work_without_importing_the_service_facade(tmp_path):
    code = dedent(
        """
        import importlib.abc
        import socket
        import sys
        from contextlib import contextmanager
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        forbidden = {
            'app.domain.shared_services.mobile_relay_service',
            'app.application.facades.mobile_relay_facade',
        }
        class NoFacade(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname in forbidden:
                    raise AssertionError('component imported its service facade')
        sys.meta_path.insert(0, NoFacade())
        def no_network(*args, **kwargs):
            raise AssertionError('independent relay components attempted network IO')
        socket.socket.connect = no_network

        from app.domain.shared_services.mobile_relay_pairing import RelayPairing
        from app.domain.shared_services.mobile_relay_tasks import RelayTaskQueue
        from app.application.mobile_relay_ports import PairingPorts, TaskPorts
        from app.infrastructure.mobile_relay import repository

        engine = create_engine('sqlite:///' + sys.argv[1])
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        @contextmanager
        def database():
            with sessions.begin() as db:
                yield db
        pairing = RelayPairing(PairingPorts(
            public_base_url="https://relay.synthetic.invalid",
            database=database,
            ensure_tables=repository.ensure_tables,
            fresh_pairing_code=repository.fresh_pairing_code,
            desktop_for_token=repository.desktop_for_token,
            public_desktop=repository.public_desktop,
        ))
        notifications = []
        tasks = RelayTaskQueue(TaskPorts(
            database=database,
            ensure_tables=repository.ensure_tables,
            desktop_belongs_to_user=lambda user_id, relay_id:
                repository.desktop_belongs_to_user(
                    user_id=user_id, relay_id=relay_id,
                    database=database, ensure_schema=repository.ensure_tables,
                ),
            desktop_public_key=lambda user_id, relay_id:
                repository.desktop_public_key_for_user(
                    user_id=user_id, relay_id=relay_id,
                    database=database, ensure_schema=repository.ensure_tables,
                ),
            desktop_for_token=repository.desktop_for_token,
            public_desktop=repository.public_desktop,
            notify_task_creator=notifications.append,
            get_task=lambda user_id, task_id: tasks.get_task(user_id=user_id, task_id=task_id),
        ))
        from app.application.desktop_relay import e2ee
        key = e2ee.generate_private_key_b64()
        public_key = e2ee.public_key_b64(key)
        desktop = pairing.register_desktop(label='Synthetic isolated', device_id='isolated', public_key=public_key)
        assert pairing.bind_mobile_by_account(
            user_id=7408, username='Synthetic owner', pairing_code=desktop['pairing_code']
        ) is not None
        tasks.poll_desktop(relay_id=desktop['relay_id'], desktop_token=desktop['desktop_token'])
        envelope, _, _ = e2ee.seal_payload({'synthetic': True}, public_key)
        task = tasks.create_task(user_id=7408, relay_id=desktop['relay_id'], kind='synthetic.invoke', payload=envelope, client_request_id='component-request')
        _, shared = e2ee.open_envelope(envelope, key)
        sealed = e2ee.seal_result({'ok': True}, shared, ref=envelope['ref'])
        result = tasks.complete_desktop_task(
            relay_id=desktop['relay_id'], desktop_token=desktop['desktop_token'],
            task_id=task['task_id'], status='completed', result=sealed,
        )
        assert result['status'] == 'completed'
        assert result['result'] == sealed
        assert notifications == [result]
        assert forbidden.isdisjoint(sys.modules)
        engine.dispose()
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "independent-relay.db")],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
