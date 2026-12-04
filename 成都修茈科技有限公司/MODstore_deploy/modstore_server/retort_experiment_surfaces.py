"""Prompt surfaces with real, authenticated product consumers."""

from __future__ import annotations

import ast
import base64
import hashlib
import io
import re
import tokenize
from pathlib import Path
from urllib.parse import quote

WORKFLOW_NL_RESOURCE = "workflow_nl_generator"
WORKFLOW_NL_MEASUREMENT = "workflow_generation_static_validation"
WORKFLOW_EXECUTION_MEASUREMENT = "workflow_execution_terminal"
WORKFLOW_CUSTOMER_MEASUREMENT = "workflow_customer_accepted_outcome"
# Offline artifact verification is evidence for approval, never an online outcome.
WORKFLOW_BUSINESS_MEASUREMENT = "workflow_business_artifact_verification"
WORKFLOW_NL_PROMPT_PATH = (
    "成都修茈科技有限公司/MODstore_deploy/modstore_server/workflow_nl_graph.py"
)
RAG_RESOURCE = "employee_rag_context"
RAG_MEASUREMENT = "rag_citation_integrity"
RAG_PROMPT_PATH = "成都修茈科技有限公司/MODstore_deploy/modstore_server/rag_service.py"

# This is a source-change candidate, not a newly authorized online experiment
# surface. The original Retort approvals and shared-host delivery remain its
# only publication path.
HOST_DECOMPOSITION_SURFACE = "host_decomposition_policy"
HOST_DECOMPOSITION_RESOURCE = "xiaox_decomposition"
HOST_DECOMPOSITION_POLICY_PATH = "FHD/app/application/agent_runtime/instructions.py"
HOST_DECOMPOSITION_POLICY_SYMBOL = "DECOMPOSITION_POLICY"


def _host_source(repository, reference):
    from modstore_server.capability_trainer import prompt_from_source
    from modstore_server.customer_ticket_github import github

    if not re.fullmatch(r"[0-9a-f]{40}", str(reference)):
        raise ValueError("training_host_source_identity_invalid")
    value = github(
        "GET",
        f"/repos/{repository}/contents/{HOST_DECOMPOSITION_POLICY_PATH}?ref={reference}",
    )
    if value.get("encoding") != "base64":
        raise ValueError("training_host_source_unavailable")
    raw = base64.b64decode("".join(value["content"].split()), validate=True)
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
        if encoding not in {"utf-8", "utf-8-sig"}:
            raise ValueError("training_host_source_encoding_changed")
        source = raw.decode(encoding)
        policy = prompt_from_source(source, surface=HOST_DECOMPOSITION_SURFACE)
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError("training_host_source_not_parseable") from exc
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == HOST_DECOMPOSITION_POLICY_SYMBOL
            for target in node.targets
        ):
            if len(node.targets) != 1:
                raise ValueError("training_host_policy_source_not_isolated")
            node.value = ast.Constant(value="<frozen-decomposition-policy>")
    return (
        policy,
        hashlib.sha256(raw).hexdigest(),
        ast.dump(tree, include_attributes=False),
    )


