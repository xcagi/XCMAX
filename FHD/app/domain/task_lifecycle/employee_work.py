"""Domain-level employee run request and backend boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

JsonObject = dict[str, Any]


@dataclass(frozen=True)
class EmployeeWork:
    employee_id: str
    task: str
    payload: JsonObject
    user_id: int
    tenant_id: int
    session_id: str
    workspace_root: str | None
    idempotency_key: str = ""
    runtime_context: JsonObject = field(default_factory=dict)


class EmployeeBackend(Protocol):
    def start(self, work: EmployeeWork) -> int: ...

    def execute(self, work: EmployeeWork, run_id: int) -> object: ...

    def verify(self, employee_id: str, result: JsonObject) -> tuple[bool, str]: ...

    def requires_reconciliation(self, result: JsonObject) -> bool: ...

    def awaits_approval(self, result: JsonObject) -> bool: ...

    def finish(
        self,
        run_id: int,
        *,
        tenant_id: int,
        status: str,
        output: JsonObject,
        error: str,
        verified: bool,
        attempts: int = 1,
        error_code: str = "",
        approver: str = "",
    ) -> None: ...
