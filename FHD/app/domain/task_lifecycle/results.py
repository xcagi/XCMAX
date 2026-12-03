"""Pure result-envelope classification shared by task execution adapters."""

from __future__ import annotations

import copy
import math
from collections.abc import Iterator
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

STATE_DIMENSION_PROTOCOL = "xcmax.task-state-dimensions.v1"
STATE_DIMENSION_FIELDS = (
    "execution_status",
    "approval_status",
    "verification_status",
    "delivery_status",
)


def verification_supports_business_completion(report: Any) -> bool:
    """Qualify original verifier evidence after its host integrity checks.

    This pure scope check does not authenticate a report or replace readback.
    An accepted transport/admission receipt may settle its original operation,
    but cannot attest a business goal. A summary may contain host control steps;
    those are not business evidence and cannot qualify a summary by themselves.
    """
    if not isinstance(report, dict) or ("accepted" in report and report["accepted"] is not True):
        return False
    if "steps" in report:
        steps = report["steps"]
        if (
            report.get("status") not in ("verified", "not_required")
            or not isinstance(steps, list)
            or not steps
            or any(not isinstance(step, dict) for step in steps)
        ):
            return False
        business_steps = [
            step
            for step in steps
            if not (
                step.get("status") == "not_required"
                and step.get("code") == "host_control_answer_confirmed"
                and step.get("accepted") is True
                and isinstance(step.get("checks"), list)
                and step["checks"]
                and all(
                    isinstance(check, dict)
                    and check.get("source") == "host_confirmation_event"
                    and check.get("status") == "passed"
                    and isinstance(check.get("evidence"), dict)
                    and bool(check["evidence"])
                    for check in step["checks"]
                )
            )
        ]
        return bool(business_steps) and all(
            verification_supports_business_completion(step) for step in business_steps
        )
    checks = report.get("checks")
    if not isinstance(checks, list) or not checks:
        return False
    if report.get("status") == "not_required":
        # The original host may finish an explicitly read-only action after
        # checking its frozen output schema. Its caller has already checked the
        # original read_only contract; this shape grants no independent write
        # proof and is distinct from transport/admission/control observations.
        if report.get("code") != "read_only_output_contract_checked" or len(checks) != 1:
            return False
        check = checks[0]
        if not isinstance(check, dict):
            return False
        schema_evidence = check.get("evidence")
        digest = schema_evidence.get("schema_sha256") if isinstance(schema_evidence, dict) else None
        return bool(
            set(check) == {"check_id", "status", "source", "evidence"}
            and check.get("check_id") == "output_schema"
            and check.get("status") == "passed"
            and check.get("source") == "host_tool_contract"
            and isinstance(schema_evidence, dict)
            and set(schema_evidence) <= {"schema_sha256", "business_fact_verified"}
            and "schema_sha256" in schema_evidence
            and schema_evidence.get("business_fact_verified", False) is False
            and isinstance(digest, str)
            and len(digest) == 64
            and all(char in "0123456789abcdef" for char in digest)
        )
    if report.get("status") != "verified":
        return False
    for check in checks:
        if not isinstance(check, dict):
            return False
        source, evidence = check.get("source"), check.get("evidence")
        if (
            check.get("status") != "passed"
            or not isinstance(source, str)
            or not source.strip()
            or source == "super_employee_outbox"
            or not isinstance(evidence, dict)
            or not evidence
            or any(
                key in evidence
                and (
                    not isinstance(evidence[key], str)
                    or evidence[key] in {"external_tool_receipt", "task_admission"}
                )
                for key in ("scope", "completion_scope")
            )
            or any(
                key in evidence and evidence[key] is not True
                for key in ("business_effect_verified", "business_execution_verified")
            )
        ):
            return False
    return True


