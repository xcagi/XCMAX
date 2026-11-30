"""Real LangGraph/GEPA and local subprocess evidence tests; no production claims."""

import hashlib
import io
import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from retort_engine.evolution_contract import (
    digest,
    freeze_request,
    inspect_bundle,
    verify_bundle,
)
from retort_engine.evolution_evidence import run_comparison
from retort_engine.evolution_optimizer import (
    REPLANNING_PROMPT_PATH,
    CommandTrial,
    MeasuredTrialAdapter,
    optimize_measured,
    optimize_protocol,
    replanning_seed,
    validate_replanning_protocol,
)
from retort_engine.evolution_workflow import build_evolution_graph


@pytest.fixture
def protocol():
    catalog = json.loads(
        (
            Path(__file__).resolve().parents[3] / "FHD/config/audit_benchmark_ssot.json"
        ).read_text()
    )
    return freeze_request(
        {
            "request_id": str(uuid4()),
            "title": "恢复后不重复派工",
            "goal": "验证持久流程的故障恢复",
            "repository": "example/product",
            "source_sha": "a" * 40,
            "criterion_ids": ["shared-engine-B2"],
            "checks": [
                {
                    "id": "replay",
                    "criterion_ids": ["shared-engine-B2"],
                    "argv": [sys.executable, "check.py"],
                    "files": {"check.py": "b" * 64},
                    "timeout_seconds": 10,
                }
            ],
        },
        catalog,
    )


class Ports:
    def __init__(self, *, outcome="checks_passed"):
        self.effects = []
        self.outcome = outcome
        self.execution_status = "waiting"
        self.delivery_status = "waiting_delivery"

    def plan(self, protocol):
        return {"public_body": protocol["goal"]}

    def optimize(self, protocol, plan):
        return {"status": "awaiting_measured_baseline"}

    def dispatch(self, state):
        self.effects.append("dispatch")
        return {"request_id": state["protocol"]["request_id"]}

    def collect(self, state):
        return {"status": self.execution_status}

    def verify(self, state):
        return {"status": self.outcome, "evidence_digest": "c" * 64}

    def remember(self, state):
        self.effects.append("knowledge")
        return {"recorded": True}

    def delivery(self, state):
        return {"status": self.delivery_status}


def invoke(path, ports, request_id, value):
    # Close and reopen the actual SQLite checkpointer on every process boundary.
    with SqliteSaver.from_conn_string(str(path)) as saver:
        graph = build_evolution_graph(ports, saver)
        config = {"configurable": {"thread_id": request_id}}
        graph.invoke(value, config, durability="sync")
        state = graph.get_state(config)
        return state.values, [i.value for t in state.tasks for i in t.interrupts]


def approved(pending, value=True):
    return Command(
        resume={"digest": pending[0]["digest"], "approved": value, "actor_id": 1}
    )


def test_actual_checkpoint_restart_preserves_approval_and_external_effects(
    tmp_path, protocol
):
    path = tmp_path / "flow.sqlite"
    ports = Ports()
    request_id = protocol["request_id"]
    state, pending = invoke(path, ports, request_id, {"protocol": protocol})
    assert state["status"] == "awaiting_dispatch_approval" and not ports.effects
    state, pending = invoke(path, ports, request_id, approved(pending))
    assert ports.effects == ["dispatch"] and pending[0]["kind"] == "execution"
    for _ in range(3):
        state, pending = invoke(
            path, ports, request_id, Command(resume={"fake_evidence": "success"})
        )
        assert state["status"] == "waiting_execution" and ports.effects == ["dispatch"]
    ports.execution_status = "completed"
    state, pending = invoke(path, ports, request_id, Command(resume=True))
    assert state["status"] == "awaiting_acceptance" and ports.effects == ["dispatch"]
    state, pending = invoke(path, ports, request_id, approved(pending))
    assert state["status"] == "waiting_delivery" and pending[0]["kind"] == "delivery"
    for _ in range(2):
        state, pending = invoke(
            path, ports, request_id, Command(resume={"status": "deployment_verified"})
        )
        assert state["status"] == "waiting_delivery" and ports.effects == ["dispatch"]
    ports.delivery_status = "deployment_verified"
    state, pending = invoke(path, ports, request_id, Command(resume=True))
    assert state["status"] == "completed" and ports.effects == ["dispatch", "knowledge"]
    state, pending = invoke(path, ports, request_id, None)
    assert not pending and ports.effects == ["dispatch", "knowledge"]


