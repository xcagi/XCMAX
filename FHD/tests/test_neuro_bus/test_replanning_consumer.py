"""Executed-action critic dispatch on the original SQL worker and source evidence."""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from app.application import neuro_learning as service
from app.db.models.agent import AgentRunRecord
from app.infrastructure.neuro_learning import scope_for
from app.neuro_bus.routing import learning_consumer as consumer
from app.neuro_bus.routing import policy_nn
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_neuro_bus.test_replanning_experience import (
    local_replanning_sources as local_replanning_sources,
)


@pytest.fixture
def approved_models(tmp_path, monkeypatch):
    torch = pytest.importorskip("torch")
    if not hasattr(torch, "Tensor") or policy_nn.torch is None or policy_nn.nn is None:
        pytest.skip("real PyTorch is required")
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path))
    monkeypatch.delenv("XCAGI_ROUTING_POLICY_VERSION", raising=False)
    monkeypatch.setattr(policy_nn, "_policy", None)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    manifest = tmp_path / "manifest.json"
    entries = {"policies": [], "active_versions": {}}

    def approve(scope, *, purpose="replanning", version="approved-critic"):
        model = policy_nn.RoutingMLP(purpose=purpose)
        with torch.no_grad():
            for parameter in model.parameters():
                parameter.zero_()
        weights = tmp_path / f"{version}.pt"
        policy_nn.save_policy_state_dict(weights, model)
        entry = {
            "version": version,
            "path": weights.name,
            "scope": scope,
            "purpose": purpose,
            "model_spec": model.model_spec,
            "acceptance": "PASS",
            "sha256": hashlib.sha256(weights.read_bytes()).hexdigest(),
        }
        entries["policies"].append(entry)
        if purpose == "routing":
            entries["active_version"] = version
        else:
            entries["active_versions"][purpose] = version
        manifest.write_text(json.dumps(entries))
        return weights, manifest, entry

    return torch, approve


