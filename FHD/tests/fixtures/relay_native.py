"""Explicit host evidence for isolated native-worker contract tests.

The SQL approval, authenticated polling admission and forged-claim negatives live
in test_super_employee_canonical_relay; these helpers enter only the native unit
under test with a test-owned claim, retaining its original result assertions.
"""

from __future__ import annotations

import copy

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.desktop_relay.authorization import VerifiedRelayExecution


def execute_native_worker(execute, task):
    task = copy.deepcopy(task)
    task.setdefault("task_id", "native-fixture-task")
    task.setdefault("kind", "codex.invoke")
    payload = task.get("payload")
    # The owner is fixture evidence. A message's payload cannot authorize it.
    task.setdefault("created_by_user_id", 7)
    task["_verified_relay_execution"] = VerifiedRelayExecution(
        task_id=task["task_id"],
        user_id=task["created_by_user_id"],
        kind=task["kind"],
        payload_sha256=canonical_hash(payload or {}),
        origin={
            "scope": "product",
            "run_id": "fixture-run",
            "step_id": "fixture-step",
            "call_id": "fixture-call",
        },
    )
    return execute(task)