def verification_supports_surface_completion(report: Any, contract: Any, output: Any) -> bool:
    """Qualify one original, independently read browser postcondition.

    The caller must first check the original SQL call and perform fresh readback.
    This only completes its frozen page action; it cannot prove an external
    business transaction or replace ``verification_supports_business_completion``.
    """
    from app.domain.autonomy.browser_policy import BROWSER_ACTIONS, BROWSER_OBSERVATIONS
    from app.domain.browser_receipt import evidence_hash

    if not all(isinstance(value, dict) for value in (report, contract, output)):
        return False
    checks = report.get("checks")
    acceptance = contract.get("surface_acceptance")
    if not isinstance(checks, list) or len(checks) != 1 or not isinstance(acceptance, dict):
        return False
    check = checks[0]
    condition = acceptance.get("assertion")
    if not isinstance(check, dict) or not isinstance(condition, dict):
        return False
    evidence = check.get("evidence")
    if not isinstance(evidence, dict) or set(evidence) != {
        "verification_scope",
        "current_state_verified",
        "business_effect_verified",
        "session_id",
        "snapshot_sha256",
        "assertion_sha256",
        "observed_at",
        "contract_sha256",
    }:
        return False
    frozen_at, observed_at = acceptance.get("frozen_at"), evidence.get("observed_at")
    generation = output.get("session_id")
    if (
        report.get("protocol") != "xcagi.result-verification.v1"
        or report.get("status") != "verified"
        or report.get("accepted") is not True
        or report.get("code") != "result_verified"
        or contract.get("protocol") != report["protocol"]
        or not isinstance(contract.get("tool_id"), str)
        or not contract["tool_id"].startswith("mcp__")
        or not isinstance(contract.get("action"), str)
        or contract.get("action") not in BROWSER_ACTIONS - BROWSER_OBSERVATIONS
        or contract.get("read_only") is not False
        or acceptance.get("scope") != "live_page_assertion"
        or acceptance.get("current_state_verified") is not True
        or acceptance.get("business_effect_verified") is not False
        or not all(
            isinstance(acceptance.get(key), str) and acceptance[key]
            for key in ("request_id", "session_scope")
        )
        or (check.get("check_id"), check.get("source"), check.get("status"))
        != ("browser_session", "browser_session", "passed")
        or evidence.get("verification_scope") != "visible_page_assertion"
        or evidence.get("current_state_verified") is not True
        or evidence.get("business_effect_verified") is not False
        or not isinstance(generation, str)
        or not generation
        or evidence.get("session_id") != generation
        or output.get("success") is not True
        or execution_result_error(output)
        or execution_result_requires_reconciliation(output)
        or isinstance(frozen_at, bool)
        or not isinstance(frozen_at, (int, float))
        or isinstance(observed_at, bool)
        or not isinstance(observed_at, (int, float))
        or (isinstance(frozen_at, float) and not math.isfinite(frozen_at))
        or (isinstance(observed_at, float) and not math.isfinite(observed_at))
        or not 0 < frozen_at <= observed_at
        or not isinstance(condition.get("expected"), str)
        or not condition["expected"].strip()
    ):
        return False
    if contract["action"] == "browser_navigate":
        if condition.get("kind") != "url":
            return False
    elif (
        condition.get("kind") != "text"
        or condition.get("session_id") != generation
        or not all(
            isinstance(condition.get(key), str) and condition[key]
            for key in ("observation_call_id", "before_run_id", "before_call_id")
        )
    ):
        return False
    digests = [acceptance.get("config_sha256"), evidence.get("snapshot_sha256")]
    if contract["action"] != "browser_navigate":
        digests.append(condition.get("before_snapshot_sha256"))
    if not all(
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
        for value in digests
    ):
        return False
    try:
        return bool(
            all(report.get(key) == contract.get(key) for key in ("scope", "step_id", "call_id"))
            and report.get("contract_sha256")
            == contract.get("contract_sha256")
            == evidence["contract_sha256"]
            == evidence_hash(
                {key: value for key, value in contract.items() if key != "contract_sha256"}
            )
            and report.get("report_sha256")
            == evidence_hash(
                {key: value for key, value in report.items() if key != "report_sha256"}
            )
            and report.get("evidence_sha256") == evidence_hash(checks)
            and report.get("output_sha256") == evidence_hash(output)
            and evidence["assertion_sha256"] == evidence_hash(condition)
        )
    except (TypeError, ValueError):
        return False


