"""XCAGI LangGraph workflow runtime — LG-W1-T3.

``XCAGILangGraphRuntime`` is the self-contained LangGraph graph executor. It
implements the application ``WorkflowRuntime`` port purely on top of the vendored
``StateGraph`` (``langgraph.graph.state``): a ``PlanGraph`` is compiled into a
``StateGraph`` whose nodes execute business tools through the ``ToolDispatcher``,
accumulate ``node_outputs`` / ``workflow_trace`` / ``workflow_status`` via proper
channels/reducers (never bare ``LastValue`` for accumulators), emit
``state.update`` events, honour ``depends_on`` + ``branches`` / ``next``, retry
with failure short-circuit, and produce ``WorkflowRunResult`` /
``NodeExecutionResult`` from the final graph state.

It is the sole workflow graph executor. Checkpoint-based ``resume_run`` rebuilds
the graph from a ``CheckpointStore`` snapshot and skips executed nodes;
``replay_run`` reconstructs results without re-executing. Model planning happens
before execution; this runtime executes the validated persisted plan and never
runs a second model-directed tool loop. A tool registry is accepted for action
and parameter validation.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Iterator

from langgraph.graph.state import END, START, StateGraph

from app.application.workflow.ports import StateEventPublisher, WorkflowRuntime
from app.application.workflow.workflow_types import (
    StateSchema,
    WorkflowNode,
)
from app.infrastructure.workflow.langgraph_assert import assert_vendored_sources

logger = logging.getLogger(__name__)

# Fail-closed boot gate: every langgraph module must resolve to the vendored
# packages with the package-specific pinned PROVENANCE, or this
# runtime refuses to start instead of silently running on a PyPI distribution.
assert_vendored_sources()

__all__ = ["END", "START", "StateGraph", "XCAGILangGraphRuntime"]


def summary_runtime() -> Any:
    """Native context for the pinned LangChain summarization middleware."""
    from langgraph.runtime import Runtime

    return Runtime(context=None)


def _merge_dict(a: dict[str, Any] | None, b: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(a or {})
    out.update(dict(b or {}))
    return out


# Internal bookkeeping channels the runtime owns; schema-declared keys that
# collide with these are never emitted as schema writes to avoid clobbering.
_INTERNAL_CHANNELS = frozenset(
    {
        "node_outputs",
        "workflow_trace",
        "workflow_status",
        "executed",
        "blocked",
        "results",
        "failure",
        "message",
        "next_node",
        "node_statuses",
        "dependency_decisions",
    }
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _summarize_output(output: dict[str, Any]) -> str:
    text = output.get("message") or output.get("error") or output.get("output") or ""
    return str(text)[:200]


class _ReadersWriterGate:
    """Readers–writer execution gate controlling node concurrency.

    Readers — host-verified, low-risk, idempotent read-only calls — may run concurrently
    with one another. Writers — every other call — hold
    exclusive access and never overlap any other node. When ``parallel=False``
    every node is treated as a writer so the whole graph is serialized.
    """

    def __init__(
        self,
        parallel: bool,
        max_readers: int | None = None,
        *,
        resource_parallel_node_ids: frozenset[str] = frozenset(),
    ) -> None:
        self._parallel = parallel
        self._resource_parallel_node_ids = resource_parallel_node_ids
        if max_readers is None:
            try:
                max_readers = int(os.environ.get("XCAGI_PLAN_PARALLEL_MAX") or "4")
            except ValueError:
                max_readers = 4
        self._max_readers = max(1, min(32, int(max_readers)))
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._writers_waiting = 0

    @staticmethod
    def is_reader(node: WorkflowNode) -> bool:
        from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

        spec = get_tool_action_spec(node.tool_id, node.action)
        return (
            node.idempotent is True
            and node.risk == "low"
            and spec is not None
            and spec.idempotent is True
            and spec.risk == "low"
            and spec.is_read_only_call(node.params)
        )

    def _is_exclusive(self, node: WorkflowNode) -> bool:
        if not self._parallel:
            return True
        if node.node_id in self._resource_parallel_node_ids:
            # Only the Agent host sets these IDs after per-step authorization.
            # The existing scheduler selected a conflict-free wave, and the
            # original tool boundary still obtains its durable SQL claim.
            return False
        return not self.is_reader(node)

    @contextlib.contextmanager
    def execution(self, node: WorkflowNode) -> Iterator[None]:
        exclusive = self._is_exclusive(node)
        if exclusive:
            self._acquire_writer()
        else:
            self._acquire_reader()
        try:
            yield
        finally:
            if exclusive:
                self._release_writer()
            else:
                self._release_reader()

    def _acquire_reader(self) -> None:
        with self._cond:
            while self._writer or self._writers_waiting or self._readers >= self._max_readers:
                self._cond.wait()
            self._readers += 1

    def _release_reader(self) -> None:
        with self._cond:
            self._readers -= 1
            self._cond.notify_all()

    def _acquire_writer(self) -> None:
        with self._cond:
            self._writers_waiting += 1
            try:
                while self._writer or self._readers:
                    self._cond.wait()
                self._writer = True
            finally:
                self._writers_waiting -= 1

    def _release_writer(self) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()


_construction_module = importlib.import_module("app.infrastructure.workflow.langgraph_construction")
_execution_module = importlib.import_module("app.infrastructure.workflow.langgraph_execution")
if TYPE_CHECKING:
    from app.infrastructure.workflow.langgraph_construction import LangGraphConstructionMixin
    from app.infrastructure.workflow.langgraph_execution import LangGraphExecutionMixin
else:
    LangGraphConstructionMixin = _construction_module.LangGraphConstructionMixin
    LangGraphExecutionMixin = _execution_module.LangGraphExecutionMixin


class XCAGILangGraphRuntime(LangGraphConstructionMixin, LangGraphExecutionMixin, WorkflowRuntime):
    """LangGraph-backed ``WorkflowRuntime`` executing plans via a vendored StateGraph."""

    def __init__(
        self,
        tool_dispatcher: Any | None = None,
        state_event_publisher: StateEventPublisher | None = None,
        state_schema: StateSchema | None = None,
        native_checkpointer: Any | None = None,
        thread_id: str = "",
    ) -> None:
        if (native_checkpointer is None) != (not thread_id):
            raise ValueError("原生检查点必须绑定持久线程标识")
        self._dispatch: Any = tool_dispatcher or _default_dispatcher
        self._publisher: StateEventPublisher | None = state_event_publisher
        self._state_schema: StateSchema | None = state_schema
        self._callback: Any = None
        self._dependency_provider: Any = None
        self._native_checkpointer = native_checkpointer
        self._thread_id = thread_id

    def configure_dependencies(
        self,
        provider: Callable[[], dict[str, Any]],
        *,
        parallel_writers: frozenset[str] = frozenset(),
        budget_refusal: Callable[[str], bool] | None = None,
    ) -> None:
        self._dependency_provider = provider
        self._resource_parallel_node_ids = parallel_writers
        self._budget_refusal = budget_refusal

    # -- StateGraph construction -----------------------------------------------


def _default_dispatcher(tool_id: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "success": False,
        "message": f"未接线 dispatcher: {tool_id}.{action}",
    }