def test_host_replanning_release_enters_impact_even_without_customer_flag(
    tmp_path, protocol
):
    path = tmp_path / "host-approval.sqlite"
    ports = Ports()
    ports.execution_status = "completed"
    ports.delivery_status = "deployment_verified"
    ports.optimize = lambda *_: {
        "surface": "replanning_strategy",
        "status": "proposed",
        "automatically_applied": False,
    }
    ports.impact = lambda _: {
        "status": "waiting_customer_impact",
        "reason": "independent_host_replanning_acceptance_required",
    }
    request_id = protocol["request_id"]
    state, pending = invoke(
        path, ports, request_id, {"protocol": protocol, "has_customer_feedback": False}
    )
    state, pending = invoke(path, ports, request_id, approved(pending))
    state, pending = invoke(path, ports, request_id, Command(resume=True))
    state, pending = invoke(path, ports, request_id, approved(pending))
    state, pending = invoke(path, ports, request_id, Command(resume=True))
    assert pending[0]["kind"] == "customer_impact" and "knowledge" not in ports.effects
    state, pending = invoke(
        path, ports, request_id, Command(resume={"status": "customer_impact_verified"})
    )
    assert state["status"] == "waiting_customer_impact"
    assert pending[0]["kind"] == "customer_impact" and "knowledge" not in ports.effects


def test_rejected_customer_impact_waits_for_real_compensation_after_restart(
    tmp_path, protocol
):
    path = tmp_path / "feedback.sqlite"
    ports = Ports()
    ports.execution_status = "completed"
    ports.delivery_status = "deployment_verified"
    ports.impact = lambda _: {
        "status": "customer_impact_rejected",
        "reason": "negative_lift",
    }
    result = {"status": "waiting_recovery"}
    ports.recover = lambda _: dict(result)
    request_id = protocol["request_id"]
    state, pending = invoke(
        path, ports, request_id, {"protocol": protocol, "has_customer_feedback": True}
    )
    state, pending = invoke(path, ports, request_id, approved(pending))
    state, pending = invoke(path, ports, request_id, Command(resume=True))
    state, pending = invoke(path, ports, request_id, approved(pending))
    state, pending = invoke(path, ports, request_id, Command(resume=True))
    state, pending = invoke(path, ports, request_id, Command(resume=True))
    assert state["status"] == "waiting_recovery" and pending[0]["kind"] == "recovery"
    state, pending = invoke(
        path, ports, request_id, Command(resume={"status": "rollback_verified"})
    )
    assert state["status"] == "waiting_recovery" and "knowledge" not in ports.effects
    result["status"] = "rollback_verified"
    state, pending = invoke(path, ports, request_id, Command(resume=True))
    assert state["status"] == "customer_impact_rejected"
    assert state["recovery"]["status"] == "rollback_verified" and not pending
    assert "knowledge" not in ports.effects


