"""Negative controls for WG10 evidence, not simulated Agent acceptance."""

import json
from pathlib import Path
from xml.etree import ElementTree

import pytest

from scripts.dev import run_agent_fault_regression as runner
from tests.test_scripts.test_task_benchmark_evidence import holdout as holdout


@pytest.fixture
def matrix(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "CASES", {"J01": ("tests/test_fault.py",)})
    junit = tmp_path / "faults.xml"
    collection = tmp_path / "collected.json"
    collection.write_text(
        json.dumps(
            {
                "nodes": [
                    "tests/test_fault.py::test_resume[timeout]",
                    "tests/test_fault.py::test_resume[disconnect]",
                ],
                "deselected": 0,
            }
        )
    )
    root = ElementTree.Element("testsuite")
    for name in ("test_resume[timeout]", "test_resume[disconnect]"):
        ElementTree.SubElement(root, "testcase", classname="tests.test_fault", name=name)
    ElementTree.ElementTree(root).write(junit)
    return junit, collection


def test_complete_fault_matrix_is_only_engineering_evidence(matrix):
    groups = runner.summarize_faults(*matrix)
    assert groups["J01"] == {"status": "PASS", "tests": 2, "failed": 0, "skipped": 0, "missing": []}
    assert "J10" not in groups


@pytest.mark.parametrize(
    "tag,status", [("skipped", "BLOCKED"), ("failure", "FAIL"), ("error", "FAIL")]
)
def test_failed_skipped_or_xfailed_case_never_passes(matrix, tag, status):
    junit, collection = matrix
    tree = ElementTree.parse(junit)
    ElementTree.SubElement(tree.getroot()[0], tag, type="pytest.xfail")
    tree.write(junit)
    assert runner.summarize_faults(junit, collection)["J01"]["status"] == status


@pytest.mark.parametrize(
    "change", ["missing_parameter", "duplicate_result", "deselected", "empty_collection"]
)
def test_incomplete_matrix_cannot_pass_because_one_case_from_a_file_passed(matrix, change):
    junit, collection = matrix
    tree = ElementTree.parse(junit)
    if change == "missing_parameter":
        tree.getroot().remove(tree.getroot()[0])
    elif change == "duplicate_result":
        tree.getroot().append(tree.getroot()[0])
    else:
        collected = json.loads(collection.read_text())
        if change == "deselected":
            collected["deselected"] = 1
        else:
            collected["nodes"] = []
        collection.write_text(json.dumps(collected))
    tree.write(junit)
    with pytest.raises(ValueError, match="matrix"):
        runner.summarize_faults(junit, collection)


def test_deleted_required_historical_scenario_blocks_its_group(matrix, monkeypatch):
    monkeypatch.setattr(runner, "CASES", {"J09": ("tests/test_fault.py::test_parent_wait",)})
    group = runner.summarize_faults(*matrix)["J09"]
    assert group["status"] == "BLOCKED" and group["missing"]


@pytest.mark.parametrize(
    "change", [{"source_sha": "b" * 40}, {"responses": 0}, {"mode": "observe"}, {"success": False}]
)
def test_j10_reuses_original_verifier_and_rejects_nonacceptance(holdout, change):
    directory, write = holdout
    write(**{"mode": "gate", **change})
    with pytest.raises(ValueError):
        runner.verify_real_model(directory, "a" * 40)


def test_j10_cannot_replace_the_13_tasks_with_one_passing_task(holdout):
    directory, write = holdout
    write(mode="gate")
    with pytest.raises(ValueError, match="13x3"):
        runner.verify_real_model(directory, "a" * 40)


def test_j10_cannot_certify_a_new_head_after_faults_completed(tmp_path, monkeypatch):
    from scripts.dev import verify_task_benchmark_evidence

    # A verifier can correctly validate B after another worker moves HEAD.
    # Its evidence must still be rejected for the fault run captured at A.
    monkeypatch.setattr(
        verify_task_benchmark_evidence,
        "write_task_evidence",
        lambda *a, **k: {
            "status": "VERIFIED",
            "gate_passed": True,
            "execution_mode": "model_workflow",
            "source_sha": "b" * 40,
            "evidence": {"total_tasks": 13, "trials": 3},
        },
    )
    with pytest.raises(ValueError, match="same-source"):
        runner.verify_real_model(tmp_path, "a" * 40)


def test_selectors_do_not_repeat_file_and_specific_node():
    selected = runner.selectors({**runner.CASES, **runner.CONTRACT_CASES})
    assert len(selected) == len(set(selected))
    assert all("::" not in item or item.split("::")[0] not in selected for item in selected)


