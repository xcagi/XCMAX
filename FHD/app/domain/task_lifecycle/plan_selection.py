"""Bounded, side-effect-free comparison of host-admitted plan candidates.

Pydantic supplies contracts and OR-Tools supplies constrained scheduling. This
module neither judges business semantics nor grants execution authority. Its
optimality claims concern the frozen candidate set and explicit objective only.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Metric = Literal[
    "quality", "success", "risk", "cost", "time", "recovery", "resource", "reuse", "adaptability"
]
WEIGHTS: dict[Metric, float] = {
    "quality": 0.25,
    "success": 0.20,
    "risk": 0.15,
    "cost": 0.10,
    "time": 0.10,
    "recovery": 0.05,
    "resource": 0.05,
    "reuse": 0.05,
    "adaptability": 0.05,
}
_HASH = r"^[a-f0-9]{64}$"
_MAX_INT = 2_000_000_000


def selection_digest(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


class _Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True
    )


class ModelEstimate(_Contract):
    """Generator predictions stay explicitly untrusted, including confidence."""

    value: float | None = Field(default=None, ge=0, le=1)
    confidence: float = Field(default=0.0, ge=0, le=1)
    rationale: str = Field(default="", max_length=2000)


class CandidatePlan(_Contract):
    candidate_id: str = Field(min_length=1, max_length=80)
    strategy: Literal[
        "direct", "serial", "parallel", "delegation", "hybrid", "recovery", "wait", "compensation"
    ]
    revision: dict[str, Any]
    schema_digests: dict[str, str] = Field(max_length=128)
    predictions: dict[Metric, ModelEstimate] = Field(default_factory=dict, max_length=9)
    provenance: dict[str, str] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def bounded(self) -> CandidatePlan:
        import re

        try:
            encoded = json.dumps(self.revision, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("candidate revision must be canonical JSON") from exc
        if len(encoded) > 131072:
            raise ValueError("candidate revision is too large")
        if any(not re.fullmatch(_HASH, value) for value in self.schema_digests.values()):
            raise ValueError("schema digests must be SHA256")
        if any(len(key) > 80 or len(value) > 2000 for key, value in self.provenance.items()):
            raise ValueError("candidate provenance is too large")
        return self


class CandidateSet(_Contract):
    protocol: Literal["candidate_plans.v1"] = "candidate_plans.v1"
    context_digest: str = Field(pattern=_HASH)
    candidates: list[CandidatePlan] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def identities(self) -> CandidateSet:
        if len({item.candidate_id for item in self.candidates}) != len(self.candidates):
            raise ValueError("candidate identities must be unique")
        return self


class Signal(_Contract):
    """All normalized metrics are benefits: one is best, zero is worst.

    The host owns source classification. A model estimate is not a measurement;
    source unknown must retain its entire uncertainty interval.
    """

    value: float | None = Field(default=None, ge=0, le=1)
    source: Literal[
        "measured", "independent_review", "catalog", "simulation", "model_estimate", "unknown"
    ] = "unknown"
    confidence: float = Field(default=0.0, ge=0, le=1)
    evidence_digest: str = ""

    @model_validator(mode="after")
    def provenance(self) -> Signal:
        import re

        if self.value is None or self.source == "unknown":
            if self.value is not None or self.confidence != 0 or self.source != "unknown":
                raise ValueError("unknown signals have no value or confidence")
        elif not re.fullmatch(_HASH, self.evidence_digest):
            raise ValueError("known signals require bound evidence")
        return self


class ScheduleNode(_Contract):
    node_id: str = Field(min_length=1, max_length=200)
    duration_ms: int = Field(ge=0, le=_MAX_INT)
    depends_on: list[str] = Field(default_factory=list, max_length=128)
    resources: dict[str, int] = Field(default_factory=dict, max_length=32)
    release_ms: int = Field(default=0, ge=0, le=_MAX_INT)

    @model_validator(mode="after")
    def demands(self) -> ScheduleNode:
        if any(
            type(value) is not int or not 0 < value <= 1024 for value in self.resources.values()
        ):
            raise ValueError("resource demands must be bounded positive integers")
        if len(self.depends_on) != len(set(self.depends_on)):
            raise ValueError("dependency identities must be unique")
        return self


class CandidateEvaluation(_Contract):
    """Only the host adapter constructs this type, after original policy checks."""

    candidate_id: str = Field(min_length=1, max_length=80)
    fingerprint: str = Field(pattern=_HASH)
    constraint_status: Literal["FEASIBLE", "INFEASIBLE", "UNKNOWN"]
    rejection_reasons: list[str] = Field(default_factory=list, max_length=64)
    signals: dict[Metric, Signal] = Field(default_factory=dict, max_length=9)
    cost_units: int = Field(ge=0, le=_MAX_INT)
    duration_ms: int = Field(ge=0, le=_MAX_INT)
    schedule_nodes: list[ScheduleNode] = Field(default_factory=list, max_length=128)
    resource_capacities: dict[str, int] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def capacities(self) -> CandidateEvaluation:
        if any(
            type(value) is not int or not 0 < value <= 1024
            for value in self.resource_capacities.values()
        ):
            raise ValueError("resource capacities must be bounded positive integers")
        if self.constraint_status == "FEASIBLE" and self.rejection_reasons:
            raise ValueError("rejected candidate cannot be feasible")
        return self


class SelectionPolicy(_Contract):
    """Frozen host policy. Never populate this object from the MCP arguments."""

    weights: dict[Metric, float] = Field(default_factory=lambda: dict(WEIGHTS))
    minimum_confidence: float = Field(default=0.5, ge=0, le=1)
    budget_units: int = Field(default=_MAX_INT, ge=0, le=_MAX_INT)
    deadline_ms: int = Field(default=_MAX_INT, ge=0, le=_MAX_INT)
    solver: Literal["auto", "enumeration", "cp_sat"] = "auto"
    solver_timeout_seconds: float = Field(default=1.0, gt=0, le=5)
    current_candidate_id: str | None = Field(default=None, min_length=1, max_length=80)
    switch_cost: float = Field(default=0.0, ge=0, le=1)
    switch_margin: float = Field(default=0.0, ge=0, le=1)

    @model_validator(mode="after")
    def normalized(self) -> SelectionPolicy:
        if set(self.weights) != set(WEIGHTS) or any(
            value < 0 or not math.isfinite(value) for value in self.weights.values()
        ):
            raise ValueError("policy must define all nine nonnegative weights")
        if not math.isclose(sum(self.weights.values()), 1.0, abs_tol=1e-9):
            raise ValueError("policy weights must sum to one")
        return self


def _interval(signal: Signal) -> tuple[float, float]:
    if signal.value is None:
        return 0.0, 1.0
    error = 1.0 - signal.confidence
    return max(0.0, signal.value - error), min(1.0, signal.value + error)


def score_candidate(row: CandidateEvaluation, policy: SelectionPolicy) -> dict[str, Any]:
    intervals = {key: _interval(row.signals.get(key, Signal())) for key in WEIGHTS}
    known = {key: signal for key, signal in row.signals.items() if signal.value is not None}
    return {
        "uncertainty_method": "policy_band_not_statistical_confidence_interval",
        "lower": round(sum(policy.weights[key] * intervals[key][0] for key in WEIGHTS), 9),
        "upper": round(sum(policy.weights[key] * intervals[key][1] for key in WEIGHTS), 9),
        "point": round(
            sum(
                policy.weights[key] * signal.value
                for key, signal in known.items()
                if signal.value is not None
            ),
            9,
        )
        if len(known) == 9
        else None,
        "confidence": round(
            sum(policy.weights[key] * signal.confidence for key, signal in known.items()), 9
        ),
        "unknown_dimensions": sorted(set(WEIGHTS) - set(known)),
        "lower_dimensions": {key: round(intervals[key][0], 9) for key in WEIGHTS},
        "evidence_sources": {key: row.signals.get(key, Signal()).source for key in WEIGHTS},
    }


def _schedule_shape(row: CandidateEvaluation) -> list[str]:
    nodes = {node.node_id: node for node in row.schedule_nodes}
    if len(nodes) != len(row.schedule_nodes):
        raise ValueError("duplicate schedule node")
    if any(set(node.depends_on) - set(nodes) for node in nodes.values()):
        raise ValueError("dangling schedule dependency")
    if any(set(node.resources) - set(row.resource_capacities) for node in nodes.values()):
        raise ValueError("resource capacity is unknown")
    try:
        return list(
            TopologicalSorter(
                {key: set(node.depends_on) for key, node in nodes.items()}
            ).static_order()
        )
    except CycleError as exc:
        raise ValueError("cyclic schedule") from exc


def _schedule_valid(
    row: CandidateEvaluation, schedule: dict[str, list[int]], deadline: int
) -> bool:
    nodes = {node.node_id: node for node in row.schedule_nodes}
    if set(schedule) != set(nodes):
        return False
    for key, node in nodes.items():
        start, end = schedule[key]
        if start < node.release_ms or end - start != node.duration_ms or end > deadline:
            return False
        if any(start < schedule[parent][1] for parent in node.depends_on):
            return False
    for resource, capacity in row.resource_capacities.items():
        changes: dict[int, int] = {}
        for key, node in nodes.items():
            amount = node.resources.get(resource, 0)
            start, end = schedule[key]
            if start == end:
                continue
            changes[start] = changes.get(start, 0) + amount
            changes[end] = changes.get(end, 0) - amount
        used = 0
        for _, change in sorted(changes.items()):
            used += change
            if used > capacity:
                return False
    return True


def _solve_schedule(
    rows: list[CandidateEvaluation], scores: dict[str, dict], policy: SelectionPolicy
) -> tuple[str, str | None, dict[str, list[int]], str, dict[str, Any]]:
    import importlib

    try:
        ortools = importlib.import_module("ortools")
        cp_model = importlib.import_module("ortools.sat.python.cp_model")
    except ImportError:
        return "UNKNOWN", None, {}, "ortools_unavailable", {}
    model, solver = cp_model.CpModel(), cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = policy.solver_timeout_seconds
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    chosen: dict[str, cp_model.IntVar] = {}
    variables: dict[str, dict[str, tuple[cp_model.IntVar, cp_model.IntVar]]] = {}
    ordered = sorted(rows, key=lambda row: row.candidate_id)
    objectives = []
    for index, row in enumerate(ordered):
        chosen[row.candidate_id] = selected = model.new_bool_var(f"candidate_{index}")
        if not row.schedule_nodes:
            if row.duration_ms > policy.deadline_ms:
                model.add(selected == 0)
        intervals: dict[str, cp_model.IntervalVar] = {}
        variables[row.candidate_id] = {}
        for node in row.schedule_nodes:
            start = model.new_int_var(0, policy.deadline_ms, f"s_{index}_{node.node_id}")
            end = model.new_int_var(0, policy.deadline_ms, f"e_{index}_{node.node_id}")
            intervals[node.node_id] = model.new_optional_interval_var(
                start, node.duration_ms, end, selected, f"i_{index}_{node.node_id}"
            )
            model.add(start >= node.release_ms).only_enforce_if(selected)
            variables[row.candidate_id][node.node_id] = (start, end)
        for node in row.schedule_nodes:
            for parent in node.depends_on:
                model.add(
                    variables[row.candidate_id][node.node_id][0]
                    >= variables[row.candidate_id][parent][1]
                ).only_enforce_if(selected)
        for resource, capacity in row.resource_capacities.items():
            users = [node for node in row.schedule_nodes if resource in node.resources]
            if users:
                model.add_cumulative(
                    [intervals[node.node_id] for node in users],
                    [node.resources[resource] for node in users],
                    capacity,
                )
        value = round(scores[row.candidate_id]["lower"] * 1_000_000)
        objectives.append(selected * (value * (len(rows) + 1) - index))
    model.add_exactly_one(list(chosen.values()))
    model.maximize(sum(objectives))
    result = solver.solve(model)
    status = solver.status_name(result)
    proof = {
        "version": ortools.__version__,
        "status": status,
        "objective_value": solver.objective_value,
        "best_objective_bound": solver.best_objective_bound,
        "objective_precision": 1e-6,
    }
    if status not in {"OPTIMAL", "FEASIBLE"}:
        return status, None, {}, "constraint_solver", proof
    winners = [key for key, variable in chosen.items() if solver.value(variable)]
    if len(winners) != 1:
        return "MODEL_INVALID", None, {}, "solver_selection_mismatch", proof
    identity = winners[0]
    row = next(item for item in rows if item.candidate_id == identity)
    schedule = {
        key: [solver.value(pair[0]), solver.value(pair[1])]
        for key, pair in variables[identity].items()
    }
    if not _schedule_valid(row, schedule, policy.deadline_ms):
        return "MODEL_INVALID", None, {}, "solver_schedule_mismatch", proof
    index = next(i for i, item in enumerate(ordered) if item.candidate_id == identity)
    objective = round(scores[identity]["lower"] * 1_000_000) * (len(rows) + 1) - index
    if not math.isclose(solver.objective_value, objective, abs_tol=0.01):
        return "MODEL_INVALID", None, {}, "solver_objective_mismatch", proof
    return status, identity, schedule, "constraint_solver", proof


def select_candidates(
    candidate_set: CandidateSet,
    evaluations: list[CandidateEvaluation],
    policy: SelectionPolicy | None = None,
) -> dict[str, Any]:
    """Recompute all scores; return a proposal, never an execution permit."""
    policy = policy or SelectionPolicy()
    frozen = candidate_set.model_dump(mode="json")
    source = {
        "candidates": frozen,
        "evaluations": [row.model_dump(mode="json") for row in evaluations],
        "policy": policy.model_dump(mode="json"),
    }
    report: dict[str, Any] = {
        "protocol": "plan_selection.v1",
        "context_digest": candidate_set.context_digest,
        "candidate_set_digest": selection_digest(frozen),
        "input_digest": selection_digest(source),
        "selected_candidate_id": None,
        "status": "UNKNOWN",
        "solver": "enumeration",
        "optimality_scope": "frozen_candidate_set_and_explicit_lower_bound_objective",
        "execution_authorized": False,
        "verified": False,
        "scores": {},
        "rejected": {},
        "pareto_candidate_ids": [],
        "schedule": {},
        "reason": "",
    }
    ids = {row.candidate_id for row in candidate_set.candidates}
    if (
        len(evaluations) != len(ids)
        or {row.candidate_id for row in evaluations} != ids
        or policy.current_candidate_id is not None
        and policy.current_candidate_id not in ids
    ):
        return {**report, "status": "MODEL_INVALID", "reason": "evaluation_identity_mismatch"}
    scores = {row.candidate_id: score_candidate(row, policy) for row in evaluations}
    report["scores"] = scores
    eligible: list[CandidateEvaluation] = []
    seen: dict[str, str] = {}
    for row in sorted(evaluations, key=lambda item: item.candidate_id):
        reasons = list(row.rejection_reasons)
        if row.constraint_status != "FEASIBLE":
            reasons.append("hard_constraints_" + row.constraint_status.lower())
        if row.cost_units > policy.budget_units:
            reasons.append("budget_exceeded")
        if not row.schedule_nodes and row.duration_ms > policy.deadline_ms:
            reasons.append("deadline_exceeded")
        if scores[row.candidate_id]["confidence"] < policy.minimum_confidence:
            reasons.append("insufficient_confidence")
        try:
            _schedule_shape(row)
        except ValueError as exc:
            reasons.append(str(exc))
        if row.fingerprint in seen:
            reasons.append("duplicate_of:" + seen[row.fingerprint])
        elif not reasons:
            seen[row.fingerprint] = row.candidate_id
        if reasons:
            report["rejected"][row.candidate_id] = reasons
        else:
            eligible.append(row)
    if not eligible:
        report.update(
            status="INFEASIBLE"
            if all(
                row.constraint_status == "INFEASIBLE"
                or row.candidate_id in report["rejected"]
                and all(
                    reason
                    not in {
                        "hard_constraints_unknown",
                        "insufficient_confidence",
                        "resource capacity is unknown",
                    }
                    for reason in report["rejected"][row.candidate_id]
                )
                for row in evaluations
            )
            else "UNKNOWN",
            reason="no_eligible_candidate",
        )
        return report
    for row in eligible:
        vector = scores[row.candidate_id]["lower_dimensions"]
        if not any(
            other.candidate_id != row.candidate_id
            and all(
                scores[other.candidate_id]["lower_dimensions"][key] >= vector[key]
                for key in WEIGHTS
            )
            and any(
                scores[other.candidate_id]["lower_dimensions"][key] > vector[key] for key in WEIGHTS
            )
            for other in eligible
        ):
            report["pareto_candidate_ids"].append(row.candidate_id)
    # Scheduling feasibility may differ among Pareto-dominated plans. Therefore
    # keep every admitted candidate in the constraint model, not just the front.
    complex_constraints = any(row.schedule_nodes for row in eligible)
    if policy.solver == "enumeration" and complex_constraints:
        return {**report, "reason": "constraint_solver_required"}
    if policy.solver == "cp_sat" or complex_constraints:
        report["solver"] = "ortools_cp_sat"
        report["objective_precision"] = 1e-6
        status, selected, schedule, reason, proof = _solve_schedule(eligible, scores, policy)
        report["solver_proof"] = proof
        report.update(
            status=status, selected_candidate_id=selected, schedule=schedule, reason=reason
        )
    else:
        best = min(eligible, key=lambda row: (-scores[row.candidate_id]["lower"], row.candidate_id))
        report.update(
            status="OPTIMAL",
            selected_candidate_id=best.candidate_id,
            reason="finite_candidate_enumeration",
        )
    selected_id, current = report["selected_candidate_id"], policy.current_candidate_id
    if selected_id is not None and current and current != selected_id:
        current_row = next((row for row in eligible if row.candidate_id == current), None)
        if current_row is not None:
            threshold = scores[current]["upper"] + policy.switch_cost + policy.switch_margin
            if scores[selected_id]["lower"] <= threshold:
                report.update(
                    selected_candidate_id=None,
                    status="UNKNOWN",
                    reason="switch_gain_not_established",
                    schedule={},
                )
                report["continue_candidate_id"] = current
    return report


def simulate_scenarios(
    candidate_set: CandidateSet,
    evaluations: list[CandidateEvaluation],
    policy: SelectionPolicy,
    scenarios: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Counterfactual scheduling only; no tool executor or production I/O exists.

    Scenarios are host-authored finite faults and resource/cost/time stressors,
    not assertions that the simulated alternate would actually succeed.
    """
    if len(scenarios) > 16:
        raise ValueError("at most sixteen scenarios")
    output = []
    for scenario in scenarios:
        allowed = {
            "name",
            "failed_candidates",
            "duration_multiplier",
            "cost_multiplier",
            "unavailable_resources",
            "weights",
        }
        if set(scenario) - allowed or not isinstance(scenario.get("name"), str):
            raise ValueError("invalid scenario")
        duration, cost = (
            scenario.get("duration_multiplier", 1.0),
            scenario.get("cost_multiplier", 1.0),
        )
        if any(
            type(value) not in {float, int} or not math.isfinite(value) or not 0 <= value <= 100
            for value in (duration, cost)
        ):
            raise ValueError("invalid scenario multiplier")
        for key in ("failed_candidates", "unavailable_resources"):
            values = scenario.get(key, [])
            if (
                not isinstance(values, list)
                or len(values) > 128
                or any(not isinstance(value, str) or len(value) > 80 for value in values)
            ):
                raise ValueError("invalid scenario identity list")
        copies = []
        for original in evaluations:
            data = original.model_dump(mode="json")
            data["cost_units"] = math.ceil(data["cost_units"] * cost)
            data["duration_ms"] = math.ceil(data["duration_ms"] * duration)
            # Host cost/time benefits use 1 - utilization. Preserve unknowns,
            # and classify every changed estimate as simulated rather than measured.
            for metric, factor in (("cost", cost), ("time", duration)):
                signal = data["signals"].get(metric)
                if signal and signal["value"] is not None and factor != 1.0:
                    signal.update(
                        value=max(0.0, min(1.0, 1.0 - (1.0 - signal["value"]) * factor)),
                        source="simulation",
                        evidence_digest=selection_digest([scenario, original.fingerprint, metric]),
                    )
            for node in data["schedule_nodes"]:
                node["duration_ms"] = math.ceil(node["duration_ms"] * duration)
            if original.candidate_id in scenario.get("failed_candidates", []) or any(
                set(node.resources) & set(scenario.get("unavailable_resources", []))
                for node in original.schedule_nodes
            ):
                data["constraint_status"] = "INFEASIBLE"
                data["rejection_reasons"] = [*data["rejection_reasons"], "scenario_fault"]
            copies.append(CandidateEvaluation.model_validate(data))
        changed_policy = policy.model_dump(mode="json")
        if "weights" in scenario:
            changed_policy["weights"] = copy.deepcopy(scenario["weights"])
        result = select_candidates(
            candidate_set, copies, SelectionPolicy.model_validate(changed_policy)
        )
        output.append(
            {
                "name": scenario["name"],
                "source": "simulation",
                "observed_business_outcome": False,
                "scenario_digest": selection_digest(scenario),
                "result": result,
            }
        )
    return output


