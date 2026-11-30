"""Original qualification receipt reconciliation; synthetic fixtures only."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from app.application.agent_runtime import configuration
from tests.test_application.test_xiaox_account_configuration import account as account


@pytest.fixture
def unresolved_receipt(account):
    key = "a" * 32
    account.pending_request_id = key
    account.succeeds = False
    account.error_code = "runtime_qualification_receipt_pending"
    with pytest.raises(configuration.RuntimeSetupError):
        configuration.get_account_runtime_settings("41")
    settings = account.attempts[0][0]
    account.receipt = {
        "client_request_id": key,
        "state": "completed",
        "rejection": {
            "code": "CODEX_UPSTREAM_QUOTA_EXHAUSTED",
            "provider": "litellm",
            "model": "team-model",
            "response_model": "claude-fixture",
            "key_source": "platform",
            "config_revision": "7",
            "billing_status": "released",
        },
    }
    return settings, settings.qualification_file.with_name("setup-attempt.json")


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        (None, "client_request_id", "b" * 32),
        (None, "state", "receipt_missing"),
        (None, "state", "failed"),
        (None, "rejection", None),
        ("rejection", "code", "unknown"),
        ("rejection", "code", []),
        ("rejection", "provider", "other-provider"),
        ("rejection", "model", "other-model"),
        ("rejection", "response_model", "other-response"),
        ("rejection", "config_revision", "8"),
        ("rejection", "key_source", "user_override"),
        ("rejection", "billing_status", "pending"),
    ],
)
def test_unbound_or_incomplete_receipt_keeps_original_pending_request(
    account, unresolved_receipt, section, field, value
):
    _, attempt = unresolved_receipt
    original = attempt.read_bytes()
    (account.receipt[section] if section else account.receipt)[field] = value
    for _ in range(2):
        status = configuration.get_account_runtime_status("41")
        assert status["qualification"] == "in_progress" and status["retry_required"] is False
        with pytest.raises(configuration.RuntimeSetupError) as retry:
            configuration.get_account_runtime_settings("41", retry=True)
        assert retry.value.code == "runtime_qualification_receipt_pending"
        assert attempt.read_bytes() == original
    assert len(account.attempts) == 1


def test_receipt_query_cannot_release_another_accounts_attempt(account, unresolved_receipt):
    settings, attempt = unresolved_receipt
    original = attempt.read_bytes()
    calls = len(account.calls)
    assert configuration.get_account_runtime_status("42")["qualification"] == "required"
    assert len(account.calls) == calls + 1  # Other account only resolves its own route.
    previous = json.loads(original)
    assert (
        configuration._check_qualification_receipt(
            replace(settings.route, credential="private-account-42"), previous
        )
        == previous
    )
    assert account.calls[-1].headers["Authorization"] == "Bearer private-account-42"
    assert account.calls[-1].url.path.endswith("/" + account.pending_request_id)
    assert attempt.read_bytes() == original and len(account.attempts) == 1


def test_confirmed_context_limit_preserves_independent_qualification(account, unresolved_receipt):
    _, attempt = unresolved_receipt
    account.receipt["rejection"]["code"] = "CODEX_UPSTREAM_CONTEXT_LIMIT"
    status = configuration.get_account_runtime_status("41")
    assert status["qualification"] == "failed" and status["retry_required"] is True
    assert status["error_code"] == "runtime_qualification_receipt_unavailable"
    assert json.loads(attempt.read_text())["pending_request_id"] is None
    assert len(account.attempts) == 1


@pytest.mark.parametrize(
    "defect", [None, "client_request_id", "provider", "billing_status", "usage", "terminal_status"]
)
def test_generated_terminal_requires_original_settled_proof(account, unresolved_receipt, defect):
    _, attempt = unresolved_receipt
    original = attempt.read_bytes()
    account.receipt.pop("rejection")
    usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    proof = {
        "schema": "xcmax.responses-billing.v1",
        "provider": "litellm",
        "model": "team-model",
        "key_source": "platform",
        "config_revision": "7",
        "client_request_id": account.pending_request_id,
        "usage": usage,
        "billing_status": "settled",
        "billed": True,
        "request_id": "original-wallet-request",
        "hold_no": "original-wallet-hold",
        "charge_amount": "0.01",
    }
    if defect and defect != "terminal_status":
        proof[defect] = "mismatched"
    account.receipt["response"] = {
        "id": "original-response",
        "status": [] if defect == "terminal_status" else "completed",
        "model": "claude-fixture",
        "usage": usage,
        "xcagi": proof,
    }
    status = configuration.get_account_runtime_status("41")
    if defect:
        assert status["qualification"] == "in_progress" and status["retry_required"] is False
        assert attempt.read_bytes() == original
    else:
        assert status["error_code"] == "runtime_qualification_receipt_unavailable"
        assert status["qualification"] == "failed" and status["retry_required"] is True
        assert json.loads(attempt.read_text())["pending_request_id"] is None
    assert len(account.attempts) == 1  # A terminal receipt never substitutes for qualification.
