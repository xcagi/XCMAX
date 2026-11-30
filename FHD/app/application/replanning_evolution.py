"""Run one optional Retort proposal on the original learning tick and SQL lease."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import time
from copy import deepcopy
from pathlib import Path

from app.infrastructure.neuro_learning import canonical, digest


def _configured_protocol():
    # The existing operator-owned Retort RSI protocol is the only command
    # source. Feedback, prompts, model output and request parameters cannot set it.
    configured = os.environ.get("MODSTORE_RETORT_RSI_PROTOCOL", "")
    if not configured:
        return None
    path = Path(configured)
    if path.stat().st_size > 2_000_000:
        raise ValueError("Retort protocol exceeds the bounded input size")
    protocol = json.loads(path.read_bytes())
    if not isinstance(protocol, dict):
        raise ValueError("Retort protocol must be an object")
    if protocol.get("surface") != "replanning_strategy":
        return None
    return digest(protocol), deepcopy(protocol)


def verify_replanning_protocol_sources(protocol):
    from retort_engine.evolution_optimizer import validate_replanning_protocol

    from app.application.agent_runtime.instructions import REPLANNING_STRATEGY_PROMPT
    from app.application.neuro_learning import verify_replanning_sources
    from app.build_identity import verified_source_sha

    if protocol["frozen"].get("source_sha") != verified_source_sha():
        raise ValueError("replanning source reader does not match the frozen host build")
    validate_replanning_protocol(protocol, {"replanning_strategy": REPLANNING_STRATEGY_PROMPT})

    cases = [row for name in ("trainset", "valset", "holdout") for row in protocol[name]]
    expected = [row["event_id"] for row in cases]
    if len(expected) != len(set(expected)) or not 3 <= len(expected) <= 300:
        raise ValueError("replanning source inventory is duplicate or unbounded")
    scope = protocol["frozen"]["scope_sha256"]
    observed = verify_replanning_sources(scope=scope, event_ids=expected)
    originals = {row["event_id"]: row for row in observed}
    if len(originals) != len(expected) or set(originals) != set(expected):
        raise ValueError("replanning original SQL source is unavailable or revoked")
    for case in cases:
        original = originals[case["event_id"]]
        extra = original.get("extra") or {}
        decision = (extra.get("replanning_experience") or {}).get("decision") or {}
        # Sequence is a read cursor, not part of the original event identity.
        source = {key: value for key, value in original.items() if key != "sequence"}
        if (
            case.get("source") != source
            or case.get("source_evidence_sha256") != digest(source)
            or case.get("scope") != scope
            or case.get("root_task_id") != extra.get("root_run_id")
            or case.get("input_sha256") != decision.get("goal_contract_digest")
            or case.get("observed_at") != original.get("ts")
        ):
            raise ValueError("replanning dataset differs from current original SQL evidence")


def run_replanning_candidate_tick(*, store, max_seconds=5, max_candidates=1):
    """Prepare a reviewable source patch; never approve, apply or publish it.

    Crashed or timed-out attempts stay unknown until their existing evidence is
    reconciled. A scheduler retry cannot redraw datasets or run another search.

    max_seconds is an admission and worker budget, not a whole-tick hard
    deadline. Synchronous host SQL/readback keeps the original connection/pool
    timeouts and is not cancelled here. Its elapsed time reduces the budget
    available to proposal, measurement and process cleanup; an overrun blocks
    dispatch or retaining a measured candidate, rather than claiming SQL was
    forcibly interrupted.
    """
    blocked = {"status": "BLOCKED", "automatically_applied": False}
    if (
        type(max_seconds) not in (int, float)
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 60
        or type(max_candidates) is not int
        or max_candidates != 1
    ):
        return {**blocked, "reason": "invalid_replanning_optimization_budget"}
    started = time.monotonic()
    try:
        configured = _configured_protocol()
        if configured is None:
            return {**blocked, "reason": "operator_replanning_protocol_unconfigured"}
        from retort_engine.evolution_optimizer import (
            optimize_protocol,
            replanning_seed,
            validate_replanning_protocol,
        )
        from retort_engine.secure_artifacts import (
            SecureArtifactError,
            read_private_json,
            write_private_json,
        )

        from app.application.agent_runtime.instructions import REPLANNING_STRATEGY_PROMPT
        from app.build_identity import verified_source_sha

        template_id, protocol = configured
        if not (
            os.environ.get("RETORT_ARTIFACT_MASTER_KEY")
            or os.environ.get("MODSTORE_LLM_MASTER_KEY")
        ):
            return {**blocked, "reason": "retort_private_artifact_key_unconfigured"}
        seed = {"replanning_strategy": REPLANNING_STRATEGY_PROMPT}
        frozen = validate_replanning_protocol(protocol, seed)
        if replanning_seed(protocol, source_sha=verified_source_sha()) != seed:
            raise ValueError("replanning protocol does not bind the running host source")
        verify_replanning_protocol_sources(protocol)
        candidate_id = digest({"protocol": protocol, "seed": seed})
        scope = frozen["scope_sha256"]
        claimed = store.claim(scope, lease_seconds=max_seconds + 60)
        if claimed is None:
            return {**blocked, "reason": "learning_scope_busy"}
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        return {
            **blocked,
            "reason": "replanning_protocol_or_original_source_unavailable",
            "error": type(exc).__name__,
        }

    token, state = claimed
    previous = state.get("replanning_evolution") or {}
    if previous.get("candidate_id") == candidate_id:
        if previous.get("stage") == "running":
            previous = {
                **previous,
                "stage": "interrupted_unknown",
                "reason": "original_attempt_requires_reconciliation",
            }
            state["replanning_evolution"] = previous
        store.checkpoint(scope, token, state, release=True)
        return {**blocked, **previous, "resumed": True}
    # A different template/input cannot erase an unfinished attempt's identity.
    if previous.get("stage") in {"running", "interrupted_unknown"}:
        store.checkpoint(scope, token, state, release=True)
        return {
            **blocked,
            "reason": "previous_attempt_requires_reconciliation",
            "candidate_id": previous.get("candidate_id"),
        }
    attempt = {
        "candidate_id": candidate_id,
        "template_id": template_id,
        "frozen_sha256": protocol["frozen_sha256"],
        "stage": "running",
        "started_at": time.time(),
        "automatically_applied": False,
        "source_manifest": [
            {"event_id": row["event_id"], "source_evidence_sha256": row["source_evidence_sha256"]}
            for name in ("trainset", "valset", "holdout")
            for row in protocol[name]
        ],
    }
    state["replanning_evolution"] = attempt
    store.checkpoint(scope, token, state)
    try:
        evidence = Path(protocol["evidence_dir"]) / "replanning" / candidate_id
        evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        protocol_path = evidence / "protocol.json"
        if (
            protocol_path.exists()
            and read_private_json(protocol_path, allow_legacy=False) != protocol
        ):
            raise ValueError("persisted Retort protocol changed")
        write_private_json(protocol_path, protocol)
        remaining = max_seconds - (time.monotonic() - started)
        if remaining <= 0:
            raise TimeoutError("replanning source verification exhausted the tick budget")
        result = optimize_protocol(protocol_path, seed=seed, max_seconds=remaining)
        # The second original read detects revocation or source repair during a
        # measured search before any result can be handed to the approval path.
        verify_replanning_protocol_sources(protocol)
        if time.monotonic() - started >= max_seconds:
            raise TimeoutError("replanning verification exhausted the tick budget")
        encoded = canonical(result)
        if len(encoded.encode()) > 200_000:
            raise ValueError("replanning proposal exceeds the retained evidence budget")
        write_private_json(evidence / "candidate.json", result)
        attempt.update(
            stage="candidate_for_review"
            if result["status"] == "proposed"
            else "no_verified_improvement",
            result=result,
            evidence_sha256=hashlib.sha256(encoded.encode()).hexdigest(),
            completed_at=time.time(),
        )
    except (
        ImportError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        TimeoutError,
        SecureArtifactError,
        subprocess.SubprocessError,
    ) as exc:
        attempt.update(
            stage="interrupted_unknown",
            reason="original_attempt_requires_reconciliation",
            error=type(exc).__name__,
        )
    state["replanning_evolution"] = attempt
    store.checkpoint(scope, token, state, release=True)
    return {**blocked, **attempt}
