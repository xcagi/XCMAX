"""Host proposal feedback cannot turn catalog faults into absent actions."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.agent_runtime import action_proposal as proposal
from app.application.capability_catalog import CapabilityCatalogError, capability_failure

OPTIONS = {"customers.create": ("customers", "create")}
OUTPUT = json.dumps({"capability": "customers.create", "params": {"unit_name": "original"}})
DESCRIPTION = {
    "success": True,
    "capability": {
        "schema_digest": "a" * 64,
        "input_schema": {
            "type": "object",
            "properties": {"unit_name": {"type": "string"}},
            "required": ["unit_name"],
        },
    },
}


@pytest.mark.parametrize("phase", ["search", "describe", "dispatch", "repair"])
def test_catalog_failure_reaches_original_runtime_boundary(phase):
    fault = capability_failure(TimeoutError("private backend URL"))
    invoke = Mock(side_effect=[DESCRIPTION, fault] if phase == "dispatch" else [fault])
    bridge = SimpleNamespace(invoke=invoke)
    with pytest.raises(CapabilityCatalogError) as failure:
        if phase == "search":
            proposal.write_proposal_options(bridge, "token")
        elif phase == "repair":
            proposal.proposal_contract(
                bridge,
                "token",
                OPTIONS,
                {
                    "tool_id": "customers",
                    "action": "create",
                    "schema_violation": {"path": "$"},
                },
            )
        else:
            proposal.dispatch_action_proposal(bridge, "token", "original-run", OUTPUT, OPTIONS)
    assert failure.value.result["error_code"] == "capability_catalog_unavailable"
    assert failure.value.result["cause_type"] == "TimeoutError"
    assert "private" not in str(failure.value)
    if phase == "describe":
        assert [call.args[1] for call in invoke.call_args_list] == ["capability_describe"]


@pytest.mark.parametrize("uncertain", [False, True])
def test_dispatch_requires_consistent_nonexecution_proof(uncertain):
    receipt = {
        "success": False,
        "verified": False,
        "status": "failed",
        "error_code": "validation_failed",
        "execution": {"outcome": "not_executed", "committed": False, "effect": "none"},
    }
    if uncertain:
        receipt["reconciliation_required"] = True
    bridge = SimpleNamespace(invoke=Mock(side_effect=[DESCRIPTION, receipt]))
    result = proposal.dispatch_action_proposal(bridge, "token", "original-run", OUTPUT, OPTIONS)
    assert result["dispatched"] is uncertain
    assert result["execution"] == receipt["execution"]
    if uncertain:
        assert result["reconciliation_required"] is True


def test_dispatch_timeout_after_bridge_started_is_not_a_nonexecution_receipt():
    timeout = TimeoutError("after original tool dispatch")
    invoke = Mock(side_effect=[DESCRIPTION, timeout])
    with pytest.raises(TimeoutError) as failure:
        proposal.dispatch_action_proposal(
            SimpleNamespace(invoke=invoke), "token", "original-run", OUTPUT, OPTIONS
        )
    assert failure.value is timeout
    assert [call.args[1] for call in invoke.call_args_list] == [
        "capability_describe",
        "execute_action",
    ]


def test_paged_catalog_cannot_publish_partial_choices_after_failure():
    first = {
        "success": True,
        "capabilities": [
            {
                "tool_id": "customers",
                "action": "create",
                "read_only": False,
            }
        ],
        "next_offset": 30,
    }
    invoke = Mock(side_effect=[first, capability_failure(ConnectionError("outage"))])
    with pytest.raises(CapabilityCatalogError):
        proposal.write_proposal_options(SimpleNamespace(invoke=invoke), "token")
    assert [call.args[2]["offset"] for call in invoke.call_args_list] == [0, 30]