class _SelectionObligation(_Contract):
    model_config = ConfigDict(str_strip_whitespace=False)
    obligation_id: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=256)
    source: str = Field(min_length=1, max_length=4000)
    kind: Literal["reply", "read", "write", "constraint", "planned_action", "verification"]
    applicability: Literal["remaining_child", "outside_child", "unknown"]
    reason: str = Field(min_length=1, max_length=1000)


class _SelectionSource(_Contract):
    source_id: str = Field(min_length=1, max_length=256)
    status: Literal["enumerated", "context_only", "unknown"]
    reason: str = Field(min_length=1, max_length=1000)


class _SelectionInventory(_Contract):
    obligations: list[_SelectionObligation] = Field(min_length=1, max_length=64)
    source_coverage: list[_SelectionSource] = Field(min_length=1, max_length=256)
    unknowns: list[str] = Field(max_length=64)


class _SelectionReceipt(_Contract):
    parent_goal_digest: str = Field(pattern=_HASH)
    child_run_id: str = Field(min_length=1, max_length=200)
    decision_id: str = Field(pattern=_HASH)
    plan_version: int = Field(ge=0, le=64)
    inventory_digest: str = Field(pattern=_HASH)
    inventory: _SelectionInventory
    digest: str = Field(pattern=_HASH)


