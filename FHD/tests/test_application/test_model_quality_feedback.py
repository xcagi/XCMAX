"""Original SQL goal outcomes influence no authority or invocation in this query."""

from __future__ import annotations

import copy
import json
import time
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime import goal_verification_task as checkpoint
from app.application.agent_runtime.goal_admission import (
    attribute_segment_review,
    merge_review_segments,
    review_segment_plan,
    review_segment_progress,
)
from app.application.agent_runtime.model_feedback import model_quality_feedback
from app.application.agent_runtime.verification_budget import JOB_KEY, VERIFIER_VERSION
from app.db.models.agent import AgentRunRecord
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract, canonical_digest
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.goal_verification_task import _review
from tests.fixtures.xiaox_goal_review import freeze_inventory, response


@pytest.fixture
def history(trusted_actor):
    actor = trusted_actor(role="admin")
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    store = XiaoxBindingStore(repository)

    def add(route="route-a", *, positive=True, segmented=False):
        message = (
            "逐项解释。\n1. 库存定义\n2. 库存单位\n3. 库存用途\n4. 库存变化"
            if segmented
            else "解释库存的含义"
        )
        run = AgentRun(str(actor.user_id), message, status="running", intent="xiaox.runtime")
        run.metadata.update(runtime_type="xiaox", runtime_context=copy.deepcopy(actor.context))
        contract = build_goal_contract(run)
        run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
        sources = (
            [
                message[item["start"] : item["end"]].strip()
                for item in review_segment_plan(contract, 1600)["items"]
            ]
            if segmented
            else [message]
        )
        freeze_inventory(run, [{"source": source, "kind": "reply"} for source in sources])
        contract = run.metadata["runtime_goal_contract"]
        repository.save(run)
        grant = store.create(
            run.run_id,
            runtime_config={
                "provider_id": "fixture",
                "route_identity": route,
                "authorized_model_routes": ["route-a", "route-b"],
            },
        )
        store.update(
            run.run_id,
            lambda _run, metadata: metadata.update(
                active_seconds=0,
                active_started_at=time.time(),
                deadline_at=time.time() + 60,
                model_requests={
                    "execution": {
                        "purpose": "execution",
                        "state": "completed",
                        "route_identity": route,
                        "gateway_kind": "market",
                        "model_identity_verified": True,
                        "gateway_attempts_verified": True,
                    }
                },
            ),
        )
        output = (
            "库存表示当前持有的货物数量，按商品计量单位记录，用于采购与销售判断，随出入库变动。"
        )
        job = checkpoint.begin_verification(
            store,
            run.run_id,
            generation=grant.binding.metadata["generation"],
            rows=[],
            output=output,
        )
        state = SimpleNamespace(store=store, run_id=run.run_id, output=output)
        report = _review(state, status="verified" if positive else "needs_work")
        if segmented:
            plan = review_segment_plan(contract, 1600)
            reviews = []
            for index, group in enumerate(plan["groups"]):
                part = copy.deepcopy(report["review"])
                part["goals"] = [
                    {
                        **part["goals"][0],
                        "goal_id": item["item_id"],
                        "source": message[item["start"] : item["end"]].strip(),
                    }
                    for item in group
                ]
                if index == len(plan["groups"]) - 1:
                    part["goals"].append(
                        {
                            **part["goals"][0],
                            "goal_id": "global:request",
                            "source": "逐项解释。",
                        }
                    )
                reviews.append(part)
            if not positive:
                reviews[0]["goals"][0].update(status="unmet", evidence_ids=[])
            report["review"] = attribute_segment_review(merge_review_segments(reviews), contract)
            report["segments"] = {
                "completed": 2,
                "total": 2,
                "plan_digest": plan["digest"],
            }
        elif not positive:
            report["review"]["goals"][0].update(
                status="unmet",
                evidence_ids=[],
                reason="The original explanation lacks detail.",
            )
        if not segmented:
            reviews = [report["review"]]
        originals = []
        for index, part in enumerate(reviews):
            raw = response(part)
            raw["id"] = f"independent-review-{index}"
            originals.append({"response": raw, "digest": canonical_digest(raw)})
            report["attempts"].append(
                {
                    "attempt": index + 1,
                    "response_id": raw["id"],
                    "response_status": "completed",
                    **({"state": "reviewed"} if index == len(reviews) - 1 else {}),
                    **({"segment": index + 1} if segmented else {}),
                }
            )
            row = {
                "purpose": "verification",
                "state": "completed",
                "route_identity": "verifier-only",
                "verification_job_id": job["job_id"],
                "verification_input_digest": job["input_digest"],
                "verification_version": VERIFIER_VERSION,
                "verification_response": raw,
                "verification_response_digest": canonical_digest(raw),
            }
            store.update(
                run.run_id,
                lambda _run, metadata: metadata["model_requests"].update(
                    {"verifier" if index == 0 else f"verifier-{index}": row}
                ),
            )
        if segmented:
            checkpoint.save_verification_progress(
                store,
                run.run_id,
                job_id=job["job_id"],
                generation=grant.binding.metadata["generation"],
                progress={
                    "state": "response_received",
                    **review_segment_progress(
                        plan,
                        {
                            key: job[key]
                            for key in (
                                "goal_digest",
                                "evidence_digest",
                                "response_digest",
                            )
                        },
                        originals,
                    ),
                },
            )
        report["report_digest"] = canonical_digest(
            {key: value for key, value in report.items() if key != "report_digest"}
        )
        checkpoint.finish_verification(
            store,
            run.run_id,
            job_id=job["job_id"],
            generation=grant.binding.metadata["generation"],
            review=report,
        )

        def finish(parent, _metadata):
            parent.status = "completed" if positive else "blocked"
            parent.final_output["xiaox_result"] = {"goal_response": output}
            _metadata["coordinator_active"] = False

        store.update(run.run_id, finish)
        return run.run_id

    def feedback(**kwargs):
        return model_quality_feedback(
            repository,
            user_id=str(actor.user_id),
            tenant_id=str(actor.tenant_id),
            mod_id="",
            route_identities=["route-a", "route-b", "verifier-only", "unobserved"],
            **kwargs,
        )

    return SimpleNamespace(actor=actor, repository=repository, add=add, feedback=feedback)


