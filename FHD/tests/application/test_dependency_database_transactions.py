"""Original resource transactions on the existing SQLite/PostgreSQL fixture."""

from __future__ import annotations

import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from app.application.agent_orchestrator.result_verification import bind_execution_receipt
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from tests.application.test_dependency_resources import acquire, candidate
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture
def resource_repositories(admission_sessions):
    repository = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    repository._ensure_schema()
    return repository, lambda: SQLAlchemyAgentRunRepository(
        session_factory=admission_sessions, auto_create=False
    )


def test_concurrent_original_claims_admit_exactly_one_writer(resource_repositories):
    repository, reopen = resource_repositories
    attempts = [candidate(repository, identity) for identity in ("first", "second")]
    barrier = threading.Barrier(2)

    def submit(attempt):
        barrier.wait(timeout=10)
        return acquire(reopen(), *attempt)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, attempts))
    assert sum(result["admitted"] for result in results) == 1
    rejected = next(result for result in results if not result["admitted"])
    assert rejected["blockers"][0]["code"] == "resource_busy"
    original_calls = [
        call for run, _, _ in attempts for call in reopen().get(run.run_id).tool_calls
    ]
    assert len(original_calls) == 1
    assert original_calls[0].metadata["resource_claim"]["call_id"] == original_calls[0].call_id


def test_original_read_claims_share_resource_and_exclude_writer(resource_repositories):
    repository, reopen = resource_repositories
    readers = [candidate(repository, identity, read=True) for identity in ("first", "second")]
    for attempt in readers:
        assert acquire(reopen(), *attempt)["admitted"]
    result = acquire(reopen(), *candidate(repository, "writer"))
    assert not result["admitted"]
    assert {row["run_id"] for row in result["blockers"]} == {run.run_id for run, _, _ in readers}
    assert all(row["code"] == "resource_busy" for row in result["blockers"])


def test_reopened_unknown_claim_keeps_original_receipt_after_lease_expiry(resource_repositories):
    repository, reopen = resource_repositories
    owner, call, spec = candidate(repository, "unknown-owner")
    acquired_at = datetime.now(UTC)
    assert acquire(repository, owner, call, spec, now=acquired_at)["admitted"]
    owner.status = call.status = "failed"
    call.finished_at = acquired_at.isoformat()
    call.output = {"success": False, "execution": {"outcome": "unknown"}}
    bind_execution_receipt(call)
    repository.save(owner)
    original = copy.deepcopy(reopen().get(owner.run_id).tool_calls[0].to_dict())
    contender = candidate(reopen(), "after-restart")
    result = acquire(reopen(), *contender, now=acquired_at + timedelta(hours=1))
    assert not result["admitted"]
    assert result["blockers"] == [
        {
            "code": "resource_reconciliation_required",
            "run_id": owner.run_id,
            "call_id": call.call_id,
            "lease_expired": True,
        }
    ]
    assert reopen().get(owner.run_id).tool_calls[0].to_dict() == original
    assert not reopen().get(contender[0].run_id).tool_calls