def verification_supports_owned_screen_completion(report: Any, contract: Any, output: Any) -> bool:
    """Qualify one original, independently read owned-screen postcondition.

    This only completes its frozen visible-DOM assertion. It cannot prove an
    external business write and does not replace business-effect verification.
    """
    from app.domain.browser_receipt import evidence_hash

    if not all(isinstance(value, dict) for value in (report, contract, output)):
        return False
    checks = report.get("checks")
    acceptance = contract.get("surface_acceptance")
    if not isinstance(checks, list) or len(checks) != 1 or not isinstance(acceptance, dict):
        return False
    check = checks[0]
    assertion = acceptance.get("assertion")
    if not isinstance(check, dict) or not isinstance(assertion, dict):
        return False
    evidence = check.get("evidence")
    if not isinstance(evidence, dict) or set(evidence) != {
        "verification_scope",
        "current_state_verified",
        "business_effect_verified",
        "session_id",
        "request_id",
        "observed_at",
        "assertion_sha256",
        "observations_sha256",
        "contract_sha256",
    }:
        return False
    frozen_at, observed_at = acceptance.get("frozen_at"), evidence.get("observed_at")
    generation = output.get("session_id")
    if (
        report.get("protocol") != "xcagi.result-verification.v1"
        or report.get("status") != "verified"
        or report.get("accepted") is not True
        or report.get("code") != "result_verified"
        or contract.get("protocol") != report["protocol"]
        or contract.get("tool_id") != "aiopen"
        or contract.get("action")
        not in {"ui_type", "ui_select", "ui_navigate", "ui_click", "ui_upload", "ui_scroll"}
        or contract.get("read_only") is not False
        or acceptance.get("scope") != "live_dom_assertions"
        or acceptance.get("current_state_verified") is not True
        or acceptance.get("business_effect_verified") is not False
        or (check.get("check_id"), check.get("source"), check.get("status"))
        != ("owned_screen", "owned_screen", "passed")
        or evidence.get("verification_scope") != "visible_dom_assertions"
        or evidence.get("current_state_verified") is not True
        or evidence.get("business_effect_verified") is not False
        or not isinstance(generation, str)
        or not generation
        or evidence.get("session_id") != generation
        or assertion.get("session_id") != generation
        or output.get("success") is not True
        or isinstance(frozen_at, bool)
        or not isinstance(frozen_at, (int, float))
        or isinstance(observed_at, bool)
        or not isinstance(observed_at, (int, float))
        or (isinstance(frozen_at, float) and not math.isfinite(frozen_at))
        or (isinstance(observed_at, float) and not math.isfinite(observed_at))
        or not 0 < frozen_at <= observed_at
        or not isinstance(evidence.get("request_id"), str)
        or not evidence["request_id"]
        or evidence.get("request_id") == output.get("request_id")
    ):
        return False
    digests = [
        evidence.get("assertion_sha256"),
        evidence.get("observations_sha256"),
        evidence.get("contract_sha256"),
    ]
    if not all(
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
        for value in digests
    ):
        return False
    try:
        return bool(
            all(report.get(key) == contract.get(key) for key in ("scope", "step_id", "call_id"))
            and report.get("contract_sha256")
            == contract.get("contract_sha256")
            == evidence["contract_sha256"]
            and evidence["assertion_sha256"] == evidence_hash(assertion)
            and report.get("report_sha256")
            == evidence_hash(
                {key: value for key, value in report.items() if key != "report_sha256"}
            )
            and report.get("evidence_sha256") == evidence_hash(checks)
            and report.get("output_sha256") == evidence_hash(output)
        )
    except (TypeError, ValueError):
        return False


