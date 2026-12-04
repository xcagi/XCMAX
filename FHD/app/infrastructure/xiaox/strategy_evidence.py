"""Observe original native probes and runtime capacity without dispatching work."""

from __future__ import annotations

import copy
import os
from typing import Any

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.result_verification import (
    _accepted_report_valid,
    latest_step_call,
    verified_effect_receipt,
)
from app.application.agent_orchestrator.run_models import active_plan_steps
from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.receipts import read_call_receipt


def _scope(binding: Any) -> dict[str, str]:
    return {
        "parent_run_id": binding.run_id,
        "owner_id": binding.run.user_id,
        "tenant_id": tenant_id_of_run(binding.run),
        "mod_id": mod_id_of_run(binding.run),
        "parent_goal_digest": str(binding.run.metadata.get("runtime_goal_digest") or ""),
    }


def _seal(binding: Any, evidence: dict[str, Any]) -> dict[str, Any]:
    result = {
        "protocol": "strategy_evidence.v1",
        **_scope(binding),
        **evidence,
        "business_effect_verified": False,
        "proves_candidate_execution": False,
    }
    result["source_digest"] = canonical_hash(result)
    return result


def collect_strategy_evidence(
    bridge: Any, binding: Any, probe_call_ids: list[str]
) -> list[dict[str, Any]]:
    """Re-read settled parent calls, retaining each original child's proof owner.

    These are existing observations, not new executions. Callers must use normal
    task_evidence first to settle accounting; this reader never records a receipt.
    """
    if (
        not isinstance(probe_call_ids, list)
        or len(probe_call_ids) > 32
        or any(
            not isinstance(value, str) or not value or len(value) > 160 for value in probe_call_ids
        )
        or len(set(probe_call_ids)) != len(probe_call_ids)
    ):
        raise XiaoxBindingError("strategy_evidence_invalid", "探查必须引用唯一的原父任务调用")
    binding = bridge.store.check_current(binding.run_id, generation=binding.metadata["generation"])
    result, seen = [], set()
    for identity in probe_call_ids:
        original = binding.metadata.get("calls", {}).get(identity)
        if not isinstance(original, dict):
            raise XiaoxBindingError("strategy_evidence_invalid", "探查调用不属于原父任务")
        spec = bridge.authorized_action_spec(binding, original)
        preview = (spec.tool_id, spec.action) == ("elt_import", "preview")
        if not spec.is_read_only_call(original.get("params") or {}) and not preview:
            raise XiaoxBindingError(
                "strategy_evidence_not_read_only", "该调用不是只读探查或原生预演"
            )
        receipt = read_call_receipt(bridge.store, binding, original)
        child = bridge.store.repository.get(
            str(receipt.get("run_id") or original.get("child_run_id") or "")
        )
        if preview and child is not None:
            from app.application.elt.preview_verification import read_preview_evidence

            steps = active_plan_steps(child, include_compensations=True)
            record = latest_step_call(child, steps[0]) if len(steps) == 1 else None
            if record is not None:
                native = read_preview_evidence(
                    record, record.output, child.metadata.get("runtime_context") or {}
                )
                if (
                    native.get("status") != "verified"
                    or native.get("code") != "result_preview_verified"
                    or not any(
                        check.get("status") == "passed"
                        and check.get("source") == "elt_preview"
                        and (check.get("evidence") or {}).get("scope") == "preview_only"
                        and (check.get("evidence") or {}).get("business_effect_verified") is False
                        for check in native.get("checks", [])
                    )
                ):
                    raise XiaoxBindingError(
                        "strategy_preview_unverified", "原生预演事实已变化或尚未核验"
                    )
        if (
            receipt.get("verified") is not True
            or receipt.get("success") is not True
            or receipt.get("status") != "completed"
            or receipt.get("pending_approval")
            or receipt.get("reconciliation_required")
            or original.get("state") != "completed"
            or original.get("child_run_id") != receipt.get("run_id")
            or original.get("accounted_cost_units", -1) < receipt.get("ai_cost_units_total", 0)
        ):
            raise XiaoxBindingError("strategy_evidence_unsettled", "请先核验并结清原探查调用")
        child = bridge.store.repository.get(receipt["run_id"])
        if (
            child is None
            or child.status != "completed"
            or child.updated_at != receipt.get("child_updated_at")
            or child.user_id != binding.run.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(binding.run)
            or mod_id_of_run(child) != mod_id_of_run(binding.run)
            or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != binding.run_id
            or (child.metadata.get("task_context") or {}).get("task_id")
            != original.get("child_task_id")
        ):
            raise XiaoxBindingError("strategy_evidence_changed", "原探查范围或回执已变化")
        steps = active_plan_steps(child, include_compensations=True)
        if len(steps) != 1 or (child.metadata.get("plan_revision") or {}).get("version", 0):
            raise XiaoxBindingError("strategy_evidence_changed", "探查必须保留原始单次调用")
        step = steps[0]
        record = latest_step_call(child, step)
        if (
            record is None
            or step.status != "completed"
            or record.status != "completed"
            or (step.tool_id, step.action, step.params)
            != (original.get("tool_id"), original.get("action"), original.get("params"))
            or not _accepted_report_valid(child, step, record)
            or (
                not preview
                and (record.metadata.get("verification_contract") or {}).get("read_only")
                is not True
            )
            or (child.run_id, record.call_id) in seen
        ):
            raise XiaoxBindingError("strategy_evidence_unverified", "探查缺少唯一的原始绑定回执")
        seen.add((child.run_id, record.call_id))
        level = (
            "independent_readback"
            if verified_effect_receipt(child, step)
            else "contract_checked_observation"
        )
        native = {}
        if preview:
            from app.application.elt.preview_verification import read_preview_evidence

            native = read_preview_evidence(
                record, record.output, child.metadata.get("runtime_context") or {}
            )
            if (
                level != "independent_readback"
                or native.get("status") != "verified"
                or native.get("code") != "result_preview_verified"
                or not any(
                    check.get("status") == "passed"
                    and check.get("source") == "elt_preview"
                    and (check.get("evidence") or {}).get("scope") == "preview_only"
                    and (check.get("evidence") or {}).get("business_effect_verified") is False
                    for check in native.get("checks", [])
                )
            ):
                raise XiaoxBindingError(
                    "strategy_preview_unverified", "原生预演事实已变化或尚未核验"
                )
            level = "native_preview"
        result.append(
            _seal(
                binding,
                {
                    "source": "native_elt_preview" if preview else "original_parent_read_only",
                    "parent_call_id": identity,
                    "child_run_id": child.run_id,
                    "child_task_id": original["child_task_id"],
                    "child_call_id": record.call_id,
                    "child_updated_at": child.updated_at,
                    "tool_id": spec.tool_id,
                    "action": spec.action,
                    "schema_digest": spec.schema_digest,
                    "input_sha256": canonical_hash(record.params),
                    "contract_sha256": record.metadata["verification_contract"]["contract_sha256"],
                    "output_sha256": record.metadata["verification_output_sha256"],
                    "report_sha256": record.metadata["verification"]["report_sha256"],
                    "observed_duration_ms": record.duration_ms
                    if record.started_at
                    and record.finished_at
                    and type(record.duration_ms) is int
                    and record.duration_ms >= 0
                    else None,
                    "original_child_cost_units": receipt["ai_cost_units_total"],
                    "verification_level": level,
                    "scope": "preview_only" if preview else "read_observation",
                    "native_checks": copy.deepcopy(native.get("checks", [])),
                },
            )
        )
    return result


