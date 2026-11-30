"""Real SQL receipts and real host sessions drive detached dispatch policy experiments."""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from retort_dispatch_contracts import dispatch_experiment_verdict, validate_evaluation_partitions
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.business_action_ledger import canonical_hash
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.group_chat import dispatch_learning as learning
from app.db.models.user import User
from app.neuro_bus.routing.online_learner import OnlineLearner
from app.neuro_bus.routing.policy_paths import read_policy_manifest, update_policy_manifest
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_verified_result_feedback import dispatch_run


@pytest.fixture
def environment(tmp_path, monkeypatch, trusted_actor):
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "policies"))
    actor = trusted_actor(user_id=9, role="admin")
    engine = create_engine(f"sqlite:///{tmp_path / 'history.sqlite3'}")
    repository = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=engine))
    update_policy_manifest(
        lambda manifest: manifest.update(active_version="cognitive-original", policies=[])
    )
    yield actor, repository
    engine.dispose()


def _record(monkeypatch, repository, *, success=True, receipt=None, **kwargs):
    features = {
        "match": 0.5,
        "verified_quality": float(success is True),
        "capacity": 0.5,
        "efficiency": 0.5,
    }
    selection = {
        "candidates": [
            {"employee_id": "specialist", "components": features, "excluded_reasons": []},
            {
                "employee_id": "unchosen",
                "components": dict.fromkeys(features, 1.0),
                "excluded_reasons": [],
            },
        ],
        "policy_receipt": receipt or {},
    }
    run = dispatch_run(
        monkeypatch,
        outcome=success,
        selection=learning.seal_dispatch_selection(selection),
        context_override={"turn_id": receipt["source_id"]} if receipt else None,
        **kwargs,
    )
    repository.save(run)
    return run


def _choose(actor, repository, key="next-task", **kwargs):
    return learning.select_dispatch_policy(
        repository, context=actor.context, candidate_ids={"specialist"}, decision_key=key, **kwargs
    )


def _state(actor):
    return read_policy_manifest()[learning.NAMESPACE][
        canonical_hash(learning._scope(actor.context))
    ]


def _prepare(monkeypatch, actor, repository, *, shadow=True):
    for index in range(30):
        _record(monkeypatch, repository, success=index % 2 == 0)
    weights, receipt = _choose(actor, repository)
    assert weights == learning.DEFAULT_WEIGHTS
    assert receipt["phase"] == "shadow"
    if shadow:
        for index in range(10):
            _, receipt = _choose(actor, repository, f"shadow-{index}")
            _record(monkeypatch, repository, success=index % 2 == 0, receipt=receipt)
        _choose(actor, repository, "observe-shadow")
    return _state(actor)["pending"]["artifact"]["candidate_sha256"]


def _canary(monkeypatch, actor, repository, candidate, *, unknown=False):
    learning.authorize_dispatch_candidate(
        repository, context=actor.context, candidate_sha256=candidate
    )
    counts = {"candidate": 0, "control": 0}
    scope = learning._scope(actor.context)
    for index in range(2000):
        key = f"experiment-{index}"
        bucket = int(canonical_hash([candidate, canonical_hash([scope, key])])[:8], 16) % 10
        variant = "candidate" if bucket == 0 else "control"
        if counts[variant] == 20:
            continue
        _, receipt = _choose(actor, repository, key)
        assert receipt["phase"] == "canary" and receipt["variant"] == variant
        result = True if variant == "candidate" else counts[variant] < 5
        if unknown and variant == "candidate" and counts[variant] == 0:
            result = "unknown"
        _record(monkeypatch, repository, success=result, receipt=receipt)
        counts[variant] += 1
        if min(counts.values()) == 20:
            break
    assert counts == {"candidate": 20, "control": 20}
    _choose(actor, repository, "evaluate-canary")


def test_sql_calibration_seals_holdout_and_never_applies_offline_candidate(
    environment, monkeypatch
):
    actor, repository = environment
    candidate = _prepare(monkeypatch, actor, repository, shadow=False)
    pending = _state(actor)["pending"]
    assert pending["artifact"]["candidate_sha256"] == candidate
    assert len(pending["artifact"]["sources"]) == 30  # unchosen employee is never labeled
    groups = [set(values) for values in pending["artifact"]["partitions"]]
    assert not (groups[0] & groups[1] or groups[1] & groups[2] or groups[0] & groups[2])
    assert (
        pending["artifact"]["weights"]["verified_quality"]
        > learning.DEFAULT_WEIGHTS["verified_quality"]
    )
    assert _state(actor).get("active") is None
    assert read_policy_manifest()["active_version"] == "cognitive-original"
    reopened = SQLAlchemyAgentRunRepository(session_factory=repository._session_factory)
    assert _choose(actor, reopened, "reopened")[1]["candidate_sha256"] == candidate
    with pytest.raises(ValueError, match="shadow"):
        learning.authorize_dispatch_candidate(
            repository, context=actor.context, candidate_sha256=candidate
        )


