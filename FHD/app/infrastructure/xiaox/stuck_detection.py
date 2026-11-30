"""Tool-loop detection adapted from OpenHands' ``StuckDetector``.

Upstream: ``openhands-sdk==1.64.1``, ``openhands/sdk/conversation/stuck_detector.py``
(MIT, see ``FHD/third_party/openhands-stuck/LICENSE``). The pattern logic and
thresholds are kept identical: a repeating action/observation cycle, a repeating
action/error streak, and an alternating action/observation cycle.

Only the surrounding OpenHands conversation model is replaced by the three event
types this host can observe from the runtime (tool call, business observation,
tool error). Monologue detection is omitted because this host's stream carries no
agent message events; that gap is covered by the product-side no-progress rule in
``binding.observe_tool_result``.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from typing import Any

# Same window as upstream: captures 4 repeats of a two-event cycle plus context.
MAX_EVENTS_TO_SCAN = 20


@dataclass(frozen=True)
class StuckThresholds:
    action_observation: int = 4
    action_error: int = 3
    monologue: int = 3
    alternating_pattern: int = 6


@dataclass(frozen=True)
class ToolActionEvent:
    tool_name: str
    arguments: Any
    tool_call_id: str
    thought: str = ""
    llm_response_id: str = ""

    @property
    def action(self) -> Any:
        return self.arguments


@dataclass(frozen=True)
class ToolObservationEvent:
    tool_name: str
    observation: Any
    tool_call_id: str


@dataclass(frozen=True)
class ToolErrorEvent:
    error: str
    tool_call_id: str
    validation_errors: tuple[Any, ...] = ()


class ToolStuckDetector:
    """Identical pattern checks to upstream ``StuckDetector.is_stuck``."""

    def __init__(self, events: list[Any], thresholds: StuckThresholds | None = None) -> None:
        self.events = events[-MAX_EVENTS_TO_SCAN:]
        self.thresholds = thresholds or StuckThresholds()

    def is_stuck(self) -> bool:
        return self.detect() is not None

    def detect(self) -> str | None:
        """Return the matched upstream pattern name, or ``None``."""
        events = self.events
        minimum = min(
            self.thresholds.action_observation,
            self.thresholds.action_error,
            self.thresholds.monologue,
        )
        if len(events) < minimum:
            return None
        actions, observations = self._collect_actions_and_observations(
            events, self.thresholds.action_observation
        )
        if self._is_stuck_repeating_action_observation(actions, observations):
            return "repeating_action_observation"
        if self._is_stuck_repeating_action_error(
            *self._collect_actions_and_observations(events, len(events))
        ):
            return "repeating_action_error"
        if len(events) >= self.thresholds.alternating_pattern and (
            self._is_stuck_alternating_action_observation(events)
        ):
            return "alternating_action_observation"
        return None

    @staticmethod
    def _collect_actions_and_observations(
        events: list[Any], max_needed: int
    ) -> tuple[list[Any], list[Any]]:
        actions: list[Any] = []
        observations: list[Any] = []
        for event in reversed(events):
            if isinstance(event, ToolActionEvent) and len(actions) < max_needed:
                actions.append(event)
            elif (
                isinstance(event, (ToolObservationEvent, ToolErrorEvent))
                and len(observations) < max_needed
            ):
                observations.append(event)
            if len(actions) >= max_needed and len(observations) >= max_needed:
                break
        return actions, observations

    def _is_stuck_repeating_action_observation(
        self, last_actions: list[Any], last_observations: list[Any]
    ) -> bool:
        threshold = self.thresholds.action_observation
        if self._invalid_calls_share_response(last_actions[:threshold]):
            return False
        if len(last_actions) < threshold or len(last_observations) < threshold:
            return False
        return all(
            self._event_eq(last_actions[0], action) for action in last_actions[:threshold]
        ) and all(
            self._event_eq(last_observations[0], observation)
            for observation in last_observations[:threshold]
        )

    def _action_error_streak(self, last_actions: list[Any], last_observations: list[Any]) -> int:
        if not last_actions or not last_observations:
            return 0
        reference = last_actions[0]
        if not isinstance(reference, ToolActionEvent):
            return 0
        remaining = list(last_observations)
        reference_error: ToolErrorEvent | None = None
        streak = 0
        counted_response: str | None = None
        for action in last_actions:
            if not isinstance(action, ToolActionEvent):
                break
            index = next(
                (
                    i
                    for i, observation in enumerate(remaining)
                    if getattr(observation, "tool_call_id", None) == action.tool_call_id
                ),
                None,
            )
            if index is None:
                break
            observation = remaining.pop(index)
            if not isinstance(observation, ToolErrorEvent):
                break
            if reference_error is None:
                reference_error = observation
            if not self._same_error_action(reference, action, reference_error, observation):
                break
            # Parallel calls are one attempt: the model sees their errors together.
            if action.llm_response_id != counted_response:
                counted_response = action.llm_response_id
                streak += 1
        return streak

    def _same_error_action(
        self,
        reference: ToolActionEvent,
        action: ToolActionEvent,
        reference_error: ToolErrorEvent,
        error: ToolErrorEvent,
    ) -> bool:
        if reference.tool_name != action.tool_name:
            return False
        if reference.action is None and action.action is None:
            left = reference_error.validation_errors
            right = error.validation_errors
            if left and right:
                if not any(
                    getattr(item, "type", "") in ("value_error", "assertion_error")
                    for item in [*left, *right]
                ):
                    return Counter(
                        (getattr(e, "type", ""), tuple(getattr(e, "loc", ()))) for e in left
                    ) == Counter(
                        (getattr(e, "type", ""), tuple(getattr(e, "loc", ()))) for e in right
                    )
        return self._event_eq(reference, action)

    def _is_stuck_repeating_action_error(
        self, last_actions: list[Any], last_observations: list[Any]
    ) -> bool:
        # Upstream: one repeat past the threshold.
        return (
            self._action_error_streak(last_actions, last_observations)
            > self.thresholds.action_error
        )

    def _is_stuck_alternating_action_observation(self, events: list[Any]) -> bool:
        threshold = self.thresholds.alternating_pattern
        last_actions: list[Any] = []
        last_observations: list[Any] = []
        for event in reversed(events):
            if isinstance(event, ToolActionEvent) and len(last_actions) < threshold:
                last_actions.append(event)
            elif (
                isinstance(event, (ToolObservationEvent, ToolErrorEvent))
                and len(last_observations) < threshold
            ):
                last_observations.append(event)
            if len(last_actions) == threshold and len(last_observations) == threshold:
                break
        if self._invalid_calls_share_response(last_actions):
            return False
        if not (len(last_actions) == threshold and len(last_observations) == threshold):
            return False
        actions_equal = all(
            self._event_eq(last_actions[i], last_actions[i + 2]) for i in range(threshold - 2)
        )
        observations_equal = all(
            self._event_eq(last_observations[i], last_observations[i + 2])
            for i in range(threshold - 2)
        )
        return actions_equal and observations_equal

    @staticmethod
    def _invalid_calls_share_response(actions: list[Any]) -> bool:
        response_ids = [
            action.llm_response_id
            for action in actions
            if isinstance(action, ToolActionEvent) and action.action is None
        ]
        return len(response_ids) != len(set(response_ids))

    def _event_eq(self, left: Any, right: Any) -> bool:
        if type(left) is not type(right):
            return False
        if isinstance(left, ToolActionEvent):
            return bool(
                left.thought == right.thought
                and left.tool_name == right.tool_name
                and left.action == right.action
            )
        if isinstance(left, ToolObservationEvent):
            return bool(left.tool_name == right.tool_name and left.observation == right.observation)
        if isinstance(left, ToolErrorEvent):
            return bool(left.error == right.error)
        return bool(left == right)


def events_from_history(history: list[dict[str, Any]]) -> list[Any]:
    """Rebuild detector events from the JSON-safe observation records."""
    events: list[Any] = []
    for item in history:
        action = item.get("action") or {}
        events.append(
            ToolActionEvent(
                tool_name=str(action.get("tool") or ""),
                arguments=_json_value(action.get("arguments")),
                tool_call_id=str(action.get("call_id") or ""),
                llm_response_id=str(action.get("group") or action.get("call_id") or ""),
            )
        )
        if error := item.get("error"):
            events.append(
                ToolErrorEvent(
                    error=str(error),
                    tool_call_id=str(action.get("call_id") or ""),
                )
            )
        else:
            events.append(
                ToolObservationEvent(
                    tool_name=str(action.get("tool") or ""),
                    observation=_json_value(item.get("observation")),
                    tool_call_id=str(action.get("call_id") or ""),
                )
            )
    return events


def _json_value(value: Any) -> Any:
    """Normalise to plain JSON data so equality never depends on object identity."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError):
        return str(value)