def frozen_selection_obligations(
    contract: dict[str, Any], rows: list[dict[str, Any]], *, answers: Any = ()
) -> list[dict[str, Any]]:
    """Read parent obligations only from bound original child receipt projections.

    Invalid selected receipts raise rather than becoming an empty inventory.
    No selection annotation means the historical, ordinary-run contract applies.
    This checks provenance; it does not prove the model inventory is exhaustive.
    """
    from app.domain.task_lifecycle.agent_runtime_contract import validate_goal_contract
    from app.domain.task_lifecycle.goal_review_models import goal_source_catalogue

    obligations: dict[tuple[str, str, str], dict[str, Any]] = {}
    child_proofs: dict[str, str] = {}
    for row in rows:
        receipt = row.get("receipt") if isinstance(row, dict) else None
        if not isinstance(receipt, dict) or "candidate_selection" not in receipt:
            continue
        raw = receipt["candidate_selection"]
        try:
            proof = _SelectionReceipt.model_validate(raw)
            if proof.model_dump(mode="json") != raw:
                raise ValueError("selection receipt cannot normalize bound source values")
            validate_goal_contract(contract)
        except (ValueError, TypeError) as exc:
            raise ValueError("selection_receipt_contract_invalid") from exc
        if proof.digest != selection_digest(
            {key: value for key, value in raw.items() if key != "digest"}
        ):
            raise ValueError("selection_receipt_digest_mismatch")
        if proof.parent_goal_digest != contract["digest"]:
            raise ValueError("selection_parent_goal_mismatch")
        identities = [row[key] for key in ("child_run_id", "evidence_id") if key in row]
        if not identities or any(
            value != proof.child_run_id for value in [receipt.get("run_id"), *identities]
        ):
            raise ValueError("selection_child_identity_mismatch")
        revision = receipt.get("plan_revision") or {}
        if (
            not isinstance(revision, dict)
            or type(revision.get("version", 0)) is not int
            or revision.get("version", 0) != proof.plan_version
        ):
            raise ValueError("selection_plan_version_mismatch")
        if proof.child_run_id in child_proofs and child_proofs[proof.child_run_id] != proof.digest:
            raise ValueError("selection_receipt_conflict")
        child_proofs[proof.child_run_id] = proof.digest
        if proof.inventory_digest != selection_digest(raw["inventory"]):
            raise ValueError("selection_inventory_digest_mismatch")
        inventory = proof.inventory
        if (
            inventory.unknowns
            or any(item.applicability == "unknown" for item in inventory.obligations)
            or any(item.status == "unknown" for item in inventory.source_coverage)
        ):
            raise ValueError("selection_inventory_unknown")
        sources = goal_source_catalogue(contract, answers)
        coverage = {item.source_id: item for item in inventory.source_coverage}
        if len(coverage) != len(inventory.source_coverage) or len(
            {item.obligation_id for item in inventory.obligations}
        ) != len(inventory.obligations):
            raise ValueError("selection_inventory_duplicate")
        if set(goal_source_catalogue(contract)) - set(coverage):
            raise ValueError("selection_inventory_source_missing")
        if coverage["request"].status != "enumerated":
            raise ValueError("selection_inventory_request_omitted")
        if "host:constraints" in coverage and coverage["host:constraints"].status != "enumerated":
            raise ValueError("selection_inventory_host_constraints_omitted")
        for source_id, source in coverage.items():
            mentioned = any(item.source_id == source_id for item in inventory.obligations)
            if (source.status == "enumerated") != mentioned:
                raise ValueError("selection_inventory_source_mismatch")
            if not source_id.startswith("child:") and source_id not in sources:
                raise ValueError("selection_inventory_source_unknown")
        local_obligations = set()
        for item in inventory.obligations:
            if item.source_id not in coverage or not item.source.strip():
                raise ValueError("selection_inventory_source_mismatch")
            if item.source_id.startswith("child:"):
                continue  # Internal implementation contracts do not enlarge the parent goal.
            src_row = sources.get(item.source_id)
            if (
                not src_row
                or item.source not in src_row["text"]
                or item.kind not in src_row["allowed_kinds"]
            ):
                raise ValueError("selection_obligation_source_mismatch")
            key = (item.source_id, item.kind, item.source)
            if key in local_obligations:
                raise ValueError("selection_inventory_ambiguous_obligations")
            local_obligations.add(key)
            obligations.setdefault(
                key,
                {
                    **item.model_dump(mode="json"),
                    "selection_child_run_id": proof.child_run_id,
                    "selection_decision_id": proof.decision_id,
                },
            )
    return list(obligations.values())