@pytest.mark.parametrize(
    "phase", ["dispatch", "acceptance", "verification", "execution"]
)
def test_failed_or_rejected_work_never_becomes_verified_knowledge(
    tmp_path, protocol, phase
):
    path = tmp_path / "flow.sqlite"
    ports = Ports(outcome="failed" if phase == "verification" else "checks_passed")
    request_id = protocol["request_id"]
    state, pending = invoke(path, ports, request_id, {"protocol": protocol})
    state, pending = invoke(
        path, ports, request_id, approved(pending, phase != "dispatch")
    )
    if phase != "dispatch":
        ports.execution_status = "failed" if phase == "execution" else "completed"
        state, pending = invoke(path, ports, request_id, Command(resume=True))
    if phase == "acceptance":
        state, pending = invoke(path, ports, request_id, approved(pending, False))
    assert (
        state["status"] in {"failed", "rejected"} and "knowledge" not in ports.effects
    )
    assert not pending


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["criterion_ids"].append("fake-domain-B1"),
        lambda p: p["checks"].append(p["checks"][0]),
        lambda p: p["checks"][0].update(files={"../check.py": "b" * 64}),
        lambda p: p["checks"][0].update(criterion_ids=["shared-engine-B3"]),
    ],
)
def test_protocol_rejects_unmapped_or_ambiguous_checks(protocol, mutate):
    from retort_engine.evolution_contract import REQUEST_SCHEMA

    request = {k: v for k, v in protocol.items() if k in REQUEST_SCHEMA["properties"]}
    catalog = json.loads(
        (
            Path(__file__).resolve().parents[3] / "FHD/config/audit_benchmark_ssot.json"
        ).read_text()
    )
    mutate(request)
    with pytest.raises(ValueError):
        freeze_request(request, catalog)


def git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, check=True, text=True, capture_output=True
    ).stdout.strip()


@pytest.fixture
def comparison(tmp_path, protocol):
    project = tmp_path / "project"
    project.mkdir()
    git(project, "init", "-q")
    git(project, "config", "user.name", "Component Test")
    git(project, "config", "user.email", "components@example.invalid")
    script = b"import os\nfrom pathlib import Path\nassert 'FAKE_SECRET_TOKEN' not in os.environ\nassert Path('value').read_text() == 'fixed'\n"
    (project / "check.py").write_bytes(script)
    (project / "value").write_text("broken")
    git(project, "add", "check.py", "value")
    git(project, "commit", "-qm", "before")
    source = git(project, "rev-parse", "HEAD")
    (project / "value").write_text("fixed")
    git(project, "commit", "-qam", "after")
    target = git(project, "rev-parse", "HEAD")
    before = tmp_path / "before"
    git(project, "worktree", "add", "--detach", str(before), source)
    protocol.update(source_sha=source)
    protocol["checks"][0]["files"] = {"check.py": hashlib.sha256(script).hexdigest()}
    protocol["protocol_digest"] = digest(
        {k: v for k, v in protocol.items() if k != "protocol_digest"}
    )
    return protocol, before, project, tmp_path / "evidence", target


def test_comparison_uses_real_distinct_commits_and_keeps_domain_unrated(
    comparison, monkeypatch
):
    protocol, before, after, output, target = comparison
    monkeypatch.setenv("FAKE_SECRET_TOKEN", "must-not-reach-tests")
    bundle = run_comparison(
        protocol,
        before=before,
        after=after,
        output=output,
        run_id="42",
        target_sha=target,
        isolation="local_test",
    )
    assert bundle["checks"][0]["before"]["returncode"] != 0
    result = verify_bundle(
        protocol, bundle, output, run_id="42", target_sha=target, isolation="local_test"
    )
    assert (
        result["status"] == "checks_passed"
        and result["score"] is None
        and result["domain_status"] == "UNRATED"
    )
    comparison_report = result["comparison"]
    assert comparison_report["schema"] == "retort.paired-checks/v1"
    assert comparison_report["baseline_sha"] == protocol["source_sha"]
    assert comparison_report["candidate_sha"] == target
    assert comparison_report["baseline_passed"] == 0
    assert comparison_report["candidate_passed"] == comparison_report["total"] == 1
    assert (
        comparison_report["bundle_digest"]
        == result["evidence_digest"]
        == digest(bundle)
    )
    pair = comparison_report["checks"][0]
    assert pair["baseline_returncode"] == bundle["checks"][0]["before"]["returncode"]
    assert pair["candidate_log_sha256"] == bundle["checks"][0]["after"]["log_sha256"]
    with pytest.raises(ValueError, match="isolation"):
        verify_bundle(protocol, bundle, output, run_id="42", target_sha=target)
    (output / "replay-after.log").write_text("forged")
    with pytest.raises(ValueError, match="hash"):
        verify_bundle(
            protocol,
            bundle,
            output,
            run_id="42",
            target_sha=target,
            isolation="local_test",
        )