def _rewrite(history, run_id, mutate):
    """Inject a historical corrupt snapshot without bypassing production guards."""
    with history.repository.transaction() as db:
        record = db.get(AgentRunRecord, run_id)
        payload = json.loads(record.payload_json)
        mutate(payload)
        record.payload_json = json.dumps(payload, ensure_ascii=False)


def test_feedback_rechecks_positive_and_negative_goal_reports_after_sql_reopen(history):
    ids = [history.add(), history.add(positive=False), history.add("route-b")]
    before = {key: history.repository.get(key).to_dict() for key in ids}
    result = history.feedback()
    assert result == {
        "route-a": {"samples": 2, "pass_rate": 0.5, "observed": True},
        "route-b": {"samples": 1, "pass_rate": 1.0, "observed": True},
        "verifier-only": {"samples": 0, "pass_rate": None, "observed": False},
        "unobserved": {"samples": 0, "pass_rate": None, "observed": False},
    }
    reopened = SQLAlchemyAgentRunRepository(session_factory=history.actor.factory)
    assert (
        model_quality_feedback(
            reopened,
            user_id=str(history.actor.user_id),
            tenant_id=str(history.actor.tenant_id),
            mod_id="",
            route_identities=list(result),
        )
        == result
    )
    assert {key: reopened.get(key).to_dict() for key in ids} == before


