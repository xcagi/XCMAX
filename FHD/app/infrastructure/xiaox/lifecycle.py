"""Persist Codex lifecycle observations in the original run, without scheduling work."""

from __future__ import annotations

import copy
from typing import Any, NoReturn

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

PROTOCOL = "xiaox.lifecycle.v1"
METHODS = frozenset({"turn/started", "turn/completed", "item/started", "item/completed"})
_TERMINAL = frozenset({"completed", "failed", "interrupted", "declined"})
_ATTEMPT_ADMITTED = "runtime.xiaox.attempt.admitted"
# These SDK ThreadItem variants have no status field. Tool variants do, so a
# malformed raw notification cannot invent their successful completion.
_STATUSLESS_ITEMS = frozenset(
    {
        "agentMessage",
        "contextCompaction",
        "enteredReviewMode",
        "exitedReviewMode",
        "functionCallOutput",
        "hookPrompt",
        "imageView",
        "plan",
        "reasoning",
        "sleep",
        "subAgentActivity",
        "userMessage",
        "webSearch",
    }
)


class RuntimeEventUnchanged(Exception):
    """An existing observation needs no SQL write or repeated public notification."""


def _conflict(message: str) -> NoReturn:
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    raise XiaoxBindingError("runtime_event_conflict", message)