def selection_goal_coverage_errors(
    contract: dict[str, Any], rows: list[dict[str, Any]], review: Any, *, answers: Any = ()
) -> list[str]:
    """Every frozen parent obligation needs a distinct satisfied review entry.

    Outside-child only described the earlier selection scope. At final parent
    verification it cannot waive the obligation or make it not applicable.
    Existing goal verification still owns evidence adequacy and actual success.
    """
    from app.domain.task_lifecycle.goal_review_models import GoalReview, goal_source_catalogue

    try:
        obligations = frozen_selection_obligations(contract, rows, answers=answers)
    except (ValueError, TypeError, KeyError) as exc:
        return [str(exc) if str(exc).startswith("selection_") else "selection_inventory_invalid"]
    if not obligations:
        return []
    try:
        reviewed = GoalReview.model_validate(review)
    except (ValueError, TypeError):
        return ["selection_final_review_invalid"]
    if len({item.goal_id for item in reviewed.goals}) != len(reviewed.goals):
        return ["selection_final_goal_duplicate"]
    sources = goal_source_catalogue(contract, answers)
    matches = [
        [
            index
            for index, goal in enumerate(reviewed.goals)
            if (
                goal.status == "satisfied"
                and goal.source_id == item["source_id"]
                and goal.kind == item["kind"]
                and item["source"] in goal.source
                and goal.source in sources[item["source_id"]]["text"]
            )
        ]
        for item in obligations
    ]
    owners: dict[int, int] = {}

    def assign(obligation: int, visited: set[int]) -> bool:
        for goal in matches[obligation]:
            if goal in visited:
                continue
            visited.add(goal)
            if goal not in owners or assign(owners[goal], visited):
                owners[goal] = obligation
                return True
        return False

    errors = []
    for index, item in enumerate(obligations):
        if not assign(index, set()):
            errors.append(
                f"selection_obligation_unverified:{item['selection_child_run_id']}:{item['obligation_id']}"
            )
    return errors