def tool_observation(name: str, result: dict[str, Any]) -> dict[str, Any]:
    if name != "execute_action":
        return result
    # Compare business facts, not fresh child/call IDs or accounting timestamps.
    # Preserve the entire tool output: changing business data is real progress.
    return {
        **{
            key: result.get(key)
            for key in ("success", "verified", "status", "execution", "error_code", "artifacts")
        },
        "tool_calls": [
            {key: row.get(key) for key in ("tool_id", "action", "params", "output", "status")}
            for row in result.get("tool_calls") or []
        ],
    }


def build_observation_record(
    name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
    observation: dict[str, Any],
) -> dict[str, Any]:
    error = (
        str(result.get("error_code") or result.get("error") or result.get("status") or "")
        if result.get("success") is False or str(result.get("status") or "") in {"failed", "error"}
        else ""
    )
    return {
        "action": {
            "tool": name,
            "arguments": {k: v for k, v in arguments.items() if k != "call_id"},
            "call_id": str(arguments.get("call_id") or ""),
            "group": str(result.get("request_group") or arguments.get("call_id") or ""),
        },
        "observation": observation,
        "error": error,
    }


def record_loop_stop(
    run: Any,
    metadata: dict[str, Any],
    history: list[dict[str, Any]],
    extra: dict[str, Any],
    message: str,
) -> None:
    """Persist the readable stop reason once; later observations keep the first one."""
    if metadata.get("tool_call_limit"):
        return
    metadata["tool_call_limit"] = {
        "reason": "tool_loop_detected",
        "used_tool_calls": metadata.get("tool_invocation_count", 0),
        "observations": len(history),
        **extra,
    }
    run.add_event(
        "runtime.tool.stopped",
        message,
        {"reason": "tool_loop_detected", **extra},
    )
