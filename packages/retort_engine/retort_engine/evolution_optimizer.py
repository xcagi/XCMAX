"""GEPA adapter for measured trials; optimization never changes audit standards."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import time
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import uuid4

from gepa import EvaluationBatch, optimize
from gepa.core.adapter import GEPAAdapter
from gepa.core.result import GEPAResult

from retort_engine.evolution_contract import digest

Trial = Callable[[dict[str, str], dict[str, Any]], dict[str, Any]]


class MeasuredTrialAdapter(GEPAAdapter[dict[str, Any], dict[str, Any], dict[str, Any]]):
    propose_new_texts = None

    def __init__(self, trial: Trial, components=None):
        self.trial = trial
        self.components = frozenset(components) if components is not None else None

    def evaluate(self, batch, candidate, capture_traces=False):
        if (
            not isinstance(candidate, dict)
            or (self.components is not None and set(candidate) != self.components)
            or any(
                not isinstance(value, str) or not 1 <= len(value) <= 16000
                for value in candidate.values()
            )
        ):
            raise ValueError("optimizer may only change the frozen text components")
        results = [self.trial(deepcopy(candidate), deepcopy(item)) for item in batch]
        for result in results:
            if (
                result.get("execution_mode") != "real"
                or not re.fullmatch(
                    r"[0-9a-f]{64}", str(result.get("evidence_digest", ""))
                )
                or type(result.get("score")) not in (int, float)
                or not math.isfinite(result["score"])
                or not 0 <= result["score"] <= 1
            ):
                raise ValueError(
                    "GEPA requires measured task results and retained evidence"
                )
        return EvaluationBatch(
            outputs=results,
            scores=[r["score"] for r in results],
            trajectories=results if capture_traces else None,
        )

    def make_reflective_dataset(self, candidate, eval_batch, components_to_update):
        return {
            component: [
                {
                    "Inputs": r.get("input", ""),
                    "Outputs": r.get("output", ""),
                    "Feedback": r.get("feedback", ""),
                }
                for r in eval_batch.trajectories or []
            ]
            for component in components_to_update
        }


def optimize_measured(
    *,
    seed: dict[str, str],
    trainset: list[dict],
    valset: list[dict],
    holdout: list[dict],
    trial: Trial,
    max_metric_calls: int,
    reflection_lm=None,
    proposer=None,
    run_dir: Path | None = None,
) -> dict[str, Any]:
    """Keep the final holdout out of GEPA's candidate search and reflection."""
    groups = [
        {str(row.get("id") or "") for row in data}
        for data in (trainset, valset, holdout)
    ]
    if (
        any(not group for group in groups)
        or any(
            len(group) != len(data)
            for group, data in zip(groups, (trainset, valset, holdout))
        )
        or any("" in group for group in groups)
        or groups[0] & groups[1]
        or groups[0] & groups[2]
        or groups[1] & groups[2]
        or any(len(data) > 100 for data in (trainset, valset, holdout))
    ):
        raise ValueError(
            "separate nonempty training, validation and holdout tasks required"
        )
    if not 4 <= max_metric_calls <= 300:
        raise ValueError("bounded GEPA evaluation budget required")
    if reflection_lm is None and proposer is None:
        raise ValueError(
            "a configured reflection model or trusted proposal source is required"
        )
    # Freeze caller-owned seeds and datasets before GEPA or a trusted trial can
    # mutate them. The final holdout is never part of reflection/search inputs.
    seed, trainset, valset, holdout = deepcopy((seed, trainset, valset, holdout))
    baseline_seed = deepcopy(seed)
    adapter = MeasuredTrialAdapter(trial, components=seed)
    result: GEPAResult[dict[str, Any], int] = optimize(
        seed_candidate=seed,
        trainset=trainset,
        valset=valset,
        adapter=adapter,
        reflection_lm=reflection_lm,
        custom_candidate_proposer=proposer,
        max_metric_calls=max_metric_calls,
        reflection_minibatch_size=1,
        display_progress_bar=False,
        raise_on_exception=True,
        run_dir=str(run_dir) if run_dir else None,
    )
    candidate = result.best_candidate
    baseline = adapter.evaluate(holdout, baseline_seed)
    proposed = adapter.evaluate(holdout, candidate)
    no_regression = all(
        new >= old for old, new in zip(baseline.scores, proposed.scores)
    )
    improved = (
        candidate != baseline_seed
        and no_regression
        and sum(proposed.scores) > sum(baseline.scores)
    )
    return {
        "engine": "gepa",
        "status": "proposed" if improved else "no_verified_improvement",
        "candidate": candidate if improved else baseline_seed,
        "automatically_applied": False,
        "baseline_scores": baseline.scores,
        "candidate_scores": proposed.scores,
        "holdout_digest": digest(holdout),
        "evidence_digest": digest(
            {"baseline": baseline.outputs, "candidate": proposed.outputs}
        ),
        "search_budget": max_metric_calls,
        "holdout_evaluations": 2 * len(holdout),
    }


