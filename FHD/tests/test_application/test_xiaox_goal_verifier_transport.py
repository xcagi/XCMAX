"""Bounded review transport, strict response schema and original request budgets."""

from __future__ import annotations

import copy
import json
import time

import httpx
import pytest

from app.application.agent_runtime.goal_verifier import verify_runtime_goal
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_report_coverage,
)
from app.domain.task_lifecycle.goal_review_models import goal_review_spans
from app.infrastructure.xiaox.binding import XiaoxBinding
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import goal as goal
from tests.fixtures.xiaox_goal_review import receipt as receipt
from tests.fixtures.xiaox_goal_review import response as response
from tests.fixtures.xiaox_goal_review import review as review
from tests.fixtures.xiaox_goal_review import verifier as verifier


def test_known_format_repaired_once_within_original_budget(verifier):
    complete = review(goal(), goal("再查询second", goal_id="second"))
    verifier.replies = [
        response({}, text="{"),
        response(complete),
    ]
    verifier.run.metadata["xiaox_runtime"]["deadline_at"] = time.time() + 3
    report = verifier.verify()
    assert report["accepted"] and len(verifier.requests) == 2
    assert all(0 < request.extensions["timeout"]["read"] <= 3 for request in verifier.requests)
    first_body, second_body = (json.loads(request.content) for request in verifier.requests)
    assert first_body["max_output_tokens"] < second_body["max_output_tokens"] <= 8000
    assert "紧凑JSON" in second_body["input"][-1]["content"]
    assert verifier.run.metadata["xiaox_runtime"]["goal_format_retry_used"] is True


@pytest.mark.parametrize(
    "kind",
    [
        "refusal",
        "tool_call",
        "incomplete",
        "content_filter",
        "message_incomplete",
        "message_in_progress",
    ],
)
def test_refusal_tool_call_and_truncation_cannot_be_retried_into_acceptance(verifier, kind):
    complete = review(goal(), goal("再查询second", goal_id="second"))
    first = response(complete)
    if kind == "refusal":
        first["output"][0]["content"] = [{"type": "refusal", "refusal": "deny"}]
    elif kind == "tool_call":
        first["output"] = [
            {
                "type": "function_call",
                "id": "call",
                "call_id": "call",
                "name": "forbidden",
                "arguments": "{}",
            }
        ]
    elif kind.startswith("message_"):
        first["output"][0]["status"] = kind.removeprefix("message_")
    else:
        first.update(
            status="incomplete",
            incomplete_details={
                "reason": "content_filter" if kind == "content_filter" else "max_output_tokens"
            },
        )
    verifier.replies = [first, response(complete)]
    report = verifier.verify()
    assert report["status"] == "unavailable" and report["accepted"] is False
    assert len(verifier.requests) == 1 and len(verifier.replies) == 1
    assert not verifier.run.metadata["xiaox_runtime"].get("goal_format_retry_used")


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("wrapper", ["{}", "```json\n{}\n```"])
def test_duplicate_json_keys_cannot_overwrite_a_negative_review(verifier, nested, wrapper):
    raw = json.dumps(review(goal(), goal("再查询second", goal_id="second")))
    raw = raw.replace(
        '"status": "satisfied"' if nested else '"violations": []',
        '"status": "unmet", "status": "satisfied"'
        if nested
        else '"violations": ["must reject"], "violations": []',
        1,
    )
    verifier.replies = [response({}, text=wrapper.format(raw)) for _ in range(2)]
    report = verifier.verify()
    assert report["accepted"] is False and report["status"] == "unavailable"
    assert len(verifier.requests) == 2
    assert {item["state"] for item in report["attempts"]} == {"invalid_format"}


