"""Original result-tree collection and SQL snapshot races, not live business acceptance."""

from __future__ import annotations

import copy
import time
from unittest.mock import Mock

import pytest

from app.application.agent_orchestrator.run_audit_scope import collect_result_manifest
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import receipt_verified
from app.domain.task_lifecycle.results import ResultManifest
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.result_verification import _adapter, _passed
from tests.fixtures.result_verification import result_source as _source
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.test_application.test_xiaox_binding import make_binding


@pytest.fixture(autouse=True)
def _result_fixture_capability(monkeypatch):
    from app.application.agent_orchestrator import tool_spec

    original = tool_spec.get_tool_action_spec
    fixture = ToolActionSpecV2(tool_id="result_fixture", action="read", risk="low", read_only=True)

    def resolve(tool_id, action):
        return (
            fixture
            if (tool_id, action) == ("result_fixture", "read")
            else original(tool_id, action)
        )

    monkeypatch.setattr(tool_spec, "get_tool_action_spec", resolve)


def _tree(monkeypatch, count=1000, depth=10):
    _adapter(monkeypatch, lambda **_: _passed())
    root = _source(0)
    runs = {root.run_id: root}
    parent = root
    for index in range(1, count + 1):
        child = _source(index, parent)
        runs[child.run_id] = child
        if index < depth:
            parent = child
    return root, runs


def test_thousand_original_results_reduce_ten_levels_independent_of_arrival_order(monkeypatch):
    root, runs = _tree(monkeypatch)
    read = Mock(side_effect=lambda identity: copy.deepcopy(runs.get(identity)))
    manifest = collect_result_manifest(root, read)
    assert manifest["complete"] is True and manifest["conflicts"] == []
    assert len(manifest["sources"]) == 1001
    assert len(manifest["preserved_run_ids"]) == 1001
    assert read.call_count == 2001  # one collection read + one version check per descendant
    assert ResultManifest.model_validate(manifest).model_dump() == manifest
    for run in runs.values():
        if "child_results" in run.metadata:
            run.metadata["child_results"] = dict(
                reversed(list(run.metadata["child_results"].items()))
            )
    assert collect_result_manifest(root, runs.get) == manifest
    original_leaf = runs["run-result-1000"]
    original_leaf.final_output["data"]["revision"] = 2
    original_leaf.touch()
    revised = collect_result_manifest(root, runs.get)
    assert revised["digest"] != manifest["digest"]
    before = {row["run_id"]: row for row in manifest["sources"]}
    after = {row["run_id"]: row for row in revised["sources"]}
    assert before["run-result-999"] == after["run-result-999"]
    assert before[root.run_id]["subtree_sha256"] != after[root.run_id]["subtree_sha256"]


@pytest.mark.parametrize(
    "failure",
    ["missing", "owner", "tenant", "mod", "parent", "cycle", "corrupt_call", "changed_read"],
)
def test_invalid_descendant_never_hides_behind_successful_parent(monkeypatch, failure):
    root, runs = _tree(monkeypatch, count=3, depth=2)
    target = runs["run-result-2"]
    if failure == "missing":
        del runs[target.run_id]
    elif failure == "owner":
        target.user_id = "foreign-owner"
    elif failure in {"tenant", "mod", "parent"}:
        target.metadata["runtime_context"][
            {"tenant": "tenant_id", "mod": "mod_id", "parent": "parent_run_id"}[failure]
        ] = "foreign"
    elif failure == "cycle":
        target.metadata["child_results"] = {root.run_id: {}}
    elif failure == "corrupt_call":
        target.tool_calls[0].output["data"]["index"] = "forged"
    reads = {}

    def read(identity):
        reads[identity] = reads.get(identity, 0) + 1
        value = copy.deepcopy(runs.get(identity))
        if failure == "changed_read" and identity == target.run_id and reads[identity] > 1:
            value.final_output["private"] = "late mutation"
        return value

    manifest = collect_result_manifest(root, read)
    assert manifest["complete"] is False
    assert manifest["conflicts"]
    assert target.run_id in manifest["affected_run_ids"]
    assert root.run_id in manifest["affected_run_ids"]
    assert "run-result-3" in manifest["preserved_run_ids"]
    assert "foreign-owner" not in str(manifest) and "late mutation" not in str(manifest)
    assert root.status == "completed"  # a derived view cannot mutate execution truth


def test_bound_artifact_dependency_localizes_downstream_invalidation(monkeypatch):
    root, runs = _tree(monkeypatch, count=2, depth=1)
    dependent = _source(
        3, root, params={"file_path": "/api/agent/runs/run-result-1/artifacts/art-original"}
    )
    runs[dependent.run_id] = dependent
    runs["run-result-1"].status = "failed"
    manifest = collect_result_manifest(root, runs.get)
    assert set(manifest["affected_run_ids"]) == {root.run_id, "run-result-1", "run-result-3"}
    assert manifest["preserved_run_ids"] == ["run-result-2"]