def review_strategy_previews(bridge: Any, binding: Any, revision: Any, specs: dict) -> list[dict]:
    """Apply the signed workbook writer's existing in-memory plan review only."""
    from app.application.agent_orchestrator.param_references import unresolved_placeholders
    from app.application.agent_orchestrator.verification_workbook import (
        is_workbook_write,
        review_workbook_write,
    )

    binding = bridge.store.check_current(binding.run_id, generation=binding.metadata["generation"])
    result = []
    for node in revision.nodes:
        if (node.tool_id, node.action) != ("employee", "execute") or not is_workbook_write(
            node.params
        ):
            continue
        if unresolved_placeholders(node.params):
            continue  # Future outputs cannot be substituted with speculative files.
        spec = bridge.authorized_action_spec(
            binding,
            {
                "tool_id": node.tool_id,
                "action": node.action,
                "params": node.params,
            },
        )
        if spec.schema_digest != specs[node.node_id].schema_digest:
            raise XiaoxBindingError("schema_changed", "工作簿预检能力契约已变化")
        context = bridge._child_context(binding, {"child_task_id": ""})
        try:
            review, changes = review_workbook_write(node.params, context)
        except (OSError, ValueError, PermissionError) as exc:
            raise XiaoxBindingError(
                "strategy_preview_unavailable", "原工作簿计划未通过受信预检"
            ) from exc
        result.append(
            _seal(
                binding,
                {
                    "source": "owned_workbook_plan_review",
                    "source_node_id": node.node_id,
                    "tool_id": node.tool_id,
                    "action": node.action,
                    "schema_digest": spec.schema_digest,
                    "input_sha256": canonical_hash(node.params),
                    "verification_level": "native_static_review",
                    "scope": "preview_only",
                    "review": review,
                    "change_count": len(changes),
                },
            )
        )
    return result


def strategy_resource_facts(binding: Any) -> dict[str, Any]:
    """Observe existing process-local limits; never reserve or start a worker."""
    from app.application.agent_orchestrator import task_dispatcher
    from app.infrastructure.workflow.langgraph_runtime import _ReadersWriterGate
    from app.utils.resilience import rate_limiter

    with task_dispatcher._dispatcher_lock:
        dispatcher = task_dispatcher._dispatcher
    snapshot = dispatcher.snapshot() if dispatcher is not None else None
    concurrency, tenant_limit, _threshold, _cooldown = rate_limiter._tool_gate_limits()
    tenant = tenant_id_of_run(binding.run)
    with rate_limiter._tool_gate_lock:
        global_active = rate_limiter._tool_inflight
        tenant_active = rate_limiter._tool_inflight_by_tenant.get(tenant, 0)
    try:
        action_limit = max(
            1, min(concurrency, int(os.environ.get("XCAGI_TOOL_MAX_INFLIGHT_PER_ACTION", "8")))
        )
    except ValueError:
        action_limit = min(concurrency, 8)
    return {
        "protocol": "strategy_resources.v1",
        "scope": "current_process",
        "tenant_id": tenant,
        "dispatcher": {
            "status": "observed" if snapshot else "unknown",
            **(
                {key: snapshot[key] for key in ("running", "max_workers", "active_count")}
                if snapshot
                else {}
            ),
        },
        "tool_slots": {
            "status": "observed",
            "global_limit": concurrency,
            "global_active": global_active,
            "tenant_limit": tenant_limit,
            "tenant_active": tenant_active,
            "per_action_limit": action_limit,
            "per_action_availability": "not_observed",
        },
        "parallel_read_limit": _ReadersWriterGate(parallel=True)._max_readers,
        "reservation_created": False,
        "future_availability": "unknown",
        "named_resource_capacity": "unknown",
    }
