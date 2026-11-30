"""Compose the existing employee, GitHub and audit components through LangGraph."""

from __future__ import annotations

import json
import hashlib
import os
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import case, text, update
from sqlalchemy.exc import IntegrityError

from modstore_server.customer_service_tools import json_dumps, json_loads
from modstore_server.integrations.repository_packages import load_repository_module
from modstore_server.models import RetortEvolutionRun, get_engine, get_session_factory
from modstore_server.operational_errors import RECOVERABLE_ERRORS

TERMINAL = {"completed", "rejected", "failed", "cancelled", "customer_impact_rejected"}


def catalog():
    root = Path(
        os.environ.get("XCMAX_MONOREPO_ROOT") or Path(__file__).resolve().parents[3]
    )
    return json.loads((root / "FHD/config/audit_benchmark_ssot.json").read_text())


@contextmanager
def checkpoint():
    dsn = os.environ.get("MODSTORE_RETORT_CHECKPOINT_DSN", "")
    if dsn.startswith("postgresql://"):
        from langgraph.checkpoint.postgres import PostgresSaver

        with PostgresSaver.from_conn_string(dsn) as saver:
            saver.setup()
            yield saver
    elif dsn.startswith("sqlite:///"):
        from langgraph.checkpoint.sqlite import SqliteSaver

        with SqliteSaver.from_conn_string(dsn.removeprefix("sqlite:///")) as saver:
            yield saver
    else:
        raise ValueError(
            "Retort 持久流程尚未配置；请选择已有 PostgreSQL 或隔离验收数据库"
        )


@contextmanager
def run_lock(request_id):
    """Use native database session locks; local SQLite uses the filelock package."""
    key = "retort:" + str(UUID(request_id))
    engine = get_engine()
    if engine.dialect.name == "sqlite":
        from filelock import FileLock

        with FileLock(
            str(engine.url.database) + "." + key.replace(":", "-") + ".lock", timeout=0
        ):
            yield
        return
    with engine.connect() as connection:
        if engine.dialect.name == "postgresql":
            acquire, release = (
                "pg_try_advisory_lock(hashtextextended(:key, 0))",
                "pg_advisory_unlock(hashtextextended(:key, 0))",
            )
        elif engine.dialect.name in {"mysql", "mariadb"}:
            acquire, release = "GET_LOCK(:key, 0)", "RELEASE_LOCK(:key)"
        else:
            raise ValueError("该数据库尚未提供可验证的跨进程执行锁")
        if not connection.execute(text("SELECT " + acquire), {"key": key}).scalar():
            raise ValueError("该任务正在另一执行节点处理中")
        try:
            yield
        finally:
            connection.execute(text("SELECT " + release), {"key": key})


def create_run(
    request,
    actor_id,
    *,
    customer_feedback=None,
    training_candidate=None,
    life_reflection=None,
    _session=None,
):
    contract = load_repository_module("retort_engine.evolution_contract")
    protocol = contract.freeze_request(request, catalog())
    from modstore_server.customer_ticket_github import configuration

    if protocol["repository"] != configuration()["repository"]:
        raise ValueError("改进任务只能使用已绑定的共享产品仓库")
    source = customer_feedback or training_candidate or {}
    lifecycle = (source.get("growthbook") or {}).get("lifecycle") or {}
    from modstore_server.retort_experiment_surfaces import (
        surface_identity,
        surface_lock_name,
    )

    surface_lock = (
        run_lock(str(uuid5(NAMESPACE_URL, surface_lock_name(lifecycle))))
        if lifecycle
        else nullcontext()
    )
    with (
        surface_lock,
        nullcontext(_session)
        if _session is not None
        else get_session_factory()() as db,
    ):
        previous = db.get(RetortEvolutionRun, protocol["request_id"])
        if previous:
            if (
                previous.user_id != actor_id
                or json_loads(previous.protocol_json, {}) != protocol
                or json_loads(previous.effects_json, {}).get("customer_feedback")
                != customer_feedback
                or json_loads(previous.effects_json, {}).get("training_candidate")
                != training_candidate
                or json_loads(previous.effects_json, {}).get("life_reflection")
                != life_reflection
            ):
                raise ValueError("相同请求编号已绑定其他任务")
            return previous.id
        if lifecycle:
            active = db.query(RetortEvolutionRun).filter(
                RetortEvolutionRun.status.notin_(TERMINAL)
            )
            for other in active:
                effects = json_loads(other.effects_json, {})
                prior = (
                    effects.get("customer_feedback")
                    or effects.get("training_candidate")
                    or {}
                )
                prior_lifecycle = (prior.get("growthbook") or {}).get("lifecycle") or {}
                if prior_lifecycle and surface_identity(
                    prior_lifecycle
                ) == surface_identity(lifecycle):
                    raise ValueError("experiment_surface_already_reserved")
        row = RetortEvolutionRun(
            id=protocol["request_id"],
            user_id=actor_id,
            protocol_json=json_dumps(protocol),
            effects_json=json_dumps(
                {
                    key: value
                    for key, value in {
                        "customer_feedback": customer_feedback,
                        "training_candidate": training_candidate,
                        "life_reflection": life_reflection,
                    }.items()
                    if value
                }
            ),
        )
        db.add(row)
        if _session is not None:
            # The life state CAS and this original Retort row commit together.
            # Integrity errors belong to that caller's transaction/retry.
            db.flush()
            return row.id
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            previous = db.get(RetortEvolutionRun, protocol["request_id"])
            if (
                previous is None
                or previous.user_id != actor_id
                or json_loads(previous.protocol_json, {}) != protocol
                or json_loads(previous.effects_json, {}).get("customer_feedback")
                != customer_feedback
                or json_loads(previous.effects_json, {}).get("training_candidate")
                != training_candidate
                or json_loads(previous.effects_json, {}).get("life_reflection")
                != life_reflection
            ):
                raise ValueError("相同请求编号已绑定其他任务") from None
            return previous.id
        return row.id