def host_training_source(body, *, policy):
    """Freeze this source surface's evidence; generic Retort still owns approval."""
    from modstore_server.capability_trainer import (
        _canonical_host,
        _host_json,
        host_decomposition_policy,
        host_trial_identity,
        measure_host_decomposition_candidate,
    )
    from modstore_server.customer_ticket_github import configuration, github

    if (
        policy.get("prompt_path") != HOST_DECOMPOSITION_POLICY_PATH
        or policy.get("prompt_symbol", HOST_DECOMPOSITION_POLICY_SYMBOL)
        != HOST_DECOMPOSITION_POLICY_SYMBOL
        or policy.get("growthbook")
    ):
        raise ValueError("training_host_publication_path_unbound")
    protocol_path = policy.get("trial_protocol_path")
    if not isinstance(protocol_path, str) or not protocol_path:
        raise ValueError("training_host_trial_protocol_unavailable")
    try:
        protocol = _host_json(Path(protocol_path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError("training_host_trial_protocol_unavailable") from exc
    identity = host_trial_identity(protocol)
    if identity["scope"] != policy.get("source_scope") or identity["scope"][
        "owner_id"
    ] != policy.get("owner_id"):
        raise ValueError("training_host_source_scope_unbound")
    bundle = _host_json(body["bundle_json"])
    if (
        not isinstance(bundle, dict)
        or not isinstance(bundle.get("policies"), dict)
        or set(body["files"]) != {"baseline", "candidate"}
    ):
        raise ValueError("training_host_bundle_files_invalid")
    if (
        identity["source_sha"] != body["source_sha"]
        or bundle.get("source_sha") != body["source_sha"]
        or bundle.get("surface") != HOST_DECOMPOSITION_SURFACE
        or any(
            host_decomposition_policy(body["files"][name])
            != (bundle.get("policies") or {}).get(arm)
            for name, arm in (("baseline", "control"), ("candidate", "candidate"))
        )
    ):
        raise ValueError("training_host_source_bundle_changed")
    original_sources = {item["source_run_id"] for item in identity["trainset"]}
    if (
        not body["failure_run_ids"]
        or len(body["failure_run_ids"]) != len(set(body["failure_run_ids"]))
        or not set(body["failure_run_ids"]).issubset(original_sources)
    ):
        raise ValueError("training_host_original_sources_unbound")
    repository = configuration()["repository"]
    if github("GET", f"/repos/{repository}/commits/main")["sha"] != body["source_sha"]:
        raise ValueError("training_baseline_not_current_main")
    baseline, source_sha256, _ = _host_source(repository, body["source_sha"])
    if host_decomposition_policy(baseline) != bundle["policies"]["control"]:
        raise ValueError("training_baseline_prompt_changed")
    # Submitted result_json is an untrusted proposal attachment. Scores are
    # re-read through the configured immutable check and original SDK receipts.
    try:
        evidence = measure_host_decomposition_candidate(bundle, protocol=protocol)
    except (OSError, ImportError) as exc:
        raise ValueError("training_host_trial_runtime_unavailable") from exc
    if evidence["status"] != "candidate_for_approval":
        raise ValueError("training_candidate_not_improved")
    return {
        "resource_id": body["resource_id"],
        "prompt_path": HOST_DECOMPOSITION_POLICY_PATH,
        "prompt_symbol": HOST_DECOMPOSITION_POLICY_SYMBOL,
        "host_decomposition": {
            "bundle": bundle,
            "offline_evidence": evidence,
            "source_file_sha256": source_sha256,
            "source_policy_sha256": hashlib.sha256(baseline.encode()).hexdigest(),
            "replacement": _canonical_host(bundle["policies"]["candidate"]),
        },
    }


def verify_host_source(source, target_sha):
    """A passed CI bundle cannot substitute a different approved policy/source patch."""
    from modstore_server.capability_trainer import host_decomposition_policy
    from modstore_server.customer_ticket_github import configuration, github

    host = source["host_decomposition"]
    bundle = host["bundle"]
    repository = configuration()["repository"]
    baseline, source_sha256, core = _host_source(repository, bundle["source_sha"])
    candidate, _, actual_core = _host_source(repository, target_sha)
    files = github("GET", f"/repos/{repository}/compare/{bundle['source_sha']}...{target_sha}").get(
        "files"
    )
    if (
        not isinstance(files, list)
        or len(files) != 1
        or files[0].get("filename") != HOST_DECOMPOSITION_POLICY_PATH
        or files[0].get("status") != "modified"
        or source_sha256 != host["source_file_sha256"]
        or hashlib.sha256(baseline.encode()).hexdigest() != host["source_policy_sha256"]
        or host_decomposition_policy(baseline) != bundle["policies"]["control"]
        or host_decomposition_policy(candidate) != bundle["policies"]["candidate"]
        or core != actual_core
    ):
        raise ValueError("training_host_approved_source_changed")
    return {
        "status": "source_policy_verified",
        "source_sha": target_sha,
        "policy_sha256": bundle["policy_sha256"]["candidate"],
        "bundle_sha256": bundle["sha256"],
        "production_acceptance": False,
    }


def host_training_plan(source):
    from modstore_server.customer_service_tools import json_dumps

    host = source["host_decomposition"]
    return "\n\n以下仅为待审批的宿主分解建议替换；核心授权、预算、核验和在途任务身份不得改变。必须沿原源码 PR、核验与交付链路发布。\n" + json_dumps(
        {
            "path": source["prompt_path"],
            "symbol": source["prompt_symbol"],
            "expected_source_file_sha256": host["source_file_sha256"],
            "expected_sha256": host["source_policy_sha256"],
            "replacement": host["replacement"],
            "offline_evidence": host["offline_evidence"],
            "production_acceptance": False,
        }
    )


def verify_customer_training_release(spec, effects, delivery):
    """A customer training trial consumes the approved prompt from its real release."""
    source = effects.get("training_candidate")
    life = spec.get("lifecycle") or {}
    if not source or life.get("measurement_scope") != WORKFLOW_CUSTOMER_MEASUREMENT:
        return
    from fastapi import HTTPException

    from modstore_server import workflow_nl_graph
    from modstore_server.capability_trainer import prompt_from_source
    from modstore_server.customer_ticket_github import configuration, github

    if (
        life.get("surface") != "workflow_nl_prompt"
        or source.get("surface") != "workflow_nl_prompt"
        or source.get("resource_id") != WORKFLOW_NL_RESOURCE
        or source.get("prompt_path") != WORKFLOW_NL_PROMPT_PATH
        or source.get("growthbook") != spec
        or not re.fullmatch(r"[0-9a-f]{40}", str(delivery.get("release_sha", "")))
    ):
        raise ValueError("training_customer_release_unbound")
    try:
        repository = configuration()["repository"]
        content = github(
            "GET",
            f"/repos/{repository}/contents/{quote(WORKFLOW_NL_PROMPT_PATH, safe='/')}"
            f"?ref={delivery['release_sha']}",
        )
        if content.get("encoding") != "base64":
            raise ValueError("training_release_source_unavailable")
        released = prompt_from_source(
            base64.b64decode("".join(content["content"].split()), validate=True).decode("utf-8"),
            surface="workflow_nl_prompt",
        )
    except (HTTPException, KeyError, TypeError, ValueError, SyntaxError) as exc:
        raise ValueError("training_customer_release_prompt_unavailable") from exc
    if released != life["treatment_prompt"]:
        raise ValueError("training_customer_release_prompt_changed")
    if workflow_nl_graph.SYSTEM_PROMPT != life["treatment_prompt"]:
        raise ValueError("training_customer_runtime_prompt_changed")


def surface_identity(lifecycle):
    """Bind approvals and concurrency to a registered consumer, not an arbitrary label."""
    surface = lifecycle.get("surface")
    if surface == "employee_prompt":
        resource = lifecycle.get("employee_id")
        if isinstance(resource, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", resource):
            return surface, resource
    elif (
        surface == "workflow_nl_prompt"
        and lifecycle.get("resource_id") == WORKFLOW_NL_RESOURCE
        and not lifecycle.get("employee_id")
        and lifecycle.get("measurement_scope")
        in {WORKFLOW_NL_MEASUREMENT, WORKFLOW_EXECUTION_MEASUREMENT, WORKFLOW_CUSTOMER_MEASUREMENT}
    ):
        # This shared generator serves many owners. The runtime separately binds
        # each observation to that authenticated owner's actual workflow ID.
        return surface, WORKFLOW_NL_RESOURCE
    elif (
        surface == "rag_context_prompt"
        and lifecycle.get("resource_id") == RAG_RESOURCE
        and not lifecycle.get("employee_id")
        and lifecycle.get("measurement_scope") == RAG_MEASUREMENT
    ):
        return surface, RAG_RESOURCE
    raise ValueError("invalid_feedback_experiment_lifecycle")


def surface_lock_name(lifecycle):
    surface, resource = surface_identity(lifecycle)
    # Preserve the existing employee lock identity across mixed-version workers.
    suffix = resource if surface == "employee_prompt" else f"{surface}:{resource}"
    return "xcagi:experiment:" + suffix
