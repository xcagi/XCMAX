"""Bounded proposal evidence in the original run, never a planner or executor.

The native decision owner supplies alternatives. These helpers only validate
their contracts and edit detached snapshots; the caller owns the original SQL
CAS. Candidate estimates and host previews never authorize business execution.
"""

from __future__ import annotations

import copy
import re
from datetime import UTC, datetime
from typing import Annotated, Any, NoReturn

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.agent_orchestrator.plan_revision import PlanRevision
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.application.agent_runtime.verification_budget import extract_ai_cost_budget_units
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

_KEY = "strategy_candidates"
_PROTOCOL = "strategy_candidates.v1"
CANDIDATE_TTL_SECONDS = 300
_MAXIMUM = {
    "max_candidates": 24,
    "max_rounds": 4,
    "max_depth": 3,
    "max_without_progress": 2,
}
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_Identity = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[\w.:-]+$")]
_ParentCall = Annotated[str, Field(min_length=1, max_length=160)]
_Text = Annotated[str, Field(min_length=1, max_length=2000)]
_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


def batch_expired(record: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Unknown or non-current timestamps cannot keep a preview selectable."""
    try:
        value = record["created_at"]
        if not isinstance(value, str):
            return True
        created = datetime.fromisoformat(value.replace("Z", "+00:00"))
        current = now if now is not None else datetime.now(UTC)
        if created.tzinfo is None or current.tzinfo is None:
            return True
        age = (current - created).total_seconds()
        return age < 0 or age > CANDIDATE_TTL_SECONDS
    except (KeyError, TypeError, ValueError, OverflowError):
        return True


class StrategyCandidateError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    @model_validator(mode="after")
    def finite_json(self):
        # Nested tool parameters use Any, so scalar float validation alone is
        # insufficient. Reject non-JSON payloads before hashing or persistence.
        try:
            canonical_digest(self.model_dump(mode="python"))
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("candidate contracts must contain finite JSON") from exc
        return self


class StrategyCandidate(_Contract):
    candidate_id: _Identity
    parent_candidate_id: str = Field(default="", max_length=80, pattern=r"^[\w.:-]*$")
    approach: _Text
    revision: PlanRevision
    schema_digests: dict[str, str]
    assumptions: list[_Text] = Field(default_factory=list, max_length=32)
    risk_summary: str = Field(default="", max_length=4000)
    expected_benefit: str = Field(default="", max_length=4000)
    evidence_call_ids: list[_Identity] = Field(default_factory=list, max_length=32)
    probe_call_ids: list[_ParentCall] = Field(default_factory=list, max_length=32)
    # This is an uncalibrated model estimate, never a measured success rate.
    success_probability: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def complete_bindings(self):
        if not self.approach.strip() or any(not item.strip() for item in self.assumptions):
            raise ValueError("strategy text must not be blank")
        if set(self.schema_digests) != {node.node_id for node in self.revision.nodes} or any(
            not _DIGEST.fullmatch(value) for value in self.schema_digests.values()
        ):
            raise ValueError("every replacement node requires its capability digest")
        if any(
            len(identities) != len(set(identities))
            for identities in (self.evidence_call_ids, self.probe_call_ids)
        ):
            raise ValueError("evidence call identities must be distinct")
        if any(not identity.strip() for identity in self.probe_call_ids):
            raise ValueError("parent probe call identities must not be blank")
        return self


class StrategyBatch(_Contract):
    batch_id: _Identity
    context_digest: _Digest
    candidates: list[StrategyCandidate] = Field(min_length=1, max_length=8)
    finish: bool = False

    @model_validator(mode="after")
    def distinct_candidates(self):
        identities = [candidate.candidate_id for candidate in self.candidates]
        if len(identities) != len(set(identities)):
            raise ValueError("candidate identities must be distinct")
        return self


class _Selection(_Contract):
    # AgentRun.add_event adds the existing tracing envelope. Only these fields
    # constitute selection provenance; trace fields never confer authority.
    model_config = ConfigDict(extra="ignore", strict=True, allow_inf_nan=False)
    candidate_id: _Identity
    batch_id: _Identity
    candidate_digest: _Digest
    context_digest: _Digest
    selection_reason: str = Field(min_length=1, max_length=4000)
    attempt_id: str = Field(min_length=1, max_length=160)
    revision_digest: _Digest


def _fail(code: str, message: str) -> NoReturn:
    raise StrategyCandidateError(code, message)


def _limits(value: Any) -> dict[str, int]:
    if (
        not isinstance(value, dict)
        or set(value) != set(_MAXIMUM)
        or any(
            type(value[key]) is not int or not 0 <= value[key] <= maximum
            for key, maximum in _MAXIMUM.items()
        )
    ):
        _fail("strategy_state_invalid", "原任务策略搜索上限无效")
    return dict(value)


def _proposal(record: dict) -> dict:
    return {key: record[key] for key in ("batch_id", "context_digest", "candidates", "finish")}


def load_candidate_state(run: AgentRun) -> dict[str, Any]:
    """Validate saved evidence and return an isolated projection."""
    if _KEY not in run.metadata:
        return {"protocol": _PROTOCOL, "limits": dict(_MAXIMUM), "batches": []}
    state = copy.deepcopy(run.metadata[_KEY])
    if (
        not isinstance(state, dict)
        or set(state) != {"protocol", "limits", "batches"}
        or state["protocol"] != _PROTOCOL
        or not isinstance(state["batches"], list)
    ):
        _fail("strategy_state_invalid", "原任务策略候选账本无效")
    limits = _limits(state["limits"])
    known: dict[str, int] = {}
    batch_ids: set[str] = set()
    complete_ids: set[str] = set()
    try:
        canonical_digest(state)
        for index, record in enumerate(state["batches"]):
            if not isinstance(record, dict) or set(record) != {
                "batch_id",
                "proposal_digest",
                "context_digest",
                "progress_digest",
                "base_version",
                "created_at",
                "finish",
                "candidates",
                "depths",
                "results",
            }:
                raise ValueError("invalid batch record")
            batch = StrategyBatch.model_validate(_proposal(record))
            if (
                batch.batch_id in batch_ids
                or record["proposal_digest"] != canonical_digest(batch.model_dump(mode="json"))
                or not isinstance(record["progress_digest"], str)
                or not _DIGEST.fullmatch(record["progress_digest"])
                or type(record["base_version"]) is not int
                or record["base_version"] < 0
                or not isinstance(record["created_at"], str)
                or not 0 < len(record["created_at"]) <= 80
                or not isinstance(record["depths"], dict)
            ):
                raise ValueError("invalid batch identity")
            depths = {}
            for candidate in batch.candidates:
                parent = candidate.parent_candidate_id
                if (
                    candidate.candidate_id in known
                    or candidate.revision.base_version != record["base_version"]
                    or (parent and parent not in complete_ids)
                ):
                    raise ValueError("invalid candidate lineage")
                depth = known[parent] + 1 if parent else 0
                if depth > limits["max_depth"]:
                    raise ValueError("candidate depth exceeded")
                depths[candidate.candidate_id] = depth
            if record["depths"] != depths or any(
                type(value) is not int for value in record["depths"].values()
            ):
                raise ValueError("invalid candidate depth")
            known.update(depths)
            results = record["results"]
            if results is None:
                if index != len(state["batches"]) - 1:
                    raise ValueError("unfinished earlier batch")
            elif (
                not isinstance(results, list)
                or any(not isinstance(row, dict) for row in results)
                or [row.get("candidate_id") for row in results] != list(depths)
            ):
                raise ValueError("results do not bind original candidates")
            else:
                complete_ids.update(depths)
            batch_ids.add(batch.batch_id)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise StrategyCandidateError("strategy_state_invalid", "原候选证据或血缘无效") from exc
    if len(batch_ids) > limits["max_rounds"] or len(known) > limits["max_candidates"]:
        _fail("strategy_state_invalid", "原策略候选历史超过累计上限")
    return state


def candidate_limits(run: AgentRun) -> dict[str, int]:
    """Advertise finite exploration capacity using original task facts."""
    state = load_candidate_state(run)
    limits = state["limits"]
    used = sum(len(row["candidates"]) for row in state["batches"])
    revision = run.metadata.get("plan_revision") or {}
    attempts = revision.get("attempts", [])
    maximum = (revision.get("limits") or {}).get("max_attempts", 4)
    if not isinstance(attempts, list) or type(maximum) is not int or not 0 <= maximum <= 4:
        _fail("strategy_state_invalid", "原计划修订次数无效")
    remaining_attempts = max(0, maximum - len(attempts))
    plan_nodes = (run.metadata.get("plan") or {}).get("nodes") or []
    failed_count = sum(step.status == "failed" for step in run.steps)
    width = min(8, 2 + failed_count + min(3, len(plan_nodes) // 4), remaining_attempts * 2)
    budget = extract_ai_cost_budget_units(run.metadata)
    spent = run.metadata.get("ai_cost_units_total", 0)
    if type(spent) is not int or spent < 0:
        _fail("strategy_budget_invalid", "原任务已用费用无效")
    if budget is not None:
        width = min(width, max(0, budget - spent))
    remaining_rounds = max(0, limits["max_rounds"] - len(state["batches"]))
    remaining_candidates = max(0, limits["max_candidates"] - used)
    return {
        **limits,
        "candidates_used": used,
        "rounds_used": len(state["batches"]),
        "remaining_candidates": remaining_candidates,
        "remaining_rounds": remaining_rounds,
        "max_candidates_per_batch": min(width, remaining_candidates) if remaining_rounds else 0,
    }


def find_candidate(run: AgentRun, candidate_id: str) -> dict[str, Any] | None:
    for record in load_candidate_state(run)["batches"]:
        for proposal in record["candidates"]:
            if proposal["candidate_id"] == candidate_id:
                result = next(
                    (row for row in record["results"] or [] if row["candidate_id"] == candidate_id),
                    None,
                )
                return {
                    **{
                        key: record[key]
                        for key in (
                            "batch_id",
                            "context_digest",
                            "progress_digest",
                            "base_version",
                        )
                    },
                    "depth": record["depths"][candidate_id],
                    "proposal": copy.deepcopy(proposal),
                    "proposal_digest": canonical_digest(proposal),
                    "result": copy.deepcopy(result),
                }
    return None


def reserve_batch(
    run: AgentRun,
    batch: StrategyBatch,
    context_digest: str,
    progress_digest: str,
) -> tuple[dict[str, Any], bool]:
    """Reserve before preview; the caller MUST CAS-save before doing further work."""
    batch = StrategyBatch.model_validate(batch.model_dump(mode="json"))
    state = load_candidate_state(run)
    proposal = batch.model_dump(mode="json")
    digest = canonical_digest(proposal)
    prior = next((row for row in state["batches"] if row["batch_id"] == batch.batch_id), None)
    if prior is not None:
        if prior["proposal_digest"] != digest:
            _fail("strategy_batch_conflict", "同一策略批次不能更换候选内容")
        return copy.deepcopy(prior), True
    if run.status in {"completed", "succeeded", "cancelled", "paused", "rejected", "timed_out"}:
        _fail("strategy_run_inactive", "原任务已结束或暂停，不接受新候选")
    if batch.context_digest != context_digest or not _DIGEST.fullmatch(context_digest):
        _fail("strategy_context_stale", "候选环境已变化，请重新读取原任务事实")
    if not _DIGEST.fullmatch(progress_digest):
        _fail("strategy_progress_invalid", "原任务进展摘要无效")
    if any(row["results"] is None for row in state["batches"]):
        _fail("strategy_batch_pending", "原候选批次尚未完成，须恢复同一批次")
    if any(
        row["finish"]
        and row["context_digest"] == context_digest
        and not batch_expired(row)
        and not all(result.get("status") == "stale" for result in row["results"])
        for row in state["batches"]
    ):
        _fail("strategy_search_finished", "此环境下的候选搜索已结束")
    limits = candidate_limits(run)
    if len(batch.candidates) > limits["max_candidates_per_batch"]:
        _fail("strategy_budget_exhausted", "候选数量超出原任务剩余搜索预算")
    if (
        sum(row["progress_digest"] == progress_digest for row in state["batches"])
        >= limits["max_without_progress"]
    ):
        _fail("strategy_no_progress", "没有新增已核验成果，停止重复策略搜索")
    version = (run.metadata.get("plan_revision") or {}).get("version", 0)
    if type(version) is not int or version < 0:
        _fail("strategy_state_invalid", "原计划版本无效")
    depths = {}
    for candidate in batch.candidates:
        if find_candidate(run, candidate.candidate_id) is not None:
            _fail("strategy_candidate_reused", "候选身份不能跨批次重复使用")
        if candidate.revision.base_version != version:
            _fail("strategy_context_stale", "候选不属于当前计划版本")
        parent = (
            find_candidate(run, candidate.parent_candidate_id)
            if candidate.parent_candidate_id
            else None
        )
        if candidate.parent_candidate_id and (parent is None or parent["result"] is None):
            _fail("strategy_parent_invalid", "候选只能细化已有已评估分支")
        depth = parent["depth"] + 1 if parent else 0
        if depth > limits["max_depth"]:
            _fail("strategy_depth_exhausted", "候选递归细化超过原任务深度上限")
        depths[candidate.candidate_id] = depth
    record = {
        **proposal,
        "proposal_digest": digest,
        "progress_digest": progress_digest,
        "base_version": version,
        "created_at": utc_now_iso(),
        "depths": depths,
        "results": None,
    }
    state["batches"].append(record)
    run.metadata[_KEY] = state
    return copy.deepcopy(record), False


def complete_batch(run: AgentRun, batch_id: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    """Settle one reserved preview exactly once; no execution verdict is implied."""
    state = load_candidate_state(run)
    record = next((row for row in state["batches"] if row["batch_id"] == batch_id), None)
    if record is None:
        _fail("strategy_batch_missing", "原任务没有登记该候选批次")
    if (
        not isinstance(results, list)
        or any(not isinstance(row, dict) for row in results)
        or [row.get("candidate_id") for row in results]
        != [candidate["candidate_id"] for candidate in record["candidates"]]
    ):
        _fail("strategy_results_invalid", "预演结果必须逐项绑定原候选")
    try:
        canonical_digest(results)
    except (TypeError, ValueError, RecursionError) as exc:
        raise StrategyCandidateError("strategy_results_invalid", "预演结果必须是有限 JSON") from exc
    if record["results"] is not None and record["results"] != results:
        _fail("strategy_result_conflict", "已结算的预演结果不能改写")
    record["results"] = copy.deepcopy(results)
    run.metadata[_KEY] = state
    return copy.deepcopy(record)


def validate_strategy_selection(
    run: AgentRun, evidence: dict[str, Any], *, revision: PlanRevision | dict | None = None
) -> dict[str, Any]:
    """Validate historical provenance, not current freshness or execution authority."""
    try:
        selected = _Selection.model_validate(evidence).model_dump(mode="json")
    except ValueError as exc:
        raise StrategyCandidateError("strategy_selection_invalid", "策略选择证据格式无效") from exc
    if (
        selected["selection_reason"] != selected["selection_reason"].strip()
        or not selected["selection_reason"].strip()
    ):
        _fail("strategy_selection_invalid", "策略选择依据必须明确且规范化")
    if "run_id" in evidence and evidence["run_id"] != run.run_id:
        _fail("strategy_selection_mismatch", "策略选择不属于原任务")
    candidate = find_candidate(run, selected["candidate_id"])
    if candidate is None or (candidate["result"] or {}).get("status") != "viable":
        _fail("strategy_selection_mismatch", "策略选择没有原候选预审证据")
    proposal = candidate["proposal"]["revision"]
    if (
        revision is not None
        and PlanRevision.model_validate(revision).model_dump(mode="json") != proposal
    ):
        _fail("strategy_selection_mismatch", "策略选择不能更换原修订内容")
    if any(
        selected[key] != expected
        for key, expected in {
            "batch_id": candidate["batch_id"],
            "candidate_digest": candidate["proposal_digest"],
            "context_digest": candidate["context_digest"],
            "revision_digest": canonical_digest(proposal),
        }.items()
    ):
        _fail("strategy_selection_mismatch", "策略选择与原提案摘要不一致")
    state = run.metadata.get("plan_revision")
    attempts = state.get("attempts") if isinstance(state, dict) else None
    matching = (
        [
            row
            for row in attempts
            if isinstance(row, dict) and row.get("attempt_id") == selected["attempt_id"]
        ]
        if isinstance(attempts, list)
        else []
    )
    if (
        len(matching) != 1
        or type(matching[0].get("base_version")) is not int
        or matching[0]["base_version"] != proposal["base_version"]
        or matching[0].get("proposal_digest") != selected["revision_digest"]
    ):
        _fail("strategy_selection_mismatch", "策略选择必须绑定原修订尝试")
    for event in run.events:
        if (
            event.event_type == "strategy.selected"
            and isinstance(event.data, dict)
            and event.data.get("attempt_id") == selected["attempt_id"]
        ):
            if _Selection.model_validate(event.data).model_dump(mode="json") != selected:
                _fail("strategy_selection_changed", "同一修订尝试不能更换已选策略或依据")
    return copy.deepcopy(selected)


def strategy_selection_for_revision(run: AgentRun, revision: PlanRevision) -> dict[str, Any] | None:
    """Derive publication provenance from validated original events, if selected."""
    digest = canonical_digest(revision.model_dump(mode="json"))
    selected = None
    for event in run.events:
        if event.event_type == "strategy.selected":
            evidence = validate_strategy_selection(run, event.data)
            if evidence["revision_digest"] == digest:
                selected = validate_strategy_selection(run, evidence, revision=revision)
    return selected


def _protect_candidate_ledger(
    run: AgentRun, previous: AgentRun, *, allow_cas: bool = False
) -> None:
    """Only original snapshot CAS may append or settle; stale writers retain history."""
    if _KEY not in run.metadata and _KEY not in previous.metadata:
        return
    old = load_candidate_state(previous)
    if _KEY not in run.metadata:
        if allow_cas:
            _fail("strategy_history_changed", "不能删除原策略候选历史")
        run.metadata[_KEY] = old
        return
    current = load_candidate_state(run)
    if current["limits"] != old["limits"]:
        _fail("strategy_history_changed", "原策略搜索上限不能改变")
    before, after = old["batches"], current["batches"]
    changed = []
    for index, (left, right) in enumerate(zip(before, after, strict=False)):
        if left == right:
            continue
        if {key: value for key, value in left.items() if key != "results"} != {
            key: value for key, value in right.items() if key != "results"
        } or (left["results"] is not None and right["results"] is not None):
            _fail("strategy_history_changed", "原策略提案和预演证据不能改写")
        changed.append(index)
    if not allow_cas:
        if len(after) > len(before) or any(before[index]["results"] is None for index in changed):
            _fail("strategy_cas_required", "策略候选登记与预演结算必须使用原快照 CAS")
        run.metadata[_KEY] = old
        return
    if len(after) < len(before) or any(after[index]["results"] is None for index in changed):
        _fail("strategy_history_changed", "原策略历史与已结算结果不能删除")
    if len(after) > len(before):
        if len(after) != len(before) + 1 or changed or after[-1]["results"] is not None:
            _fail("strategy_cas_required", "必须先持久登记单个候选批次，再结算预演")
        expected, replayed = reserve_batch(
            copy.deepcopy(previous),
            StrategyBatch.model_validate(_proposal(after[-1])),
            after[-1]["context_digest"],
            after[-1]["progress_digest"],
        )
        if replayed or {key: value for key, value in expected.items() if key != "created_at"} != {
            key: value for key, value in after[-1].items() if key != "created_at"
        }:
            _fail("strategy_history_changed", "候选登记不符合原任务累计约束")
    elif len(changed) > 1:
        _fail("strategy_history_changed", "同一事务只能结算原待处理批次")


def protect_candidate_evidence(
    run: AgentRun, previous: AgentRun, *, allow_cas: bool = False
) -> None:
    """Preserve immutable proposals and CAS-bound selection events on stale saves."""
    _protect_candidate_ledger(run, previous, allow_cas=allow_cas)
    old = {event.event_id: event for event in previous.events}
    frozen = {
        event.event_id: validate_strategy_selection(previous, event.data)
        for event in previous.events
        if event.event_type == "strategy.selected"
    }
    incoming: dict[str, Any] = {}
    for event in run.events:
        before = incoming.get(event.event_id) or old.get(event.event_id)
        if (
            before is not None
            and (
                event.event_type == "strategy.selected" or before.event_type == "strategy.selected"
            )
            and before.to_dict() != event.to_dict()
        ):
            _fail("strategy_selection_changed", "原策略选择事件不能改写")
        incoming[event.event_id] = event
        if event.event_type != "strategy.selected" or event.event_id in old:
            continue
        if not allow_cas:
            _fail("strategy_cas_required", "策略选择必须与原修订尝试使用快照 CAS")
        selected = validate_strategy_selection(run, event.data)
        persisted = find_candidate(previous, selected["candidate_id"])
        if persisted is None or (persisted["result"] or {}).get("status") != "viable":
            _fail("strategy_selection_mismatch", "策略选择必须引用已持久保存的预审")
        if any(
            item["attempt_id"] == selected["attempt_id"] and item != selected
            for item in frozen.values()
        ):
            _fail("strategy_selection_changed", "同一修订尝试不能更换原选择证据")
    if allow_cas and not set(frozen).issubset(incoming):
        _fail("strategy_selection_changed", "不能删除原策略选择事件")
    if frozen:
        # The repository uses this same append-only event merge. Retain it here
        # before an ordinary stale snapshot's revision attempts are restored.
        events = {identity: copy.deepcopy(event) for identity, event in old.items()}
        for identity, event in incoming.items():
            events.setdefault(identity, event)
        run.events = list(events.values())
