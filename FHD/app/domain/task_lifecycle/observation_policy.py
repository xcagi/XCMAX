"""Pure admission rules for evidence-bound observations.

Observation producers may report data, but only the host may decide whether a
receipt is admissible as an observation source. These rules are domain facts:
they contain no repository access, dispatcher calls, or model invocation.
"""

from __future__ import annotations

OBSERVATION_SOURCES = frozenset({"model", "tool", "environment", "user"})
OBSERVATION_CLASSIFICATIONS = frozenset({"fact", "inference", "unknown"})
MAX_OBSERVATION_TTL_SECONDS = 86_400


def valid_observation_source(source: object) -> bool:
    return isinstance(source, str) and source in OBSERVATION_SOURCES


def valid_observation_classification(classification: object) -> bool:
    return isinstance(classification, str) and classification in OBSERVATION_CLASSIFICATIONS


def validate_observation_ttl(ttl_seconds: object) -> bool:
    """TTL must be an explicit bounded integer; booleans are not integers here."""
    return type(ttl_seconds) is int and 0 <= ttl_seconds <= MAX_OBSERVATION_TTL_SECONDS
