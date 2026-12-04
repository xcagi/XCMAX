"""Actual account setup and frozen-route continuity with synthetic qualifications."""

from __future__ import annotations

import copy
from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.application.agent_runtime import configuration
from app.application.agent_runtime import model_feedback as routing
from app.infrastructure.llm.model_router import RoutingRequest, get_model_router, reset_model_router
from app.infrastructure.xiaox.policy import RuntimePolicyError
from tests.test_application.test_xiaox_account_configuration import account as account
from tests.test_application.test_xiaox_model_gateway import gateway as gateway
from tests.test_application.test_xiaox_model_gateway import post


@pytest.fixture(autouse=True)
def routing_config(monkeypatch):
    monkeypatch.delenv("FHD_MODEL_ROUTING_ENABLED", raising=False)
    monkeypatch.delenv("FHD_MODEL_SMALL", raising=False)
    monkeypatch.delenv("FHD_MODEL_LARGE", raising=False)
    reset_model_router()
    yield
    reset_model_router()


def test_task_routing_binds_qualified_alternates_only_and_resumes_same_order(account, monkeypatch):
    routes = [
        ("litellm", "team-model"),
        ("litellm", "qualified-alternate"),
        ("litellm", "unqualified"),
    ]
    discovery = Mock(return_value=routes)
    monkeypatch.setattr(routing.FailoverDiscovery, "candidates", discovery)
    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "qualified-alternate", "platform"),
    )
    alternate = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(configuration, "enterprise_model_for_actor", lambda _owner: None)
    primary = configuration.get_account_runtime_settings("41")
    staged = configuration.get_account_runtime_settings("41", qualify=False, task_routing=True)
    assert staged.route.identity == primary.route.identity
    assert staged.authorized_route_identities() == [
        primary.route.identity,
        alternate.route.identity,
    ]
    assert len(account.attempts) == 2
    previous = {
        **staged.route.runtime_identity(),
        "fallback_routes": [alternate.route.runtime_identity()],
    }
    discovery.reset_mock(side_effect=True)
    discovery.side_effect = AssertionError("continuation must not discover replacement models")
    resumed = configuration.get_account_runtime_settings("41", previous=previous, task_routing=True)
    assert [
        route.identity for route in resumed.qualified_routes()
    ] == staged.authorized_route_identities()


def qualified_routes(account, monkeypatch):
    original = configuration.resolve_account_route

    def resolve(*args, **kwargs):
        result = original(*args, **kwargs)
        if result["model"] == "large-qualified":
            result = copy.deepcopy(result)
            result["model_capabilities"]["context_window"] = 64000
        return result

    monkeypatch.setattr(configuration, "resolve_account_route", resolve)
    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "large-qualified", "platform"),
    )
    alternate = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(configuration, "enterprise_model_for_actor", lambda _owner: None)
    primary = configuration.get_account_runtime_settings("41")
    discovery = Mock(return_value=[("litellm", "team-model"), ("litellm", "large-qualified")])
    monkeypatch.setattr(routing.FailoverDiscovery, "candidates", discovery)
    return primary, alternate, discovery


def test_capability_matching_uses_existing_evidence_without_new_probe(account, monkeypatch):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    router = get_model_router()
    assert router.select_qualified(
        RoutingRequest("hello", required_capabilities=("tools",)), [primary, alternate]
    ) in (primary, alternate)
    with pytest.raises(RuntimePolicyError, match="capabilities"):
        router.select_qualified(
            RoutingRequest("hello", required_capabilities=("vision",)), [primary, alternate]
        )
    assert len(account.attempts) == 2


@pytest.mark.parametrize(
    "body,required",
    [
        (
            {
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": "data:image/png;base64,fixture"}
                        ],
                    }
                ]
            },
            ("vision",),
        ),
        (
            {
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "fixture",
                        "schema": {"type": "object"},
                    }
                }
            },
            ("schema",),
        ),
        (
            {
                "tools": [
                    {
                        "type": "function",
                        "name": "mcp__xcmax__execute_action",
                        "parameters": {"type": "object"},
                    }
                ]
            },
            ("tools",),
        ),
    ],
)
def test_actual_model_capability_denial_precedes_io_and_billing(gateway, body, required):
    from app.infrastructure.billing import model_usage as ledger

    client, store, calls, _, app = gateway
    checked = []

    def deny(route, requirements):
        checked.append((route.identity, requirements))
        raise RuntimePolicyError("No independent capability evidence")

    app.state.xiaox_require_model_capabilities = deny
    response = post(client, **body)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "model_capability_unverified"
    assert checked == [(app.state.xiaox_model_route.identity, required)]
    assert not calls and not store.binding.metadata.get("model_requests")
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    # Plain text mentioning a capability is not a structured image/schema input.
    assert post(client, input="Discuss image_url and JSON schema in plain text.").status_code == 200
    assert len(calls) == 1 and len(checked) == 1