@pytest.mark.parametrize(
    "defect",
    [
        "report_digest",
        "false_coverage",
        "job_digest",
        "changed_output",
        "changed_goal",
        "missing_verifier",
        "verifier_digest",
        "only_verifier",
        "unknown",
        "failed",
        "mixed_routes",
        "identity_unverified",
        "attempts_unverified",
        "later_execution",
        "business_unknown",
        "tenant",
        "mod",
        "malformed_requests",
        "malformed_state",
        "changed_verifier_judgment",
        "tool_request",
    ],
)
def test_invalid_mixed_or_unsettled_evidence_never_becomes_a_quality_failure(history, defect):
    run_id = history.add()

    def mutate(payload):
        metadata = payload["metadata"]
        runtime = metadata["xiaox_runtime"]
        calls = runtime["model_requests"]
        report = metadata["runtime_goal_verification"]
        job = metadata[JOB_KEY]
        if defect == "report_digest":
            report["feedback"] += " changed"
        elif defect == "false_coverage":
            report["review"]["goals"][0]["status"] = "unmet"
            report["report_digest"] = canonical_digest(
                {key: value for key, value in report.items() if key != "report_digest"}
            )
            job["report_digest"] = report["report_digest"]
        elif defect == "job_digest":
            job["input_digest"] = "wrong-job"
        elif defect == "changed_output":
            job["output"] = "Different answer"
        elif defect == "changed_goal":
            payload["message"] = "Different original request"
        elif defect == "missing_verifier":
            calls.pop("verifier")
        elif defect == "verifier_digest":
            calls["verifier"]["verification_response_digest"] = "wrong-response"
        elif defect == "only_verifier":
            calls.pop("execution")
        elif defect in {"unknown", "failed"}:
            calls["execution"]["state"] = defect
        elif defect == "mixed_routes":
            calls["second"] = {**calls["execution"], "route_identity": "route-b"}
            job["model_requests_before"].append("second")
        elif defect == "identity_unverified":
            calls["execution"]["model_identity_verified"] = False
        elif defect == "attempts_unverified":
            calls["execution"]["gateway_attempts_verified"] = False
        elif defect == "later_execution":
            calls["later"] = copy.deepcopy(calls["execution"])
        elif defect == "business_unknown":
            runtime["calls"] = {"unknown-operation": {"state": "unknown"}}
        elif defect == "tenant":
            metadata["runtime_context"]["tenant_id"] = "foreign-tenant"
        elif defect == "mod":
            metadata["runtime_context"]["_mod_authorization"] = {"mod_id": "foreign-mod"}
        elif defect == "malformed_requests":
            runtime["model_requests"] = ["not-a-ledger"]
        elif defect in {"changed_verifier_judgment", "tool_request"}:
            raw = calls["verifier"]["verification_response"]
            if defect == "tool_request":
                raw["output"] = [{"type": "function_call", "name": "execute"}]
            else:
                review = json.loads(raw["output"][0]["content"][0]["text"])
                review["goals"][0].update(status="unmet", evidence_ids=[])
                raw["output"][0]["content"][0]["text"] = json.dumps(review)
            calls["verifier"]["verification_response_digest"] = canonical_digest(raw)
        else:
            calls["execution"]["state"] = {"unexpected": "object"}

    _rewrite(history, run_id, mutate)
    assert not any(row["observed"] for row in history.feedback().values())


@pytest.mark.parametrize("positive", [True, False])
def test_all_original_segments_rebuild_one_observed_task_outcome(history, positive):
    history.add(segmented=True, positive=positive)
    assert history.feedback()["route-a"] == {
        "samples": 1,
        "pass_rate": float(positive),
        "observed": True,
    }


@pytest.mark.parametrize(
    "defect",
    ["missing_call", "missing_part", "forged_part", "changed_judgment", "wrong_plan"],
)
def test_segment_checksums_cannot_replace_original_settlement_and_all_judgments(history, defect):
    run_id = history.add(segmented=True)

    def mutate(payload):
        metadata = payload["metadata"]
        calls = metadata["xiaox_runtime"]["model_requests"]
        job = metadata[JOB_KEY]
        saved = job["review_segments"]
        if defect == "missing_call":
            calls.pop("verifier")
        elif defect == "missing_part":
            saved["responses"].pop(0)
        elif defect == "wrong_plan":
            saved["plan_digest"] = "forged-plan"
            report = metadata["runtime_goal_verification"]
            report["segments"]["plan_digest"] = saved["plan_digest"]
            report["report_digest"] = canonical_digest(
                {key: value for key, value in report.items() if key != "report_digest"}
            )
            job["report_digest"] = report["report_digest"]
        else:
            original = saved["responses"][0]
            raw = original["response"]
            review = json.loads(raw["output"][0]["content"][0]["text"])
            review["goals"][0].update(status="unmet", evidence_ids=[])
            raw["output"][0]["content"][0]["text"] = json.dumps(review)
            original["digest"] = canonical_digest(raw)
            if defect == "changed_judgment":
                calls["verifier"]["verification_response"] = copy.deepcopy(raw)
                calls["verifier"]["verification_response_digest"] = original["digest"]
        saved["digest"] = canonical_digest(
            {key: value for key, value in saved.items() if key != "digest"}
        )

    _rewrite(history, run_id, mutate)
    assert not history.feedback()["route-a"]["observed"]