@pytest.mark.parametrize(
    "wrapper",
    ["```json\n{}", "说明\n```json\n{}\n```", "```json\n{}\n```\n说明", "```jsonc\n{}\n```"],
)
def test_incomplete_or_annotated_code_fences_remain_invalid(verifier, wrapper):
    raw = json.dumps(review(goal(), goal("再查询second", goal_id="second")))
    verifier.replies = [response({}, text=wrapper.format(raw)) for _ in range(2)]
    report = verifier.verify()
    assert not report["accepted"] and report["status"] == "unavailable"
    assert len(verifier.requests) == 2
    assert {item["state"] for item in report["attempts"]} == {"invalid_format"}


def test_fenced_review_still_requires_original_host_receipts(verifier):
    verifier.rows = verifier.rows[:1]
    raw = json.dumps(review(goal(), goal("再查询second", goal_id="second")))
    verifier.replies = [response({}, text=f"```json\n{raw}\n```")]
    report = verifier.verify()
    assert not report["accepted"] and report["status"] == "unavailable"
    assert report["error_code"] == "goal_verification_invalid_gap"
    assert verifier.classify(report)[0] == "blocked"


def test_format_retry_requires_an_original_task_reservation(verifier):
    verifier.replies = [response({}, text="{"), response(review(goal()))]
    report = verify_runtime_goal(
        XiaoxBinding(verifier.run), verifier.config, rows=verifier.rows, output=verifier.output
    )
    assert not report["accepted"] and len(verifier.requests) == 1
    assert len(verifier.replies) == 1


def test_invalid_format_stops_after_two_calls_without_declaring_success(verifier):
    verifier.replies = [response({}, text="{"), response({}, text="{")]
    report = verifier.verify()
    assert report["status"] == "unavailable" and len(verifier.requests) == 2
    assert verifier.classify(report)[0] == "blocked"


def test_transport_unknown_does_not_trigger_automatic_model_retry(verifier):
    verifier.replies = [httpx.ReadTimeout("fixture timeout")]
    report = verifier.verify()
    assert report["status"] == "unavailable" and len(verifier.requests) == 1
    assert report["error_code"] == "goal_verification_transport_error"
    assert report["attempts"][0]["state"] == "request_timeout"


@pytest.mark.parametrize(("capacity", "expected"), [(6000, 6000), (16000, 8192)])
def test_mimo_review_reserves_reasoning_output_within_qualified_capacity(
    verifier, capacity, expected
):
    verifier.config.model = "mimo-v2.6-pro"
    verifier.config.auto_compact_token_limit = verifier.config.context_window - capacity
    verifier.run.metadata["xiaox_runtime"]["runtime_config"] = {"upstream_vendor": "xiaomi"}
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    assert verifier.verify()["accepted"]
    assert [json.loads(req.content)["max_output_tokens"] for req in verifier.requests] == [expected]


def test_long_request_reserves_more_than_8192_on_qualified_route_first_attempt(verifier):
    verifier.config.context_window = 64000
    verifier.config.auto_compact_token_limit = 32000
    _large_source_review(verifier, count=256, detail="，保留原始业务条件并逐项核对对应记录身份" * 2)
    first = json.loads(verifier.replies[0]["output"][0]["content"][0]["text"])
    first["goals"][0].update(status="unmet", evidence_ids=[])
    verifier.replies[0] = response(first)
    report = verifier.verify()
    assert not report["accepted"]
    assert len(verifier.requests) == 4
    assert report["review"]["goals"][0]["status"] == "unmet"
    assert 8192 < json.loads(verifier.requests[0].content)["max_output_tokens"] <= 32000


def test_exhausted_route_capacity_preserves_task_instead_of_truncating_goals(verifier):
    verifier.config.auto_compact_token_limit = 31000
    verifier.replies = [response({}, status="incomplete"), response({}, status="incomplete")]
    report = verifier.verify()
    assert report["error_code"] == "goal_verification_budget_exhausted"
    assert not report["accepted"] and verifier.classify(report)[0] == "blocked"
    assert [json.loads(req.content)["max_output_tokens"] for req in verifier.requests] == [1000]
    assert len(verifier.replies) == 1