class CommandTrial:
    """Trusted evaluation protocol; GEPA only changes candidate text, never the scorer."""

    def __init__(self, protocol, *, local_test=False, deadline=None):
        from jsonschema import Draft202012Validator

        from retort_engine.evolution_contract import CHECK_SCHEMA

        Draft202012Validator(CHECK_SCHEMA).validate(protocol["check"])
        if not local_test and not re.fullmatch(
            r"[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}",
            protocol.get("container_image", ""),
        ):
            raise ValueError("RSI trials require a digest-pinned evaluation image")
        self.protocol, self.local_test = deepcopy(protocol), local_test
        self.deadline = deadline

    def __call__(self, candidate, item):
        from retort_engine.evolution_evidence import _check_test_files, execute_check

        project = Path(self.protocol["project"]).resolve()
        check = dict(self.protocol["check"])
        _check_test_files(project, check["files"], deadline=self.deadline)
        if self.deadline is not None and self.deadline <= time.monotonic():
            raise TimeoutError("Retort optimization exhausted its wall-clock budget")
        request = {"candidate": candidate, "task": item}
        root = Path(self.protocol["evidence_dir"]).resolve() / uuid4().hex
        root.mkdir(parents=True, mode=0o700)
        (root / "input.json").write_text(json.dumps(request, ensure_ascii=False))
        log = root / "result.log"
        code, timed_out = execute_check(
            check,
            project,
            log,
            None if self.local_test else self.protocol["container_image"],
            json.dumps(request, ensure_ascii=False).encode(),
            deadline=self.deadline,
        )
        _check_test_files(project, check["files"], deadline=self.deadline)
        if code or timed_out:
            raise ValueError("RSI evaluation failed; no promotion allowed")
        result = json.loads(log.read_text())
        return {
            **result,
            "execution_mode": "real",
            "input": item,
            "evidence_digest": digest(
                {
                    "input": request,
                    "protocol": self.protocol,
                    "log_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
                }
            ),
            "evidence_path": str(root),
        }


REPLANNING_PROMPT_PATH = "FHD/app/application/agent_runtime/instructions.py"
REPLANNING_PROMPT_SYMBOL = "REPLANNING_STRATEGY_PROMPT"


def replanning_seed(protocol, *, source_sha):
    """Read only the actual host constant bound by the independent source check."""
    frozen = protocol.get("frozen") or {}
    path = Path(protocol["project"]) / REPLANNING_PROMPT_PATH
    source = path.read_bytes()
    expected = hashlib.sha256(source).hexdigest()
    if (
        len(source) > 262144
        or frozen.get("source_sha") != source_sha
        or frozen.get("source_file_sha256") != expected
        or protocol.get("check", {}).get("files", {}).get(REPLANNING_PROMPT_PATH)
        != expected
    ):
        raise ValueError(
            "replanning source file differs from its frozen independent check"
        )
    values = [
        node.value.value
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == REPLANNING_PROMPT_SYMBOL
            for target in node.targets
        )
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    ]
    if len(values) != 1:
        raise ValueError("replanning source prompt symbol is unavailable or ambiguous")
    return {"replanning_strategy": values[0]}


