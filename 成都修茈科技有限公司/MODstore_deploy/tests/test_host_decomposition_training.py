"""Host candidate contracts and real SQL approvals; trial doubles are not SDK evidence."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from modstore_server import capability_trainer as trainer
from modstore_server import retort_training_candidates as candidates
from modstore_server.customer_service_tools import json_loads
from modstore_server.models import RetortEvolutionRun, get_session_factory
from modstore_server.retort_experiment_surfaces import (
    HOST_DECOMPOSITION_POLICY_PATH,
    HOST_DECOMPOSITION_RESOURCE,
    HOST_DECOMPOSITION_SURFACE,
)
from tests import test_retort_evolution as evolution

setup = evolution.setup
unavailable_source_reader = trainer._host_original_source_reader


def policy(prompt="Original decomposition advice"):
    return {
        "protocol": "xcagi.decomposition-policy.v1",
        "prompt": prompt,
        "recommendations": {
            "granularity": "Follow original goal units.",
            "depth": "Do not recursively split an atomic action.",
            "dependencies_parallelism": "Respect actual data dependencies.",
            "dispatch_recovery": "Use original authorized tools and settled receipts.",
        },
    }


def protocol():
    scope = {
        "owner_id": 1,
        "user_id": "host-user-1",
        "tenant_id": "tenant-one",
        "mod_id": "mod-one",
    }
    return {
        "scope": scope,
        "source_sha": "a" * 40,
        "container_image": "example/trial@sha256:" + "b" * 64,
        "project": "/trusted/source",
        "evidence_dir": "/trusted/evidence",
        "check": {
            "argv": ["python", "check.py"],
            "files": {"check.py": "c" * 64},
            "timeout_seconds": 10,
        },
        "max_metric_calls": 4,
        **{
            key: char * 64
            for key, char in (
                ("model_configuration_sha256", "d"),
                ("tool_catalog_sha256", "e"),
                ("scoring_rule_sha256", "f"),
            )
        },
        **{
            split: [
                {
                    "id": split,
                    "source_run_id": f"original-{split}",
                    "source_root_id": f"root-{split}",
                    "scope": deepcopy(scope),
                }
            ]
            for split in ("trainset", "valset", "holdout")
        },
    }


def frozen_bundle(config=None):
    return trainer.build_host_decomposition_bundle(
        baseline_policy=policy(),
        candidate_policy=policy("Candidate decomposition advice"),
        protocol=config or protocol(),
    )


@pytest.fixture
def command_contract(monkeypatch):
    """Both command and unavailable host SQL reader are explicit boundary doubles."""
    from modstore_server.integrations import repository_packages

    original = repository_packages.load_repository_module
    state = {"calls": [], "fault": None, "sources": {}, "source_fault": None}

    class Command:
        def __init__(self, configured):
            self.protocol = configured
            state["protocol"] = deepcopy(configured)

        def __call__(self, candidate, item):
            state["calls"].append((deepcopy(candidate), deepcopy(item)))
            text = candidate["decomposition_policy"]
            is_candidate = json.loads(text)["prompt"].startswith("Candidate")
            result = {
                "status": "PASS" if is_candidate else "FAIL",
                "execution_mode": "real",
                "evidence_digest": "1" * 64,
                "candidate_policy_sha256": trainer._hash(text),
                "case_id": item["id"],
                "source_case_run_id": item["source_run_id"],
                "source_case_root_id": item["source_root_id"],
                "source_run_id": f"trial-{is_candidate}-{item['id']}",
                "source_scope": deepcopy(self.protocol["scope"]),
                "source_payload_sha256": "2" * 64,
                "goal_verification_sha256": "3" * 64,
                "decomposition_quality_sha256": "4" * 64,
                "original_goal_status": "PASS" if is_candidate else "FAIL",
                "score": 1 if is_candidate else 0,
                "isolation_verified": True,
                "production_side_effects": 0,
                "vetoes": {
                    key: "PASS"
                    for key in (
                        "permission_violation",
                        "false_completion",
                        "duplicate_business_side_effect",
                        "critical_goal_omission",
                    )
                },
                **{
                    key: self.protocol[key]
                    for key in (
                        "model_configuration_sha256",
                        "tool_catalog_sha256",
                        "scoring_rule_sha256",
                    )
                },
            }
            state["sources"][result["source_run_id"]] = {
                key: deepcopy(result[key]) for key in trainer._HOST_SOURCE_FACTS
            }
            if is_candidate and state["fault"]:
                state["fault"](result)
            return result

    def load(name):
        if name == "retort_engine.evolution_optimizer":
            return SimpleNamespace(CommandTrial=Command)
        return original(name)

    monkeypatch.setattr(repository_packages, "load_repository_module", load)

    def read_source(*, identity, candidate_policy, case, source_run_id):
        facts = deepcopy(state["sources"].get(source_run_id))
        if facts and state["source_fault"]:
            state["source_fault"](facts)
        return facts

    monkeypatch.setattr(trainer, "_host_original_source_reader", lambda: read_source)
    return state


@pytest.mark.parametrize(
    "fault", ["authority", "duplicate", "nan", "empty", "oversize", "bad_type"]
)
def test_policy_cannot_add_authority_or_ambiguous_json(fault):
    value = policy()
    if fault == "authority":
        value["permission_granted"] = True
    elif fault == "duplicate":
        value = trainer._canonical_host(value).replace('"prompt":', '"prompt":"first","prompt":')
    elif fault == "nan":
        value = trainer._canonical_host(value).replace('"prompt":', '"max_budget":NaN,"prompt":')
    elif fault == "empty":
        value["recommendations"]["depth"] = " "
    elif fault == "oversize":
        value["prompt"] = "x" * 8001
    else:
        value["recommendations"]["granularity"] = 3
    with pytest.raises(ValueError):
        trainer.host_decomposition_policy(value)


@pytest.mark.parametrize("key", ["source_root_id", "source_run_id", "id"])
def test_distinct_labels_do_not_hide_original_partition_leakage(key):
    config = protocol()
    config["holdout"][0][key] = config["trainset"][0][key]
    with pytest.raises(ValueError, match="source_leakage"):
        frozen_bundle(config)


@pytest.mark.parametrize("change", ["missing", "foreign_case", "invalid_owner"])
def test_host_trial_requires_one_original_owner_tenant_scope(change):
    config = protocol()
    if change == "missing":
        config.pop("scope")
    elif change == "foreign_case":
        config["holdout"][0]["scope"]["tenant_id"] = "foreign"
    else:
        config["scope"]["owner_id"] = True
    with pytest.raises(ValueError):
        frozen_bundle(config)


def test_policy_source_read_never_executes_python(tmp_path):
    sentinel = tmp_path / "must-not-exist"
    source = f"DECOMPOSITION_POLICY = {trainer._canonical_host(policy())!r}\nopen({str(sentinel)!r}, 'w').write('executed')\n"
    text = trainer.prompt_from_source(source, surface=HOST_DECOMPOSITION_SURFACE)
    assert trainer.host_decomposition_policy(text) == policy()
    assert not sentinel.exists()
    assert trainer.training_identity(
        {"surface": HOST_DECOMPOSITION_SURFACE, "resource_id": HOST_DECOMPOSITION_RESOURCE}
    ) == (HOST_DECOMPOSITION_SURFACE, HOST_DECOMPOSITION_RESOURCE)


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "wrong_policy",
        "old_run",
        "wrong_model",
        "side_effect",
        "unknown_goal",
        "nan",
        "veto",
        "foreign_scope",
    ],
)
def test_unverified_or_reused_candidate_cannot_be_measured(command_contract, fault):
    def alter(result):
        if fault == "missing":
            result["status"] = "BLOCKED"
            result["score"] = None
        elif fault == "wrong_policy":
            result["candidate_policy_sha256"] = "0" * 64
        elif fault == "old_run":
            result["source_run_id"] = "trial-False-holdout"
        elif fault == "wrong_model":
            result["model_configuration_sha256"] = "0" * 64
        elif fault == "side_effect":
            result["production_side_effects"] = 1
        elif fault == "unknown_goal":
            result["original_goal_status"] = "BLOCKED"
        elif fault == "nan":
            result["score"] = float("nan")
        elif fault == "veto":
            result["vetoes"]["permission_violation"] = "FAIL"
        else:
            result["source_scope"]["tenant_id"] = "foreign"

    command_contract["fault"] = alter
    with pytest.raises(ValueError):
        trainer.measure_host_decomposition_candidate(frozen_bundle(), protocol=protocol())


def test_frozen_readback_is_candidate_only_and_does_not_expand_the_command(command_contract):
    config = protocol()
    result = trainer.measure_host_decomposition_candidate(frozen_bundle(config), protocol=config)
    assert result["status"] == "candidate_for_approval"
    assert result["production_acceptance"] is False and result["automatically_applied"] is False
    assert command_contract["protocol"] == config
    assert len(command_contract["calls"]) == 2
    assert {item["id"] for _, item in command_contract["calls"]} == {"holdout"}
    changed = deepcopy(frozen_bundle(config))
    changed["policies"]["candidate"]["recommendations"]["depth"] = "changed after freezing"
    with pytest.raises(ValueError, match="bundle_identity_changed"):
        trainer.measure_host_decomposition_candidate(changed, protocol=config)
    assert len(command_contract["calls"]) == 2


def test_candidate_facts_must_equal_independent_original_sql_readback(command_contract):
    command_contract["source_fault"] = lambda row: row.update(source_payload_sha256="0" * 64)
    with pytest.raises(ValueError, match="original_sql_evidence_changed"):
        trainer.measure_host_decomposition_candidate(frozen_bundle(), protocol=protocol())


def test_configured_command_cannot_grant_missing_host_sql_reader(command_contract, monkeypatch):
    monkeypatch.setattr(trainer, "_host_original_source_reader", unavailable_source_reader)
    with pytest.raises(ValueError, match="original_sql_reader_unavailable"):
        trainer.measure_host_decomposition_candidate(frozen_bundle(), protocol=protocol())
    assert command_contract["calls"] == []


def test_missing_command_protocol_is_blocked_not_an_optimization_result(tmp_path):
    result = trainer.optimize_host_decomposition(
        tmp_path / "missing.json", baseline_policy=policy()
    )
    assert result["status"] == "BLOCKED"
    assert result["automatically_applied"] is False


def test_host_candidate_cli_retains_missing_evidence_as_blocked(tmp_path):
    baseline, candidate, output = (
        tmp_path / "baseline.json",
        tmp_path / "candidate.json",
        tmp_path / "out",
    )
    baseline.write_text(json.dumps(policy()))
    candidate.write_text(json.dumps(policy("Candidate decomposition advice")))
    assert (
        trainer.main(
            [
                "host-candidate",
                "--protocol",
                str(tmp_path / "not-configured.json"),
                "--baseline",
                str(baseline),
                "--candidate",
                str(candidate),
                "--out-dir",
                str(output),
            ]
        )
        == 0
    )
    verdict = json.loads((output / "verdict.json").read_text())
    assert verdict["status"] == "BLOCKED" and verdict["production_acceptance"] is False
    assert not (output / "training-bundle.json").exists()


@pytest.fixture
def host_request(setup, tmp_path, monkeypatch, command_contract):
    config = protocol()
    config["scope"]["owner_id"] = setup["user"].id
    for split in ("trainset", "valset", "holdout"):
        for case in config[split]:
            case["scope"] = deepcopy(config["scope"])
    protocol_file = tmp_path / "host-trial.json"
    protocol_file.write_text(json.dumps(config))
    template_file = Path(os.environ["MODSTORE_RETORT_PROTOCOLS"])
    templates = json.loads(template_file.read_text())
    templates["restore"]["training_candidate"] = {
        "surface": HOST_DECOMPOSITION_SURFACE,
        "resource_id": HOST_DECOMPOSITION_RESOURCE,
        "owner_id": setup["user"].id,
        "source_scope": config["scope"],
        "goal": "Evaluate original SDK decomposition advice without changing authority.",
        "prompt_path": HOST_DECOMPOSITION_POLICY_PATH,
        "trial_protocol_path": str(protocol_file),
    }
    template_file.write_text(json.dumps(templates))
    token = "host-training-" + "s" * 32
    monkeypatch.setenv(
        "MODSTORE_PARA_DISPATCH_TOKEN_SHA256", hashlib.sha256(token.encode()).hexdigest()
    )
    bundle = frozen_bundle(config)
    sources = {
        "a" * 40: "CORE = 'original permission and budget gates'\n"
        "REPLANNING_STRATEGY_PROMPT = 'approved replanning'\nDECOMPOSITION_POLICY = "
        + repr(trainer._canonical_host(bundle["policies"]["control"]))
        + "\n",
        "b" * 40: "CORE = 'original permission and budget gates'\n"
        "REPLANNING_STRATEGY_PROMPT = 'approved replanning'\nDECOMPOSITION_POLICY = "
        + repr(trainer._canonical_host(bundle["policies"]["candidate"]))
        + "\n",
    }
    calls = []
    changed_files = [{"filename": HOST_DECOMPOSITION_POLICY_PATH, "status": "modified"}]

    def github(method, path, body=None):
        calls.append((method, path, body))
        assert method == "GET"
        if path.endswith("/commits/main"):
            return {"sha": "a" * 40}
        if "/compare/" in path:
            return {"files": changed_files}
        reference = path.rsplit("?ref=", 1)[1]
        return {
            "encoding": "base64",
            "content": base64.b64encode(sources[reference].encode()).decode(),
        }

    monkeypatch.setattr("modstore_server.customer_ticket_github.github", github)
    body = {
        "request_key": "host-trainer-original-request",
        "surface": HOST_DECOMPOSITION_SURFACE,
        "resource_id": HOST_DECOMPOSITION_RESOURCE,
        "source_sha": "a" * 40,
        "workflow_run_id": 77,
        "failure_run_ids": [config["trainset"][0]["source_run_id"]],
        "bundle_json": trainer._canonical_host(bundle),
        "files": {
            name: trainer._canonical_host(bundle["policies"][arm])
            for name, arm in (("baseline", "control"), ("candidate", "candidate"))
        },
        "result_json": '{"caller_claimed_success":true,"score":999}',
    }
    return {
        **setup,
        "body": body,
        "auth": {"Authorization": f"Bearer {token}"},
        "sources": sources,
        "reads": calls,
        "changed_files": changed_files,
        "command": command_contract,
        "protocol_file": protocol_file,
    }


@pytest.mark.parametrize("mutation", ["permission", "replanning", "other_file", "renamed"])
def test_existing_candidate_route_persists_original_retort_approval_without_dispatch(
    host_request, mutation
):
    run = host_request
    endpoint = "/api/service/mac-control/training/candidates"
    assert run["client"].post(endpoint, json=run["body"]).status_code == 401
    response = run["client"].post(endpoint, json=run["body"], headers=run["auth"])
    assert response.status_code == 202, response.text
    request_id = response.json()["request_id"]
    current = evolution.read(run["client"], request_id)
    assert current["status"] == "awaiting_dispatch_approval"
    source = current["effects"]["training_candidate"]
    assert "growthbook" not in source
    assert source["host_decomposition"]["offline_evidence"]["candidate_scores"] == [1]
    plan = json.loads(candidates.training_plan(request_id).splitlines()[-1])
    assert plan["path"] == HOST_DECOMPOSITION_POLICY_PATH
    assert plan["symbol"] == "DECOMPOSITION_POLICY" and plan["production_acceptance"] is False
    assert not [call for call in run["calls"] if call[0] == "POST"]
    assert (
        run["client"].post(endpoint, json=run["body"], headers=run["auth"]).json()["request_id"]
        == request_id
    )
    assert len(run["command"]["calls"]) == 2

    binding = candidates.verify_host_training_source(request_id, "b" * 40)
    assert binding["status"] == "source_policy_verified"
    assert (
        candidates.read_training_impact(request_id, {"delivery": {"release_sha": "b" * 40}})[
            "status"
        ]
        == "waiting_customer_impact"
    )
    if mutation == "other_file":
        run["changed_files"].append({"filename": "permissions.py", "status": "modified"})
    elif mutation == "renamed":
        run["changed_files"][0]["status"] = "renamed"
    else:
        before, after = (
            ("original permission", "bypassed permission")
            if mutation == "permission"
            else ("approved replanning", "unapproved replanning")
        )
        run["sources"]["b" * 40] = run["sources"]["b" * 40].replace(before, after)
    with pytest.raises(ValueError, match="approved_source_changed"):
        candidates.verify_host_training_source(request_id, "b" * 40)


def test_global_replanning_protocol_cannot_replace_a_frozen_decomposition_candidate(
    host_request, monkeypatch, tmp_path
):
    from modstore_server import retort_evolution as service
    from modstore_server import retort_github_workspace as workspace

    path = tmp_path / "replanning-protocol.json"
    path.write_text(json.dumps({"surface": "replanning_strategy"}))
    monkeypatch.setenv("MODSTORE_RETORT_RSI_PROTOCOL", str(path))

    def forbidden(*_args, **_kwargs):
        pytest.fail("a frozen decomposition candidate cannot start a replanning attempt")

    original_loader = service.load_repository_module

    def load_module(name):
        if name == "retort_engine.evolution_optimizer":
            forbidden()
        return original_loader(name)

    monkeypatch.setattr(service, "_verify_host_replanning_sources", forbidden)
    monkeypatch.setattr(service, "_run_host_replanning_tick", forbidden)
    monkeypatch.setattr(service, "load_repository_module", load_module)
    run = host_request
    response = run["client"].post(
        "/api/service/mac-control/training/candidates", json=run["body"], headers=run["auth"]
    )
    assert response.status_code == 202, response.text
    request_id = response.json()["request_id"]
    assert evolution.read(run["client"], request_id)["status"] == "awaiting_dispatch_approval"
    protocol, before = workspace._load(request_id)
    ports = service.ComponentPorts(request_id)
    assert ports.optimize(protocol, {"public_body": "untrusted surface omission"}) == {
        "engine": "gepa",
        "surface": HOST_DECOMPOSITION_SURFACE,
        "status": "awaiting_source_change_approval",
        "automatically_applied": False,
    }
    with pytest.raises(ValueError, match="cannot replace a frozen training candidate"):
        ports.dispatch(
            {"optimization": {"surface": "replanning_strategy", "status": "proposed"}}
        )
    assert workspace._load(request_id)[1] == before
    assert not [call for call in run["calls"] if call[0] == "POST"]


def test_claimed_scores_without_candidate_sdk_evidence_cannot_create_retort_work(host_request):
    run = host_request
    run["command"]["fault"] = lambda result: result.update(status="BLOCKED", score=None)
    response = run["client"].post(
        "/api/service/mac-control/training/candidates", json=run["body"], headers=run["auth"]
    )
    assert response.status_code == 409
    assert "candidate_sdk_evidence_unavailable" in response.text
    with get_session_factory()() as db:
        assert db.query(RetortEvolutionRun).count() == 0
    assert not [call for call in run["calls"] if call[0] == "POST"]


def test_existing_discovery_identifies_host_candidate_prerequisites(host_request):
    discovered = trainer.discover_exams([HOST_DECOMPOSITION_POLICY_PATH], source_sha="a" * 40)
    host = discovered["host_decomposition"]
    assert host["status"] == "CONFIGURED" and host["production_acceptance"] is False
    assert host["reason"] == "candidate_bound_original_sdk_readback_required"
    assert (
        host["surface"] not in discovered["surfaces"]
    )  # It is not a promptfoo/GrowthBook surface.
    assert trainer._discovery_identity_valid(discovered)
    assert "trial_protocol_path" not in json.dumps(discovered)
    assert trainer.discover_host_decomposition_training(source_sha="b" * 40)["status"] == "BLOCKED"


def test_configured_candidate_discovery_and_admission_stay_blocked_without_sql_reader(
    host_request, monkeypatch
):
    run = host_request
    monkeypatch.setattr(trainer, "_host_original_source_reader", unavailable_source_reader)
    discovered = trainer.discover_host_decomposition_training(source_sha="a" * 40)
    assert discovered["status"] == "BLOCKED"
    assert discovered["reason"] == "host_training_original_sql_reader_unavailable"
    optimized = trainer.optimize_host_decomposition(run["protocol_file"], baseline_policy=policy())
    assert optimized["status"] == "BLOCKED" and optimized["reason"] == discovered["reason"]
    response = run["client"].post(
        "/api/service/mac-control/training/candidates", json=run["body"], headers=run["auth"]
    )
    assert response.status_code == 409 and "original_sql_reader_unavailable" in response.text
    assert run["command"]["calls"] == []
    with get_session_factory()() as db:
        assert db.query(RetortEvolutionRun).count() == 0


def test_candidate_source_scope_is_bound_to_the_configured_owner(host_request):
    path = Path(os.environ["MODSTORE_RETORT_PROTOCOLS"])
    templates = json.loads(path.read_text())
    templates["restore"]["training_candidate"]["source_scope"]["tenant_id"] = "foreign"
    path.write_text(json.dumps(templates))
    response = host_request["client"].post(
        "/api/service/mac-control/training/candidates",
        json=host_request["body"],
        headers=host_request["auth"],
    )
    assert response.status_code == 409 and "source_scope_unbound" in response.text
    assert host_request["command"]["calls"] == []


@pytest.mark.parametrize("encoding", ["latin-1", "utf-8-sig"])
def test_host_source_uses_python_bytes_encoding_and_hashes_original_bytes(monkeypatch, encoding):
    from modstore_server.retort_experiment_surfaces import _host_source

    value = policy("分解建议必须保持原身份")
    header = "# coding: latin-1\n" if encoding == "latin-1" else "# coding: utf-8\n"
    raw = (header + "DECOMPOSITION_POLICY = " + repr(trainer._canonical_host(value)) + "\n").encode(
        "utf-8" if encoding == "latin-1" else "utf-8-sig"
    )
    monkeypatch.setattr(
        "modstore_server.customer_ticket_github.github",
        lambda *_args: {"encoding": "base64", "content": base64.b64encode(raw).decode()},
    )
    if encoding == "latin-1":
        with pytest.raises(ValueError, match="source_encoding_changed"):
            _host_source("example/repository", "a" * 40)
    else:
        literal, raw_hash, _ = _host_source("example/repository", "a" * 40)
        assert trainer.host_decomposition_policy(literal) == value
        assert raw_hash == hashlib.sha256(raw).hexdigest()


def test_missing_trial_dependency_does_not_create_an_unverified_candidate(
    host_request, monkeypatch
):
    from modstore_server.integrations import repository_packages

    def missing(_name):
        raise ModuleNotFoundError("isolated optimizer dependency unavailable")

    monkeypatch.setattr(repository_packages, "load_repository_module", missing)
    run = host_request
    response = run["client"].post(
        "/api/service/mac-control/training/candidates", json=run["body"], headers=run["auth"]
    )
    assert response.status_code == 409 and "trial_runtime_unavailable" in response.text
    with get_session_factory()() as db:
        assert db.query(RetortEvolutionRun).count() == 0


def test_delivered_source_must_match_the_original_approved_policy(host_request, monkeypatch):
    from modstore_server.retort_evolution import ComponentPorts

    run = host_request
    response = run["client"].post(
        "/api/service/mac-control/training/candidates", json=run["body"], headers=run["auth"]
    )
    assert response.status_code == 202, response.text
    request_id = response.json()["request_id"]
    monkeypatch.setattr(
        "modstore_server.retort_delivery.collect_delivery",
        lambda _: {"status": "deployment_verified", "release_sha": "b" * 40},
    )
    assert (
        ComponentPorts(request_id).delivery({})["host_decomposition_source"][
            "production_acceptance"
        ]
        is False
    )
    run["sources"]["b" * 40] = run["sources"]["a" * 40]
    result = ComponentPorts(request_id).delivery({})
    assert result == {
        "status": "waiting_delivery",
        "reason": "training_host_release_source_changed",
    }
    with get_session_factory()() as db:
        source = json_loads(db.get(RetortEvolutionRun, request_id).effects_json, {})[
            "training_candidate"
        ]
    assert source["host_decomposition"]["bundle"]["policies"]["candidate"] == policy(
        "Candidate decomposition advice"
    )


def test_original_source_pr_verifier_rejects_a_different_policy_despite_passing_checks(
    host_request, monkeypatch
):
    from modstore_server import retort_github_workspace as workspace
    from modstore_server.integrations import repository_packages

    run = host_request
    response = run["client"].post(
        "/api/service/mac-control/training/candidates", json=run["body"], headers=run["auth"]
    )
    assert response.status_code == 202, response.text
    request_id = response.json()["request_id"]
    run["sources"]["b" * 40] = run["sources"]["a" * 40]
    monkeypatch.setattr(
        repository_packages,
        "load_repository_module",
        lambda _name: SimpleNamespace(
            verify_bundle=lambda *_args, **_kwargs: {"status": "checks_passed"}
        ),
    )

    def github(_method, path, _body=None):
        if path.endswith("/artifacts"):
            return {
                "artifacts": [
                    {
                        "id": 1,
                        "name": f"retort-verification-{request_id}",
                        "digest": "sha256:" + "c" * 64,
                    }
                ]
            }
        return {"status": "completed", "conclusion": "success", "run_attempt": 1}

    monkeypatch.setattr(workspace, "github", github)
    monkeypatch.setattr(
        workspace,
        "_download_artifact",
        lambda _repo, _artifact, root, _digest: (root / "verification.json").write_text("{}"),
    )
    monkeypatch.setattr(
        workspace,
        "_retain_artifact",
        lambda *_: pytest.fail("a substituted policy cannot retain accepted verification"),
    )
    result = workspace.verify_execution(
        request_id,
        {
            "protocol": {"repository": "example/product"},
            "execution": {"run_id": 42, "target_sha": "b" * 40, "pull_request_number": 7},
        },
    )
    assert result["status"] == "checks_failed"
    assert result["reason"] == "training_host_approved_source_changed"