def test_real_shadow_authorized_canary_promotes_and_actual_regression_rolls_back(
    environment, monkeypatch
):
    actor, repository = environment
    candidate = _prepare(monkeypatch, actor, repository)
    assert _state(actor)["pending"]["shadow_evidence"]["status"] == "candidate_for_approval"
    _canary(monkeypatch, actor, repository, candidate)
    assert _state(actor)["active"]["artifact"]["candidate_sha256"] == candidate
    for index in range(10):
        _, receipt = _choose(actor, repository, f"regression-{index}")
        assert receipt["applied_candidate_sha256"] == candidate
        _record(monkeypatch, repository, success=False, receipt=receipt)
    weights, receipt = _choose(actor, repository, "observe-regression")
    assert _state(actor)["active"] is None
    assert receipt["status"] == "rolled_back"
    assert weights == learning.DEFAULT_WEIGHTS


def test_unknown_original_assignment_cannot_disappear_from_canary_window(environment, monkeypatch):
    actor, repository = environment
    candidate = _prepare(monkeypatch, actor, repository)
    _canary(monkeypatch, actor, repository, candidate, unknown=True)
    state = _state(actor)
    assert state.get("active") is None
    assert state["pending"]["evaluation"]["status"] == "unverified_observation"
    original = copy.deepcopy(state["pending"]["cohort_sources"])
    # Even a very small recent scan reloads the original fixed experiment window.
    _choose(actor, repository, "bounded-scan", limit=1)
    assert _state(actor)["pending"]["cohort_sources"] == original
    assert _state(actor).get("active") is None


def test_forged_roles_receipts_and_revoked_authority_never_publish(environment, monkeypatch):
    actor, repository = environment
    candidate = _prepare(monkeypatch, actor, repository)
    forged = {**actor.context, "user_id": "10", "role": "admin"}
    with pytest.raises(ValueError):
        learning.authorize_dispatch_candidate(
            repository, context=forged, candidate_sha256=candidate
        )
    _, receipt = _choose(actor, repository, "forge-receipt")
    receipt["variant"] = "candidate"
    receipt["receipt_sha256"] = canonical_hash(
        {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    )
    run = _record(monkeypatch, repository, receipt=receipt)
    assert learning._observation(run, learning._scope(actor.context)) is None
    learning.authorize_dispatch_candidate(
        repository, context=actor.context, candidate_sha256=candidate
    )
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).role = "user"
    weights, receipt = _choose(actor, repository, "revoked")
    assert weights is None and receipt["status"] == "blocked"


def test_new_session_revalidates_old_grant_and_restores_default_weights(
    environment, monkeypatch, trusted_actor
):
    actor, repository = environment
    candidate = _prepare(monkeypatch, actor, repository)
    learning.authorize_dispatch_candidate(
        repository, context=actor.context, candidate_sha256=candidate
    )
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).role = "user"
    fresh = trusted_actor(user_id=9, role="user")
    weights, receipt = _choose(fresh, repository, "new-session")
    assert weights == learning.DEFAULT_WEIGHTS and receipt["status"] == "authorization_revoked"
    assert _state(fresh).get("pending") is None


def test_sealed_sql_source_drift_blocks_existing_candidate(environment, monkeypatch):
    from app.db.models.agent import AgentRunRecord

    actor, repository = environment
    candidate = _prepare(monkeypatch, actor, repository)
    source = _state(actor)["pending"]["artifact"]["sources"][0]["id"]
    with repository._session_factory.begin() as db:
        record = db.get(AgentRunRecord, source)
        value = json.loads(record.payload_json)
        value["tool_calls"][0]["cost_units"] += 1
        record.payload_json = json.dumps(value)
    with pytest.raises(ValueError, match="evidence changed"):
        learning.authorize_dispatch_candidate(
            repository, context=actor.context, candidate_sha256=candidate
        )
    assert _choose(actor, repository)[0] is None


def test_missing_sibling_is_unknown_and_shared_sources_cannot_cross_partitions():
    sample = {
        "id": "a",
        "task_id": "left",
        "expected_tasks": ["left", "right"],
        "source_group": "parent",
        "created_at": "1",
        "success": True,
        "cost_units": 1,
        "duration_ms": 2,
        "evidence_sha256": "a" * 64,
    }
    assert learning._aggregate([sample])[0]["success"] is None
    sibling = {**sample, "id": "b", "task_id": "right", "success": False}
    assert learning._aggregate([sample, sibling])[0]["success"] is False
    with pytest.raises(ValueError, match="separate"):
        validate_evaluation_partitions([sample], [sibling], [{"id": "c", "source_group": "other"}])


def test_manifest_writers_preserve_every_namespace(environment, tmp_path):
    def change(index):
        update_policy_manifest(
            lambda manifest: manifest.setdefault("scoped_test", {}).update({str(index): index})
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(change, range(18)))
    policy = tmp_path / "weights.bin"
    policy.write_bytes(b"recorded-model")
    OnlineLearner()._update_manifest("7", policy)
    manifest = read_policy_manifest()
    assert manifest["active_version"] == "7"
    assert manifest["scoped_test"] == {str(i): i for i in range(18)}


