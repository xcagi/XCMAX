"""Non-serializable evidence of one authenticated server claim on this desktop."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock

from app.application.agent_orchestrator.business_action_ledger import canonical_hash


@dataclass
class VerifiedRelayExecution:
    task_id: str
    user_id: int
    kind: str
    payload_sha256: str
    origin: dict
    _used: bool = False
    _lock: Lock = field(default_factory=Lock, repr=False)

    def consume(self, task: dict) -> bool:
        with self._lock:
            if (
                self._used
                or task.get("task_id") != self.task_id
                or task.get("created_by_user_id") != self.user_id
                or task.get("kind") != self.kind
                or canonical_hash(task.get("payload") or {}) != self.payload_sha256
            ):
                return False
            self._used = True
            return True


def trusted_native_context(context: dict) -> bool:
    evidence = context.get("_verified_relay_execution")
    return isinstance(evidence, VerifiedRelayExecution) and evidence._used