def test_paired_checks_pass_is_not_an_improvement_score(comparison):
    protocol, before, after, output, target = comparison
    git(before, "checkout", "--detach", target)
    protocol["source_sha"] = target
    protocol["protocol_digest"] = digest(
        {k: v for k, v in protocol.items() if k != "protocol_digest"}
    )
    (after / "notes.txt").write_text("unrelated change")
    git(after, "add", "notes.txt")
    git(after, "commit", "-qm", "unrelated change")
    target = git(after, "rev-parse", "HEAD")
    bundle = run_comparison(
        protocol,
        before=before,
        after=after,
        output=output,
        run_id="42",
        target_sha=target,
        isolation="local_test",
    )
    report = verify_bundle(
        protocol, bundle, output, run_id="42", target_sha=target, isolation="local_test"
    )
    assert report["comparison"]["baseline_passed"] == 1
    assert report["comparison"]["candidate_passed"] == 1
    assert report["domain_status"] == "UNRATED"
    assert report["score"] is None

    (after / "value").write_text("regressed")
    git(after, "commit", "-qam", "regression")
    target = git(after, "rev-parse", "HEAD")
    bundle = run_comparison(
        protocol,
        before=before,
        after=after,
        output=output,
        run_id="43",
        target_sha=target,
        isolation="local_test",
    )
    failed = inspect_bundle(
        protocol, bundle, output, run_id="43", target_sha=target, isolation="local_test"
    )
    assert failed["status"] == "checks_failed"
    assert failed["comparison"]["baseline_passed"] == 1
    assert failed["comparison"]["candidate_passed"] == 0
    assert failed["domain_status"] == "UNRATED"
    with pytest.raises(ValueError, match="independent check failed"):
        verify_bundle(
            protocol,
            bundle,
            output,
            run_id="43",
            target_sha=target,
            isolation="local_test",
        )


def test_independent_checks_cannot_be_rewritten_by_candidate(comparison):
    protocol, before, after, output, _target = comparison
    (after / "check.py").write_text("pass\n")
    git(after, "commit", "-qam", "weaken evaluator")
    with pytest.raises(ValueError, match="test/data changed"):
        run_comparison(
            protocol,
            before=before,
            after=after,
            output=output,
            run_id="42",
            target_sha=git(after, "rev-parse", "HEAD"),
            isolation="local_test",
        )


@pytest.mark.parametrize(
    "holdout_expected, expected_status",
    [("fixed", "proposed"), ("original", "no_verified_improvement")],
)
def test_gepa_runs_real_trials_and_cannot_optimize_on_holdout(
    tmp_path, holdout_expected, expected_status
):
    evaluator = tmp_path / "evaluate.py"
    evaluator.write_text(
        "import json, sys\nx=json.load(sys.stdin)\nprint(json.dumps({'score':float(x['candidate']['plan']==x['task']['expected']), 'feedback':'compare expected result'}))\n"
    )
    trial = CommandTrial(
        {
            "project": str(tmp_path),
            "evidence_dir": str(tmp_path / "trials"),
            "check": {
                "id": "measure",
                "criterion_ids": ["shared-engine-B2"],
                "argv": [sys.executable, "evaluate.py"],
                "timeout_seconds": 10,
                "files": {
                    "evaluate.py": hashlib.sha256(evaluator.read_bytes()).hexdigest()
                },
            },
        },
        local_test=True,
    )
    seen = []

    def propose(candidate, reflective_dataset, components_to_update):
        seen.append(reflective_dataset)
        return {"plan": "fixed"}

    result = optimize_measured(
        seed={"plan": "original"},
        trainset=[{"id": "train", "expected": "fixed"}],
        valset=[{"id": "validation", "expected": "fixed"}],
        holdout=[{"id": "secret_holdout", "expected": holdout_expected}],
        trial=trial,
        max_metric_calls=6,
        proposer=propose,
        run_dir=tmp_path / "gepa-search",
    )
    assert (
        result["status"] == expected_status and result["automatically_applied"] is False
    )
    assert "secret_holdout" not in json.dumps(seen) and list(
        (tmp_path / "trials").glob("*/result.log")
    )