def test_more_than_64_goals_cannot_be_silently_reduced_to_success(verifier):
    verifier.replies = [
        response(
            review(
                *(goal(goal_id=str(index), status="unmet", evidence_ids=[]) for index in range(65))
            )
        )
    ]
    report = verifier.verify()
    assert report["error_code"] == "goal_verification_goal_limit_exceeded"
    assert not report["accepted"] and len(verifier.requests) == 1
    assert verifier.classify(report)[0] == "blocked"


def test_second_attempt_transport_failure_is_not_mislabeled_as_prior_format_error(verifier):
    verifier.replies = [response({}, text="{"), httpx.ReadTimeout("fixture timeout")]
    report = verifier.verify()
    assert report["error_code"] == "goal_verification_transport_error"
    assert len(verifier.requests) == 2 and not report["accepted"]


def test_expired_original_deadline_does_not_start_new_verifier_budget(verifier):
    verifier.run.metadata["xiaox_runtime"]["deadline_at"] = time.time() - 1
    report = verifier.verify()
    assert report["error_code"] == "goal_verification_budget_exhausted"
    assert not verifier.requests


def _large_source_review(
    verifier, count=1000, *, kind="reply", separator="\n", detail="", numbered=False
):
    verb = {"read": "查询", "write": "执行", "reply": "解释"}[kind]
    business = kind != "reply"
    items = [f"{verb}第{index}项{detail}" for index in range(count)]
    if numbered:
        items = [f"{index}. {item}" for index, item in enumerate(items, 1)]
    verifier.run.message = separator.join(items)
    verifier.run.metadata["runtime_goal_contract"] = build_goal_contract(verifier.run)
    verifier.rows = [receipt(str(index)) for index in range(count)] if business else []
    verifier.output = "\n".join(f"第{index}项结果" for index in range(count))
    spans = goal_review_spans(verifier.run.metadata["runtime_goal_contract"])
    inventory = verifier.freeze(
        *(
            {"source": span["text"].strip(), "source_id": span["source_id"], "kind": kind}
            for span in spans
        )
    )
    assert len(inventory["goals"]) == count
    assessments = [
        {
            **goal(
                span["text"].strip(),
                goal_id=inventory["goals"][index]["goal_id"],
                source_id=span["source_id"],
                kind=kind,
                evidence_ids=["child-" + str(index)] if business else ["response"],
            ),
            "source_span_ids": [span["span_id"]],
        }
        for index, span in enumerate(spans)
    ]
    verifier.replies = [
        response(review(*assessments[start : start + 64])) for start in range(0, count, 64)
    ]
    return spans


@pytest.mark.parametrize("separator", ["\n", "；"])
def test_thousand_goals_are_reviewed_in_bounded_batches_with_host_source_coverage(
    verifier, separator
):
    spans = _large_source_review(verifier, separator=separator)
    report = verifier.verify()
    assert report["accepted"] and len(report["review"]["goals"]) == 1000, report["feedback"]
    assert len(verifier.requests) == 16
    bodies = [json.loads(request.content) for request in verifier.requests]
    payloads = [json.loads(body["input"][1]["content"]) for body in bodies]
    assert all(body["tools"] == [] for body in bodies)
    assert all(
        payload["output_schema"]["properties"]["goals"]["maxItems"] == 64 for payload in payloads
    )
    assert [span for payload in payloads for span in payload["source_batch"]] == spans
    assert all(payload["original_request"]["text"] == verifier.run.message for payload in payloads)
    coverage = goal_report_coverage(
        verifier.run.metadata["runtime_goal_contract"], [], verifier.output, [], report
    )
    assert coverage["completed"] and coverage["required"] == 1000
    assert coverage["source_required"] == 1000 and coverage["source_coverage_proven"]
    assert len({goal["goal_id"] for goal in report["review"]["goals"]}) == 1000