@pytest.fixture
def reported_run(matrix, tmp_path, monkeypatch):
    from scripts.dev import benchmark_evidence

    monkeypatch.setattr(runner, "CONTRACT_CASES", {"C01": ("tests/test_fault.py",)})
    monkeypatch.setattr(runner.importlib.metadata, "version", lambda name: "test-version")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k omitted --lf")
    state = {"exit_code": 0, "identity_calls": 0, "change_at": None, "model_calls": 0}

    def identity(*args, **kwargs):
        state["identity_calls"] += 1
        changed = state["identity_calls"] == state["change_at"]
        return {
            "source_sha": ("b" if changed else "a") * 40,
            "dataset_sha256": "d" * 64,
            "tracked_source_dirty": False,
            "execution_mode": kwargs["execution_mode"],
        }

    def execute(command, environment):
        assert environment["PYTEST_ADDOPTS"] == ""
        assert "xfail_strict=true" in command
        assert command.count("tests/test_fault.py") == 1
        state["native_tools_required"] = environment["REQUIRE_RESILIENCE_TOOLS"]
        destination = next(
            item.split("=", 1)[1] for item in command if item.startswith("--junitxml=")
        )
        Path(destination).write_bytes(matrix[0].read_bytes())
        Path(environment["XCAGI_FAULT_COLLECTION_PATH"]).write_bytes(matrix[1].read_bytes())
        return state["exit_code"]

    def real_model(*args):
        state["model_calls"] += 1
        return {"status": "PASS"}

    monkeypatch.setattr(benchmark_evidence, "evidence_identity", identity)
    monkeypatch.setattr(runner, "run_pytest", execute)
    monkeypatch.setattr(runner, "verify_real_model", real_model)

    def run(*mode):
        output = tmp_path / "report"
        code = runner.main([*mode, "--output", str(output)])
        return code, json.loads((output / "wg10.json").read_text())

    return run, state


@pytest.mark.parametrize("mode", ["--contracts-only", "--faults-only", None])
def test_report_never_promotes_selected_contracts_to_full_acceptance(reported_run, mode):
    run, state = reported_run
    code, report = run(*([mode] if mode else []))
    assert code == 0
    assert report["contracts_passed"] is True
    assert report["faults_passed"] is (mode != "--contracts-only")
    assert report["wg10_accepted"] is (mode is None)
    assert state["model_calls"] == (1 if mode is None else 0)
    if mode == "--contracts-only":
        assert set(report["matrix_sources"]) == {"C01"}
        assert set(report["groups"]) == {"C01", "J10"}
        assert report["groups"]["J10"]["status"] == "BLOCKED"
        assert report["status"] == "BLOCKED"
        assert state["native_tools_required"] == "0"
    else:
        assert set(report["matrix_sources"]) == {"J01", "C01"}


@pytest.mark.parametrize("tag", ["skipped", "failure", "error"])
def test_contract_entrypoint_rejects_failed_skipped_and_xfailed_receipts(matrix, reported_run, tag):
    tree = ElementTree.parse(matrix[0])
    ElementTree.SubElement(tree.getroot()[0], tag, type="pytest.xfail")
    tree.write(matrix[0])
    code, report = reported_run[0]("--contracts-only")
    assert code == 1
    assert report["contracts_passed"] is report["faults_passed"] is report["wg10_accepted"] is False


def test_contract_entrypoint_rejects_missing_parameter_receipt(matrix, reported_run):
    tree = ElementTree.parse(matrix[0])
    tree.getroot().remove(tree.getroot()[0])
    tree.write(matrix[0])
    code, report = reported_run[0]("--contracts-only")
    assert code == 1
    assert report["groups"]["C01"]["status"] == "BLOCKED"
    assert report["contracts_passed"] is False


@pytest.mark.parametrize("change_at", [2, 3])
def test_contract_evidence_cannot_certify_source_changed_during_or_after_execution(
    reported_run, change_at
):
    run, state = reported_run
    state["change_at"] = change_at
    code, report = run("--contracts-only")
    assert code == 1
    assert report["tracked_source_dirty"] is True
    assert report["contracts_passed"] is False


def test_passing_junit_does_not_override_failed_pytest_exit(reported_run):
    run, state = reported_run
    state["exit_code"] = 2
    code, report = run("--contracts-only")
    assert code == 1
    assert report["contracts_passed"] is False
    assert report["pytest_exit_code"] == 2


def test_subset_and_full_fault_selection_are_mutually_exclusive():
    with pytest.raises(SystemExit) as error:
        runner.main(["--contracts-only", "--faults-only"])
    assert error.value.code == 2