def validate_replanning_protocol(protocol, seed):
    """A host surface extends the existing frozen Retort check, not its scorer."""
    frozen = protocol.get("frozen") or {}
    datasets = {name: protocol.get(name) for name in ("trainset", "valset", "holdout")}
    if (
        protocol.get("surface") != "replanning_strategy"
        or set(seed) != {"replanning_strategy"}
        or not isinstance(seed["replanning_strategy"], str)
        or not 1 <= len(seed["replanning_strategy"]) <= 16000
        or protocol.get("frozen_sha256") != digest(frozen)
        or not re.fullmatch(r"[0-9a-f]{40}", str(frozen.get("source_sha", "")))
        or any(
            not re.fullmatch(r"[0-9a-f]{64}", str(frozen.get(key, "")))
            for key in (
                "scope_sha256",
                "model_configuration_sha256",
                "schema_sha256",
                "tool_catalog_sha256",
                "rule_set_sha256",
                "parent_prompt_sha256",
                "source_file_sha256",
                "template_inventory_sha256",
            )
        )
        or frozen["parent_prompt_sha256"]
        != hashlib.sha256(seed["replanning_strategy"].encode()).hexdigest()
        or frozen.get("dataset_sha256") != digest(datasets)
        or frozen.get("checks_sha256")
        != digest([protocol.get("check"), protocol.get("proposal_check")])
        or frozen.get("container_image") != protocol.get("container_image")
    ):
        raise ValueError(
            "replanning strategy lacks its frozen source/check/model contract"
        )
    from retort_engine.evolution_contract import safe_relative
    from retort_engine.evolution_evidence import _check_test_files

    inventory_name = protocol.get("template_inventory_path")
    if (
        not isinstance(inventory_name, str)
        or protocol.get("check", {}).get("files", {}).get(inventory_name)
        != frozen["template_inventory_sha256"]
    ):
        raise ValueError(
            "replanning requires a protected operator-reviewed template inventory"
        )
    project = Path(protocol["project"])
    inventory_path = project / safe_relative(inventory_name)
    if inventory_path.stat().st_size > 2_000_000:
        raise ValueError("replanning template inventory exceeds its bounded size")
    _check_test_files(project, {inventory_name: frozen["template_inventory_sha256"]})
    inventory = json.loads(inventory_path.read_bytes())
    entries = inventory.get("cases") if isinstance(inventory, dict) else None
    if (
        not isinstance(entries, list)
        or not 3 <= len(entries) <= 300
        or any(not isinstance(entry, dict) for entry in entries)
        or inventory.get("schema") != "xcagi.replanning-template-inventory.v1"
        or inventory.get("source_sha") != frozen["source_sha"]
        or inventory.get("scope_sha256") != frozen["scope_sha256"]
    ):
        raise ValueError("replanning template review inventory is not source-bound")
    reviewed = {entry.get("event_id"): entry for entry in entries}
    if len(reviewed) != len(entries) or set(reviewed) != {
        row.get("event_id")
        for rows in datasets.values()
        if isinstance(rows, list)
        for row in rows
        if isinstance(row, dict)
    }:
        raise ValueError(
            "replanning template review inventory differs from the frozen dataset"
        )
    seen = {
        key: set()
        for key in ("root_task_id", "input_sha256", "template_sha256", "event_id")
    }
    previous_time = float("-inf")
    for rows in datasets.values():
        if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
            raise ValueError(
                "replanning requires bounded independent dataset partitions"
            )
        local, times = {key: set() for key in seen}, []
        for row in rows:
            if (
                not isinstance(row, dict)
                or row.get("scope") != frozen["scope_sha256"]
                or not isinstance(row.get("root_task_id"), str)
                or not row["root_task_id"]
                or any(
                    not re.fullmatch(r"[0-9a-f]{64}", str(row.get(key, "")))
                    for key in (
                        "input_sha256",
                        "template_sha256",
                        "event_id",
                        "source_evidence_sha256",
                    )
                )
                or type(row.get("observed_at")) not in (int, float)
                or not math.isfinite(row["observed_at"])
                or row.get("source_evidence_sha256") != digest(row.get("source"))
            ):
                raise ValueError(
                    "replanning dataset lacks original scoped SQL evidence"
                )
            if any(
                row.get(key) != reviewed[row["event_id"]].get(key)
                for key in ("root_task_id", "source_evidence_sha256", "template_sha256")
            ):
                raise ValueError(
                    "replanning template label differs from its operator-reviewed source"
                )
            for key, observed_values in seen.items():
                if row[key] in observed_values:
                    raise ValueError(
                        "replanning task/template/source leaks across partitions"
                    )
                local[key].add(row[key])
            times.append(row["observed_at"])
        if min(times) <= previous_time:
            raise ValueError(
                "replanning training/validation/holdout time windows overlap"
            )
        previous_time = max(times)
        for key, observed_values in seen.items():
            observed_values.update(local[key])
    return frozen