@pytest.mark.parametrize("message,large", [("请分析本月销售", True), ("你好", False)])
def test_default_auto_routing_selects_only_qualified_capacity(account, monkeypatch, message, large):
    primary, alternate, discovery = qualified_routes(account, monkeypatch)
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=RoutingRequest(message)
    )
    assert selected.route.identity == (alternate if large else primary).route.identity
    assert len(account.attempts) == 2
    assert discovery.call_count == 1
    assert get_model_router().status()["qualified_selections"] == 1
    assert get_model_router().status()["primary_changes"] == int(large)
    assert selected.authorized_route_identities() == (
        [alternate.route.identity] if large else [primary.route.identity, alternate.route.identity]
    )


@pytest.mark.parametrize(
    "samples,alternate_score,explicit_model,expected_alternate",
    [
        (5, 0.8, False, True),
        (4, 1.0, False, False),
        (5, float("nan"), False, False),
        (5, 0.8, True, False),
    ],
)
def test_task_feedback_only_breaks_qualified_capacity_ties_in_trusted_scope(
    account, monkeypatch, samples, alternate_score, explicit_model, expected_alternate
):
    from app.application.agent_orchestrator.run_repository import AgentRunRepository
    from app.application.agent_runtime import model_feedback

    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "quality-qualified", "platform"),
    )
    alternate = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(configuration, "enterprise_model_for_actor", lambda _owner: None)
    primary = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(
        routing.FailoverDiscovery,
        "candidates",
        Mock(return_value=[("litellm", "team-model"), ("litellm", "quality-qualified")]),
    )
    feedback = Mock(
        return_value={
            primary.route.identity: {"samples": 5, "pass_rate": 0.4, "observed": True},
            alternate.route.identity: {
                "samples": samples,
                "pass_rate": alternate_score,
                "observed": True,
            },
        }
    )
    monkeypatch.setattr(model_feedback, "model_quality_feedback", feedback)
    if explicit_model:
        monkeypatch.setenv("FHD_MODEL_SMALL", "team-model")
        reset_model_router()
    repository = Mock(spec=AgentRunRepository)
    scope = routing.RoutingScope(repository, "trusted-tenant", "trusted-mod")
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=RoutingRequest("你好"), routing_scope=scope
    )
    assert selected.route.identity == (alternate if expected_alternate else primary).route.identity
    assert set(selected.authorized_route_identities()) == {
        primary.route.identity,
        alternate.route.identity,
    }
    feedback.assert_called_once_with(
        repository,
        user_id="41",
        tenant_id="trusted-tenant",
        mod_id="trusted-mod",
        route_identities=[primary.route.identity, alternate.route.identity],
    )
    assert len(account.attempts) == 2  # Reading feedback never qualifies or calls a model.
    feedback.reset_mock()
    previous = {
        **selected.route.runtime_identity(),
        "fallback_routes": [
            item.route.runtime_identity() for item in selected.authorized_fallbacks
        ],
    }
    resumed = configuration.get_account_runtime_settings(
        "41",
        previous=previous,
        task_routing=True,
        routing_request=RoutingRequest("请分析"),
        routing_scope=scope,
    )
    assert resumed.authorized_route_identities() == selected.authorized_route_identities()
    feedback.assert_not_called()


def test_explicit_disable_stops_new_discovery_but_keeps_frozen_recovery(account, monkeypatch):
    primary, alternate, discovery = qualified_routes(account, monkeypatch)
    frozen = configuration.get_account_runtime_settings("41", qualify=False, task_routing=True)
    previous = {
        **frozen.route.runtime_identity(),
        "fallback_routes": [item.route.runtime_identity() for item in frozen.authorized_fallbacks],
    }
    monkeypatch.setenv("FHD_MODEL_ROUTING_ENABLED", "0")
    reset_model_router()
    discovery.side_effect = AssertionError("No new route discovery is authorized")
    selected = configuration.get_account_runtime_settings("41", task_routing=True)
    assert selected.route.identity == primary.route.identity
    assert selected.authorized_fallbacks == ()
    resumed = configuration.get_account_runtime_settings("41", previous=previous, task_routing=True)
    assert resumed.authorized_route_identities() == [
        primary.route.identity,
        alternate.route.identity,
    ]
    assert len(account.attempts) == 2


def test_explicit_model_preference_is_not_replaced_by_automatic_routing(account, monkeypatch):
    _, alternate, discovery = qualified_routes(account, monkeypatch)
    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "large-qualified", "platform"),
    )
    discovery.side_effect = AssertionError("Explicit model choice is exact")
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=RoutingRequest("你好")
    )
    assert selected.route.identity == alternate.route.identity
    assert selected.authorized_fallbacks == ()
    assert len(account.attempts) == 2