def test_gepa_rejects_leaking_holdout_ids():
    with pytest.raises(ValueError, match="separate"):
        optimize_measured(
            seed={"plan": "a"},
            trainset=[{"id": "same"}],
            valset=[{"id": "validation"}],
            holdout=[{"id": "same", "changed": True}],
            trial=lambda *_: {},
            max_metric_calls=6,
        )


def replanning_protocol_fixture(tmp_path):
    """Local protocol fixtures exercise plumbing, never real-model/business claims."""
    host = tmp_path / REPLANNING_PROMPT_PATH
    host.parent.mkdir(parents=True)
    host.write_text(
        'REPLANNING_STRATEGY_PROMPT = "original"\nPROTECTED_GOAL_RULE = "strict"\n'
    )
    context = {
        key: digest(key)
        for key in (
            "model_configuration_sha256",
            "schema_sha256",
            "tool_catalog_sha256",
            "rule_set_sha256",
        )
    }
    measure = tmp_path / "measure.py"
    measure.write_text(
        "import json, sys\nx=json.load(sys.stdin)\n"
        "print(json.dumps({**"
        + repr(context)
        + ",'score':float(x['candidate']['replanning_strategy']=='fixed'),"
        "'feedback':'compare the retained oracle',"
        "'measurement_scope':'isolated_replanning_replay','business_side_effects':0,"
        "'model_receipt_sha256':'a'*64,'independent_readback_sha256':'b'*64}))\n"
    )
    propose = tmp_path / "propose.py"
    propose.write_text(
        "import json, sys\njson.load(sys.stdin)\n"
        "print(json.dumps({**"
        + repr(context)
        + ",'candidate':{'replanning_strategy':'fixed'},'model_receipt_sha256':'c'*64}))\n"
    )
    scope = digest("fixture-scope")
    datasets = {}
    for clock, name in enumerate(("trainset", "valset", "holdout"), 1):
        source = {"fixture": name}
        datasets[name] = [
            {
                "id": name,
                "event_id": digest(name),
                "root_task_id": name,
                "input_sha256": digest("input-" + name),
                "template_sha256": digest("template-" + name),
                "source": source,
                "source_evidence_sha256": digest(source),
                "scope": scope,
                "observed_at": clock,
            }
        ]
    checks = []
    inventory = {
        "schema": "xcagi.replanning-template-inventory.v1",
        "source_sha": "a" * 40,
        "scope_sha256": scope,
        "cases": [
            {
                key: row[key]
                for key in (
                    "event_id",
                    "root_task_id",
                    "source_evidence_sha256",
                    "template_sha256",
                )
            }
            for rows in datasets.values()
            for row in rows
        ],
    }
    inventory_path = tmp_path / "reviewed_templates.json"
    inventory_path.write_text(json.dumps(inventory))
    inventory_sha = hashlib.sha256(inventory_path.read_bytes()).hexdigest()
    for filename in ("measure.py", "propose.py"):
        checks.append(
            {
                "id": filename[:-3],
                "criterion_ids": ["shared-engine-B2"],
                "argv": [sys.executable, filename],
                "timeout_seconds": 3,
                "files": {
                    inventory_path.name: inventory_sha,
                    filename: hashlib.sha256(
                        (tmp_path / filename).read_bytes()
                    ).hexdigest(),
                    REPLANNING_PROMPT_PATH: hashlib.sha256(
                        host.read_bytes()
                    ).hexdigest(),
                },
            }
        )
    frozen = {
        "source_sha": "a" * 40,
        "scope_sha256": scope,
        **{
            key: digest(key)
            for key in (
                "model_configuration_sha256",
                "schema_sha256",
                "tool_catalog_sha256",
                "rule_set_sha256",
            )
        },
        "parent_prompt_sha256": hashlib.sha256(b"original").hexdigest(),
        "source_file_sha256": hashlib.sha256(host.read_bytes()).hexdigest(),
        "template_inventory_sha256": inventory_sha,
        "dataset_sha256": digest(datasets),
        "checks_sha256": digest(checks),
        "container_image": "fixture/image@sha256:" + "d" * 64,
    }
    return {
        "surface": "replanning_strategy",
        "template_inventory_path": inventory_path.name,
        "project": str(tmp_path),
        "evidence_dir": str(tmp_path / "evidence"),
        "check": checks[0],
        "proposal_check": checks[1],
        "max_metric_calls": 6,
        "container_image": frozen["container_image"],
        "frozen": frozen,
        "frozen_sha256": digest(frozen),
        **datasets,
    }


