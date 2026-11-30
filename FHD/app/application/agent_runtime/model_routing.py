"""Select and freeze qualified model routes inside the existing account lifecycle."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from app.application.agent_orchestrator.run_repository import AgentRunRepository
from app.application.market_llm.protocols import PreparedChatRoute
from app.application.market_llm.routing import FailoverDiscovery
from app.infrastructure.llm.model_router import RoutingRequest, get_model_router
from app.infrastructure.xiaox.policy import (
    RuntimePolicyError,
    RuntimeSettings,
    qualification_host_identity,
    qualification_refresh_due,
)


@dataclass(frozen=True)
class RoutingScope:
    """Host-bound scope for reading original task outcomes, never model authority."""

    repository: AgentRunRepository
    tenant_id: str
    mod_id: str


def account_task_routes(
    owner: str,
    settings: RuntimeSettings,
    prepared: PreparedChatRoute,
    previous: dict[str, Any] | None,
    routing_request: RoutingRequest | None = None,
    routing_scope: RoutingScope | None = None,
) -> RuntimeSettings:
    """Freeze exact same-account candidates before business execution."""
    from app.application.agent_runtime.configuration import (
        RuntimeSetupError,
        _account_runtime_inputs,
        _read_setup_attempt,
        enterprise_model_for_actor,
        httpx_sync_client,
    )

    route = settings.route
    assert route is not None and settings.qualification_file is not None
    if route.key_source != "platform":
        return settings
    fallbacks = []
    if previous is not None:
        frozen = previous.get("fallback_routes", [])
        if (
            not isinstance(frozen, list)
            or len(frozen) > 2
            or any(not isinstance(item, dict) for item in frozen)
        ):
            raise RuntimeSetupError("runtime_changed", "原任务备用路由记录无效。")
        for identity in frozen:
            candidate, _, _ = _account_runtime_inputs(owner, identity)
            candidate.require_qualified()
            fallbacks.append(candidate)
        return replace(settings, authorized_fallbacks=tuple(fallbacks))

    router = get_model_router()
    # Explicit account choices remain exact. Recovered tasks above keep their
    # original authorization even after a configuration switch changes.
    if not router.enabled or enterprise_model_for_actor(owner):
        return settings
    discovery = FailoverDiscovery(
        prepared.connection,
        lambda: discovery._fetch("/api/llm/catalog"),
        httpx_sync_client,
        {"provider": prepared.route[0], "model": prepared.route[1]},
    )
    for candidate_choice in discovery.candidates(*prepared.route):
        if candidate_choice == prepared.route:
            continue
        try:
            candidate, _, _ = _account_runtime_inputs(owner, selected_candidate=candidate_choice)
            candidate.require_qualified()
            assert candidate.qualification_file is not None
            attempt_path = candidate.qualification_file.with_name("setup-attempt.json")
            if attempt_path.exists() and qualification_refresh_due(
                _read_setup_attempt(attempt_path, candidate.qualification_file)
            ):
                continue
            replace(settings, authorized_fallbacks=(*fallbacks, candidate))
        except (RuntimeSetupError, RuntimePolicyError):
            continue
        fallbacks.append(candidate)
        if len(fallbacks) == 2:
            break
    if fallbacks and routing_request is not None:
        try:
            settings.require_qualified()
        except RuntimePolicyError:
            pass
        else:
            candidates = [settings, *fallbacks]
            quality_scores = {}
            if routing_scope is not None:
                from app.application.agent_runtime.model_feedback import model_quality_feedback

                observations = model_quality_feedback(
                    routing_scope.repository,
                    user_id=owner,
                    tenant_id=routing_scope.tenant_id,
                    mod_id=routing_scope.mod_id,
                    route_identities=[
                        candidate.route.identity for candidate in candidates if candidate.route
                    ],
                )
                quality_scores = {
                    identity: observation["pass_rate"]
                    for identity, observation in observations.items()
                    if observation["observed"]
                    and observation["samples"] >= 5
                    and observation["pass_rate"] is not None
                }
            selected = router.select_qualified(
                routing_request, candidates, quality_scores=quality_scores
            )
            compatible: list[RuntimeSettings] = []
            for candidate in candidates:
                if candidate is selected:
                    continue
                try:
                    candidate.require_capabilities(routing_request.required_capabilities)
                    replace(selected, authorized_fallbacks=(*compatible, candidate))
                except RuntimePolicyError:
                    continue
                compatible.append(candidate)
            return replace(selected, authorized_fallbacks=tuple(compatible))
    if fallbacks:
        attempt = _read_setup_attempt(
            settings.qualification_file.with_name("setup-attempt.json"), settings.qualification_file
        )
        if (
            attempt.get("state") == "failed"
            and attempt.get("route_identity") == route.identity
            and attempt.get("host_identity") == qualification_host_identity()
            and attempt.get("error_code")
            in {
                "runtime_model_quota_exhausted",
                "runtime_model_request_conflict",
                "runtime_model_rate_limited",
                "runtime_model_gateway_unavailable",
            }
        ):
            try:
                settings.require_qualified()
            except RuntimePolicyError:
                # Only a new, not-yet-bound business task can choose a new primary.
                # The failed qualification and its billing evidence stay on the original route.
                selected, *remaining = fallbacks
                compatible = []
                for candidate in remaining:
                    try:
                        replace(selected, authorized_fallbacks=(*compatible, candidate))
                    except RuntimePolicyError:
                        continue
                    compatible.append(candidate)
                return replace(selected, authorized_fallbacks=tuple(compatible))
    return replace(settings, authorized_fallbacks=tuple(fallbacks))
