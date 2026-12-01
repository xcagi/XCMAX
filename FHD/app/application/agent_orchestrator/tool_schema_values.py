"""Compatibility re-exports for the domain-owned ToolSpec value predicates."""

from __future__ import annotations

from app.domain.task_lifecycle.tool_schema_values import allows_empty_value, type_matches

__all__ = ["allows_empty_value", "type_matches"]