def test_replanning_uses_real_gepa_and_original_process_checks_but_cannot_publish(
    tmp_path, monkeypatch
):
    from retort_engine import evolution_optimizer as optimizer

    protocol = replanning_protocol_fixture(tmp_path)
    path = tmp_path / "protocol.json"
    path.write_text(json.dumps(protocol))
    seed = replanning_seed(protocol, source_sha="a" * 40)
    command = optimizer.CommandTrial
    monkeypatch.setattr(
        optimizer,
        "CommandTrial",
        lambda value, **kw: command(value, local_test=True, **kw),
    )
    result = optimize_protocol(path, seed=seed, max_seconds=30)
    assert result["status"] == "proposed"
    assert result["candidate"] == {"replanning_strategy": "fixed"}
    assert result["production_acceptance"] == "BLOCKED"
    assert result["source_patch"]["path"] == REPLANNING_PROMPT_PATH
    assert result["automatically_applied"] is False
    assert replanning_seed(protocol, source_sha="a" * 40) == seed
    assert len(list((tmp_path / "evidence").glob("*/result.log"))) >= 4


@pytest.mark.parametrize("mutation", ["template", "scope", "time", "check", "source"])
def test_replanning_optimizer_freezes_groups_source_and_independent_scorer(
    tmp_path, mutation
):
    protocol = replanning_protocol_fixture(tmp_path)
    row = protocol["holdout"][0]
    if mutation == "template":
        row["template_sha256"] = protocol["trainset"][0]["template_sha256"]
    elif mutation == "scope":
        row["scope"] = digest("another-owner")
    elif mutation == "time":
        row["observed_at"] = 1
    elif mutation == "check":
        protocol["check"]["argv"] = [sys.executable, "bypass.py"]
    else:
        row["source"]["fixture"] = "forged"
    protocol["frozen"]["dataset_sha256"] = digest(
        {name: protocol[name] for name in ("trainset", "valset", "holdout")}
    )
    protocol["frozen_sha256"] = digest(protocol["frozen"])
    with pytest.raises(ValueError, match="replanning"):
        validate_replanning_protocol(protocol, {"replanning_strategy": "original"})


def test_optimizer_components_and_trial_inputs_are_immutable():
    seed, item = {"replanning_strategy": "original"}, {"id": "original"}

    def trial(candidate, row):
        candidate["replanning_strategy"] = "in-place forgery"
        row["id"] = "erased"
        return {"execution_mode": "real", "evidence_digest": "a" * 64, "score": 0.0}

    adapter = MeasuredTrialAdapter(trial, components=seed)
    adapter.evaluate([item], seed)
    assert seed == {"replanning_strategy": "original"} and item == {"id": "original"}
    with pytest.raises(ValueError, match="frozen text"):
        adapter.evaluate([item], {**seed, "permission_policy": "allow all"})


def test_replanning_template_inventory_cannot_be_relabelled_after_freeze(tmp_path):
    protocol = replanning_protocol_fixture(tmp_path)
    inventory = tmp_path / protocol["template_inventory_path"]
    original = json.loads(inventory.read_text())
    original["cases"][0]["template_sha256"] = digest("new label")
    inventory.write_text(json.dumps(original))
    with pytest.raises(ValueError, match="independent test/data changed"):
        validate_replanning_protocol(protocol, {"replanning_strategy": "original"})


def test_replanning_reflection_cannot_escape_frozen_command_budget(tmp_path):
    protocol = replanning_protocol_fixture(tmp_path)
    path = tmp_path / "protocol.json"
    path.write_text(json.dumps(protocol))
    with pytest.raises(ValueError, match="frozen isolated command"):
        optimize_protocol(
            path,
            seed={"replanning_strategy": "original"},
            reflection_lm=lambda _: None,
            max_seconds=1,
        )