@pytest.mark.parametrize("change", ["unchanged", "version", "pending", "removed", "late_version"])
def test_batched_goal_review_retains_exact_hierarchy_through_final_merge(verifier, change):
    from app.application.agent_runtime.verification_budget import JOB_KEY
    from app.domain.task_lifecycle.hierarchy import revise_hierarchy

    _large_source_review(verifier, 65)
    node = {
        "node_id": "support",
        "goal": "核对说明引用的原始数据",
        "kind": "atomic",
        "covers": ["original"],
        "capability": {"tool_id": "products", "action": "query", "schema_digest": "a" * 64},
    }
    revision = {"expected_version": 0, "reason": "核对分批报告的原层级身份", "nodes": [node]}
    plan = revise_hierarchy(None, revision, original_goal=verifier.run.message, calls={})
    verifier.run.metadata["runtime_hierarchy"] = plan
    verifier.rows = [{**receipt("support"), "goal_node_id": "support", "hierarchy_plan_version": 1}]
    calls = {row["call_id"]: row for row in verifier.rows}
    saved = []

    def update_tree(*, pending=False):
        if not pending:
            # Inject persisted version drift: the public revision API correctly
            # rejects an unchanged tree before this checkpoint guard is reached.
            changed = copy.deepcopy(plan)
            changed["version"] += 1
            verifier.run.metadata["runtime_hierarchy"] = changed
            return
        verifier.run.metadata["runtime_hierarchy"] = revise_hierarchy(
            plan,
            {
                **revision,
                "expected_version": 1,
                "nodes": [
                    node,
                    {
                        "node_id": "remaining",
                        "goal": "补充原交付",
                        "kind": "composite",
                        "covers": ["original"],
                    },
                ],
            },
            original_goal=verifier.run.message,
            calls=calls,
        )

    def progress(value):
        if value["state"] == "batch_completed":
            saved.append(copy.deepcopy(value["batch_checkpoint"]))
            if change == "late_version" and value["batch_id"] == "batch-1":
                update_tree()

    report = verify_runtime_goal(
        XiaoxBinding(verifier.run),
        verifier.config,
        rows=verifier.rows,
        output=verifier.output,
        on_progress=progress,
    )
    assert len(verifier.requests) == 2 and len(saved[-1]["reports"]) == 2
    if change == "late_version":
        assert (
            not report["accepted"] and report["error_code"] == "goal_verification_evidence_changed"
        )
        return
    assert report["accepted"] and report["hierarchy_digest"], report["feedback"]
    assert saved[-1]["input"]["hierarchy_digest"] == report["hierarchy_digest"]
    for request in verifier.requests:
        payload = json.loads(json.loads(request.content)["input"][1]["content"])
        assert payload["source_batch"]
        assert payload["task_hierarchy"]["hierarchy_digest"] == report["hierarchy_digest"]
    verifier.run.metadata[JOB_KEY] = {"batch_checkpoint": saved[-1]}
    if change in {"version", "pending"}:
        update_tree(pending=change == "pending")
    elif change == "removed":
        verifier.run.metadata.pop("runtime_hierarchy")
    restored = verifier.verify()
    assert len(verifier.requests) == 2, (
        "Completed batches cannot spend again or cover a different tree"
    )
    if change == "unchanged":
        assert restored["accepted"] and restored["hierarchy_digest"] == report["hierarchy_digest"]
    else:
        assert not restored["accepted"]
        assert restored["error_code"] == (
            "hierarchy_incomplete" if change == "pending" else "goal_verification_evidence_changed"
        )


