"""Event record model for the agent-run control plane."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator.run_model_support import new_id, utc_now_iso

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun


class EventCursorExpired(ValueError):
    """A missing cursor must be resynchronised, never silently replayed as new."""

    def __init__(self, run_id: str, after_event_id: str, reason: str = "cursor_not_found"):
        super().__init__(reason)
        self.run_id, self.after_event_id, self.reason = run_id, after_event_id, reason

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": False,
            "error_code": "observation_cursor_expired",
            "reason": self.reason,
            "run_id": self.run_id,
            "resync_required": True,
            "recovery_action": "read_original_run_then_resubscribe",
        }


@dataclass
class RunEvent:
    run_id: str
    event_type: str
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: new_id("evt"))
    created_at: str = field(default_factory=utc_now_iso)
    sequence: int = 0

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "event_id": self.event_id,
            "run_id": self.run_id,
            "event_type": self.event_type,
            "message": self.message,
            "data": self.data,
            "created_at": self.created_at,
        }
        # Do not alter legacy CAS snapshots merely by reading them. The next
        # ordinary ledger commit assigns their durable order under its row lock.
        if self.sequence:
            result["sequence"] = self.sequence
        return result


def run_event_from_dict(data: dict[str, Any]) -> RunEvent:
    return RunEvent(
        run_id=str(data.get("run_id") or ""),
        event_type=str(data.get("event_type") or ""),
        message=str(data.get("message") or ""),
        data=dict(data.get("data") or {}),
        event_id=str(data.get("event_id") or "") or new_id("evt"),
        created_at=str(data.get("created_at") or "") or utc_now_iso(),
        sequence=int(data.get("sequence") or 0),
    )


def sequence_run_events(run: AgentRun) -> None:
    """Assign committed order after evidence merge, independent of source clocks."""
    # Validate before mutating anything. A loaded history gap is evidence of
    # missing events, not permission to renumber the surviving records.
    events_after(run.run_id, run.events)
    by_step: dict[str, list[dict[str, Any]]] = {}
    observation_count = 0
    for ordinal, event in enumerate(run.events, 1):
        if not event.sequence:
            event.sequence = ordinal
        if (
            event.event_type == "observation.recorded"
            and event.data.get("protocol") == "xcagi.observation.v1"
        ):
            observation_count += 1
            by_step.setdefault(str(event.data.get("step_id") or ""), []).append(
                {**copy.deepcopy(event.data), "sequence": event.sequence}
            )
    # Step observations are a view of the same persisted event, not a second
    # task ledger. A stale worker cannot discard an already committed sample.
    for step in run.steps:
        original = [
            row for row in step.observations if row.get("protocol") != "xcagi.observation.v1"
        ]
        step.observations = original + by_step.get(step.step_id, [])
    if observation_count:
        run.metadata["observation_count"] = observation_count


def events_after(
    run_id: str, events: list[RunEvent], after_event_id: str | None = None
) -> list[RunEvent]:
    """Return a validated suffix; detect missing, duplicate and reordered history."""
    seen: set[str] = set()
    for ordinal, event in enumerate(events, 1):
        if (
            event.run_id != run_id
            or event.event_id in seen
            or (event.sequence and event.sequence != ordinal)
        ):
            raise EventCursorExpired(run_id, after_event_id or "", "event_history_gap")
        seen.add(event.event_id)
    if not after_event_id:
        return events
    for index, event in enumerate(events):
        if event.event_id == after_event_id:
            return events[index + 1 :]
    raise EventCursorExpired(run_id, after_event_id)