def test_original_command_trial_kills_work_within_shared_deadline(tmp_path):
    script = tmp_path / "wait.py"
    script.write_text("import time\ntime.sleep(10)\n")
    protocol = {
        "project": str(tmp_path),
        "evidence_dir": str(tmp_path / "evidence"),
        "check": {
            "id": "bounded",
            "criterion_ids": ["shared-engine-B2"],
            "argv": [sys.executable, script.name],
            "timeout_seconds": 10,
            "files": {script.name: hashlib.sha256(script.read_bytes()).hexdigest()},
        },
    }
    started = time.monotonic()
    trial = CommandTrial(protocol, local_test=True, deadline=started + 0.15)
    with pytest.raises((TimeoutError, ValueError)):
        trial({"plan": "candidate"}, {"id": "fixture"})
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("reap_timeout", [False, True])
def test_original_container_cleanup_cannot_add_thirty_seconds(
    tmp_path, monkeypatch, reap_timeout
):
    from contextlib import nullcontext

    from retort_engine import evolution_evidence as evidence

    observed = {}

    class FinishedProcess:
        pid, returncode = 1, 0

        def communicate(self, *, input, timeout):
            observed["process"] = timeout

        def wait(self, *, timeout):
            observed["reap"] = timeout
            if reap_timeout:
                raise subprocess.TimeoutExpired("docker run", timeout)

    def cleanup(argv, **kwargs):
        assert argv[:3] == ["docker", "rm", "-f"]
        observed["cleanup"] = kwargs["timeout"]

    monkeypatch.setattr(
        evidence.subprocess, "Popen", lambda *a, **kw: FinishedProcess()
    )
    monkeypatch.setattr(evidence.subprocess, "run", cleanup)
    monkeypatch.setattr(evidence.os, "killpg", lambda *a: None)
    deadline = time.monotonic() + 0.2
    with pytest.raises(subprocess.TimeoutExpired) if reap_timeout else nullcontext():
        code, timeout = evidence.execute_check(
            {"argv": ["python", "check.py"], "timeout_seconds": 30},
            tmp_path,
            tmp_path / "log",
            "fixture/image@sha256:" + "d" * 64,
            deadline=deadline,
        )
        assert code == 0 and timeout is False
    assert 0 < observed["process"] <= observed["reap"] <= 0.2
    assert 0 < observed["cleanup"] <= 0.2


def test_command_hashing_exhaustion_never_starts_worker(tmp_path, monkeypatch):
    from retort_engine import evolution_evidence as evidence

    protocol = replanning_protocol_fixture(tmp_path)
    monkeypatch.setattr(
        evidence.subprocess,
        "Popen",
        lambda *a, **kw: pytest.fail("expired worker started"),
    )
    trial = CommandTrial(protocol, local_test=True, deadline=time.monotonic() - 0.01)
    with pytest.raises(TimeoutError, match="deadline"):
        trial({"replanning_strategy": "original"}, protocol["holdout"][0])