def _verify_host_replanning_sources(protocol):
    # Reuse the installed host's original SQL reader. A service without that
    # reader/source remains blocked; a static dataset digest is not a readback.
    from app.application.replanning_evolution import verify_replanning_protocol_sources

    verify_replanning_protocol_sources(protocol)


def _run_host_replanning_tick():
    from app.application.replanning_evolution import run_replanning_candidate_tick
    from app.infrastructure.neuro_learning import get_learning_store

    return run_replanning_candidate_tick(
        store=get_learning_store(), max_seconds=60, max_candidates=1
    )


def _optimize_host_replanning(request_id, configured, source_sha):
    """Consume the original host SQL attempt; never start a second GEPA path."""
    from modstore_server.retort_github_workspace import _load, _save

    _, effects = _load(request_id)
    if source := effects.get("training_candidate"):
        # A submitted candidate already freezes its own replacement and source.
        # Global RSI configuration cannot replace it with a different surface.
        return {
            "engine": "gepa",
            "surface": source["surface"],
            "status": "awaiting_source_change_approval",
            "automatically_applied": False,
        }

    _verify_host_replanning_sources(configured)
    module = load_repository_module("retort_engine.evolution_optimizer")
    seed = module.replanning_seed(configured, source_sha=source_sha)
    identity = hashlib.sha256(
        json.dumps(
            {"protocol": configured, "seed": seed},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()
    observed = _run_host_replanning_tick()
    if observed.get("candidate_id") != identity or observed.get("stage") not in {
        "candidate_for_review",
        "no_verified_improvement",
    }:
        return {
            "engine": "gepa",
            "surface": "replanning_strategy",
            "status": "blocked",
            "reason": observed.get("reason", "original_host_attempt_unavailable"),
            "automatically_applied": False,
        }
    result = observed["result"]
    _verify_host_replanning_sources(configured)
    _save(
        request_id,
        replanning_optimization={
            "candidate_id": identity,
            "stage": "measured",
            "protocol": configured,
            "result": result,
        },
    )
    return result


class ComponentPorts:
    def __init__(self, request_id):
        self.request_id = request_id

    def plan(self, protocol):
        from modstore_server.retort_customer_feedback import (
            approval_policy,
            private_approval_context,
        )

        module = load_repository_module("retort_engine.models")
        tasks = [
            module.ImprovementTask(
                f"{protocol['request_id']}:{item['id']}",
                item["requirement"],
                item["domain_id"],
                protocol["goal"],
                "优先迁移成熟组件，在原员工工作空间完成改造并提交证据。",
                item["requirement"],
                "fhd-core-maintainer",
                "P1",
            ).to_dict()
            for item in protocol["criteria"]
        ]
        sources = protocol["references"]
        feedback = private_approval_context(self.request_id)
        policy = approval_policy(self.request_id)
        from modstore_server.retort_training_candidates import training_plan

        training = training_plan(self.request_id)
        from modstore_server.xiaoc_life_evolution import private_source

        reflection = private_source(self.request_id)
        return {
            **({"private_life_reflection": reflection} if reflection else {}),
            **({"private_customer_feedback": feedback} if feedback else {}),
            **({"feedback_policy": policy} if policy else {}),
            "prior_outcomes": outcome_knowledge(limit=5),
            "tasks": tasks,
            "sources": sources,
            "public_title": protocol["title"],
            "public_body": protocol["goal"]
            + "\n\n验收要求：\n"
            + "\n".join(
                f"- {item['id']}: {item['requirement']}"
                for item in protocol["criteria"]
            )
            + "\n\n参考：\n"
            + "\n".join(f"- {s['url']} @ {s['source_commit']}" for s in sources)
            + "\n\n测试协议："
            + protocol["protocol_digest"]
            + training,
        }

    def optimize(self, protocol, plan):
        if plan.get("private_life_reflection"):
            # Optional RSI has no approved engineering lease yet. The original
            # frozen plan can be reviewed without starting another paid model.
            return {
                "engine": "gepa",
                "status": "awaiting_approved_experiment_budget",
                "automatically_applied": False,
            }
        path = os.environ.get("MODSTORE_RETORT_RSI_PROTOCOL", "")
        if not path:
            return {
                "engine": "gepa",
                "status": "awaiting_measured_baseline",
                "automatically_applied": False,
            }
        surface = None
        try:
            configured = json.loads(Path(path).read_bytes())
            surface = configured.get("surface")
            if surface == "replanning_strategy":
                # The existing authorization binds this exact source patch and
                # measured proposal. Host checks/permissions are never components.
                return _optimize_host_replanning(
                    self.request_id, configured, protocol["source_sha"]
                )
            module = load_repository_module("retort_engine.evolution_optimizer")
            return module.optimize_protocol(
                Path(path), seed={"plan": plan["public_body"]}, reflection_lm=reflect
            )
        except RECOVERABLE_ERRORS as exc:
            # RSI is auxiliary: retain the original plan and expose the failed
            # experiment at approval, without publishing an unmeasured proposal.
            return {
                "engine": "gepa",
                "status": "experiment_failed",
                **({"surface": surface} if surface == "replanning_strategy" else {}),
                "error_type": type(exc).__name__,
                "automatically_applied": False,
            }

    def dispatch(self, state):
        from modstore_server.retort_customer_feedback import check_dispatch
        from modstore_server.retort_github_workspace import begin_dispatch
        from modstore_server.xiaoc_life_evolution import (
            check_dispatch as check_life_dispatch,
        )

        if (state.get("optimization") or {}).get("surface") == "replanning_strategy":
            from modstore_server.retort_github_workspace import _load

            _, effects = _load(self.request_id)
            if effects.get("training_candidate"):
                raise ValueError("replanning dispatch cannot replace a frozen training candidate")
            attempt = effects.get("replanning_optimization") or {}
            if (
                attempt.get("stage") != "measured"
                or attempt.get("result") != state["optimization"]
            ):
                raise ValueError(
                    "replanning dispatch lacks its measured original attempt"
                )
            _verify_host_replanning_sources(attempt["protocol"])
        check_dispatch(self.request_id, state)
        check_life_dispatch(self.request_id, state)
        return begin_dispatch(self.request_id, state)

    def collect(self, state):
        from modstore_server.retort_github_workspace import collect_execution

        return collect_execution(self.request_id)

    def verify(self, state):
        from modstore_server.retort_github_workspace import verify_execution

        return verify_execution(self.request_id, state)

    def delivery(self, state):
        from modstore_server.retort_delivery import collect_delivery
        from modstore_server.retort_training_candidates import (
            verify_host_training_source,
        )

        result = collect_delivery(state)
        if result.get("status") == "deployment_verified":
            try:
                source = verify_host_training_source(self.request_id, result.get("release_sha"))
            except ValueError:
                return {
                    "status": "waiting_delivery",
                    "reason": "training_host_release_source_changed",
                }
            if source is not None:
                result["host_decomposition_source"] = source
        return result

    def impact(self, state):
        if (state.get("optimization") or {}).get("surface") == "replanning_strategy":
            # A host source release is not a GrowthBook employee exposure. Keep
            # the original workflow waiting for the independently signed host
            # acceptance originals instead of converting replay scores to lift.
            return {
                "status": "waiting_customer_impact",
                "reason": "independent_host_replanning_acceptance_required",
                "source": "autonomy_operating_gate:replanning-evolution",
                "release_sha": state.get("delivery", {}).get("release_sha"),
                "verified_at": None,
            }
        from modstore_server.retort_customer_feedback import read_impact
        from modstore_server.retort_training_candidates import read_training_impact
        from modstore_server.workflow_customer_feedback import customer_refund_impact

        return (
            customer_refund_impact(self.request_id, state)
            or read_training_impact(self.request_id, state)
            or read_impact(self.request_id, state["delivery"], state=state)
        )

    def recover(self, state):
        from modstore_server.retort_feedback_recovery import recover_release

        self.remember(state)
        policy = (
            state.get("plan", {}).get("feedback_policy", {}).get("growthbook") or {}
        )
        experiment = {}
        if policy.get("lifecycle"):
            from modstore_server.retort_feedback_experiments import advance_experiment

            experiment = advance_experiment(
                self.request_id, state["delivery"], state=state, reject=True
            )
        result = recover_release(self.request_id, state)
        if experiment and experiment.get("status") not in {"measured", "withdrawn"}:
            result = {
                "status": "waiting_recovery",
                "reason": "experiment_withdrawal_unverified",
                "release_recovery": result,
                "experiment": experiment,
            }
        self.remember({**state, "recovery": result})
        return result

    def remember(self, state):
        if (state.get("optimization") or {}).get(
            "surface"
        ) == "replanning_strategy" and state.get("impact", {}).get("status") not in {
            "customer_impact_verified",
            "customer_impact_rejected",
        }:
            raise ValueError(
                "independent host replanning impact is required before success memory"
            )
        rejected = state.get("impact", {}).get("status") == "customer_impact_rejected"
        knowledge = {
            "request_id": self.request_id,
            "protocol": state["protocol"],
            "verification": state["verification"],
            "delivery": state["delivery"],
            "approval": state["approval"],
            "plan": state["plan"],
            "optimization": state["optimization"],
            "evidence_verified": True,
            "scope": (
                "rejected_shared_host_delivery"
                if rejected
                else "accepted_shared_host_delivery"
            ),
            "outcome": "rejected" if rejected else "accepted",
            "recovery": state.get("recovery", {}),
        }
        if state.get("impact"):
            knowledge["customer_impact"] = state["impact"]
        with get_session_factory()() as db:
            row = db.get(RetortEvolutionRun, self.request_id)
            row.knowledge_json = json_dumps(knowledge)
            db.commit()
        return {
            "request_id": self.request_id,
            "recorded": True,
            "evidence_verified": True,
        }


def advance_run(request_id, *, approval=None, ports=None):
    from langgraph.types import Command

    workflow = load_repository_module("retort_engine.evolution_workflow")
    with run_lock(request_id), checkpoint() as saver:
        with get_session_factory()() as db:
            row = db.get(RetortEvolutionRun, request_id)
            if row is None:
                raise ValueError("改进任务不存在")
            if row.status in TERMINAL:
                if approval is not None:
                    raise ValueError("该任务已经结束，不能重复批准")
                return json_loads(row.snapshot_json, {})
            protocol = json_loads(row.protocol_json, {})
            sources = json_loads(row.effects_json, {})
            customer_feedback = bool(
                sources.get("customer_feedback") or sources.get("training_candidate")
            )
            recheck = row.status == "impact_recheck"
        graph = workflow.build_evolution_graph(
            ports or ComponentPorts(request_id), saver
        )
        config = {"configurable": {"thread_id": request_id}}
        before = graph.get_state(config)
        if recheck and before.values.get("status") == "completed":
            # Revisit only the impact/recovery tail using the original persisted
            # delivery and approvals. Planning, execution and release are not replayed.
            graph.update_state(config, {"status": "delivered"}, as_node="delivery")
            before = graph.get_state(config)
        pauses = [i.value for task in before.tasks for i in task.interrupts]
        if approval is not None:
            if (
                len(pauses) != 1
                or pauses[0].get("kind") not in {"dispatch_approval", "acceptance"}
                or approval.get("digest") != pauses[0].get("digest")
            ):
                raise ValueError("审批内容已变化，请刷新证据后重新审阅")
            value = Command(resume=approval)
        elif pauses and pauses[0].get("kind") in {
            "execution",
            "delivery",
            "customer_impact",
            "recovery",
        }:
            value = Command(resume={"poll": True})
        elif pauses:
            snapshot = _snapshot(before)
            _project(request_id, snapshot)
            return snapshot
        else:
            value = (
                {"protocol": protocol, "has_customer_feedback": customer_feedback}
                if not before.values
                else None
            )
        try:
            graph.invoke(value, config, durability="sync")
            snapshot = _snapshot(graph.get_state(config))
            _project(request_id, snapshot)
            return snapshot
        except RECOVERABLE_ERRORS as exc:
            snapshot = _snapshot(graph.get_state(config))
            from httpx import HTTPError

            error = (
                "连接状态未确认，保留任务等待核对"
                if isinstance(exc, HTTPError)
                else str(exc)[:1000]
            )
            _project(request_id, snapshot, error)
            raise


def _snapshot(state):
    return {
        **state.values,
        "pending": [i.value for task in state.tasks for i in task.interrupts],
    }


def _project(request_id, snapshot, error=""):
    with get_session_factory()() as db:
        status = snapshot.get("status", "created")
        db.execute(
            update(RetortEvolutionRun)
            .where(RetortEvolutionRun.id == request_id)
            .values(
                snapshot_json=json_dumps(snapshot),
                # The original customer can reopen after impact was read but
                # before this projection. A stale completion must not lose that
                # transaction's durable request to revisit the impact tail.
                status=(
                    case(
                        (
                            RetortEvolutionRun.status == "impact_recheck",
                            "impact_recheck",
                        ),
                        else_=status,
                    )
                    if status == "completed"
                    else status
                ),
                error=error,
                updated_at=datetime.now(UTC),
            )
        )
        db.commit()


def reflect(messages, *, max_tokens=4096):
    from modstore_server.runtime_async import run_coro_sync
    from modstore_server.services.llm import (
        chat_dispatch_via_platform_only,
        resolve_platform_bench_llm,
    )

    provider, model = resolve_platform_bench_llm()
    if not provider or not model:
        raise ValueError("RSI 辅助实验尚未绑定平台模型")
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    return run_coro_sync(
        chat_dispatch_via_platform_only(
            provider, model, messages, max_tokens=max_tokens
        )
    )


def tick():
    if not os.environ.get("MODSTORE_RETORT_CHECKPOINT_DSN"):
        return {"processed": 0, "reason": "not_configured"}
    from modstore_server.workflow_customer_feedback import (
        request_customer_refund_rechecks,
    )

    request_customer_refund_rechecks()
    # Completed training runs still need the original impact/compensation tail
    # when real post-rollout observations trip the existing stop-loss guard.
    from modstore_server.retort_training_candidates import (
        request_postpromotion_regression_rechecks,
    )

    request_postpromotion_regression_rechecks()
    with get_session_factory()() as db:
        ids = [
            r.id
            for r in db.query(RetortEvolutionRun)
            .filter(RetortEvolutionRun.status.notin_(TERMINAL))
            .order_by(RetortEvolutionRun.updated_at)
            .limit(10)
        ]
    errors = []
    for request_id in ids:
        try:
            advance_run(request_id)
        except RECOVERABLE_ERRORS as exc:
            errors.append({"request_id": request_id, "error": type(exc).__name__})
    return {"processed": len(ids), "errors": errors}


def outcome_knowledge(limit=8):
    """Only structured, release-bound results enter the next decision; no customer text."""
    with get_session_factory()() as db:
        records = [
            json_loads(r.knowledge_json, {})
            for r in db.query(RetortEvolutionRun)
            .order_by(RetortEvolutionRun.updated_at.desc())
            .limit(max(1, min(int(limit), 50)))
            if json_loads(r.knowledge_json, {}).get("evidence_verified") is True
            and json_loads(r.knowledge_json, {}).get("delivery", {}).get("status")
            == "deployment_verified"
            and (
                r.status == "completed"
                or json_loads(r.knowledge_json, {})
                .get("customer_impact", {})
                .get("status")
                == "customer_impact_rejected"
            )
        ]
    return [
        {
            "request_id": r["request_id"],
            "goal": r["protocol"]["goal"],
            "criteria": r["protocol"]["criterion_ids"],
            "verification": r["verification"],
            "delivery": r["delivery"],
            "sources": r["protocol"]["references"],
            "scope": r["scope"],
            "outcome": r.get("outcome", "accepted"),
            "customer_impact": {
                key: value
                for key, value in r.get("customer_impact", {}).items()
                if key
                in {"status", "reason", "release_sha", "experiment", "commercial"}
            },
            "recovery_status": r.get("recovery", {}).get("status", "not_required"),
        }
        for r in records
    ]


def accepted_knowledge(limit=8):
    return [row for row in outcome_knowledge(limit) if row["outcome"] == "accepted"]