@pytest.mark.parametrize("mutation", ["omit", "wrong_batch", "missing_binding", "duplicate_write"])
def test_cross_batch_gaps_and_reused_writes_never_complete_root(verifier, mutation):
    _large_source_review(verifier, 65, kind="write" if mutation == "duplicate_write" else "read")
    last = json.loads(verifier.replies[1]["output"][0]["content"][0]["text"])
    first = json.loads(verifier.replies[0]["output"][0]["content"][0]["text"])
    if mutation == "omit":
        last["goals"] = []
        verifier.replies += [response(last)]
    elif mutation == "wrong_batch":
        last["goals"][0]["source_span_ids"] = first["goals"][0]["source_span_ids"]
    elif mutation == "missing_binding":
        del last["goals"][0]["source_span_ids"]
    else:
        verifier.rows = [receipt(str(index), read_only=False) for index in range(65)]
        first["goals"][0].update(kind="write", evidence_ids=["child-0"])
        last["goals"][0].update(kind="write", evidence_ids=["child-0"])
        verifier.replies[0] = response(first)
    verifier.replies[1] = response(last)
    report = verifier.verify()
    assert not report["accepted"] and verifier.classify(report)[0] == "blocked"
    if mutation == "duplicate_write":
        assert "重用了" in report["feedback"]


def test_stored_large_review_cannot_remove_source_proof_or_goal_with_new_hash(verifier):
    _large_source_review(verifier, 65)
    report = verifier.verify()
    assert report["accepted"], report["feedback"]
    for removed in ("source_coverage", "goal"):
        tampered = copy.deepcopy(report)
        if removed == "source_coverage":
            tampered.pop("source_coverage")
        else:
            tampered["review"]["goals"].pop()
        tampered["report_digest"] = canonical_digest(
            {key: value for key, value in tampered.items() if key != "report_digest"}
        )
        assert not goal_report_coverage(
            verifier.run.metadata["runtime_goal_contract"], [], verifier.output, [], tampered
        )["completed"]