@pytest.mark.parametrize("revoked_partition", ["training", "evaluation", "source_change"])
def test_real_local_seal_sql_tick_trains_only_candidate_and_rechecks_revocation(
    local_replanning_sources, approved_models, monkeypatch, revoked_partition
):
    source = local_replanning_sources
    training = source.build(holdout=False)
    heldout = [source.build(holdout=True) for _ in range(consumer.MIN_EVALUATION)]
    scope = scope_for(training["extra"])
    observed = [training, *heldout]
    assert all(scope_for(row["extra"]) == scope for row in observed)
    assert all(
        row["reward"] is None
        and row["eligible"] is False
        and row["extra"]["replanning_experience"]["training_eligible"] is True
        and policy_nn.replanning_local_label(row) is not None
        for row in observed
    )
    assert len({row["extra"]["root_run_id"] for row in heldout}) == consumer.MIN_EVALUATION
    assert not consumer._holdout(training) and all(consumer._holdout(row) for row in heldout)
    config = {"window_size": 100, "update_threshold": 1}

    first = consumer.consume_learning_feedback(**config)
    assert first["replanning_training"]["reason"] == "baseline_policy_unavailable"
    native = source.store.state(scope)["replanning_learning"]
    assert native["trainable_local_labels"] == 1 + consumer.MIN_EVALUATION
    assert len(native["window"]) == 1 and len(native["holdout"]) == consumer.MIN_EVALUATION
    assert not native.get("candidate") and not native.get("trained_sample_ids")

    torch, approve = approved_models
    approve(scope, purpose="routing", version="approved-routing")
    assert consumer.consume_learning_feedback(**config)["replanning_training"]["reason"] == (
        "baseline_policy_unavailable"
    )
    weights, manifest, _ = approve(scope)
    baseline_bytes, manifest_bytes = weights.read_bytes(), manifest.read_bytes()
    updates, computed_versions = [], []
    fail_after_compute = [revoked_partition != "evaluation"]
    real_update = consumer.OnlineLearner.update_policy

    def update(learner, **kwargs):
        updates.append(learner.purpose)
        version = real_update(learner, **kwargs)
        computed_versions.append(version)
        if fail_after_compute[0]:
            fail_after_compute[0] = False
            raise OSError("process interrupted after immutable candidate bytes")
        return version

    monkeypatch.setattr(consumer.OnlineLearner, "update_policy", update)
    if revoked_partition != "evaluation":
        interrupted = consumer.consume_learning_feedback(**config)
        assert interrupted["scopes"][0]["reason"] == "consumer_error"
        frozen = source.store.state(scope)["replanning_learning"]
        assert frozen["pending_batch"]["baseline_policy"]["policy_version"] == "approved-critic"
        assert not frozen.get("training_ack") and not frozen.get("candidate")
        frozen_batch = frozen["pending_batch"]["batch_id"]
        # Change the current approved version while retaining the original grant;
        # recovery must finish its frozen baseline instead of silently switching.
        approve(scope, version="new-approved-critic")
        if revoked_partition == "source_change":
            entries = json.loads(manifest.read_text())
            for entry in entries["policies"]:
                if entry["version"] == "approved-critic":
                    entry["status"] = "revoked"
            manifest.write_text(json.dumps(entries))
            blocked = consumer.consume_learning_feedback(**config)
            assert blocked["replanning_training"]["reason"] == "baseline_policy_unavailable"
            aborted = source.store.state(scope)["replanning_learning"]
            assert aborted["pending_batch"] is None
            assert aborted["last_aborted_batch"] == {
                "batch_id": frozen_batch,
                "reason": "baseline_policy_unavailable",
            }
            assert len(updates) == 1
        manifest_bytes = manifest.read_bytes()
    report = consumer.consume_learning_feedback(**config)
    if revoked_partition == "training":
        assert len(computed_versions) == 2 and computed_versions[0] == computed_versions[1]
    elif revoked_partition == "source_change":
        assert len(computed_versions) == 2 and computed_versions[0] != computed_versions[1]
    assert report["updated"] is True
    assert report["replanning_training"]["status"] == "CANDIDATE"
    state = source.store.state(scope)
    native, candidate = state["replanning_learning"], state["replanning_learning"]["candidate"]
    assert candidate["purpose"] == "replanning"
    assert candidate["stage"] == "shadow" and candidate["acceptance"] == "BLOCKED"
    assert not state.get("active_policy") and not state.get("candidate")
    assert not state["window"] and not state["holdout"]
    assert native["pending_batch"] is None
    assert native["training_ack"] == {
        "batch_id": candidate["batch_id"],
        "version": candidate["version"],
    }
    assert native["trained_sample_ids"] == [training["event_id"]]
    assert set(candidate["training_task_ids"]).isdisjoint(candidate["holdout"]["task_ids"])
    assert candidate["holdout"]["count"] == consumer.MIN_EVALUATION
    assert candidate["holdout"]["measured"] is True
    assert candidate["holdout"]["release_authorized"] is False
    assert candidate["holdout"]["policy_value_estimate"] is None
    assert candidate["holdout"]["candidate"]["root_count"] == consumer.MIN_EVALUATION
    assert candidate["numerical_health"]["minimum_logged_propensity"] is None
    assert candidate["experiment"]["configuration"]["torch_version"] == str(torch.__version__)
    assert candidate["experiment"]["configuration"]["objective"] == "observed_action_bce_v1"
    assert candidate["experiment"]["baseline_policy"]["policy_version"] == (
        "new-approved-critic" if revoked_partition == "source_change" else "approved-critic"
    )
    assert all(
        len(ref["sample_sha256"]) == 64
        for ref in candidate["source_manifest"] + candidate["evaluation_source_manifest"]
    )
    assert weights.read_bytes() == baseline_bytes and manifest.read_bytes() == manifest_bytes

    # A new LearningStore instance reads the same control record and ACK.
    from app.infrastructure.neuro_learning import LearningStore

    reopened = LearningStore(source.store._factory)
    monkeypatch.setattr(consumer, "get_learning_store", lambda: reopened)
    assert consumer.consume_learning_feedback(**config)["updated"] is False
    assert updates == ["replanning"] * (1 if revoked_partition == "evaluation" else 2)
    assert (
        reopened.state(scope)["replanning_learning"]["candidate"]["version"] == candidate["version"]
    )
    cached = policy_nn.load_learned_policy(scope, candidate, purpose="replanning")
    assert cached is not None

    row = training if revoked_partition == "training" else heldout[0]
    identity = {key: row["extra"][key] for key in ("user_id", "tenant_id", "mod_id")}
    if revoked_partition == "source_change":
        # Normal saves preserve sealed evidence. Corrupt the actual SQL source
        # to exercise fail-closed readback without weakening that write guard.
        with source.runtime.actor.factory.begin() as db:
            record = db.get(AgentRunRecord, row["extra"]["run_id"])
            payload = json.loads(record.payload_json)
            assert payload["metadata"].pop("replanning_local_outcomes")
            record.payload_json = json.dumps(payload)
        assert (
            "replanning_local_outcomes"
            not in source.repository.get(row["extra"]["run_id"]).metadata
        )
    else:
        assert service.revoke_learning_evidence(
            identity=identity, event_id=row["event_id"], reason="source_withdrawn"
        )["ok"]
    # Cache hits must reread the actual SQL tombstone before the next tick.
    assert policy_nn.load_learned_policy(scope, candidate, purpose="replanning") is None
    consumer.consume_learning_feedback(**config)
    invalid = reopened.state(scope)["replanning_learning"]["candidate"]
    assert invalid["stage"] == "invalidated" and invalid["lineage_status"] == "INVALID"
    assert invalid["acceptance"] == "BLOCKED"
    assert not reopened.state(scope).get("active_policy")
    assert updates == ["replanning"] * (1 if revoked_partition == "evaluation" else 2)
    assert weights.read_bytes() == baseline_bytes and manifest.read_bytes() == manifest_bytes


def test_selected_action_metrics_do_not_infer_unexecuted_outcomes(
    local_replanning_sources, approved_models
):
    source = local_replanning_sources
    row = source.build(holdout=False)
    torch, approve = approved_models
    scope = scope_for(row["extra"])
    approve(scope)
    model = policy_nn.get_policy(scope=scope, purpose="replanning")
    original = policy_nn.observed_replanning_metrics(model, [row])
    index = model.model_spec["action_space"].index(row["action"])
    with torch.no_grad():
        for other in range(len(model.model_spec["action_space"])):
            if other != index:
                model.net[-1].bias[other] = 100
    changed = policy_nn.observed_replanning_metrics(model, [row])
    assert original == changed
    assert original["available"] is True
    assert original["count"] == original["root_count"] == 1
    assert original["action_coverage"][row["action"]]["count"] == 1
    assert len(original["unobserved_actions"]) == 4
    unknown = copy.deepcopy(row)
    unknown["success"] = None
    unknown["extra"]["replanning_experience"]["local_outcome"].update(
        status="unknown", independent=False, success=None, evidence_sha256=None
    )
    assert policy_nn.replanning_local_label(unknown) is None
    assert policy_nn.observed_replanning_metrics(model, [unknown])["available"] is False