class ResultArtifactReference(BaseModel):
    """An authorized reference to original bytes, never a copied business file."""

    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str
    artifact_id: str
    uri: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ResultSource(BaseModel):
    """Versioned projection of the existing SQL Run and its original calls."""

    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str
    parent_run_id: str
    task_id: str
    generation: int = Field(ge=0)
    version: str
    execution_status: str
    verification_status: Literal["verified", "contract_checked", "unverified"]
    output_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    call_ids: list[str]
    step_ids: list[str]
    children: list[str]
    dependencies: list[str]
    evidence: list[dict[str, Any]]
    artifacts: list[ResultArtifactReference]
    subtree_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ResultManifest(BaseModel):
    """A reproducible index over SQL evidence, with no execution or success authority."""

    model_config = ConfigDict(extra="forbid", strict=True)
    protocol: Literal["xcmax.result-manifest.v1"] = "xcmax.result-manifest.v1"
    root_run_id: str
    user_id: str
    tenant_id: str
    mod_id: str
    complete: bool
    state: str
    sources: list[ResultSource] = Field(max_length=10000)
    conflicts: list[dict[str, Any]]
    affected_run_ids: list[str]
    preserved_run_ids: list[str]
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def goal_receipt_evidence(row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Copy business facts without binding the mutable phase display to their digest."""
    operation = {key: copy.deepcopy(row.get(key)) for key in ("tool_id", "action", "params")}
    raw = row.get("receipt")
    receipt = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    receipt.pop("state_dimensions", None)
    # Omit only a derived view matching the already bound execution facts.
    # Contradictory flags and every original execution fact stay in the digest.
    no_effect_failure = receipt.get("status") == "failed" and (
        execution_result_proven_not_executed(receipt)
    )
    if receipt.get("definitive_failure") is no_effect_failure:
        receipt.pop("definitive_failure", None)
    return operation, receipt, isinstance(raw, dict)


_STATE_ALIASES = {
    "success": "completed",
    "succeeded": "completed",
    "done": "completed",
    "ok": "completed",
    "failure": "failed",
    "fail": "failed",
    "error": "failed",
    "denied": "rejected",
    "aborted": "cancelled",
    "outcome_unknown": "unknown",
    "in_progress": "running",
    "inflight": "running",
    "approval_required": "waiting_approval",
    "authorization_required": "waiting_auth",
    "needs_user_input": "waiting_user",
    "waiting": "waiting_user",
    "partial_failure": "partial",
}

_APPROVAL_STATES = {
    "waiting_approval",
    "awaiting_approval",
    "pending_approval",
}
_UNKNOWN_STATES = {
    "unknown",
    "interrupted",
    "partial",
    "partial_success",
    "timeout",
    "timed_out",
}
_ACTIVE_STATES = _UNKNOWN_STATES | {
    "blocked",
    "pending",
    "accepted",
    "queued",
    "planning",
    "running",
    "processing",
    "retrying",
}
_UNFINISHED_STATES = (
    _APPROVAL_STATES
    | _ACTIVE_STATES
    | {
        "waiting_user",
        "waiting_input",
        "awaiting_input",
        "waiting_auth",
        "waiting_authorization",
        "awaiting_auth",
        "requires_token",
        "paused",
        "failed",
        "blocked",
        "cancelled",
        "canceled",
        "rejected",
        "expired",
        "timeout",
        "timed_out",
        "interrupted",
        "partial",
        "partial_success",
    }
)

_EXECUTION_ENVELOPE_KEYS = frozenset(
    {
        "success",
        "ok",
        "error",
        "outcome",
        "execution_state",
        "execution_status",
        "execution_outcome",
        "exit_status",
        "outcome_unknown",
        "reconciliation_required",
        "requires_reconciliation",
        "requires_token",
        "pending_approval",
        "needs_user_input",
        "task_id",
        "execution_id",
    }
)


def execution_result_envelopes(
    data: dict[str, Any], *, include_execution: bool = False
) -> Iterator[dict[str, Any]]:
    """Walk result envelopes; authoritative receipt readers include execution summaries.

    Ordinary control replies may embed a separate unfinished workflow summary.
    Business rows in items/sheets are never interpreted as run states.
    """
    pending: list[tuple[dict[str, Any], dict[str, Any] | None]] = [(data, None)]
    seen: set[int] = set()
    while pending:
        current, data_parent = pending.pop()
        if id(current) in seen:
            continue
        if len(seen) >= 256:
            yield {"error": "任务结果层级超限，需核对原结果", "requires_reconciliation": True}
            return
        seen.add(id(current))
        # A tool can return an order/customer row in data. Its generic status
        # describes that entity, not whether the tool ran (e.g. cancelled order).
        # Keep business evidence visible, but classify only explicit execution
        # envelopes. Nested output/result wrappers retain their ordinary meaning.
        # Trace adapters copy their own run ID onto business data; only an
        # independent child-run identity denotes an execution envelope.
        if data_parent is not None and not (
            _EXECUTION_ENVELOPE_KEYS.intersection(current)
            or any(
                current.get(key)
                and current[key] not in (data_parent.get("run_id"), data_parent.get("agent_run_id"))
                for key in ("run_id", "agent_run_id")
            )
        ):
            yield {key: value for key, value in current.items() if key not in {"state", "status"}}
        else:
            yield current
        children = [
            (current.get(key), current if key == "data" else None)
            for key in (
                "result",
                "output",
                "data",
                "payload",
                "final_output",
                "business_result",
                "chat_payload",
            )
        ]
        if include_execution:
            children.append((current.get("execution"), None))
        for key in ("outputs", "node_outputs"):
            outputs = current.get(key)
            if isinstance(outputs, dict):
                children.extend((value, None) for value in outputs.values())
            elif isinstance(outputs, list):
                children.extend((value, None) for value in outputs)
        for key in ("tool_records", "legacy_tool_records", "_tool_records"):
            records = current.get(key)
            if isinstance(records, list):
                children.extend(
                    (record.get("output"), None) for record in records if isinstance(record, dict)
                )
        pending.extend((item, flag) for item, flag in reversed(children) if isinstance(item, dict))


def execution_result_states(data: dict[str, Any]) -> set[str]:
    """Normalize transport aliases once for the existing run, batch and verifier adapters."""
    return {
        _STATE_ALIASES.get(state, state)
        for key in (
            "state",
            "status",
            "outcome",
            "execution_state",
            "execution_status",
            "agent_status",
            "run_status",
            "execution_outcome",
            "exit_status",
        )
        if (state := str(data.get(key) or "").strip().lower())
    }


def execution_result_wait_reason(data: dict[str, Any]) -> str:
    """Describe a known wait without merging user input into business approval."""
    reasons: set[str] = set()
    for result in execution_result_envelopes(data):
        states = execution_result_states(result)
        if result.get("requires_token") or states & {
            "waiting_auth",
            "waiting_authorization",
            "awaiting_auth",
            "requires_token",
        }:
            reasons.add("authorization")
        if result.get("pending_approval") or states & _APPROVAL_STATES:
            reasons.add("approval")
        if result.get("needs_user_input") or states & {
            "waiting_user",
            "waiting_input",
            "awaiting_input",
        }:
            reasons.add("input")
        if "paused" in states:
            reasons.add("paused")
    return next(
        (
            reason
            for reason in ("authorization", "approval", "input", "paused")
            if reason in reasons
        ),
        "",
    )


def execution_result_error(data: dict[str, Any]) -> str:
    """Inspect canonical result envelopes, never infer success from HTTP delivery."""
    for result in execution_result_envelopes(data):
        if result.get("error"):
            return str(result["error"])
        for key in ("verification", "artifact_postcondition"):
            report = result.get(key)
            if report is False:
                return "任务结果未通过核验"
            if not isinstance(report, dict):
                continue
            states = execution_result_states(report)
            verdict = str(report.get("verdict") or "").strip().lower()
            states.add(_STATE_ALIASES.get(verdict, verdict))
            # This only rejects explicit negative receipts. A claimed pass is
            # not independent evidence; its collection belongs to the verifier.
            if (
                report.get("error")
                or states & (_UNFINISHED_STATES | {"unverified", "not_verified", "inconclusive"})
                or any(
                    report.get(flag) is False for flag in ("success", "ok", "passed", "accepted")
                )
                or (report.get("verified") is False and "not_required" not in states)
            ):
                return str(
                    report.get("error")
                    or report.get("reason")
                    or report.get("message")
                    or "任务结果未通过核验"
                )
        if (
            execution_result_states(result) & _UNFINISHED_STATES
            or result.get("reconciliation_required")
            or result.get("requires_reconciliation")
            or result.get("outcome_unknown") is True
            or result.get("pending_approval")
            or result.get("requires_token")
            or result.get("needs_user_input")
            or (
                (result.get("execution_accepted") is True or result.get("accepted") is True)
                and "completed" not in execution_result_states(result)
            )
        ):
            return str(result.get("message") or "任务尚未完成")
        outputs = result.get("outputs")
        if isinstance(outputs, dict):
            outputs = list(outputs.values())
        if isinstance(outputs, list) and any(not isinstance(item, dict) for item in outputs):
            return "任务结果无效"
    for result in execution_result_envelopes(data):
        if result.get("success") is False or result.get("ok") is False:
            return str(result.get("message") or result.get("summary") or "任务执行失败")
    return ""


def execution_result_outcome_unknown(
    data: dict[str, Any], *, include_execution: bool = False
) -> bool:
    """Distinguish uncertain effects from ordinary pending or approval states."""
    return any(
        execution_result_states(result) & _UNKNOWN_STATES
        or result.get("reconciliation_required")
        or result.get("requires_reconciliation")
        or result.get("outcome_unknown") is True
        for result in execution_result_envelopes(data, include_execution=include_execution)
    )


def execution_result_proven_not_executed(data: dict[str, Any]) -> bool:
    """An explicit failed receipt must consistently attest that no effect occurred."""
    execution = data.get("execution")
    if not (
        data.get("success") is False
        and isinstance(execution, dict)
        and execution.get("outcome") == "not_executed"
        and execution.get("committed") is False
    ):
        return False
    return not execution_result_outcome_unknown(data, include_execution=True) and all(
        not execution_result_states(row)
        - {"failed", "cancelled", "rejected", "expired", "not_started", "not_executed"}
        and not any(
            row.get(flag)
            for flag in (
                "success",
                "ok",
                "verified",
                "execution_accepted",
                "accepted",
                "pending_approval",
                "requires_token",
                "needs_user_input",
                "requires_user_decision",
            )
        )
        and ("committed" not in row or row["committed"] is False)
        and row.get("effect") in (None, "none")
        and (
            "execution" not in row
            or (
                isinstance(row["execution"], dict)
                and row["execution"].get("outcome") == "not_executed"
                and row["execution"].get("committed") is False
            )
        )
        and row.get("in_flight", 0) == 0
        and row.get("unknown", 0) == 0
        for row in execution_result_envelopes(data, include_execution=True)
    )


def execution_result_pending_state(data: dict[str, Any]) -> str:
    """Project an unfinished receipt without treating acceptance as completion."""
    if execution_result_outcome_unknown(data):
        return "unknown"
    waiting = execution_result_wait_reason(data)
    if waiting:
        return {
            "authorization": "waiting_auth",
            "approval": "waiting_approval",
            "input": "waiting_input",
            "paused": "paused",
        }[waiting]
    states = set().union(
        *(execution_result_states(row) for row in execution_result_envelopes(data))
    )
    # The orchestration may be blocked precisely because an acknowledged effect
    # is still pending independent readback. Keep that known effect state rather
    # than presenting the stopped graph as a failed request or a new unknown.
    for row in execution_result_envelopes(data):
        report = row.get("verification")
        if (
            isinstance(report, dict)
            and report.get("protocol") == "xcagi.result-verification.v1"
            and report.get("accepted") is False
            and row.get("execution_state")
            in {"pending", "accepted", "queued", "running", "processing"}
        ):
            return str(row["execution_state"])
    pending = next(
        (
            state
            for state in (
                "blocked",
                "retrying",
                "running",
                "processing",
                "planning",
                "queued",
                "pending",
                "accepted",
            )
            if state in states
        ),
        "",
    )
    if not pending and any(
        (row.get("execution_accepted") is True or row.get("accepted") is True)
        and "completed" not in execution_result_states(row)
        for row in execution_result_envelopes(data)
    ):
        return "queued"
    return pending


def execution_result_requires_reconciliation(data: dict[str, Any]) -> bool:
    """Preserve unresolved execution through the same envelopes used by verification.

    Known accepted waits stay unfinished and do not invent an unknown effect.
    """
    known_wait = bool(execution_result_wait_reason(data))
    return any(
        execution_result_states(result) & (_UNKNOWN_STATES if known_wait else _ACTIVE_STATES)
        or result.get("reconciliation_required")
        or result.get("requires_reconciliation")
        or result.get("outcome_unknown") is True
        or (
            not known_wait
            and (result.get("execution_accepted") is True or result.get("accepted") is True)
            and "completed" not in execution_result_states(result)
        )
        for result in execution_result_envelopes(data)
    )


def normalize_execution_result(data: dict[str, Any]) -> dict[str, Any]:
    """Keep the first receipt and durable replay on the same result contract.

    A transport success cannot override an unfinished or failed child execution.
    Retain its original identity/evidence while making the outer status usable
    by execution, billing and graph consumers. Business status is not run state.
    """
    error = execution_result_error(data)
    requires_reconciliation = execution_result_requires_reconciliation(data)
    if not (error or requires_reconciliation):
        return data
    result = dict(data)
    if error:
        result.update(success=False, message=error)
    if requires_reconciliation:
        result.update(success=False, retryable=False)
        # A confirmed wait is still unfinished; independent uncertain evidence
        # continues to override it and retain the original readback fence.
        if execution_result_outcome_unknown(data) or execution_result_wait_reason(data) not in {
            "authorization",
            "approval",
            "input",
        }:
            result.update(outcome="unknown", reconciliation_required=True)
    return result


def execution_result_awaits_approval(data: dict[str, Any]) -> bool:
    """Keep known approval/credential waits distinct from successful execution."""
    return execution_result_wait_reason(data) in {"approval", "authorization"}
