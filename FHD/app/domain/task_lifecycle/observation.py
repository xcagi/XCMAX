"""Shared observation envelope for task and authorized environment evidence."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

PROTOCOL = "xcagi.observation.v1"
Classification = Literal["fact", "inference", "unknown"]


@dataclass(frozen=True)
class Observation:
    observation_id: str
    run_id: str
    task_id: str
    owner_id: str
    tenant_id: str
    mod_id: str
    turn_id: str
    source: str
    source_id: str
    knowledge_kind: Classification
    trust: str
    confidence_level: str
    evidence_refs: list[dict[str, Any]]
    observed_at: str
    recorded_at: str
    expires_at: str
    payload: dict[str, Any]
    step_id: str = ""
    call_id: str = ""
    protocol: str = PROTOCOL

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