def test_experiment_cost_and_unverified_results_cannot_be_optimized_away():
    control = [
        {
            "source_group": f"c{i}",
            "success": i < 5,
            "cost_units": 1,
            "duration_ms": 1,
            "evidence_sha256": "a" * 64,
        }
        for i in range(20)
    ]
    treatment = [
        {
            "source_group": f"t{i}",
            "success": True,
            "cost_units": 2,
            "duration_ms": 1,
            "evidence_sha256": "b" * 64,
        }
        for i in range(20)
    ]
    assert dispatch_experiment_verdict(control, treatment)["status"] == "no_verified_improvement"
    treatment[0]["success"] = None
    assert dispatch_experiment_verdict(control, treatment)["status"] == "unverified_observation"


def test_unsealed_or_modified_original_features_cannot_train(environment, monkeypatch):
    actor, repository = environment
    run = _record(monkeypatch, repository)
    scope = learning._scope(actor.context)
    assert learning._observation(run, scope) is not None
    # Rehashing the mutable JSON does not recreate the host-only feature seal.
    decision = run.metadata["dispatch_decision"]
    decision["selection"]["candidates"][0]["components"]["match"] = 1.0
    decision["decision_sha256"] = canonical_hash(
        {k: v for k, v in decision.items() if k != "decision_sha256"}
    )
    run.events[0].data["decision"] = copy.deepcopy(decision)
    assert learning._observation(run, scope) is None


def test_editing_manifest_phase_cannot_replace_exact_candidate_authorization(
    environment, monkeypatch
):
    actor, repository = environment
    candidate = _prepare(monkeypatch, actor, repository)
    scope_id = canonical_hash(learning._scope(actor.context))
    update_policy_manifest(
        lambda manifest: manifest[learning.NAMESPACE][scope_id]["pending"].update(
            stage="canary",
            grant=actor.context,
        )
    )
    with pytest.raises(ValueError, match="state seal"):
        learning.authorize_dispatch_candidate(
            repository, context=actor.context, candidate_sha256=candidate
        )
    weights, receipt = _choose(actor, repository, "tampered-stage")
    assert weights is None and receipt["status"] == "blocked"
    assert learning.dispatch_policy_status(context=actor.context)["status"] == "blocked"


def test_completion_of_existing_runs_retries_calibration_without_new_task_ids(
    environment, monkeypatch
):
    actor, repository = environment
    run_ids = []
    for index in range(30):
        selection = learning.seal_dispatch_selection(
            {
                "candidates": [
                    {
                        "employee_id": "specialist",
                        "components": {
                            "match": 0.5,
                            "verified_quality": float(index % 2 == 0),
                            "capacity": 0.5,
                            "efficiency": 0.5,
                        },
                        "excluded_reasons": [],
                    }
                ]
            }
        )
        run = dispatch_run(monkeypatch, outcome=index % 2 == 0, selection=selection)
        terminal = run.status
        run.status = "running"
        repository.save(run)
        run_ids.append((run.run_id, terminal))
    assert _choose(actor, repository)[1]["status"] == "insufficient_evidence"
    for run_id, terminal in run_ids:
        run = repository.get(run_id)
        run.status = terminal
        repository.save(run)
    assert _choose(actor, repository)[1]["phase"] == "shadow"


def test_management_routes_require_live_authority_exact_scope_and_csrf(
    environment, monkeypatch, trusted_actor
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.middleware.csrf import CSRFMiddleware
    from app.neuro_bus.integrations.fastapi_integration import add_neurobus_routes

    actor, repository = environment
    candidate = _prepare(monkeypatch, actor, repository)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: repository,
    )
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    add_neurobus_routes(app)
    client = TestClient(app)
    path = "/api/neurobus/dispatch-policy"
    assert client.get(path).status_code == 401
    response = client.get(path, headers=actor.headers)
    assert response.status_code == 200
    assert response.json()["data"]["pending"]["candidate_sha256"] == candidate
    assert "_actor_authorization" not in response.text and "proof" not in response.text
    payload = {"candidate_sha256": candidate, "enabled": True}
    assert (
        client.post(path + "/authorization", headers=actor.headers, json=payload).status_code == 403
    )
    headers = {**actor.headers, "X-CSRF-Token": client.cookies["csrf_token"]}
    assert (
        client.post(
            path + "/authorization", headers=headers, json={**payload, "enabled": "true"}
        ).status_code
        == 422
    )
    other = trusted_actor(user_id=11, tenant_id=8, role="admin")
    other_headers = {**other.headers, "X-CSRF-Token": client.cookies["csrf_token"]}
    assert (
        client.post(path + "/authorization", headers=other_headers, json=payload).status_code == 409
    )
    assert client.post(path + "/authorization", headers=headers, json=payload).status_code == 200
    user = trusted_actor(user_id=12, role="user")
    assert client.get(path, headers=user.headers).status_code == 403
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).is_active = False
    assert client.post(path + "/authorization", headers=headers, json=payload).status_code in {
        401,
        403,
    }
