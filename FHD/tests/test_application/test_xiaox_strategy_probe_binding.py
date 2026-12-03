"""Original sibling probes bind candidate evidence without transplanting receipts."""

from __future__ import annotations

import copy

import pytest

from app.infrastructure.xiaox.binding import XiaoxBindingError, canonical_digest
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_plan_revisions import _failed_native_child
from tests.test_application.test_xiaox_strategy_candidates import (
    _batch,
    _candidate,
    _propose,
    _select,
)
from tests.test_application.test_xiaox_tools import _invoke
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def test_settled_sibling_probe_is_bound_and_selection_rechecks_its_source(
    bridge_setup, monkeypatch
):
    from app.infrastructure.xiaox import strategy_proposals

    setup = bridge_setup
    import app.application.facades.tools_facade as tools_facade

    official = tools_facade.execute_registered_workflow_tool
    child, args, dispatched, notifications = _failed_native_child(setup, monkeypatch)

    def dispatch(tool, action, params):
        keyword = params.get("keyword", "")
        dispatched.append(keyword)
        if keyword == "unavailable":
            return {
                "success": False,
                "error_code": "business_rule",
                "message": "source unavailable",
                "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
            }
        # Official customers.query can independently read back; fabricated
        # rows from the helper stub cannot be marked verified.
        return official(tool, action, params)

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", dispatch
    )
    probe = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "sibling-probe",
            "tool_id": "customers",
            "action": "query",
            "params": {"keyword": "probe"},
        },
    )
    assert probe["verified"] is True
    probe_child = setup.store.repository.get(probe["run_id"])
    original_probe = copy.deepcopy(probe_child.to_dict())
    assert probe_child.run_id != child.run_id
    assert probe_child.metadata["runtime_context"]["parent_run_id"] == setup.run.run_id
    candidate = _candidate(args)
    candidate["probe_call_ids"] = ["sibling-probe"]
    proposal = _propose(setup, _batch(setup, [candidate]))
    result = proposal["candidates"][0]
    assert result["status"] == "viable", result
    [evidence] = [
        row
        for row in result["assessment"]["evidence"]
        if row.get("protocol") == "strategy_evidence.v1"
    ]
    assert evidence["parent_call_id"] == "sibling-probe"
    assert evidence["parent_run_id"] == setup.run.run_id
    assert evidence["child_run_id"] == probe_child.run_id
    assert evidence["child_call_id"] == probe_child.tool_calls[0].call_id
    assert evidence["verification_level"] == "independent_readback"
    assert evidence["proves_candidate_execution"] is False
    assert dispatched == ["unavailable", "probe"] and notifications == []
    original_collect = strategy_proposals.collect_strategy_evidence

    def changed_host_snapshot(*arguments):
        # Deliberate host-read fault injection; the real SQL probe is unchanged.
        observed = original_collect(*arguments)
        observed[0]["output_sha256"] = canonical_digest({"synthetic_changed_snapshot": True})
        observed[0]["source_digest"] = canonical_digest(
            {key: value for key, value in observed[0].items() if key != "source_digest"}
        )
        return observed

    with monkeypatch.context() as injected:
        injected.setattr(strategy_proposals, "collect_strategy_evidence", changed_host_snapshot)
        with pytest.raises(XiaoxBindingError) as rejected:
            _select(setup, args)
    assert rejected.value.code == "strategy_evidence_stale"
    unchanged = setup.store.repository.get(child.run_id)
    assert (unchanged.metadata.get("plan_revision") or {}).get("version", 0) == 0
    assert unchanged.metadata["plan"] == child.metadata["plan"]
    assert [call.to_dict() for call in unchanged.tool_calls] == [
        call.to_dict() for call in child.tool_calls
    ]
    assert setup.store.repository.get(probe_child.run_id).to_dict() == original_probe
    assert dispatched == ["unavailable", "probe"] and notifications == []
    selected = _select(setup, args)
    assert selected["revision_committed"] is True
    assert selected["run_id"] == child.run_id
    assert dispatched == ["unavailable", "probe"] and notifications == [True]
    assert setup.store.repository.get(probe_child.run_id).to_dict() == original_probe
