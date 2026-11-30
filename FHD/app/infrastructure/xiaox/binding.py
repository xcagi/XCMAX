"""Run-scoped Xiaox grants on the existing durable AgentRun CAS repository.

Only product control-plane glue lives here. The external runtime never owns
identity, task approval, or business receipts. Tokens are audience-separated and
only their hashes are persisted; resuming a thread cannot resurrect authority.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import math
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any

from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_digest

_KEY = "xiaox_runtime"
_AUDIENCES = frozenset({"mcp", "model"})
_MAX_TOOL_INVOCATIONS = 1024
_TOOL_LOOP_REPETITIONS = 8
_TOOL_LOOP_MAX_PERIOD = 4
_TOOL_STOP_MESSAGES = {
    "tool_call_budget_exhausted": "原任务工具调用次数已达上限，已确认回执保留",
    "tool_loop_detected": "检测到重复工具调用且结果无进展，已确认回执保留",
}
_IDENTITY_FIELDS = (
    "user_id",
    "actor_id",
    "tenant_id",
    "mod_id",
    "active_mod_id",
    "_actor_authorization",
    "_mod_authorization",
    "session_id",
    "conversation_id",
    "_conversation_revision",
    "workspace_id",
    "workspace_root",
    "parent_run_id",
    "parent_task_id",
    "root_run_id",
    "employee_id",
    "employee_tool_allowlist",
    "_employee_gate_contract",
)


def has_legacy_runtime_binding(run: AgentRun) -> bool:
    """Detect unreconciled persisted runtime protocols, including partial upgrades."""
    return (
        run.intent == "codex.runtime"
        or run.metadata.get("runtime_type") == "codex"
        or "codex_runtime" in run.metadata
        or any(
            key in run.metadata
            for key in (
                "_codex_queued_request",
                "_codex_system_prompt",
                "_codex_input_data",
                "_codex_history",
            )
        )
        or "codex_result" in run.final_output
    )


class XiaoxBindingError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def dispatch_budget_units(contract: dict[str, Any]) -> int:
    """Turn an explicit dispatch estimate into a bounded integer ledger slice."""
    requirements = contract.get("requirements") or {}
    if not isinstance(requirements, dict):
        raise XiaoxBindingError("budget_slice_required", "派工预算合同格式无效")
    explicit = requirements.get("budget_units")
    value = explicit
    if value is None:
        value = requirements.get("estimated_cost_units")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (isinstance(value, float) and not math.isfinite(value))
        or value < 0
    ):
        raise XiaoxBindingError("budget_slice_required", "派工需要明确的非负预算额度")
    if explicit is not None and type(value) is not int:
        raise XiaoxBindingError("invalid_cost", "预算额度必须是整数")
    return math.ceil(value)


def _dispatch_budget_scope(parent: AgentRun, child: AgentRun) -> None:
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

    if (
        parent.run_id == child.run_id
        or parent.user_id != child.user_id
        or tenant_id_of_run(parent) != tenant_id_of_run(child)
        or mod_id_of_run(parent) != mod_id_of_run(child)
        or (child.metadata.get("runtime_context") or {}).get("parent_run_id") != parent.run_id
    ):
        raise XiaoxBindingError("owner_changed", "预算预留不属于原父子任务范围")


def reserve_dispatch_budget(parent: AgentRun, children: list[AgentRun]) -> bool:
    """Reserve batch slices on the original Run ledger inside the caller's SQL CAS.

    The publication transaction must lock and save this parent and every child.
    A child already in Xiaox's original call ledger keeps that existing owner.
    No business or network callbacks run while these balances are changed.
    """
    from app.application.agent_runtime.verification_budget import verification_reserve
    from app.domain.task_lifecycle.budget import (
        apply_ai_budget_metadata,
        budget_exceeded_payload,
        extract_ai_cost_budget_units,
    )

    if len({child.run_id for child in children}) != len(children):
        raise XiaoxBindingError("call_conflict", "同一子任务不能重复预留预算")
    additions = []
    calls = ((parent.metadata.get(_KEY) or {}).get("calls") or {}).values()
    for child in children:
        _dispatch_budget_scope(parent, child)
        task_id = (child.metadata.get("task_context") or {}).get("task_id")
        original_calls = [
            call
            for call in calls
            if call.get("child_run_id") == child.run_id
            or (task_id and call.get("child_task_id") == task_id)
        ]
        if original_calls:
            if any(call.get("child_run_id") not in {"", child.run_id} for call in original_calls):
                raise XiaoxBindingError("evidence_mismatch", "原调用已绑定其他子任务")
            if child.metadata.get("parent_budget_reservation"):
                raise XiaoxBindingError("evidence_mismatch", "子任务存在重复预算来源")
            continue
        contract = child.metadata.get("dispatch_contract")
        if not isinstance(contract, dict):
            raise XiaoxBindingError("budget_slice_required", "子任务缺少原派工预算合同")
        units = dispatch_budget_units(contract)
        if budget_exceeded_payload(child, scope="dispatch_child"):
            raise XiaoxBindingError("budget_exceeded", "子任务预算契约无效或已超额")
        existing_budget = extract_ai_cost_budget_units(child.metadata)
        if existing_budget is not None:
            units = min(units, existing_budget)
        prior = child.metadata.get("parent_budget_reservation")
        if prior is not None:
            if not isinstance(prior, dict) or (
                prior.get("parent_run_id"),
                prior.get("budget_units"),
            ) != (parent.run_id, units):
                raise XiaoxBindingError("call_conflict", "原子任务预算预留不得改写")
            continue
        additions.append((child, units))
    if not additions:
        return False
    reserve = int(parent.metadata.get("reserved_cost_units") or 0)
    _, review_units = verification_reserve(parent.metadata.get(_KEY) or {})
    amount = sum(units for _, units in additions)
    if budget_exceeded_payload(
        parent, additional_cost_units=reserve + review_units + amount, scope="dispatch_batch"
    ):
        raise XiaoxBindingError("budget_exceeded", "父任务预算不足，未预留或发布任何子任务")
    for child, units in additions:
        apply_ai_budget_metadata(child, {"ai_cost_budget_units": units})
        child.metadata["parent_budget_reservation"] = {
            "parent_run_id": parent.run_id,
            "budget_units": units,
            "remaining_units": units,
            "accounted_units": 0,
            "state": "held",
        }
    parent.metadata["reserved_cost_units"] = reserve + amount
    return True


def settle_dispatch_budget(parent: AgentRun, child: AgentRun) -> bool:
    """Settle only the original child's durable costs under the same parent lock.

    Unknown outcomes retain unspent reservations. Re-reading the same receipt
    changes neither balance, and accounting is independent from success rewards.
    """
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
    from app.domain.task_lifecycle.agent_runtime_results import model_unsettled
    from app.domain.task_lifecycle.budget import refresh_ai_budget_metadata
    from app.domain.task_lifecycle.results import execution_result_outcome_unknown

    original = child.metadata.get("parent_budget_reservation")
    if original is None:
        return False
    _dispatch_budget_scope(parent, child)
    if not isinstance(original, dict) or original.get("parent_run_id") != parent.run_id:
        raise XiaoxBindingError("evidence_mismatch", "预算回执与原父任务不一致")
    prior = copy.deepcopy(original)
    values = [
        prior.get("budget_units"),
        prior.get("remaining_units"),
        prior.get("accounted_units"),
        child.metadata.get("ai_cost_units_total", 0),
        *[call.cost_units for call in child.tool_calls],
        *[call.cost_units for call in child.llm_calls],
    ]
    if any(type(value) is not int or value < 0 for value in values):
        raise XiaoxBindingError("evidence_mismatch", "原子任务计费回执无效")
    if (
        prior["remaining_units"] > prior["budget_units"]
        or prior.get("state") not in {"held", "settled"}
        or (prior["state"] == "settled" and prior["remaining_units"])
    ):
        raise XiaoxBindingError("evidence_mismatch", "原子任务预算预留余额无效")
    amount = max(values[3], sum(values[4:]))
    unknown = (
        requires_retry_reconciliation(child)
        or model_unsettled(child.metadata.get(_KEY) or {})
        or bool(child.metadata.get("reserved_cost_units"))
        or any(step.status in {"running", "retrying"} for step in child.steps)
        or any(
            execution_result_outcome_unknown(output, include_execution=True)
            for output in [
                child.final_output,
                *[step.output for step in child.steps],
                *[call.output for call in child.tool_calls],
            ]
        )
    )
    delta = max(amount - prior["accounted_units"], 0)
    release = min(prior["remaining_units"], delta)
    if child.status in AGENT_TERMINAL_STATES and not unknown:
        release = prior["remaining_units"]
        prior["state"] = "settled"
    prior["remaining_units"] -= release
    prior["accounted_units"] = max(amount, prior["accounted_units"])
    if prior == original:
        return False
    reserved = int(parent.metadata.get("reserved_cost_units") or 0)
    if release > reserved:
        raise XiaoxBindingError("evidence_mismatch", "原父任务预算预留不足以结算此回执")
    parent.metadata["reserved_cost_units"] = reserved - release
    parent.metadata["ai_cost_units_total"] = (
        int(parent.metadata.get("ai_cost_units_total") or 0) + delta
    )
    child.metadata["parent_budget_reservation"] = prior
    refresh_ai_budget_metadata(parent)
    return True


def _tool_observation(name: str, result: dict[str, Any]) -> dict[str, Any]:
    if name != "execute_action":
        return result
    # Compare business facts, not fresh child/call IDs or accounting timestamps.
    # Preserve the entire tool output: changing business data is real progress.
    return {
        **{
            key: result.get(key)
            for key in ("success", "verified", "status", "execution", "error_code", "artifacts")
        },
        "tool_calls": [
            {key: row.get(key) for key in ("tool_id", "action", "params", "output", "status")}
            for row in result.get("tool_calls") or []
        ],
    }


def _identity(run: AgentRun) -> str:
    context = run.metadata.get("runtime_context") or {}
    identity = {"owner": run.user_id, **{k: context.get(k) for k in _IDENTITY_FIELDS}}
    if "_credential_authorization" in context:
        identity["_credential_authorization"] = context["_credential_authorization"]
    return canonical_digest(identity)


@dataclass(frozen=True)
class XiaoxBinding:
    run: AgentRun

    @property
    def run_id(self) -> str:
        return self.run.run_id

    @property
    def context(self) -> dict[str, Any]:
        return copy.deepcopy(self.run.metadata.get("runtime_context") or {})

    @property
    def metadata(self) -> dict[str, Any]:
        return copy.deepcopy(self.run.metadata[_KEY])

    @property
    def thread_id(self) -> str:
        return str(self.metadata.get("thread_id") or "")


@dataclass(frozen=True)
class XiaoxGrant:
    binding: XiaoxBinding
    mcp_token: str
    model_token: str


def prepare_xiaox_resume(run: AgentRun, *, requested_by: str, command_id: str) -> None:
    """Stage the original control intent; the existing worker starts execution."""
    run.status, run.error = "queued", ""
    run.metadata["control"] = {
        "state": "running",
        "requested_by": requested_by,
        "command_id": command_id,
    }
    run.add_event("run.resumed", "原 Xiaox 任务恢复", {"command_id": command_id})


class XiaoxBindingStore:
    def __init__(self, repository: SQLAlchemyAgentRunRepository | None = None) -> None:
        if repository is None:
            from app.application.agent_orchestrator.run_repository import get_agent_run_repository

            resolved = get_agent_run_repository()
        else:
            resolved = repository
        if not isinstance(resolved, SQLAlchemyAgentRunRepository):
            raise XiaoxBindingError("durable_storage_required", "Xiaox 运行需要持久化任务仓储")
        self.repository = resolved

    @staticmethod
    def _reject_legacy_binding(run: AgentRun) -> None:
        # Do not initialize a second ledger over a pre-upgrade binding,
        # including cleanup/error paths, before reconciling its effects.
        if has_legacy_runtime_binding(run):
            raise XiaoxBindingError(
                "runtime_migration_required", "原运行绑定尚待迁移，禁止重建运行状态"
            )

    def get(self, run_id: str) -> XiaoxBinding:
        run = self.repository.get(run_id)
        if run is None:
            raise XiaoxBindingError("binding_missing", "Xiaox 运行绑定不存在")
        self._reject_legacy_binding(run)
        if not isinstance(run.metadata.get(_KEY), dict):
            raise XiaoxBindingError("binding_missing", "Xiaox 运行绑定不存在")
        return XiaoxBinding(run)

    def update(
        self,
        run_id: str,
        mutation: Callable[[AgentRun, dict[str, Any]], None],
        *,
        generation: int | None = None,
        retry_failed: bool = False,
        guard: Callable[[Any, AgentRun, dict[str, Any], bool], None] | None = None,
        skip_unchanged: bool = False,
    ) -> XiaoxBinding:
        """Retry only pure metadata changes, never replay a business callback."""
        for _ in range(8):
            previous = self.repository.get(run_id)
            if previous is None:
                raise XiaoxBindingError("binding_missing", "原任务不存在")
            self._reject_legacy_binding(previous)
            current = copy.deepcopy(previous)
            metadata = current.metadata.setdefault(_KEY, {})
            if generation is not None:
                self._validate_current(current, metadata, generation)
            if retry_failed:
                self._validate_authority(previous, metadata)
            if guard is None:
                mutation(current, metadata)
                if skip_unchanged and current.to_dict() == previous.to_dict():
                    # Re-observing identical receipts must not create a new SQL
                    # version. The full mutation still validates and settles facts.
                    return self.get(run_id)
                accepted = self.repository.save_if_unchanged(
                    current, previous, allow_safe_retry=retry_failed
                )
            else:
                from app.application.aiopen.service import api_key_execution_publication_scope
                from app.db.models.agent import AgentRunRecord

                # Current control commands share this original run fence.
                # The callback only inspects authority and mutates metadata;
                # it never performs model/tool I/O or commits this session.
                # Credential revocation already owns the registry lock. Hold
                # that scope before acquiring SQL locks and through commit.
                with (
                    api_key_execution_publication_scope(
                        previous.metadata.get("runtime_context") or {}
                    ) as credential_current,
                    self.repository.transaction() as db,
                ):
                    db.query(AgentRunRecord).filter_by(run_id=run_id).update(
                        {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
                    )
                    record = db.get(AgentRunRecord, run_id, populate_existing=True)
                    locked = self.repository._record_to_run(record) if record is not None else None
                    if locked is None:
                        raise XiaoxBindingError("binding_missing", "原任务不存在")
                    if locked.to_dict() != previous.to_dict():
                        continue
                    guard(db, current, metadata, credential_current)
                    mutation(current, metadata)
                    accepted = skip_unchanged and current.to_dict() == previous.to_dict()
                    if not accepted:
                        accepted = self.repository.save_if_unchanged_in_session(
                            db, current, previous, allow_safe_retry=retry_failed
                        )
                    if not accepted:
                        db.rollback()
            if accepted:
                return self.get(run_id)
        raise XiaoxBindingError("binding_conflict", "任务状态已变化，请重新读取")

    def publication_error_in_session(
        self,
        db: Any,
        run: AgentRun,
        metadata: dict[str, Any],
        *,
        generation: int | None = None,
        credential_current: bool | None = None,
    ) -> XiaoxBindingError | None:
        """Fence success publication without denying evidence or shutdown writes.

        The caller already owns the original run write lock. Login/account
        authority stays locked until that same transaction commits. Normal
        finalization has revoked its runtime tokens, so token expiry and active
        budgets do not invalidate an already observed execution receipt.
        """
        from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
        from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord
        from app.db.models.user import Session as UserSession
        from app.db.models.user import User
        from app.infrastructure.auth.agent_mod_scope import (
            AgentModAuthorizationError,
            _bound_actor,
        )

        try:
            if generation is not None and metadata.get("generation") != generation:
                raise XiaoxBindingError("token_invalid", "原运行授权已被更新")
            current, seen = run, set()
            for _ in range(16):
                if current.run_id in seen:
                    raise XiaoxBindingError("owner_changed", "任务父子关联形成循环")
                seen.add(current.run_id)
                command = (
                    db.query(AgentTaskCommandRecord)
                    .filter_by(run_id=current.run_id)
                    .order_by(
                        AgentTaskCommandRecord.created_at.desc(),
                        AgentTaskCommandRecord.command_id.desc(),
                    )
                    .first()
                )
                if command is not None and command.status in {"requested", "applied"}:
                    if command.action in {"cancel", "pause"}:
                        code = "cancelled" if command.action == "cancel" else "paused"
                        raise XiaoxBindingError(code, "任务已请求取消或暂停，原回执保留")
                if current.status in {"cancelled", "paused"}:
                    raise XiaoxBindingError(current.status, "任务已取消或暂停，原回执保留")
                if (
                    current.metadata.get("non_retryable")
                    or (current.metadata.get("recovery") or {}).get("state")
                    == "manual_reconciliation_required"
                ):
                    raise XiaoxBindingError("reconciliation_required", "原业务效果尚需核对")
                parent_id = (current.metadata.get("runtime_context") or {}).get("parent_run_id")
                if not parent_id:
                    break
                parent = (
                    db.query(AgentRunRecord)
                    .filter_by(run_id=parent_id)
                    .populate_existing()
                    .with_for_update(skip_locked=True)
                    .one_or_none()
                )
                parent_run = self.repository._record_to_run(parent) if parent is not None else None
                if parent_run is None or (
                    parent_run.user_id,
                    tenant_id_of_run(parent_run),
                    mod_id_of_run(parent_run),
                ) != (run.user_id, tenant_id_of_run(run), mod_id_of_run(run)):
                    raise XiaoxBindingError("owner_changed", "原父任务归属或控制状态不可核验")
                current = parent_run
            else:
                raise XiaoxBindingError("owner_changed", "任务父子关联层级超限")
            context = run.metadata.get("runtime_context") or {}
            if "_credential_authorization" in context and credential_current is not True:
                raise XiaoxBindingError("owner_changed", "原调用凭据已失效或无法核验，输出未发布")
            binding = context.get("_actor_authorization") or {}
            if type(binding.get("session_row_id")) is not int or not str(run.user_id).isdecimal():
                raise AgentModAuthorizationError("原账号会话绑定无效")
            # Other control paths may hold a user or parent row first. Busy
            # authority is withheld, never waited on while owning the run.
            user = (
                db.query(User)
                .filter_by(id=int(run.user_id))
                .populate_existing()
                .with_for_update(skip_locked=True)
                .one_or_none()
            )
            session = (
                db.query(UserSession)
                .filter_by(id=binding["session_row_id"])
                .populate_existing()
                .with_for_update(skip_locked=True)
                .one_or_none()
            )
            if user is None or session is None:
                raise AgentModAuthorizationError("原账号会话已失效或正在变更")
            actor = _bound_actor(context, session=db)
            if str(actor.id) != run.user_id or metadata.get("identity_digest") != _identity(run):
                raise AgentModAuthorizationError("原账号或业务范围已变化")
            self._validate_goal(run, metadata)
            # Mod conversation storage has its own existing scope/revision
            # gate. A HOST transaction must never read its table as a substitute.
            conversation = context.get("conversation_id") or context.get("session_id")
            if conversation and not context.get("_mod_authorization"):
                from app.db.models.ai import AIConversationSession

                row = (
                    db.query(AIConversationSession)
                    .filter_by(session_id=conversation)
                    .populate_existing()
                    .with_for_update(skip_locked=True)
                    .one_or_none()
                )
                if (
                    row is None
                    or row.user_id != actor.id
                    or row.deleted_at is not None
                    or type(context.get("_conversation_revision")) is not int
                    or row.revision != context["_conversation_revision"]
                ):
                    raise XiaoxBindingError("conversation_changed", "原会话已变更，输出未发布")
        except AgentModAuthorizationError:
            return XiaoxBindingError("owner_changed", "原账号授权已变更，输出未发布")
        except XiaoxBindingError as exc:
            return exc
        return None

    @staticmethod
    def _validate_goal(run: AgentRun, metadata: dict[str, Any]) -> str:
        from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal

        legacy_unstarted = (
            "version" not in metadata
            and type(metadata.get("generation")) is int
            and metadata["generation"] == 0
            and metadata.get("runtime_status") == "not_started"
            and metadata.get("coordinator_active") is False
            and metadata.get("revoked") is True
            and not any(
                metadata.get(key)
                for key in (
                    "calls",
                    "token_hashes",
                    "thread_id",
                    "model_requests",
                    "active_started_at",
                    "active_seconds",
                    "model_reconciliation_required",
                )
            )
        )
        if (
            metadata
            and not legacy_unstarted
            and (type(metadata.get("version")) is not int or metadata["version"] != 1)
        ):
            raise XiaoxBindingError(
                "runtime_contract_unsupported", "原运行绑定版本不受支持，请保留原件并核对兼容性"
            )
        if not run.metadata.get("runtime_goal_contract"):
            if metadata.get("calls") or run.metadata.get("runtime_goal_digest"):
                raise XiaoxBindingError("goal_changed", "原任务目标合同已丢失")
            return ""  # Initial host binding only; claim_call requires the contract.
        try:
            digest = validate_runtime_goal(run)
        except (TypeError, ValueError, KeyError) as exc:
            raise XiaoxBindingError("goal_changed", "原任务目标或授权范围已变化") from exc
        if metadata.get("goal_digest", digest) not in {"", digest}:
            raise XiaoxBindingError("goal_changed", "原任务目标合同不能改变")
        return digest

    @staticmethod
    def _validate_authority(run: AgentRun, metadata: dict[str, Any]) -> None:
        from app.application.agent_orchestrator.run_lifecycle import continuation_conversation_error
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

        context = dict(run.metadata.get("runtime_context") or {})
        try:
            actor = _bound_actor(context)
        except AgentModAuthorizationError as exc:
            raise XiaoxBindingError("owner_changed", "原登录身份或业务范围已失效") from exc
        if str(actor.id) != str(run.user_id) or (
            metadata.get("identity_digest") and metadata["identity_digest"] != _identity(run)
        ):
            raise XiaoxBindingError("owner_changed", "运行绑定的账号、租户或能力范围已变化")
        if "_credential_authorization" in context:
            from app.application.aiopen.service import api_key_execution_context_current

            try:
                credential_current = api_key_execution_context_current(context)
            except OSError as exc:
                raise XiaoxBindingError("owner_changed", "原调用凭据无法核验") from exc
            if not credential_current:
                raise XiaoxBindingError("owner_changed", "原调用凭据已撤销、过期或授权范围已变化")
        if context.get("session_id") or context.get("conversation_id"):
            if type(context.get("_conversation_revision")) is not int:
                raise XiaoxBindingError("conversation_changed", "会话运行缺少可信历史版本")
            if error := continuation_conversation_error(run, context):
                raise XiaoxBindingError("conversation_changed", error)
        XiaoxBindingStore._validate_goal(run, metadata)

    def create(
        self,
        run_id: str,
        *,
        ttl_seconds: int = 900,
        allowed_actions: list[str] | None = None,
        runtime_config: dict[str, Any] | None = None,
    ) -> XiaoxGrant:
        if type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 3600:
            raise XiaoxBindingError("invalid_ttl", "运行授权有效期必须在 30 至 3600 秒之间")
        config = copy.deepcopy(runtime_config or {})
        if any(x in json.dumps(config).lower() for x in ('"api_key"', '"token"', '"secret"')):
            raise XiaoxBindingError("invalid_config", "运行配置不得持久化凭据")
        tokens = {audience: f"{run_id}.{secrets.token_urlsafe(32)}" for audience in _AUDIENCES}

        def grant(run: AgentRun, metadata: dict[str, Any]) -> None:
            self._validate_authority(run, metadata)
            self._validate_control(run)
            now = time.time()
            if metadata.get("coordinator_active") and float(metadata.get("expires_at", 0)) > now:
                raise XiaoxBindingError("binding_conflict", "该任务已有活动的 Xiaox 执行者")
            if metadata.get("model_reconciliation_required") or any(
                call.get("state") in {"reserved", "unknown"}
                for call in (metadata.get("model_requests") or {}).values()
            ):
                raise XiaoxBindingError("reconciliation_required", "原模型请求或计量结果尚待核对")
            if "runtime_config" in metadata and metadata["runtime_config"] != config:
                raise XiaoxBindingError("runtime_changed", "在途任务不能更换运行时或模型配置")
            normalized = sorted(set(allowed_actions)) if allowed_actions is not None else None
            if "allowed_actions" in metadata and metadata["allowed_actions"] != normalized:
                raise XiaoxBindingError("owner_changed", "续跑不能改变原工具授权范围")
            metadata.update(
                version=1,
                identity_digest=_identity(run),
                goal_digest=self._validate_goal(run, metadata),
                runtime_config=config,
                allowed_actions=normalized,
                coordinator_active=True,
                revoked=False,
                expires_at=now + ttl_seconds,
                generation=int(metadata.get("generation", 0)) + 1,
                token_hashes={a: hashlib.sha256(t.encode()).hexdigest() for a, t in tokens.items()},
            )
            metadata.setdefault("calls", {})
            run.metadata["runtime_type"] = "xiaox"

        binding = self.update(run_id, grant)
        return XiaoxGrant(binding, tokens["mcp"], tokens["model"])

    def _validate_control(self, run: AgentRun) -> None:
        from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run

        original = run
        seen = set()
        waiting_child = None
        for _ in range(16):
            if run.run_id in seen:
                raise XiaoxBindingError("owner_changed", "任务父子关联形成循环")
            seen.add(run.run_id)
            self._validate_run_control(run, waiting_child=waiting_child)
            parent_id = str((run.metadata.get("runtime_context") or {}).get("parent_run_id") or "")
            if not parent_id:
                return
            parent = self.repository.get(parent_id)
            if (
                parent is None
                or parent.user_id != original.user_id
                or (
                    tenant_id_of_run(parent) != tenant_id_of_run(original)
                    or mod_id_of_run(parent) != mod_id_of_run(original)
                )
            ):
                raise XiaoxBindingError("owner_changed", "原父任务已丢失或归属发生变化")
            waiting_child, run = run, parent
        raise XiaoxBindingError("owner_changed", "任务父子关联层级超限")

    def _validate_run_control(
        self, run: AgentRun, *, waiting_child: AgentRun | None = None
    ) -> None:
        if (
            run.metadata.get("non_retryable")
            or (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        ):
            raise XiaoxBindingError("reconciliation_required", "业务执行结果尚未确定，禁止重放")
        command = self.repository.latest_task_control(run.run_id)
        if command is not None and command.status in {"requested", "applied"}:
            if command.action in {"cancel", "pause"}:
                code = "cancelled" if command.action == "cancel" else "paused"
                raise XiaoxBindingError(code, "任务已请求取消或暂停")
        if run.status in {"cancelled", "paused"}:
            raise XiaoxBindingError(run.status, "任务已取消或暂停")
        if run.status in AGENT_TERMINAL_STATES | {"blocked", "unknown"}:
            from app.application.agent_orchestrator.dispatch_resources import (
                dispatch_parent_binding,
            )

            if (
                run.status == "blocked"
                and (run.metadata.get("recovery") or {}).get("state") == "result_pending"
                and waiting_child is not None
                and dispatch_parent_binding(run, waiting_child)
            ):
                return  # Only its original, durably budgeted child may continue.
            raise XiaoxBindingError("run_inactive", "任务当前状态不允许继续调用")

    def check_current(self, run_id: str, *, generation: int | None = None) -> XiaoxBinding:
        binding = self.get(run_id)
        self._validate_current(binding.run, binding.metadata, generation)
        return binding

    def _validate_current(
        self, run: AgentRun, metadata: dict[str, Any], generation: int | None
    ) -> None:
        from app.application.agent_runtime.verification_budget import phase_deadline

        self._validate_control(run)
        if metadata.get("revoked"):
            code = str(metadata.get("close_reason") or "token_invalid")
            raise XiaoxBindingError(code, "运行授权已结束")
        if float(metadata.get("expires_at", 0)) <= time.time():
            raise XiaoxBindingError("token_expired", "运行授权已过期")
        if metadata.get("active_started_at") is not None and (
            phase_deadline(run, metadata) <= time.time()
        ):
            raise XiaoxBindingError("runtime_budget_exhausted", "原任务运行时长预算已耗尽")
        if generation is not None and metadata.get("generation") != generation:
            raise XiaoxBindingError("token_invalid", "运行授权已被更新")
        self._validate_authority(run, metadata)

    def authenticate(self, token: str, audience: str = "mcp") -> XiaoxBinding:
        if audience not in _AUDIENCES or not isinstance(token, str) or len(token) > 512:
            raise XiaoxBindingError("token_invalid", "运行凭据无效")
        run_id, separator, secret = token.partition(".")
        if not separator or len(secret) < 32:
            raise XiaoxBindingError("token_invalid", "运行凭据无效")
        binding = self.get(run_id)
        expected = str((binding.metadata.get("token_hashes") or {}).get(audience) or "")
        actual = hashlib.sha256(token.encode()).hexdigest()
        if not expected or not hmac.compare_digest(expected, actual):
            raise XiaoxBindingError("token_invalid", "运行凭据不属于此调用通道")
        binding = self.check_current(run_id, generation=binding.metadata.get("generation"))
        if audience == "mcp" and binding.metadata.get("active_phase") == "verification":
            raise XiaoxBindingError("verification_only", "独立核验阶段不能调用业务执行通道")
        reason = (binding.metadata.get("tool_call_limit") or {}).get("reason")
        if audience == "model" and reason in _TOOL_STOP_MESSAGES:
            raise XiaoxBindingError(reason, _TOOL_STOP_MESSAGES[reason])
        return binding

    def admit_tool_invocation(
        self, run_id: str, name: str, arguments: dict[str, Any], *, generation: int
    ) -> XiaoxBinding:
        """Charge every MCP operation to the original SQL task, including discovery."""
        from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

        if name not in XIAOX_TOOL_NAMES or not isinstance(arguments, dict):
            raise XiaoxBindingError("invalid_arguments", "运行工具或参数无效")
        denied = ""

        def admit(run: AgentRun, metadata: dict[str, Any]) -> None:
            nonlocal denied
            denied = ""
            count = metadata.get("tool_invocation_count", len(metadata.get("calls") or {}))
            if type(count) is not int or count < 0:
                raise XiaoxBindingError("invalid_budget", "原任务工具调用计数无效")
            reason = (metadata.get("tool_call_limit") or {}).get("reason")
            if name == "task_plan_read" and (
                count >= _MAX_TOOL_INVOCATIONS or reason in _TOOL_STOP_MESSAGES
            ):
                return  # Inspect the durable boundary without spending another execution turn.
            if count >= _MAX_TOOL_INVOCATIONS:
                denied = "tool_call_budget_exhausted"
            elif reason in _TOOL_STOP_MESSAGES and name not in {
                "task_evidence",
                "task_plan_read",
                "request_input",
            }:
                denied = reason
            if denied:
                if reason != denied:
                    metadata["tool_call_limit"] = {"reason": denied, "used_tool_calls": count}
                    run.add_event(
                        "runtime.tool.stopped", _TOOL_STOP_MESSAGES[denied], {"reason": denied}
                    )
                return
            metadata["tool_invocation_count"] = count + 1

        binding = self.update(run_id, admit, generation=generation, skip_unchanged=True)
        if denied:
            raise XiaoxBindingError(denied, _TOOL_STOP_MESSAGES[denied])
        return binding

    def observe_tool_result(
        self,
        run_id: str,
        name: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        *,
        generation: int,
    ) -> None:
        """Bound repeated observations without treating receipt polling as a loop."""
        if (
            name == "request_input"
            or result.get("reconciliation_required")
            or result.get("status") == "unknown"
        ):
            return
        polling = name in {"task_evidence", "task_plan_read"} or (
            result.get("in_progress")
            or result.get("pending_approval")
            or result.get("needs_user_input")
            or result.get("status") in {"claimed", "running", "waiting_user", "waiting_approval"}
        )
        signature = canonical_digest(
            [
                name,
                {k: v for k, v in arguments.items() if k not in {"call_id", "goal_node_id"}},
                _tool_observation(name, result),
            ]
        )

        def observe(run: AgentRun, metadata: dict[str, Any]) -> None:
            from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

            answers = canonical_digest(goal_answers(run))
            history = list(metadata.get("tool_observation_history") or [])
            if metadata.get("tool_observation_answers", answers) != answers:
                history = []
            if polling:
                # New asynchronous work or a changed original receipt is progress;
                # repeated polling of the same receipt neither clears nor grows a loop.
                call = (metadata.get("calls") or {}).get(arguments.get("call_id")) or {}
                key = str(call.get("child_task_id") or result.get("task_id") or "")
                observations = metadata.setdefault("tool_receipt_observations", {})
                receipt_digest = canonical_digest(_tool_observation("execute_action", result))
                if key and observations.get(key) != receipt_digest:
                    observations[key] = receipt_digest
                    history = []
                metadata.update(tool_observation_history=history, tool_observation_answers=answers)
                return
            history = (history + [signature])[-(_TOOL_LOOP_MAX_PERIOD * _TOOL_LOOP_REPETITIONS) :]
            metadata.update(tool_observation_history=history, tool_observation_answers=answers)
            for period in range(1, _TOOL_LOOP_MAX_PERIOD + 1):
                size = period * _TOOL_LOOP_REPETITIONS
                if (
                    len(history) >= size
                    and history[-size:] == history[-period:] * _TOOL_LOOP_REPETITIONS
                ):
                    if not metadata.get("tool_call_limit"):
                        metadata["tool_call_limit"] = {
                            "reason": "tool_loop_detected",
                            "period": period,
                            "repetitions": _TOOL_LOOP_REPETITIONS,
                            "used_tool_calls": metadata.get("tool_invocation_count", 0),
                        }
                        run.add_event(
                            "runtime.tool.stopped",
                            _TOOL_STOP_MESSAGES["tool_loop_detected"],
                            {"reason": "tool_loop_detected", "period": period},
                        )
                    break

        self.update(run_id, observe, generation=generation)

    @contextmanager
    def scope(self, token: str, audience: str = "mcp") -> Iterator[XiaoxBinding]:
        """Rebuild request context for every callback, including reused HTTP connections."""
        from app.domain.aiopen.principal import ScreenPrincipal
        from app.http.request_context import reset_current_http_request, set_current_http_request
        from app.infrastructure.aiopen.principal_context import screen_principal_scope
        from app.infrastructure.auth.agent_mod_scope import agent_mod_execution_scope
        from app.infrastructure.llm.model_admission import model_rate_limit_scope
        from app.infrastructure.request_context import reset_current_request, set_current_request
        from app.infrastructure.tenant_scope import (
            owned_tenant_id,
            owned_tenant_scope,
            tenant_scope,
        )
        from app.request_active_mod_ctx import (
            reset_request_active_mod_id,
            set_request_active_mod_id,
        )

        binding = self.authenticate(token, audience)
        context = binding.context
        tenant = str(context.get("tenant_id") or "")
        if not (tenant.isdigit() and int(tenant) > 0) and owned_tenant_id() is not None:
            raise XiaoxBindingError("scope_conflict", "无租户运行不能继承其他企业上下文")
        with ExitStack() as stack:
            stack.callback(reset_current_http_request, set_current_http_request(None))
            stack.callback(reset_current_request, set_current_request(None))
            stack.callback(reset_request_active_mod_id, set_request_active_mod_id(""))
            stack.enter_context(agent_mod_execution_scope(context.get("_mod_authorization")))
            stack.enter_context(
                owned_tenant_scope(int(tenant))
                if tenant.isdigit() and int(tenant) > 0
                else tenant_scope(None)
            )
            stack.enter_context(
                screen_principal_scope(ScreenPrincipal.from_ids(binding.run.user_id, tenant))
            )
            stack.enter_context(
                model_rate_limit_scope({**context, "tenant_id": tenant or "unscoped"})
            )
            yield binding

    def record_thread(
        self, run_id: str, thread_id: str, *, generation: int | None = None
    ) -> XiaoxBinding:
        if not isinstance(thread_id, str) or not thread_id.strip() or len(thread_id) > 256:
            raise XiaoxBindingError("invalid_thread", "Xiaox 会话标识无效")

        def record(run: AgentRun, metadata: dict[str, Any]) -> None:
            if metadata.get("thread_id") not in (None, "", thread_id):
                raise XiaoxBindingError("binding_conflict", "任务已绑定到另一 Xiaox 会话")
            metadata["thread_id"] = thread_id

        return self.update(run_id, record, generation=generation)

    def record_runtime_event(
        self,
        run_id: str,
        event: dict[str, Any],
        *,
        generation: int,
        host_attempt: int,
    ) -> bool:
        from app.infrastructure.xiaox.lifecycle import RuntimeEventUnchanged, reduce_runtime_event

        def record(run: AgentRun, metadata: dict[str, Any]) -> None:
            reduce_runtime_event(
                run, metadata, event, generation=generation, host_attempt=host_attempt
            )

        try:
            self.update(run_id, record, generation=generation)
        except RuntimeEventUnchanged:
            return False
        return True

    def begin_runtime_attempt(
        self,
        run_id: str,
        *,
        generation: int,
        host_attempt: int,
        admit: Callable[[AgentRun, dict[str, Any]], None] | None = None,
    ) -> None:
        from app.infrastructure.xiaox.lifecycle import begin_runtime_attempt

        def begin(run: AgentRun, metadata: dict[str, Any]) -> None:
            begin_runtime_attempt(run, metadata, generation=generation, host_attempt=host_attempt)
            if admit is not None:
                admit(run, metadata)

        self.update(run_id, begin, generation=generation)

    def revise_hierarchy(
        self,
        run_id: str,
        proposal: dict[str, Any],
        *,
        generation: int,
        validator: Callable[[XiaoxBinding, dict[str, Any]], None] | None = None,
    ) -> XiaoxBinding:
        """Commit one model-proposed refinement in the original run's SQL CAS."""
        from pydantic import ValidationError

        from app.domain.task_lifecycle.hierarchy import (
            HierarchyError,
            HierarchyRevision,
            revise_hierarchy,
        )

        try:
            normalized = HierarchyRevision.model_validate(proposal).model_dump(mode="json")
        except ValidationError as exc:
            raise XiaoxBindingError("hierarchy_invalid", "任务分解修订不符合当前合同") from exc

        def own_root(db: Any, run: AgentRun, metadata: dict[str, Any], current: bool) -> None:
            from app.db.models.agent import AgentRunRecord

            error = self.publication_error_in_session(
                db, run, metadata, generation=generation, credential_current=current
            )
            if error is not None:
                raise error
            root = run
            for _ in range(16):
                parent_id = (root.metadata.get("runtime_context") or {}).get("parent_run_id")
                if not parent_id:
                    break
                record = db.get(AgentRunRecord, parent_id, populate_existing=True)
                parent = self.repository._record_to_run(record) if record is not None else None
                if parent is None:
                    raise XiaoxBindingError("owner_changed", "原父任务不可核验")
                if parent.metadata.get("runtime_hierarchy"):
                    raise XiaoxBindingError(
                        "hierarchy_owned_by_ancestor", "请由原父任务细化同一目标树，不能另建分解树"
                    )
                root = parent
            owner = root.metadata.get("runtime_hierarchy_owner_run_id")
            if owner not in (None, run.run_id):
                raise XiaoxBindingError(
                    "hierarchy_owned_by_ancestor", "同一根任务已有层级计划，请继续原目标树"
                )
            context_root = (run.metadata.get("runtime_context") or {}).get("root_run_id")
            task_root = (run.metadata.get("task_context") or {}).get("root_run_id")
            if root.run_id != run.run_id and context_root in (None, "") and task_root in (None, ""):
                raise XiaoxBindingError("owner_changed", "后代任务缺少原根任务身份，不能另立根目标")
            if context_root not in (None, "", root.run_id) or task_root not in (
                None,
                "",
                root.run_id,
            ):
                raise XiaoxBindingError("owner_changed", "根任务身份与原 SQL 父子关联不一致")
            if owner is None:
                original = copy.deepcopy(root)
                root.metadata["runtime_hierarchy_owner_run_id"] = run.run_id
                root.add_event(
                    "runtime.hierarchy.owner",
                    data={"root_run_id": root.run_id, "owner_run_id": run.run_id},
                )
                if root is not run and not self.repository.save_if_unchanged_in_session(
                    db, root, original
                ):
                    raise XiaoxBindingError(
                        "hierarchy_version_conflict", "原根任务已变化，请重新读取"
                    )

        def revise(run: AgentRun, metadata: dict[str, Any]) -> None:
            if metadata.get("active_phase") == "verification":
                raise XiaoxBindingError("verification_only", "独立核验阶段不能修改任务分解")
            if metadata.get("waiting_input"):
                raise XiaoxBindingError("waiting_user", "请先补充原任务所需信息")
            self._validate_goal(run, metadata)
            contract = run.metadata.get("runtime_goal_contract")
            if not isinstance(contract, dict):
                raise XiaoxBindingError("goal_required", "原任务缺少持久目标合同")
            previous = run.metadata.get("runtime_hierarchy")
            if previous and any(
                revision.get("proposal") == normalized for revision in previous.get("revisions", [])
            ):
                # A lost commit response must return the committed current tree,
                # never repeat the patch or consume another plan version.
                return
            try:
                plan = revise_hierarchy(
                    previous,
                    normalized,
                    original_goal=contract["request"]["text"],
                    calls=metadata.get("calls") or {},
                    allowed_actions=metadata.get("allowed_actions"),
                    budget_units=run.metadata.get("ai_cost_budget_units"),
                )
            except HierarchyError as exc:
                raise XiaoxBindingError(exc.code, str(exc)) from exc
            plan.update(
                owner_run_id=run.run_id,
                root_run_id=(run.metadata.get("task_context") or {}).get("root_run_id")
                or (run.metadata.get("runtime_context") or {}).get("root_run_id")
                or run.run_id,
                goal_contract_digest=contract["digest"],
            )
            if validator is not None:
                validator(XiaoxBinding(run), plan)
            run.metadata["runtime_hierarchy"] = plan
            run.add_event(
                "runtime.hierarchy.revised",
                "原任务层级计划已持久化",
                {
                    "version": plan["version"],
                    "proposal": normalized,
                    "previous_digest": canonical_digest(previous),
                    "plan_digest": canonical_digest(plan),
                },
            )

        return self.update(
            run_id, revise, generation=generation, guard=own_root, skip_unchanged=True
        )

    def claim_call(
        self,
        run_id: str,
        call_id: str,
        *,
        tool_id: str,
        action: str,
        params: dict[str, Any],
        read_only: bool,
        generation: int,
        cost_units: int = 0,
        isolated_artifact: bool = False,
        goal_node_id: str = "",
        schema_digest: str | None = None,
        budget_units: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        from app.domain.task_lifecycle.budget import budget_exceeded_payload

        if not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 160:
            raise XiaoxBindingError("invalid_call", "工具调用标识无效")
        if type(cost_units) is not int or cost_units < 0:
            raise XiaoxBindingError("invalid_cost", "工具计费契约无效")
        if not isinstance(goal_node_id, str) or len(goal_node_id) > 80:
            raise XiaoxBindingError("hierarchy_node_required", "任务目标标识无效")
        if budget_units is not None and (
            type(budget_units) is not int or budget_units < cost_units
        ):
            raise XiaoxBindingError("invalid_cost", "子任务预算额度必须覆盖工具计费契约")
        fingerprint = canonical_digest({"tool_id": tool_id, "action": action, "params": params})
        # Business identity belongs to the server. A fresh model call id must not
        # create a second copy of the same effect within the same authorized turn.
        operation = canonical_digest([run_id, fingerprint, call_id if read_only else "effect"])
        # Task identity is a persistence protocol, not the display name.
        child_task_id = f"codex_{operation[:40]}"
        renamed_task_id = f"xiaox_{operation[:40]}"
        created = False

        def claim(run: AgentRun, metadata: dict[str, Any]) -> None:
            nonlocal created
            created = False
            if metadata.get("active_phase") == "verification":
                raise XiaoxBindingError("verification_only", "独立核验阶段不能派发业务工具")
            if metadata.get("waiting_input"):
                raise XiaoxBindingError("waiting_user", "请先补充原任务所需信息")
            if not run.metadata.get("runtime_goal_contract"):
                raise XiaoxBindingError("goal_required", "原任务缺少持久目标合同")
            if not read_only and run.metadata.get("runtime_completion_mode") == "reply":
                raise XiaoxBindingError("goal_mismatch", "回复任务不能申请业务写入")
            calls = metadata.setdefault("calls", {})
            existing = calls.get(call_id)
            if existing is not None and existing["fingerprint"] != fingerprint:
                raise XiaoxBindingError("call_conflict", "同一调用标识不能改变操作内容")
            plan = run.metadata.get("runtime_hierarchy")
            node: dict[str, Any] = {}
            if (plan and not goal_node_id) or (goal_node_id and not plan):
                raise XiaoxBindingError("hierarchy_node_required", "动作必须绑定原计划的原子目标")
            if existing is not None and existing.get("goal_node_id", "") != goal_node_id:
                raise XiaoxBindingError("hierarchy_call_conflict", "原调用不能改绑另一任务目标")
            if plan:
                planned_capability = ((plan.get("nodes") or {}).get(goal_node_id) or {}).get(
                    "capability"
                ) or {}
                if planned_capability.get("schema_digest") != schema_digest:
                    raise XiaoxBindingError(
                        "hierarchy_capability_mismatch",
                        "动作契约与目标计划不一致，请读取原任务回执",
                    )
            if plan and existing is None:
                from app.domain.task_lifecycle.hierarchy import (
                    HierarchyError,
                    validate_hierarchy_call,
                )
                from app.infrastructure.xiaox.receipts import read_call_receipt

                issued = [row for row in calls.values() if row.get("goal_node_id") == goal_node_id]
                if issued:
                    if any(row["fingerprint"] != fingerprint for row in issued):
                        raise XiaoxBindingError(
                            "hierarchy_call_conflict", "目标已有原业务调用，不能更换内容或重复执行"
                        )
                    if budget_units is not None and any(
                        row.get("budget_units") != budget_units for row in issued
                    ):
                        raise XiaoxBindingError("call_conflict", "原业务操作已有不同预算额度")
                    if len(calls) >= 256:
                        raise XiaoxBindingError("call_limit", "任务工具调用已达到上限")
                    calls[call_id] = copy.deepcopy(issued[0])
                    return
                evidence = copy.deepcopy(calls)
                for row in evidence.values():
                    if row.get("goal_node_id"):
                        receipt = read_call_receipt(self, XiaoxBinding(run), row)
                        row.update(receipt=receipt, state=receipt["status"])
                try:
                    node = validate_hierarchy_call(
                        plan,
                        evidence,
                        node_id=goal_node_id,
                        tool_id=tool_id,
                        action=action,
                        schema_digest=schema_digest,
                    )
                except HierarchyError as exc:
                    raise XiaoxBindingError(exc.code, str(exc)) from exc
            matches = [
                c for c in calls.values() if c["child_task_id"] in (child_task_id, renamed_task_id)
            ]
            if len({c["child_task_id"] for c in matches}) > 1 or any(
                c["fingerprint"] != fingerprint for c in matches
            ):
                raise XiaoxBindingError(
                    "reconciliation_required", "同一业务操作存在冲突的历史子任务，禁止重放"
                )
            if existing is not None:
                if budget_units is not None and existing.get("budget_units") != budget_units:
                    raise XiaoxBindingError("call_conflict", "同一调用不得变更原预算额度")
                return
            if len(calls) >= 256:
                raise XiaoxBindingError("call_limit", "任务工具调用已达到上限")
            if matches:
                if any(row.get("goal_node_id", "") != goal_node_id for row in matches):
                    raise XiaoxBindingError(
                        "hierarchy_call_conflict", "同一业务效果不能充当另一目标的新执行回执"
                    )
                if budget_units is not None and matches[0].get("budget_units") != budget_units:
                    raise XiaoxBindingError("call_conflict", "原业务操作已有不同预算额度")
                calls[call_id] = copy.deepcopy(matches[0])
                return
            level = (run.metadata.get("runtime_context") or {}).get("execution_autonomy_level")
            # Isolated file outputs retain write receipts and reservations, but
            # they do not spend the enterprise's business mutation allowance.
            business_write = not read_only and not isolated_artifact
            if business_write and level == 1:
                raise XiaoxBindingError(
                    "autonomy_level_denied", "本企业当前为 L1，仅可对话和只读查询"
                )
            if (
                business_write
                and level == 2
                and (
                    tool_id in {"xcmax_workflow", "employee"}
                    or any(
                        not (item.get("read_only") or item.get("isolated_artifact"))
                        for item in calls.values()
                    )
                )
            ):
                raise XiaoxBindingError(
                    "autonomy_level_denied", "L2 每项任务仅允许一次明确的业务操作"
                )
            # Existing calls above only read their durable receipt. New work must
            # wait until the model that proposed it has a settled usage receipt.
            model_calls = (metadata.get("model_requests") or {}).values()
            if metadata.get("model_reconciliation_required") or any(
                item.get("state") == "unknown" for item in model_calls
            ):
                raise XiaoxBindingError(
                    "reconciliation_required", "原模型计量结果尚待核对，未创建业务任务"
                )
            if any(item.get("state") == "reserved" for item in model_calls):
                raise XiaoxBindingError(
                    "call_in_progress", "原模型请求尚未结束，请先等待其计量回执"
                )
            if any((c.get("receipt") or {}).get("pending_approval") for c in calls.values()):
                raise XiaoxBindingError("waiting_user", "请先处理原业务任务的审批")
            unfinished = [
                call
                for call in calls.values()
                if call.get("state")
                not in {"completed", "failed", "cancelled", "rejected", "blocked"}
            ]
            # Independent read children may share the parent with explicit
            # bounded slices. Writes still require the batch's durable resource
            # admission; a model-proposed budget never proves independence.
            concurrent_reads = (
                budget_units is not None
                and read_only
                and all(
                    call.get("read_only") is True and call.get("budget_slice_units") is not None
                    for call in unfinished
                )
            )
            if unfinished and not concurrent_reads:
                raise XiaoxBindingError("call_in_progress", "原业务任务尚未结束，请先读取其回执")
            reserved = int(run.metadata.get("reserved_cost_units") or 0)
            from app.application.agent_runtime.verification_budget import verification_reserve

            _, verification_cost = verification_reserve(metadata)
            if budget_exceeded_payload(
                run,
                additional_cost_units=reserved
                + (cost_units if budget_units is None else budget_units)
                + verification_cost,
                scope="xiaox_child",
            ):
                raise XiaoxBindingError("budget_exceeded", "父任务剩余预算不足，未创建业务任务")
            budget = run.metadata.get("ai_cost_budget_units")
            capacity = (
                None
                if budget is None
                else max(
                    int(budget)
                    - int(run.metadata.get("ai_cost_units_total") or 0)
                    - reserved
                    - verification_cost,
                    0,
                )
            )
            if node.get("budget_units") is not None:
                assert plan is not None
                remaining = dict(node["budget_scope_limits"])
                original_calls = {row["child_task_id"]: row for row in calls.values()}
                plan_nodes = plan["nodes"]
                for row in original_calls.values():
                    prior_node_id = row.get("goal_node_id")
                    consumed = int(row.get("accounted_cost_units") or 0) + int(
                        row.get("reservation_units") or 0
                    )
                    while prior_node_id and prior_node_id in plan_nodes:
                        if prior_node_id in remaining:
                            remaining[prior_node_id] -= consumed
                        prior_node_id = plan_nodes[prior_node_id]["parent_node_id"]
                node_budget = max(0, min(remaining.values()))
                if cost_units > node_budget:
                    raise XiaoxBindingError("budget_exceeded", "子目标预算不足，未创建业务任务")
                capacity = min(capacity, node_budget) if capacity is not None else node_budget
            if budget_units is not None:
                # A frozen slice also fits every ancestor's remaining envelope.
                # Reject an oversized slice instead of silently changing its identity.
                if capacity is not None and budget_units > capacity:
                    raise XiaoxBindingError("budget_exceeded", "子目标预算不足，未创建业务任务")
                capacity = budget_units
            # The active child receives only the execution envelope. Independent
            # final review keeps its earmark in the same original task budget.
            reservation = cost_units if capacity is None else capacity
            run.metadata["reserved_cost_units"] = reserved + reservation
            from app.infrastructure.xiaox.lifecycle import call_origin

            calls[call_id] = {
                "fingerprint": fingerprint,
                "tool_id": tool_id,
                "action": action,
                "params": copy.deepcopy(params),
                "child_task_id": child_task_id,
                "child_run_id": "",
                "state": "claimed",
                "receipt": {},
                "read_only": read_only,
                **({"isolated_artifact": True} if isolated_artifact else {}),
                "created_at": utc_now_iso(),
                "generation": generation,
                **call_origin(metadata, generation=generation),
                "reservation_units": reservation,
                "reservation_state": "held",
                "accounted_cost_units": 0,
                "budget_units": capacity,
                **({"budget_slice_units": budget_units} if budget_units is not None else {}),
                **(
                    {
                        "goal_node_id": goal_node_id,
                        "hierarchy_plan_version": plan["version"],
                        "hierarchy_parent_node_id": node["parent_node_id"],
                        "narrowed_allowed_actions": node.get("allowed_actions"),
                        "context_keys": node.get("context_keys"),
                    }
                    if plan
                    else {}
                ),
            }
            created = True

        binding = self.update(run_id, claim, generation=generation)
        return binding.metadata["calls"][call_id], created

    def record_call(
        self,
        run_id: str,
        call_id: str,
        *,
        child_run_id: str = "",
        receipt: dict[str, Any] | None = None,
    ) -> XiaoxBinding:
        provided_receipt = receipt

        def record(run: AgentRun, metadata: dict[str, Any]) -> None:
            receipt = provided_receipt
            self._validate_goal(run, metadata)
            call = metadata.get("calls", {}).get(call_id)
            if call is None:
                raise XiaoxBindingError("call_missing", "调用未持久登记")
            original_run_id = call["child_run_id"] or child_run_id
            if receipt is not None and call.get("goal_node_id"):
                from app.infrastructure.xiaox.receipts import read_call_receipt

                original = {**call, "child_run_id": original_run_id}
                authoritative = read_call_receipt(self, XiaoxBinding(run), original)
                if any(
                    receipt.get(key) is True and authoritative.get(key) is not True
                    for key in ("success", "verified")
                ):
                    raise XiaoxBindingError(
                        "evidence_mismatch", "目标完成必须由原业务任务的独立回读证明"
                    )
                # Consume original readback, never a caller's completion flags.
                receipt = authoritative
            if receipt is not None and (
                receipt.get("task_id") != call["child_task_id"]
                or receipt.get("run_id") != original_run_id
                or (not original_run_id and receipt.get("status") not in {"claimed", "unknown"})
            ):
                raise XiaoxBindingError("evidence_mismatch", "业务回执与原任务或执行标识不一致")
            previous_receipt = call.get("receipt") or {}
            if (
                receipt is not None
                and (receipt.get("status") != "unknown" or receipt.get("child_updated_at"))
                and (previous_receipt.get("child_updated_at") or "")
                > (receipt.get("child_updated_at") or "")
            ):
                # A delayed observation cannot reverse newer child evidence.
                # Unversioned unknowns (for example a missing child) still block.
                return
            if child_run_id:
                if call["child_run_id"] not in ("", child_run_id):
                    raise XiaoxBindingError("call_conflict", "调用已绑定另一业务任务")
                call["child_run_id"] = child_run_id
                call["state"] = "submitted"
            if receipt is not None:
                call["receipt"] = copy.deepcopy(receipt)
                call["state"] = str(receipt.get("status") or "unknown")
                amount = receipt.get("ai_cost_units_total", 0)
                if type(amount) is not int or amount < 0:
                    raise XiaoxBindingError("evidence_mismatch", "业务任务计费回执无效")
                delta = max(amount - int(call.get("accounted_cost_units") or 0), 0)
                reserve = int(call.get("reservation_units") or 0)
                release = min(reserve, delta)
                if call["state"] in {"completed", "failed", "cancelled", "rejected", "blocked"}:
                    release = reserve
                    call["reservation_state"] = "settled"
                call["reservation_units"] = reserve - release
                call["accounted_cost_units"] = max(
                    amount, int(call.get("accounted_cost_units") or 0)
                )
                run.metadata["reserved_cost_units"] = max(
                    int(run.metadata.get("reserved_cost_units") or 0) - release, 0
                )
                run.metadata["ai_cost_units_total"] = (
                    int(run.metadata.get("ai_cost_units_total") or 0) + delta
                )
                from app.domain.task_lifecycle.budget import refresh_ai_budget_metadata

                refresh_ai_budget_metadata(run)
                if call["state"] == "unknown":
                    run.metadata["non_retryable"] = True
                    run.metadata["recovery"] = {"state": "manual_reconciliation_required"}
            for key, row in metadata["calls"].items():
                if key != call_id and row["child_task_id"] == call["child_task_id"]:
                    metadata["calls"][key] = copy.deepcopy(call)

        return self.update(run_id, record, skip_unchanged=True)

    def receipt_snapshot(self, run_id: str) -> list[dict[str, Any]]:
        from app.infrastructure.xiaox.receipts import read_call_receipt

        binding = self.get(run_id)
        self._validate_goal(binding.run, binding.metadata)
        receipts = []
        for call_id, call in binding.metadata.get("calls", {}).items():
            receipt = read_call_receipt(self, binding, call)
            saved = self.record_call(
                run_id, call_id, child_run_id=receipt.get("run_id", ""), receipt=receipt
            )
            receipts.append({"call_id": call_id, **saved.metadata["calls"][call_id]})
        return receipts

    def close(
        self,
        run_id: str,
        reason: str = "cancelled",
        *,
        generation: int | None = None,
        release_coordinator: bool = True,
    ) -> XiaoxBinding:
        def revoke(run: AgentRun, metadata: dict[str, Any]) -> None:
            if generation is not None and metadata.get("generation") != generation:
                return
            metadata.update(
                revoked=True,
                coordinator_active=False
                if release_coordinator
                else bool(metadata.get("coordinator_active")),
                token_hashes={},
                close_reason=reason,
                closed_at=utc_now_iso(),
            )

        return self.update(run_id, revoke)