def _identity(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        _conflict("运行事件缺少有效的原生身份")
    return value


def _event_fact(event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    method = event.get("method")
    if method not in METHODS:
        _conflict("不支持的运行生命周期事件")
    thread, turn = _identity(event.get("thread_id")), _identity(event.get("turn_id"))
    payload = event.get("payload", {})
    if not isinstance(payload, dict):
        _conflict("运行事件内容无效")
    if payload.get("threadId", thread) != thread or payload.get("turnId", turn) != turn:
        _conflict("运行事件的内外身份不一致")
    item_event = method.startswith("item/")
    native = payload.get("item" if item_event else "turn", {})
    if not isinstance(native, dict):
        _conflict("运行事件的原生记录无效")
    native = copy.deepcopy(native)
    item_id = _identity(event.get("item_id") or native.get("id")) if item_event else ""
    if item_event and payload.get("itemId", item_id) != item_id:
        _conflict("运行事件的条目标识不一致")
    if native.get("id", item_id if item_event else turn) != (item_id if item_event else turn):
        _conflict("运行事件的原生记录身份不一致")
    kind = _identity(native.get("type")) if item_event else "turn"
    native_status = native.get("status")
    if "status" not in native and kind in _STATUSLESS_ITEMS:
        native_status = "inProgress" if method.endswith("/started") else "completed"
    if (
        not isinstance(native_status, str)
        or native_status not in {"inProgress", *_TERMINAL}
        or (method.endswith("/started") and native_status != "inProgress")
        or (method.endswith("/completed") and native_status not in _TERMINAL)
    ):
        _conflict("运行事件状态与生命周期不一致")
    if not item_event and native_status == "declined":
        _conflict("原生轮次状态无效")
    # Normalize optional native fields, but hash the complete original body.
    # A second completion with changed text, tool arguments or output is a
    # conflict even when its status is unchanged. Private bodies are not stored.
    native.update(id=item_id if item_event else turn, status=native_status)
    fact = {
        "protocol": PROTOCOL,
        "method": method,
        "thread_id": thread,
        "turn_id": turn,
        "item_id": item_id or None,
        "item_type": kind if item_event else None,
        "status": native_status,
        "receipt_digest": canonical_digest(native),
    }
    if kind == "mcpToolCall":
        fact.update(
            tool_id=str(native.get("server") or "")[:128],
            action=str(native.get("tool") or "")[:128],
        )
    return fact, native


def begin_runtime_attempt(
    run: Any, metadata: dict[str, Any], *, generation: int, host_attempt: int
) -> None:
    """Fence the host intent before the SDK can call back with a tool request."""
    _admit_runtime_attempt(metadata, generation=generation, host_attempt=host_attempt)
    run.add_event(
        _ATTEMPT_ADMITTED,
        data={"generation": generation, "host_attempt": host_attempt},
    )


def _admit_runtime_attempt(metadata: dict[str, Any], *, generation: int, host_attempt: int) -> None:
    """Share dispatch-intent admission with the original SQL history replay."""
    if (
        type(generation) is not int
        or generation < 1
        or metadata.get("generation") != generation
        or type(host_attempt) is not int
        or host_attempt < 1
    ):
        _conflict("宿主轮次意图与原运行授权不一致")
    prior = metadata.get("runtime_attempt") or {}
    if prior:
        terminal = ((metadata.get("lifecycle") or {}).get("turns") or {}).get(
            prior.get("turn_id")
        ) or {}
        if terminal.get("state") not in _TERMINAL or any(
            terminal.get(key) != prior.get(key) for key in ("generation", "host_attempt")
        ):
            from app.infrastructure.xiaox.binding import XiaoxBindingError

            raise XiaoxBindingError(
                "runtime_event_reconciliation_required", "原 SDK 派发意图尚无确定终态，请核对原回执"
            )
        if prior.get("generation") == generation and host_attempt <= prior["host_attempt"]:
            _conflict("原宿主轮次已经派发，不能重复启动")
    metadata["runtime_attempt"] = {
        "generation": generation,
        "host_attempt": host_attempt,
        "turn_id": "",
    }


def call_origin(metadata: dict[str, Any], *, generation: int) -> dict[str, Any]:
    """Bind the host intent, which may precede observation of the native Turn ID."""
    attempt = metadata.get("runtime_attempt") or {}
    if attempt.get("generation") == generation and metadata.get("thread_id"):
        return {
            "thread_id": metadata["thread_id"],
            "turn_id": attempt.get("turn_id") or "",
            "host_attempt": attempt["host_attempt"],
        }
    turn_id = metadata.get("turn_id")
    turn = ((metadata.get("lifecycle") or {}).get("turns") or {}).get(turn_id) or {}
    if turn.get("generation") == generation and turn.get("state") == "running":
        return {
            "thread_id": turn["thread_id"],
            "turn_id": turn_id,
            "host_attempt": turn["host_attempt"],
        }
    return {}


def _advance_lifecycle(
    metadata: dict[str, Any], fact: dict[str, Any], *, generation: int, host_attempt: int
) -> dict[str, Any]:
    """One reducer serves live observation and the SQL append-only contract."""
    if type(generation) is not int or generation < 1 or metadata.get("generation") != generation:
        _conflict("原运行授权代次已变化")
    if metadata.get("thread_id") != fact["thread_id"]:
        _conflict("运行事件不属于原任务会话")
    if type(host_attempt) is not int or host_attempt < 1:
        _conflict("宿主补偿次数无效")
    attempt = metadata.get("runtime_attempt") or {}
    if attempt and (attempt.get("generation"), attempt.get("host_attempt")) != (
        generation,
        host_attempt,
    ):
        _conflict("运行事件与当前宿主派发意图不一致")
    if attempt.get("turn_id") not in (None, "", fact["turn_id"]):
        _conflict("同一宿主派发意图不能绑定另一个原生轮次")
    ledger = metadata.setdefault("lifecycle", {"version": 1, "sequence": 0, "turns": {}})
    if not isinstance(ledger, dict) or ledger.get("version") != 1:
        _conflict("原运行事件协议版本不受支持")
    turns = ledger["turns"]
    turn_id, item_id = fact["turn_id"], fact["item_id"]
    turn = turns.get(turn_id)
    if turn is None:
        active = turns.get(metadata.get("turn_id")) or {}
        if active.get("state") == "running" and active.get("generation") == generation:
            _conflict("原生轮次尚未结束，不能绑定另一轮次")
        turn = turns[turn_id] = {
            "thread_id": fact["thread_id"],
            "generation": generation,
            "host_attempt": host_attempt,
            "state": "unknown",
            "items": {},
            "seen": {},
        }
        metadata["turn_id"] = turn_id
    elif (turn["thread_id"], turn["generation"], turn["host_attempt"]) != (
        fact["thread_id"],
        generation,
        host_attempt,
    ):
        _conflict("原生轮次不能改变会话、授权代次或宿主补偿身份")
    target: dict[str, Any] = turn
    if item_id is not None:
        target = turn["items"].setdefault(
            item_id, {"type": fact["item_type"], "state": "unknown", "seen": {}}
        )
        if target["type"] != fact["item_type"]:
            _conflict("原生条目身份不能改变类型")
    phase = fact["method"].split("/")[1]
    prior_digest = target["seen"].get(phase)
    if prior_digest is not None:
        if prior_digest != fact["receipt_digest"]:
            _conflict("相同运行事件身份出现不同的原始回执")
        raise RuntimeEventUnchanged
    if phase == "started" and (target["state"] in _TERMINAL or turn["state"] in _TERMINAL):
        raise RuntimeEventUnchanged
    if attempt:
        attempt["turn_id"] = turn_id
        for call in metadata.get("calls", {}).values():
            if (call.get("generation"), call.get("host_attempt"), call.get("thread_id")) == (
                generation,
                host_attempt,
                fact["thread_id"],
            ) and not call.get("turn_id"):
                call["turn_id"] = turn_id
    previous = target["state"]
    target.update(
        state="running" if fact["status"] == "inProgress" else fact["status"],
        native_status=fact["status"],
    )
    target["seen"][phase] = fact["receipt_digest"]
    if item_id is not None and turn["state"] == "unknown":
        turn["state"] = "running"
    ledger["sequence"] += 1
    fact.update(
        sequence=ledger["sequence"],
        previous_status=previous,
        next_status=target["state"],
        generation=generation,
        host_attempt=host_attempt,
    )
    return target


def reduce_runtime_event(
    run: Any, metadata: dict[str, Any], event: dict[str, Any], *, generation: int, host_attempt: int
) -> None:
    """Pure mutation retried only by the existing SQL run CAS boundary."""
    fact, native = _event_fact(event)
    target = _advance_lifecycle(metadata, fact, generation=generation, host_attempt=host_attempt)
    if fact["item_type"] == "mcpToolCall" and fact["method"] == "item/completed":
        arguments = native.get("arguments")
        if isinstance(arguments, dict):
            call_id = arguments.get("call_id")
            call = metadata.get("calls", {}).get(call_id) if isinstance(call_id, str) else None
            if (
                call is not None
                and (
                    call.get("thread_id"),
                    call.get("turn_id"),
                    call.get("generation"),
                    native.get("server"),
                    native.get("tool"),
                )
                == (fact["thread_id"], fact["turn_id"], generation, "xcmax", "execute_action")
                and call.get("fingerprint")
                == canonical_digest(
                    {
                        "tool_id": arguments.get("tool_id"),
                        "action": arguments.get("action"),
                        "params": arguments.get("params"),
                    }
                )
            ):
                # Correlation only: the native item never authorizes a call or
                # changes business execution, accounting or verification facts.
                target["call_id"] = call_id
                fact["call_id"] = call_id
                fact["child_run_id"] = call.get("child_run_id") or None
    run.add_event("runtime.xiaox." + fact["method"].replace("/", "."), data=fact)


def preserve_lifecycle_evidence(run: Any, previous: Any, *, cas: bool) -> None:
    """Ordinary stale saves cannot manufacture or erase native lifecycle history."""
    previous_metadata = previous.metadata.get("xiaox_runtime") or {}
    prior = previous_metadata.get("lifecycle")
    current = (run.metadata.get("xiaox_runtime") or {}).get("lifecycle")

    def lifecycle_event(event: Any) -> bool:
        return bool(event.data.get("protocol") == PROTOCOL or event.event_type == _ATTEMPT_ADMITTED)

    persisted = {event.event_id: event for event in previous.events if lifecycle_event(event)}
    incoming = [event for event in run.events if lifecycle_event(event)]
    if not cas:
        run.events = [
            event
            for event in run.events
            if not lifecycle_event(event) or event.event_id in persisted
        ]
        if prior is None and current is not None:
            run.metadata["xiaox_runtime"].pop("lifecycle", None)
        return
    for event in incoming:
        old = persisted.get(event.event_id)
        if old is not None and event.to_dict() != old.to_dict():
            _conflict("已持久化的运行事件不能改写")
    metadata = run.metadata.get("xiaox_runtime") or {}
    expected = {key: copy.deepcopy(metadata.get(key)) for key in ("thread_id", "generation")}
    expected["runtime_attempt"] = copy.deepcopy(previous_metadata.get("runtime_attempt"))
    expected["turn_id"] = previous_metadata.get("turn_id")
    if prior is not None:
        expected["lifecycle"] = copy.deepcopy(prior)
    for event in incoming:
        if event.event_id in persisted:
            continue
        fact = copy.deepcopy(event.data)
        if event.run_id != run.run_id or fact.get("run_id") != run.run_id:
            _conflict("新增运行事件没有绑定原任务")
        if event.event_type == _ATTEMPT_ADMITTED:
            _admit_runtime_attempt(
                expected, generation=fact.get("generation"), host_attempt=fact.get("host_attempt")
            )
            continue
        method = fact.get("method")
        if method not in METHODS or event.event_type != "runtime.xiaox." + method.replace("/", "."):
            _conflict("新增运行事件没有绑定原任务和原生生命周期")
        native = {"id": fact.get("item_id") or fact.get("turn_id"), "status": fact.get("status")}
        if method.startswith("item/"):
            native["type"] = fact.get("item_type")
        _event_fact({**fact, "payload": {"item" if method.startswith("item/") else "turn": native}})
        digest = fact.get("receipt_digest")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            _conflict("新增运行事件缺少原始回执摘要")
        try:
            target = _advance_lifecycle(
                expected,
                fact,
                generation=fact.get("generation"),
                host_attempt=fact.get("host_attempt"),
            )
        except RuntimeEventUnchanged:
            _conflict("重复原生事件不能再次推进持久版本")
        if any(
            fact.get(key) != event.data.get(key)
            for key in ("sequence", "previous_status", "next_status")
        ):
            _conflict("原生状态转换与原始事件不一致")
        if fact.get("call_id"):
            call = metadata.get("calls", {}).get(fact["call_id"]) or {}
            if (
                (fact.get("item_type"), fact.get("tool_id"), fact.get("action"), method)
                != ("mcpToolCall", "xcmax", "execute_action", "item/completed")
                or any(
                    call.get(key) != fact.get(key) for key in ("thread_id", "turn_id", "generation")
                )
                or (call.get("child_run_id") or None) != fact.get("child_run_id")
            ):
                _conflict("原生条目没有对应的原业务调用身份")
            target["call_id"] = fact["call_id"]
    if current != expected.get("lifecycle") or (
        current is not None and metadata.get("turn_id") != expected.get("turn_id")
    ):
        _conflict("运行生命周期必须由同事务的原始事件归约")
    if metadata.get("runtime_attempt") != expected.get("runtime_attempt"):
        _conflict("原 SDK 派发意图必须保留并由同事务的原始事件归约")