def test_account_qualification_is_never_borrowed_or_automatically_probed(account, monkeypatch):
    primary, _, _ = qualified_routes(account, monkeypatch)
    selected = configuration.get_account_runtime_settings("42", qualify=False, task_routing=True)
    assert selected.runtime_root != primary.runtime_root
    assert selected.authorized_fallbacks == ()
    assert len(account.attempts) == 2


def test_new_task_can_use_qualified_backup_after_confirmed_quota_refusal(account, monkeypatch):
    _, alternate, _ = qualified_routes(account, monkeypatch)
    # A new signed revision invalidates only the default route's earlier evidence.
    original = configuration.resolve_account_route

    def resolve(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        if snapshot["model"] == "team-model":
            snapshot["config_revision"] = "8"
        return snapshot

    monkeypatch.setattr(configuration, "resolve_account_route", resolve)
    account.succeeds = False
    account.error_code = "runtime_model_quota_exhausted"
    with pytest.raises(configuration.RuntimeSetupError):
        configuration.get_account_runtime_settings("41")
    original_request = configuration.get_account_runtime_settings("41", qualify=False)
    selected = configuration.get_account_runtime_settings("41", task_routing=True)
    assert selected.route.identity == alternate.route.identity
    with pytest.raises(configuration.RuntimeSetupError):
        configuration.get_account_runtime_settings(
            "41", previous=original_request.route.runtime_identity(), task_routing=True
        )
    assert len(account.attempts) == 3


@pytest.mark.parametrize(
    "field,value",
    [
        ("credential", "other-account"),
        ("base_url", "https://other.test/v1"),
        ("key_source", "user_override"),
    ],
)
def test_fallback_cannot_change_authorized_account_or_funding(account, monkeypatch, field, value):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    changed = replace(alternate, route=replace(alternate.route, **{field: value}))
    with pytest.raises(RuntimePolicyError, match="authorized platform account"):
        replace(primary, authorized_fallbacks=(changed,))


def test_larger_output_cannot_shrink_original_input_budget(account, monkeypatch):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    changed = replace(
        alternate, route=replace(alternate.route, context_window=32000, max_output_tokens=8000)
    )
    with pytest.raises(RuntimePolicyError, match="capacity cannot shrink"):
        replace(primary, authorized_fallbacks=(changed,))


def expire_qualification(settings):
    import json

    path = settings.qualification_file.with_name("setup-attempt.json")
    attempt = json.loads(path.read_text())
    attempt["qualified_at"] -= 86401
    path.write_text(json.dumps(attempt))


def test_expired_qualification_refreshes_once_for_new_task_and_never_on_resume(
    account, monkeypatch
):
    primary, _, _ = qualified_routes(account, monkeypatch)
    expire_qualification(primary)
    before = len(account.attempts)
    status = configuration.get_account_runtime_status("41")
    assert status["qualification"] == "required"
    assert status["refresh_due"] is True and status["automatic_refresh"] is True
    assert len(account.attempts) == before
    configuration.get_account_runtime_settings(
        "41", previous=primary.route.runtime_identity(), task_routing=True
    )
    assert len(account.attempts) == before
    configuration.get_account_runtime_settings("41", task_routing=True)
    configuration.get_account_runtime_settings("41", task_routing=True)
    assert len(account.attempts) == before + 1
    assert configuration.get_account_runtime_status("41")["qualification"] == "passed"


def test_failed_automatic_refresh_does_not_repeat_paid_probe(account, monkeypatch):
    primary, _, _ = qualified_routes(account, monkeypatch)
    expire_qualification(primary)
    before = len(account.attempts)
    account.succeeds = False
    for _ in range(2):
        with pytest.raises(configuration.RuntimeSetupError):
            configuration.get_account_runtime_settings("41", task_routing=True)
    assert len(account.attempts) == before + 1
    assert configuration.get_account_runtime_status("41")["qualification"] == "failed"


def test_explicit_freshness_opt_out_prevents_automatic_paid_revalidation(account, monkeypatch):
    primary, _, _ = qualified_routes(account, monkeypatch)
    expire_qualification(primary)
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", "0")
    before = len(account.attempts)
    configuration.get_account_runtime_settings("41", task_routing=True)
    assert len(account.attempts) == before


def test_unqualified_named_model_does_not_override_account_candidates(account, monkeypatch):
    primary, _, _ = qualified_routes(account, monkeypatch)
    monkeypatch.setenv("FHD_MODEL_SMALL", "unqualified-private-model")
    reset_model_router()
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=RoutingRequest("hello")
    )
    assert selected.route.identity == primary.route.identity
    assert len(account.attempts) == 2


def test_stale_standby_is_not_frozen_as_fresh_authorization(account, monkeypatch):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    expire_qualification(alternate)
    selected = configuration.get_account_runtime_settings("41", task_routing=True)
    assert selected.route.identity == primary.route.identity
    assert selected.authorized_fallbacks == ()
    assert len(account.attempts) == 2