@pytest.mark.parametrize("claimed_unit", ["件", "吨"])
def test_mixed_tree_semantic_review_uses_verified_leaf_facts_not_employee_summary(
    monkeypatch, trusted_actor, verifier, tmp_path, claimed_unit
):
    """Real SQL facts and host tree; the semantic-model boundary is controlled."""
    import sqlite3

    from app.application.agent_runtime.goal_verifier import _review_evidence_view
    from tests.fixtures.result_verification import _adapter
    from tests.test_application.test_result_aggregation import _source
    from tests.test_application.test_xiaox_binding import make_binding

    actor = trusted_actor()
    store, parent, grant = make_binding(actor, goal_kind="read")
    database = tmp_path / "mixed-result-facts.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE facts (amount INTEGER, unit TEXT)")
        db.execute("INSERT INTO facts VALUES (17, '件')")
    readbacks = []

    def independent_read(**kwargs):
        with sqlite3.connect(database) as db:
            amount, unit = db.execute("SELECT amount, unit FROM facts").fetchone()
        actual = {"amount": amount, "unit": unit}
        readbacks.append(kwargs["step"].tool_id)
        assert kwargs["output"]["data"]["index"] == (
            amount if kwargs["step"].tool_id == "employee" else actual
        )
        return {
            "status": "verified",
            "code": "original_sql_readback",
            "checks": [
                {
                    "check_id": "facts",
                    "status": "passed",
                    "source": "separate_sql_connection",
                    "evidence": actual,
                }
            ],
        }

    _adapter(monkeypatch, independent_read)
    operation = {"tool_id": "employee", "action": "execute", "params": {"employee_id": "reader"}}
    call, _ = store.claim_call(
        parent.run_id,
        "employee",
        **operation,
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    employee = _source(
        "review-employee",
        parent,
        context=actor.context,
        task_id=call["child_task_id"],
        value=17,
        **operation,
    )
    leaf = _source(
        "review-leaf",
        employee,
        context=actor.context,
        tool_id="business_db",
        action="read",
        value={"amount": 17, "unit": "件"},
    )
    store.repository.save(employee)
    store.repository.save(leaf)
    store.record_call(parent.run_id, "employee", child_run_id=employee.run_id)
    rows = store.receipt_snapshot(parent.run_id)
    verifier.run, verifier.rows = store.get(parent.run_id).run, rows
    verifier.output = f"库存为17{claimed_unit}。"
    before = copy.deepcopy(rows)

    def model_boundary(request):
        payload = json.loads(json.loads(request.content)["input"][1]["content"])
        envelope = payload["evidence"][0]["receipt"]
        assert envelope["tool_calls"][0]["output"]["data"]["index"] == 17
        manifest = envelope["result_manifest"]
        source = next(item for item in manifest["sources"] if item["run_id"] == leaf.run_id)
        fact = source["evidence"][0]
        assert fact["independently_verified"] and fact["inline_complete"]
        assert (fact["run_id"], fact["step_id"], fact["call_id"]) == (
            leaf.run_id,
            leaf.steps[0].step_id,
            leaf.tool_calls[0].call_id,
        )
        assert manifest["source_manifest_digest"] == rows[0]["receipt"]["result_manifest"]["digest"]
        actual = fact["output"]["data"]["index"]
        matches = payload["response"] == f"库存为{actual['amount']}{actual['unit']}。"
        verifier.replies = [
            response(
                review(
                    goal(
                        verifier.run.message,
                        evidence_ids=[employee.run_id],
                        status="satisfied" if matches else "unmet",
                    ),
                    feedback="" if matches else "最终单位与原SQL叶子事实不一致",
                )
            )
        ]

    verifier.observe_request = model_boundary
    report = verifier.verify()
    assert report["accepted"] is (claimed_unit == "件"), report["feedback"]
    assert rows == before and readbacks == ["employee", "business_db"]
    assert len(verifier.requests) == 1
    projected = _review_evidence_view(
        [
            {
                "evidence_id": "employee",
                **{
                    key: rows[0][key]
                    for key in ("tool_id", "action", "params", "read_only", "state", "receipt")
                },
            }
        ]
    )[0]["receipt"]["result_manifest"]
    next(item for item in projected["sources"] if item["run_id"] == leaf.run_id)["evidence"][0][
        "output"
    ]["data"]["index"]["amount"] = 999
    assert rows == before


@pytest.mark.parametrize("unavailable", ["control", "old_attempt", "large_reference"])
def test_review_manifest_does_not_promote_control_old_or_unread_reference_to_facts(unavailable):
    from app.application.agent_runtime.goal_verifier import _review_result_manifest

    source = {
        "run_id": "leaf",
        "execution_status": "completed",
        "verification_status": "verified",
        "evidence": [
            {
                "current_attempt": True,
                "execution_status": "completed",
                "verification_status": "verified",
                "inline_complete": True,
                "output": {"amount": 17},
                "output_sha256": "a" * 64,
            }
        ],
    }
    item = source["evidence"][0]
    if unavailable == "control":
        source["verification_status"] = item["verification_status"] = "contract_checked"
    elif unavailable == "old_attempt":
        item.update(
            current_attempt=False, execution_status="failed", verification_status="unverified"
        )
    else:
        item["inline_complete"] = False
    original = {
        "digest": "b" * 64,
        "sources": [source],
        "conflicts": [],
        "affected_run_ids": [],
        "preserved_run_ids": ["leaf"],
    }
    projected = _review_result_manifest(original)
    assert "output" not in projected["sources"][0]["evidence"][0]
    assert projected["sources"][0]["evidence"][0]["independently_verified"] is (
        unavailable == "large_reference"
    )
    assert original["sources"][0]["evidence"][0]["output"] == {"amount": 17}
    assert projected["source_manifest_digest"] == original["digest"]


def test_numbered_original_goals_use_exact_source_batches(verifier):
    spans = _large_source_review(verifier, count=65, numbered=True)
    report = verifier.verify()
    assert report["accepted"], (report["error_code"], report["feedback"], len(verifier.requests))
    assert len(report["review"]["goals"]) == 65
    assert len(verifier.requests) == 2
    payloads = [
        json.loads(json.loads(request.content)["input"][1]["content"])
        for request in verifier.requests
    ]
    assert all("review_segment" not in payload for payload in payloads)
    assert [span for payload in payloads for span in payload["source_batch"]] == spans