def optimize_protocol(
    path: Path, *, seed, reflection_lm=None, proposer=None, max_seconds=None
):
    from retort_engine.secure_artifacts import read_private_json

    if max_seconds is not None and (
        type(max_seconds) not in (int, float)
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 60
    ):
        raise ValueError("bounded Retort wall-clock budget required")
    deadline = time.monotonic() + max_seconds if max_seconds is not None else None
    protocol = read_private_json(path)
    replanning = protocol.get("surface") == "replanning_strategy"
    frozen = validate_replanning_protocol(protocol, seed) if replanning else None
    if replanning and max_seconds is None:
        raise ValueError("replanning optimization requires a bounded wall-clock budget")
    if replanning and (reflection_lm is not None or proposer is not None):
        raise ValueError(
            "replanning proposals require the frozen isolated command budget"
        )
    if replanning and proposer is None and reflection_lm is None:
        proposal_trial = CommandTrial(
            {**protocol, "check": protocol["proposal_check"]}, deadline=deadline
        )

        def proposer(candidate, reflective_dataset, components_to_update):
            result = proposal_trial(
                candidate,
                {"reflection": reflective_dataset, "components": components_to_update},
            )
            if (
                not re.fullmatch(
                    r"[0-9a-f]{64}", str(result.get("model_receipt_sha256", ""))
                )
                or result.get("model_configuration_sha256")
                != frozen["model_configuration_sha256"]
            ):
                raise ValueError("replanning proposal lacks a real model receipt")
            return result["candidate"]

    run_dir = (
        Path(protocol["evidence_dir"])
        / "search"
        / digest({"protocol": protocol, "seed": seed})
    )
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    measured_trial = CommandTrial(protocol, deadline=deadline)

    def trial(candidate, item):
        result = measured_trial(candidate, item)
        if replanning and (
            result.get("measurement_scope") != "isolated_replanning_replay"
            or type(result.get("business_side_effects")) is not int
            or result["business_side_effects"] != 0
            or any(
                result.get(key) != frozen[key]
                for key in (
                    "model_configuration_sha256",
                    "schema_sha256",
                    "tool_catalog_sha256",
                    "rule_set_sha256",
                )
            )
            or any(
                not re.fullmatch(r"[0-9a-f]{64}", str(result.get(key, "")))
                for key in ("model_receipt_sha256", "independent_readback_sha256")
            )
        ):
            raise ValueError(
                "replanning trials require isolated independent measured readback"
            )
        return result

    result = optimize_measured(
        seed=seed,
        trainset=protocol["trainset"],
        valset=protocol["valset"],
        holdout=protocol["holdout"],
        trial=trial,
        max_metric_calls=protocol["max_metric_calls"],
        reflection_lm=reflection_lm,
        proposer=proposer,
        run_dir=run_dir,
    )
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("Retort optimization exhausted its wall-clock budget")
    if replanning:
        if frozen is None:
            raise ValueError("replanning strategy requires its frozen protocol")
        result.update(
            surface="replanning_strategy",
            frozen_sha256=protocol["frozen_sha256"],
            measurement_scope="isolated_replanning_replay",
            production_acceptance="BLOCKED",
            acceptance_reason="independent_host_business_evidence_and_release_authorization_required",
            source_patch={
                "path": REPLANNING_PROMPT_PATH,
                "symbol": REPLANNING_PROMPT_SYMBOL,
                "source_sha": frozen["source_sha"],
                "expected_sha256": frozen["parent_prompt_sha256"],
                "replacement": result["candidate"]["replanning_strategy"],
            },
        )
    return result