def test_original_sql_restart_restores_same_tree_without_business_replay(
    monkeypatch, trusted_actor
):
    actor = trusted_actor(user_id=9, tenant_id=7)
    _adapter(monkeypatch, lambda **_: _passed())
    root = _source(0, context=actor.context)
    child = _source(1, root, context=actor.context)
    grandchild = _source(2, child, context=actor.context)
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    for run in (root, child, grandchild):
        repository.save(run)
    first = collect_result_manifest(repository.get(root.run_id), repository.get)
    assert first["complete"]
    reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    assert collect_result_manifest(reopened.get(root.run_id), reopened.get) == first
    assert len(reopened.get(root.run_id).tool_calls) == 1
    assert len(reopened.get(child.run_id).tool_calls) == 1


def test_native_receipt_distinguishes_contract_control_from_independent_facts(
    monkeypatch, trusted_actor
):
    from app.infrastructure.xiaox.receipts import read_call_receipt

    actor = trusted_actor()
    store, parent, grant = make_binding(actor)
    _adapter(
        monkeypatch,
        lambda **_: {"status": "inconclusive", "code": "result_verifier_unavailable", "checks": []},
    )
    call, _ = store.claim_call(
        parent.run_id,
        "control",
        tool_id="result_fixture",
        action="read",
        params={"index": 44},
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    child = _source(44, parent, context=actor.context, control=True, task_id=call["child_task_id"])
    store.repository.save(child)
    store.record_call(parent.run_id, "control", child_run_id=child.run_id)
    binding = store.get(parent.run_id)
    observed = read_call_receipt(store, binding, binding.metadata["calls"]["control"])
    assert observed["status"] == "completed" and observed["success"] is True, observed
    assert observed["contract_checked"] is True and observed["verified"] is False
    assert observed["result_manifest"]["sources"][0]["verification_status"] == "contract_checked"
    assert not receipt_verified(
        {
            "call_id": "control",
            **binding.metadata["calls"]["control"],
            "state": "completed",
            "receipt": observed,
        }
    )


def test_authorized_personal_receipt_collects_empty_tenant_subtree_without_relaxing_handoff(
    monkeypatch, trusted_actor
):
    from app.application.agent_orchestrator.run_audit_scope import (
        attach_child_result,
        project_child_results,
    )
    from app.infrastructure.xiaox.receipts import read_call_receipt

    actor = trusted_actor(tenant_id=None, role="admin", tier="admin")
    store, parent, grant = make_binding(actor)
    _adapter(monkeypatch, lambda **_: _passed())
    call, _ = store.claim_call(
        parent.run_id,
        "personal-read",
        tool_id="result_fixture",
        action="read",
        params={"index": 44},
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    from app.db.models.agent import AgentRunRecord
    from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

    context = {**actor.context, "tenant_id": ""}
    child = _source(44, parent, context=context, task_id=call["child_task_id"])
    leaf = _source(45, child, context=context)
    store.repository.save(leaf)
    with pytest.raises(SubtaskContractError, match="子任务不能绑定到当前父任务"):
        store.repository.save(child)

    # A pre-contract personal receipt can still be read under its original owner.
    persisted = copy.deepcopy(child)
    persisted.metadata["runtime_context"].pop("parent_run_id")
    store.repository.save(persisted)
    with store.repository.transaction() as db:
        import json

        record = db.get(AgentRunRecord, child.run_id)
        payload = json.loads(record.payload_json)
        payload["metadata"]["runtime_context"]["parent_run_id"] = parent.run_id
        record.payload_json = json.dumps(payload, ensure_ascii=False)
    store.record_call(parent.run_id, "personal-read", child_run_id=child.run_id)
    with store.scope(grant.mcp_token) as binding:
        observed = read_call_receipt(store, binding, binding.metadata["calls"]["personal-read"])
    assert observed["success"] is True and observed["verified"] is True, observed
    manifest = observed["result_manifest"]
    assert manifest["complete"] is True and manifest["tenant_id"] == ""
    assert manifest["user_id"] == str(actor.user_id)
    assert {item["run_id"] for item in manifest["sources"]} == {child.run_id, leaf.run_id}
    assert attach_child_result(child, leaf) is False
    assert project_child_results(child, store.repository.get)[leaf.run_id]["status"] == "unknown"


@pytest.mark.parametrize(
    "root_tenant,child_tenant,child_owner",
    [("", "", "foreign"), ("", "7", "9"), ("7", "", "9")],
)
def test_personal_result_scope_rejects_foreign_owner_and_empty_tenant_crossing(
    monkeypatch, root_tenant, child_tenant, child_owner
):
    _adapter(monkeypatch, lambda **_: _passed())
    root = _source(0, context={"tenant_id": root_tenant})
    child = _source(
        1,
        root,
        context={"tenant_id": child_tenant, "user_id": child_owner, "actor_id": child_owner},
        value="private foreign result",
    )
    runs = {root.run_id: root, child.run_id: child}
    manifest = collect_result_manifest(root, runs.get)
    assert manifest["complete"] is False and manifest["state"] == "unknown"
    assert any(item["code"] == "result_scope_mismatch" for item in manifest["conflicts"])
    assert set(manifest["affected_run_ids"]) == {root.run_id, child.run_id}
    assert "private foreign result" not in str(manifest)


def test_snapshot_deduplicates_thousand_calls_and_commits_one_cas(monkeypatch, trusted_actor):
    from app.infrastructure.xiaox import receipts

    store, run, _ = make_binding(trusted_actor())

    def seed(_run, metadata):
        metadata["calls"] = {
            f"c{index:04d}": {
                "child_task_id": f"task-{index}",
                "child_run_id": f"run-{index}",
                "fingerprint": canonical_digest(
                    {"tool_id": "read", "action": "query", "params": {"index": index}}
                ),
                "tool_id": "read",
                "action": "query",
                "params": {"index": index},
                "generation": metadata["generation"],
                "created_at": f"{index:04d}",
                "state": "submitted",
                "receipt": {},
                "read_only": True,
            }
            for index in reversed(range(1000))
        }
        metadata["calls"]["alias"] = copy.deepcopy(metadata["calls"]["c0000"])

    store.update(run.run_id, seed)
    observed = Mock(
        side_effect=lambda _store, _binding, call: {
            "run_id": call["child_run_id"],
            "task_id": call["child_task_id"],
            "status": "completed",
            "success": True,
            "verified": True,
            "child_updated_at": "2026-11-30T00:00:00",
            "ai_cost_units_total": 1,
        }
    )
    monkeypatch.setattr(receipts, "read_call_receipt", observed)
    # An unchanged read may still acquire its CAS fence without publishing a run.
    persisted = Mock(wraps=store.repository.save_in_session)
    monkeypatch.setattr(store.repository, "save_in_session", persisted)
    rows = store.receipt_snapshot(run.run_id)
    assert len(rows) == 1001 and observed.call_count == 1000 and persisted.call_count == 1
    assert [row["call_id"] for row in rows[:3]] == ["alias", "c0000", "c0001"]
    assert store.get(run.run_id).run.metadata["ai_cost_units_total"] == 1000
    persisted.reset_mock()
    assert store.receipt_snapshot(run.run_id) == rows
    persisted.assert_not_called()


def test_hierarchy_thousand_call_aliases_share_one_original_readback_and_budget(
    monkeypatch, trusted_actor
):
    from app.domain.task_lifecycle.hierarchy import hierarchy_snapshot
    from app.infrastructure.xiaox import receipts
    from tests.test_application.test_xiaox_hierarchy_binding import claim, node, revise, revision

    actor = trusted_actor()
    store, run, grant = make_binding(actor)
    store.update(run.run_id, lambda parent, _: parent.metadata.update(ai_cost_budget_units=3))
    revise(store, run, grant, revision(node(budget_units=2)))
    original, created = claim(store, run, grant, cost_units=2)
    assert created and original["reservation_units"] == 2
    _adapter(monkeypatch, lambda **_: _passed())
    child = _source(
        "hierarchy-alias",
        run,
        context=actor.context,
        task_id=original["child_task_id"],
        tool_id=original["tool_id"],
        action=original["action"],
        params=original["params"],
    )
    child.metadata["ai_cost_units_total"] = 1
    store.repository.save(child)
    store.record_call(run.run_id, "model-one", child_run_id=child.run_id)

    def seed_aliases(_parent, metadata):
        # Exercise registration capacity without creating or executing 1,000
        # business operations. All aliases retain the original host identity.
        for index in range(998):
            metadata["calls"][f"alias-{index:04d}"] = copy.deepcopy(metadata["calls"]["model-one"])

    store.update(run.run_id, seed_aliases)
    before = store.get(run.run_id)
    alias, created = claim(store, run, grant, call_id="alias-0998", cost_units=2)
    assert not created and alias == before.metadata["calls"]["model-one"]
    after = store.get(run.run_id)
    assert len(after.metadata["calls"]) == 1000
    for key in ("ai_cost_budget_units", "ai_cost_units_total", "reserved_cost_units"):
        assert after.run.metadata.get(key) == before.run.metadata.get(key)
    assert after.run.metadata["runtime_hierarchy"] == before.run.metadata["runtime_hierarchy"]
    readback = Mock(wraps=receipts.read_call_receipt)
    monkeypatch.setattr(receipts, "read_call_receipt", readback)
    # An unchanged read may still acquire its CAS fence without publishing a run.
    persisted = Mock(wraps=store.repository.save_in_session)
    monkeypatch.setattr(store.repository, "save_in_session", persisted)
    rows = store.receipt_snapshot(run.run_id)
    assert len(rows) == 1000 and readback.call_count == 1 and persisted.call_count == 1
    assert {row["child_task_id"] for row in rows} == {original["child_task_id"]}
    assert all(row["receipt"]["verified"] for row in rows)
    settled = store.get(run.run_id)
    assert settled.run.metadata["ai_cost_units_total"] == 1
    assert settled.run.metadata["reserved_cost_units"] == 0
    assert hierarchy_snapshot(settled.run.metadata["runtime_hierarchy"], settled.metadata["calls"])[
        "all_business_verified"
    ]
    persisted.reset_mock()
    assert store.receipt_snapshot(run.run_id) == rows
    persisted.assert_not_called()
    assert store.get(run.run_id).run.metadata["ai_cost_units_total"] == 1


def _real_sql_receipt_batch(actor, count, *, no_effect=False):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.db.models.product import Product
    from app.infrastructure.tenant_scope import owned_tenant_scope
    from app.utils.json_safe import json_safe

    store, parent, grant = make_binding(actor)
    store.update(
        parent.run_id, lambda _run, metadata: metadata.update(deadline_at=time.time() + 600)
    )
    with owned_tenant_scope(actor.tenant_id), actor.factory.begin() as db:
        products = [
            Product(tenant_id=actor.tenant_id, name=f"Original {index}", model_number=f"P-{index}")
            for index in range(count)
        ]
        db.add_all(products)
        db.flush()
        originals = [
            json_safe(
                {column.name: getattr(row, column.name) for column in Product.__table__.columns}
            )
            for row in products
        ]
    calls, children = {}, []
    spec = get_tool_action_spec("business_db", "read")
    assert spec is not None and spec.read_only
    for index, original in enumerate(originals):
        output = (
            {
                "success": False,
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
            if no_effect
            else {"success": True, "data": [original]}
        )
        child = _source(
            f"sql-{index}",
            parent,
            context=actor.context,
            tool_id="business_db",
            action="read",
            params={"entity": "products", "id": original["id"]},
            output=output,
            spec=spec,
            status="failed" if no_effect else "completed",
        )
        if not no_effect:
            report = child.tool_calls[0].metadata["verification"]
            assert report["status"] == "verified", report
            assert any(
                check["source"] == "business_readback" and check["status"] == "passed"
                for check in report["checks"]
            )
        child.metadata["ai_cost_units_total"] = 0 if no_effect else 1
        children.append(child)
        calls[f"c{index:04d}"] = {
            "child_task_id": child.metadata["task_context"]["task_id"],
            "child_run_id": child.run_id,
            "fingerprint": canonical_digest(
                {"tool_id": "business_db", "action": "read", "params": child.steps[0].params}
            ),
            "tool_id": "business_db",
            "action": "read",
            "params": copy.deepcopy(child.steps[0].params),
            "generation": grant.binding.metadata["generation"],
            "created_at": f"{index:04d}",
            "state": "submitted",
            "receipt": {},
            "read_only": True,
            "reservation_units": 1,
            "reservation_state": "reserved",
        }
    with store.repository.transaction() as db:
        for child in children:
            store.repository.save_in_session(db, child)
    calls["alias"] = copy.deepcopy(calls["c0000"])

    def register(run, metadata):
        metadata["calls"] = calls
        run.metadata.update(
            ai_cost_budget_units=count + 1, ai_cost_units_total=0, reserved_cost_units=count
        )

    store.update(parent.run_id, register)
    return store, parent, calls, originals


def _bound_parent_metadata_copies(monkeypatch, parent_id, call_count):
    from app.infrastructure.xiaox.binding import XiaoxBinding

    original = XiaoxBinding.metadata.fget
    copied = {"call_rows": 0}

    def read(binding):
        value = original(binding)
        if binding.run_id == parent_id:
            copied["call_rows"] += len(value.get("calls", {}))
            # A complete batch may copy its input/output a bounded number of
            # times. It must not recopy C parent rows for each of U children.
            assert copied["call_rows"] <= 4 * call_count, (
                "whole-parent metadata copy work exceeded the linear batch budget",
                copied["call_rows"],
                call_count,
            )
        return value

    monkeypatch.setattr(XiaoxBinding, "metadata", property(read))
    return copied


def test_real_sql_thousand_distinct_receipts_bound_parent_copy_work(monkeypatch, trusted_actor):
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord
    from app.db.models.product import Product
    from app.infrastructure.tenant_scope import owned_tenant_scope
    from app.utils.json_safe import json_safe

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(role="admin")
    store, parent, original_calls, original_products = _real_sql_receipt_batch(actor, 1000)
    task_ids = {call["child_task_id"] for call in original_calls.values()}
    child_ids = {call["child_run_id"] for call in original_calls.values()}
    with owned_tenant_scope(actor.tenant_id), actor.factory() as db:
        assert (
            db.query(AgentTaskRecord).filter(AgentTaskRecord.task_id.in_(task_ids)).count() == 1000
        )
        assert db.query(AgentRunRecord).filter(AgentRunRecord.run_id.in_(child_ids)).count() == 1000
    frozen_parent = store.repository.get(parent.run_id)
    copied = _bound_parent_metadata_copies(monkeypatch, parent.run_id, len(original_calls))
    save = SQLAlchemyAgentRunRepository.save_in_session
    commits = []

    def count_save(repository, session, current, **kwargs):
        if current.run_id == parent.run_id:
            commits.append(current.run_id)
        return save(repository, session, current, **kwargs)

    monkeypatch.setattr(SQLAlchemyAgentRunRepository, "save_in_session", count_save)
    rows = store.receipt_snapshot(parent.run_id)
    assert len(rows) == 1001 and commits == [parent.run_id]
    assert {row["child_task_id"] for row in rows} == task_ids
    assert {row["child_run_id"] for row in rows} == child_ids
    for row in rows:
        assert all(
            row[key] == original_calls[row["call_id"]][key]
            for key in (
                "child_task_id",
                "child_run_id",
                "fingerprint",
                "tool_id",
                "action",
                "params",
                "generation",
            )
        )
        receipt = row["receipt"]
        assert (
            receipt["verified"] and receipt["contract_checked"] and receipt["status"] == "completed"
        )
        assert receipt["result_manifest"]["complete"]
        assert [source["run_id"] for source in receipt["result_manifest"]["sources"]] == [
            row["child_run_id"]
        ]
    settled = store.repository.get(parent.run_id)
    assert settled.metadata["ai_cost_units_total"] == 1000
    assert settled.metadata["reserved_cost_units"] == 0
    for key in ("runtime_goal_contract", "runtime_goal_digest", "runtime_context"):
        assert settled.metadata[key] == frozen_parent.metadata[key]
    before_reopen = settled.to_dict()
    copied["call_rows"] = 0
    commits.clear()
    reopened = XiaoxBindingStore(SQLAlchemyAgentRunRepository(session_factory=actor.factory))
    assert reopened.receipt_snapshot(parent.run_id) == rows
    assert commits == [] and reopened.repository.get(parent.run_id).to_dict() == before_reopen
    with owned_tenant_scope(actor.tenant_id), actor.factory() as db:
        observed = [
            json_safe(
                {column.name: getattr(row, column.name) for column in Product.__table__.columns}
            )
            for row in db.query(Product).order_by(Product.id)
        ]
    assert observed == original_products  # receipt collection cannot replay a business write


def test_real_sql_resume_failures_bound_parent_copy_work(monkeypatch, trusted_actor):
    from app.infrastructure.xiaox.receipts import resume_error

    store, parent, calls, _ = _real_sql_receipt_batch(
        trusted_actor(role="admin"), 8, no_effect=True
    )
    rows = store.receipt_snapshot(parent.run_id)
    assert len(rows) == 9 and all(row["receipt"]["status"] == "failed" for row in rows)
    assert all(row["receipt"]["execution"]["committed"] is False for row in rows)
    before = store.repository.get(parent.run_id).to_dict()
    _bound_parent_metadata_copies(monkeypatch, parent.run_id, len(calls))
    assert resume_error(store, store.get(parent.run_id), rows) == ""
    assert store.repository.get(parent.run_id).to_dict() == before


def test_real_receipt_read_preserves_binding_snapshot_and_return_ownership(
    monkeypatch, trusted_actor
):
    from app.infrastructure.xiaox.receipts import read_call_receipt

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    store, parent, _, _ = _real_sql_receipt_batch(trusted_actor(role="admin"), 2)
    store.receipt_snapshot(parent.run_id)
    binding = store.get(parent.run_id)
    call = binding.run.metadata["xiaox_runtime"]["calls"]["c0000"]
    before = copy.deepcopy(binding.run.to_dict())
    child_before = copy.deepcopy(store.repository.get(call["child_run_id"]).to_dict())
    receipt = read_call_receipt(store, binding, call)
    assert receipt["verified"] is True
    assert binding.run.to_dict() == before
    # A consumer may edit its returned representation without changing the
    # supplied binding, its original persisted receipt or the child SQL row.
    receipt["tool_calls"][0]["output"]["data"][0]["name"] = "Consumer edit"
    receipt["result_manifest"]["sources"][0]["evidence"][0]["output"]["data"][0]["name"] = (
        "Another consumer edit"
    )
    assert binding.run.to_dict() == before
    assert store.repository.get(parent.run_id).to_dict() == before
    assert store.repository.get(call["child_run_id"]).to_dict() == child_before


@pytest.mark.parametrize(
    "field,changed",
    [
        ("goal_node_id", "another-goal"),
        ("hierarchy_plan_version", 2),
        ("hierarchy_parent_node_id", "another-parent"),
        ("narrowed_allowed_actions", ["sales.create"]),
        ("context_keys", ["private-context"]),
    ],
)
def test_snapshot_rejects_hierarchy_identity_changed_before_cas(
    monkeypatch, trusted_actor, field, changed
):
    from app.infrastructure.xiaox import receipts
    from tests.test_application.test_xiaox_hierarchy_binding import claim, node, revise, revision

    store, run, grant = make_binding(trusted_actor())
    revise(store, run, grant, revision(node()))
    original, created = claim(store, run, grant)
    assert created
    before = store.get(run.run_id).run.to_dict()
    observed = Mock(
        return_value={
            "task_id": original["child_task_id"],
            "run_id": "",
            "status": "claimed",
            "success": False,
            "verified": False,
        }
    )
    monkeypatch.setattr(receipts, "read_call_receipt", observed)
    update = store.update

    def competing_snapshot(identity, mutation, **kwargs):
        def changed_identity(parent, metadata):
            # The SQL publication guard separately forbids editing an issued
            # identity. Even a changed observation must fail before batch CAS.
            metadata["calls"]["model-one"][field] = copy.deepcopy(changed)
            mutation(parent, metadata)

        return update(identity, changed_identity, **kwargs)

    monkeypatch.setattr(store, "update", competing_snapshot)
    cas = Mock(wraps=store.repository.save_if_unchanged)
    monkeypatch.setattr(store.repository, "save_if_unchanged", cas)
    with pytest.raises(XiaoxBindingError) as error:
        store.receipt_snapshot(run.run_id)
    assert error.value.code == "evidence_mismatch"
    observed.assert_called_once()
    cas.assert_not_called()
    assert store.get(run.run_id).run.to_dict() == before


@pytest.mark.parametrize("race", ["new_call", "generation", "newer_receipt"])
def test_snapshot_never_overwrites_concurrent_registration_or_newer_result(
    monkeypatch, trusted_actor, race
):
    from app.infrastructure.xiaox import receipts

    store, run, grant = make_binding(trusted_actor())
    call, _ = store.claim_call(
        run.run_id,
        "original",
        tool_id="read",
        action="query",
        params={},
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    store.record_call(run.run_id, "original", child_run_id="child")
    original = {
        "run_id": "child",
        "task_id": call["child_task_id"],
        "status": "completed",
        "success": True,
        "verified": True,
        "child_updated_at": "2026-11-30T01:00:00",
    }
    newer = {**original, "child_updated_at": "2026-11-30T02:00:00", "revision": 2}
    store.record_call(run.run_id, "original", receipt=original)

    def read(*_):
        if race == "newer_receipt":
            store.record_call(run.run_id, "original", receipt=newer)
        elif race == "generation":
            store.update(
                run.run_id,
                lambda _run, metadata: metadata.update(generation=metadata["generation"] + 1),
            )
        else:
            store.claim_call(
                run.run_id,
                "new",
                tool_id="read",
                action="query",
                params={"new": True},
                read_only=True,
                generation=grant.binding.metadata["generation"],
            )
        return original

    monkeypatch.setattr(receipts, "read_call_receipt", read)
    if race == "newer_receipt":
        assert store.receipt_snapshot(run.run_id)[0]["receipt"] == newer
    else:
        with pytest.raises(XiaoxBindingError, match="已变化"):
            store.receipt_snapshot(run.run_id)
        current = store.get(run.run_id).metadata
        assert current["calls"]["original"]["receipt"] == original
        if race == "new_call":
            assert "new" in current["calls"]
        else:
            assert current["generation"] == grant.binding.metadata["generation"] + 1


@pytest.mark.parametrize("drift", [None, "original_goal", "leaf_version"])
def test_native_employee_and_sql_leaf_share_original_goal_gate(
    monkeypatch, trusted_actor, verifier, tmp_path, drift
):
    import sqlite3

    from app.domain.task_lifecycle.agent_runtime_results import (
        base_runtime_result,
        classification_metadata,
        classify_runtime_result,
    )

    actor = trusted_actor()
    store, original, grant = make_binding(actor, goal_kind="read", message="查询原数据库事实")
    database = tmp_path / "original-facts.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE fact (value INTEGER)")
        db.execute("INSERT INTO fact VALUES (17)")
    reads = []

    def independent_read(**kwargs):
        with sqlite3.connect(database) as db:
            value = db.execute("SELECT value FROM fact").fetchone()[0]
        reads.append(kwargs["step"].tool_id)
        assert kwargs["output"]["data"]["index"] == value
        return {
            "status": "verified",
            "code": "sql_fact_readback",
            "checks": [
                {
                    "check_id": "source_row",
                    "status": "passed",
                    "source": "separate_sql_connection",
                    "evidence": {"value": value},
                }
            ],
        }

    _adapter(monkeypatch, independent_read)
    operation = {
        "tool_id": "employee",
        "action": "execute",
        "params": {"employee_id": "reader", "input": {"fact": 17}},
    }
    call, _ = store.claim_call(
        original.run_id,
        "employee",
        **operation,
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    employee = _source(
        "employee",
        original,
        context=actor.context,
        task_id=call["child_task_id"],
        value=17,
        **operation,
    )
    leaf = _source(
        "sql",
        employee,
        context=actor.context,
        tool_id="business_db",
        action="read",
        params={"entity": "fact"},
        value=17,
    )
    store.repository.save(employee)
    store.repository.save(leaf)
    store.record_call(original.run_id, "employee", child_run_id=employee.run_id)
    rows = store.receipt_snapshot(original.run_id)
    root = store.get(original.run_id).run
    verifier.run, verifier.rows, verifier.output = root, rows, "原数据库事实为17。"
    verifier.replies = [response(review(goal(root.message, evidence_ids=[employee.run_id])))]
    report = verifier.verify()
    assert report["accepted"], report
    root.metadata["runtime_goal_verification"] = report
    root.metadata["xiaox_runtime"]["runtime_status"] = "completed"
    result = base_runtime_result(root.run_id)
    result["output"] = verifier.output
    assert (
        classify_runtime_result(result, rows, classification_metadata(root), "auto", "completed")
        == "completed"
    )
    root.status = "completed"
    root.final_output["xiaox_result"] = result
    runs = {
        root.run_id: root,
        employee.run_id: store.repository.get(employee.run_id),
        leaf.run_id: store.repository.get(leaf.run_id),
    }
    if drift == "original_goal":
        root.message = "a smaller replacement goal"
    elif drift == "leaf_version":
        runs[leaf.run_id].touch()
    manifest = collect_result_manifest(root, lambda identity: copy.deepcopy(runs.get(identity)))
    assert manifest["complete"] is (drift is None), manifest
    assert reads == ["employee", "business_db"]  # collection never reexecutes an operation
    if drift is None:
        assert len(manifest["sources"]) == 3
        assert (
            next(row for row in manifest["sources"] if row["run_id"] == root.run_id)["step_ids"]
            == []
        )
        assert all(row["verification_status"] == "verified" for row in manifest["sources"])
    else:
        assert manifest["conflicts"]


def test_late_descendant_snapshot_cannot_erase_newer_verified_version(monkeypatch, trusted_actor):

    store, run, grant = make_binding(trusted_actor())
    call, _ = store.claim_call(
        run.run_id,
        "original",
        tool_id="read",
        action="query",
        params={},
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )

    def receipt(version):
        return {
            "task_id": call["child_task_id"],
            "run_id": "child",
            "status": "completed",
            "success": True,
            "verified": True,
            "child_updated_at": "same-parent-version",
            "result_manifest": {"sources": [{"run_id": "leaf", "version": version}]},
        }

    newer, late = receipt("v2"), receipt("v1")
    store.record_call(run.run_id, "original", child_run_id="child", receipt=newer)
    assert (
        store.record_call(run.run_id, "original", receipt=late).metadata["calls"]["original"][
            "receipt"
        ]
        == newer
    )


def test_unfinished_read_is_blocked_without_inventing_an_unknown_write(monkeypatch):
    root, runs = _tree(monkeypatch, count=1, depth=1)
    leaf = runs["run-result-1"]
    leaf.status = "running"
    leaf.steps[0].status = "running"
    manifest = collect_result_manifest(root, runs.get)
    assert not manifest["complete"] and manifest["state"] == "running"
    assert leaf.run_id in manifest["affected_run_ids"]


def test_large_or_secret_outputs_use_original_hash_and_authorized_projection(monkeypatch):
    _adapter(monkeypatch, lambda **_: _passed())
    root = _source("large", value="original-large-fact-" * 2000)
    manifest = collect_result_manifest(root, lambda _: copy.deepcopy(root))
    evidence = manifest["sources"][0]["evidence"][0]
    assert evidence["inline_complete"] is False and "output" not in evidence
    assert evidence["output_sha256"] == canonical_digest(root.tool_calls[0].output)
    assert "original-large-fact-" not in str(manifest)
    small = _source("private", value={"api_key": "private-credential", "count": 0})
    projected = collect_result_manifest(small, lambda _: copy.deepcopy(small))
    assert "private-credential" not in str(projected)
    assert projected["sources"][0]["evidence"][0]["output"]["data"]["index"]["count"] == 0
    assert small.tool_calls[0].output["data"]["index"]["api_key"] == "private-credential"


def test_old_failed_attempt_keeps_reference_but_loses_factual_qualification(monkeypatch):
    _adapter(monkeypatch, lambda **_: _passed())
    root = _source("attempts")
    old = copy.deepcopy(root.tool_calls[0])
    old.call_id, old.status, old.output = (
        "old-attempt",
        "failed",
        {"success": False, "data": {"obsolete": 999}},
    )
    root.tool_calls.insert(0, old)
    manifest = collect_result_manifest(root, lambda _: copy.deepcopy(root))
    assert manifest["complete"] is True
    evidence = {row["call_id"]: row for row in manifest["sources"][0]["evidence"]}
    assert evidence["old-attempt"]["current_attempt"] is False
    assert evidence["old-attempt"]["verification_status"] == "unverified"
    assert evidence[root.tool_calls[-1].call_id]["verification_status"] == "verified"


def _review_receipts(monkeypatch, actor, count):
    _adapter(monkeypatch, lambda **_: _passed())
    store, parent, grant = make_binding(actor)
    calls = {}
    children = []
    for index in range(count):
        child = _source(index, parent, context=actor.context)
        child.metadata["ai_cost_units_total"] = 0
        store.repository.save(child)
        params = child.steps[0].params
        calls[f"review-{index}"] = {
            "child_run_id": child.run_id,
            "child_task_id": child.metadata["task_context"]["task_id"],
            "fingerprint": canonical_digest(
                {"tool_id": "result_fixture", "action": "read", "params": params}
            ),
            "tool_id": "result_fixture",
            "action": "read",
            "params": params,
            "generation": grant.binding.metadata["generation"],
            "created_at": f"000{index}",
            "state": "submitted",
            "receipt": {},
        }
        children.append(child)
    store.update(parent.run_id, lambda _, metadata: metadata.update(calls=calls))
    return store, parent, children


def test_completed_receipt_with_missing_descendant_requires_reconciliation(
    monkeypatch, trusted_actor
):
    from app.infrastructure.xiaox.receipts import read_call_receipt

    actor = trusted_actor()
    store, parent, (child,) = _review_receipts(monkeypatch, actor, 1)
    leaf = _source("original-dependency", child, context=actor.context)
    store.repository.save(leaf)
    store.repository.save(child)
    original = store.repository.get(child.run_id).to_dict()
    read = store.repository.get
    monkeypatch.setattr(
        store.repository, "get", lambda run_id: None if run_id == leaf.run_id else read(run_id)
    )
    binding = store.get(parent.run_id)
    call = binding.metadata["calls"]["review-0"]

    receipt = read_call_receipt(store, binding, call)

    assert receipt["result_manifest"]["state"] == "unknown"
    assert receipt["status"] == "unknown" and receipt["reconciliation_required"] is True
    assert receipt["success"] is False and receipt["verified"] is False
    assert receipt["contract_checked"] is True and receipt["retryable"] is False
    assert read(child.run_id).to_dict() == original


@pytest.mark.parametrize("digests", [("a", "b", "b"), ("b", "a", "b"), ("b", "b", "a")])
def test_shared_artifact_conflict_marks_all_original_branches(monkeypatch, trusted_actor, digests):
    from app.infrastructure.xiaox import receipts

    store, parent, children = _review_receipts(monkeypatch, trusted_actor(), 3)
    child_ids = sorted(child.run_id for child in children)
    uri = "/api/agent/runs/frozen/artifacts/shared"
    originals = {run_id: store.repository.get(run_id).to_dict() for run_id in child_ids}
    observed_digests = dict(zip(child_ids, digests, strict=True))
    read_receipt = receipts.read_call_receipt

    def conflicting_observation(*args):
        receipt = read_receipt(*args)
        source = receipt["result_manifest"]["sources"][0]
        source["artifacts"] = [
            {"uri": uri, "sha256": observed_digests[receipt["run_id"]] * 64},
        ]
        return receipt

    monkeypatch.setattr(receipts, "read_call_receipt", conflicting_observation)
    rows = store.receipt_snapshot(parent.run_id)

    assert len(rows) == 3
    for row in rows:
        receipt = row["receipt"]
        assert receipt["status"] == "unknown" and receipt["reconciliation_required"] is True
        assert receipt["success"] is False and receipt["verified"] is False
        assert receipt["result_manifest"]["conflicts"] == [
            {"code": "artifact_content_conflict", "run_ids": child_ids, "uri": uri},
        ]
    assert {run_id: store.repository.get(run_id).to_dict() for run_id in child_ids} == originals