def test_independent_worker_binds_management_protocol_and_exact_commits(
    protocol, tmp_path
):
    prepare = runpy.run_path(
        str(
            Path(__file__).resolve().parents[3]
            / "FHD/scripts/autonomy/prepare_retort_verification.py"
        )
    )["prepare"]
    protocol["container_image"] = "example/test@sha256:" + "c" * 64
    protocol["protocol_digest"] = digest(
        {k: v for k, v in protocol.items() if k != "protocol_digest"}
    )
    env = {
        "PARA_GITHUB_REQUEST_ID": protocol["request_id"],
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "42",
        "GITHUB_REPOSITORY": protocol["repository"],
        "GITHUB_SHA": protocol["source_sha"],
        "MODSTORE_PARA_DISPATCH_TOKEN": "test-only",
        "GITHUB_OUTPUT": str(tmp_path / "outputs"),
        "RUNNER_TEMP": str(tmp_path),
    }
    state = {
        "request_id": protocol["request_id"],
        "run_id": 42,
        "repository": protocol["repository"],
        "finished": True,
        "conclusion": "success",
        "benchmark_protocol": protocol,
        "target_sha": "d" * 40,
    }

    def opener(request, timeout):
        assert request.headers["Authorization"] == "Bearer test-only" and timeout == 30
        return io.BytesIO(json.dumps(state).encode())

    prepare(env, opener)
    assert json.loads((tmp_path / "retort-protocol.json").read_text()) == protocol
    assert "target_sha=" + "d" * 40 in (tmp_path / "outputs").read_text()
    for key, invalid in (
        ("run_id", 43),
        ("repository", "other/repo"),
        ("finished", False),
        ("target_sha", protocol["source_sha"]),
        ("benchmark_protocol", {**protocol, "goal": "changed"}),
    ):
        original, state[key] = state[key], invalid
        with pytest.raises(ValueError):
            prepare(env, opener)
        state[key] = original
    with pytest.raises(ValueError):
        prepare({**env, "GITHUB_SHA": "e" * 40}, opener)


@pytest.mark.skipif(
    not os.environ.get("RETORT_TEST_CONTAINER_IMAGE"),
    reason="explicit isolated Docker test image required",
)
def test_real_docker_comparison_cannot_write_project_or_read_host_credentials(
    comparison, monkeypatch
):
    protocol, _before, project, output, _target = comparison
    script = b'test -z "$FAKE_SECRET_TOKEN" || exit 9\nif touch /workspace/forbidden 2>/dev/null; then exit 8; fi\ntest "$(cat value)" = fixed\n'
    (project / "check.sh").write_bytes(script)
    (project / "value").write_text("broken")
    git(project, "add", "check.sh", "value")
    git(project, "commit", "-qm", "container baseline")
    source = git(project, "rev-parse", "HEAD")
    (project / "value").write_text("fixed")
    git(project, "commit", "-qam", "container candidate")
    target = git(project, "rev-parse", "HEAD")
    before = project.parent / "container-before"
    git(project, "worktree", "add", "--detach", str(before), source)
    protocol.update(
        source_sha=source, container_image=os.environ["RETORT_TEST_CONTAINER_IMAGE"]
    )
    protocol["checks"][0].update(
        argv=["sh", "check.sh"],
        files={"check.sh": hashlib.sha256(script).hexdigest()},
        timeout_seconds=30,
    )
    protocol["protocol_digest"] = digest(
        {k: v for k, v in protocol.items() if k != "protocol_digest"}
    )
    monkeypatch.setenv("FAKE_SECRET_TOKEN", "test-only-secret")
    bundle = run_comparison(
        protocol,
        before=before,
        after=project,
        output=output,
        run_id="42",
        target_sha=target,
    )
    assert bundle["checks"][0]["before"]["returncode"] == 1
    assert (
        verify_bundle(protocol, bundle, output, run_id="42", target_sha=target)[
            "status"
        ]
        == "checks_passed"
    )
    assert not (project / "forbidden").exists()


@pytest.mark.skipif(
    not os.environ.get("RETORT_TEST_POSTGRES_DSN"),
    reason="isolated PostgreSQL required",
)
def test_official_postgres_checkpointer_restores_human_interrupt(protocol):
    from langgraph.checkpoint.postgres import PostgresSaver

    dsn = os.environ["RETORT_TEST_POSTGRES_DSN"]
    config = {"configurable": {"thread_id": protocol["request_id"]}}
    ports = Ports()
    with PostgresSaver.from_conn_string(dsn) as saver:
        saver.setup()
        graph = build_evolution_graph(ports, saver)
        graph.invoke({"protocol": protocol}, config, durability="sync")
        pending = [i.value for t in graph.get_state(config).tasks for i in t.interrupts]
    with PostgresSaver.from_conn_string(dsn) as saver:
        graph = build_evolution_graph(ports, saver)
        graph.invoke(approved(pending), config, durability="sync")
        assert graph.get_state(config).values["status"] == "waiting_execution"
    assert ports.effects == ["dispatch"]