def test_owner_intent_and_status_filter_in_sql_precedes_hydration_and_limit(history, monkeypatch):
    original_id = history.add()
    with history.repository.transaction() as db:
        original = db.get(AgentRunRecord, original_id)
        for index, override in enumerate(
            (
                {"user_id": "foreign-owner"},
                {"intent": "ordinary-chat"},
                {"status": "running"},
            )
        ):
            values = {
                column.name: getattr(original, column.name) for column in original.__table__.columns
            }
            values.update(run_id=f"excluded-{index}", updated_at="9999-01-01", **override)
            db.add(AgentRunRecord(**values))
    decoded = []
    original_decode = history.repository._record_to_run

    def decode(record):
        decoded.append(record.run_id)
        return original_decode(record)

    monkeypatch.setattr(history.repository, "_record_to_run", decode)
    assert history.feedback(limit=1)["route-a"]["samples"] == 1
    assert decoded == [original_id]


def test_query_caps_history_and_does_not_promote_a_hidden_old_observation(history, monkeypatch):
    original_id = history.add()
    with history.repository.transaction() as db:
        original = db.get(AgentRunRecord, original_id)
        for index in range(201):
            values = {
                column.name: getattr(original, column.name) for column in original.__table__.columns
            }
            values.update(run_id=f"bounded-{index}", updated_at="9999-01-01", payload_json="{}")
            db.add(AgentRunRecord(**values))
    decoded = []
    original_decode = history.repository._record_to_run

    def decode(record):
        decoded.append(record.run_id)
        return original_decode(record)

    monkeypatch.setattr(history.repository, "_record_to_run", decode)
    assert not history.feedback(limit=100000)["route-a"]["observed"]
    assert 0 < len(decoded) <= 200 and original_id not in decoded


@pytest.mark.parametrize("oversized", [True, False])
def test_historical_json_size_budget_never_hydrates_an_unbounded_snapshot(
    history, monkeypatch, oversized
):
    original_id = history.add()
    with history.repository.transaction() as db:
        original = db.get(AgentRunRecord, original_id)
        for index in range(1 if oversized else 9):
            values = {
                column.name: getattr(original, column.name) for column in original.__table__.columns
            }
            values.update(run_id=f"large-{index}", updated_at="9999-01-01")
            values["payload_json"] = "{}" + " " * (1_048_576 if oversized else 1_048_573)
            db.add(AgentRunRecord(**values))
    decoded = []
    original_decode = history.repository._record_to_run

    def decode(record):
        decoded.append(record.run_id)
        return original_decode(record)

    monkeypatch.setattr(history.repository, "_record_to_run", decode)
    result = history.feedback()
    if oversized:
        assert decoded == [original_id] and result["route-a"]["observed"]
    else:
        assert 0 < len(decoded) <= 8 and original_id not in decoded
        assert not result["route-a"]["observed"]


def test_missing_durable_evidence_is_explicitly_unobserved():
    assert model_quality_feedback(
        InMemoryAgentRunRepository(),
        user_id="1",
        tenant_id="7",
        mod_id="",
        route_identities=["a"],
    ) == {"a": {"samples": 0, "pass_rate": None, "observed": False}}


def test_deep_historical_json_cannot_interrupt_current_route_selection(history):
    original_id = history.add()
    with history.repository.transaction() as db:
        original = db.get(AgentRunRecord, original_id)
        values = {
            column.name: getattr(original, column.name) for column in original.__table__.columns
        }
        values.update(run_id="deep-history", updated_at="9999-01-01")
        values["payload_json"] = '{"metadata": {"nested":' + "[" * 2000 + "0" + "]" * 2000 + "}}"
        db.add(AgentRunRecord(**values))
    assert history.feedback()["route-a"] == {"samples": 1, "pass_rate": 1.0, "observed": True}
