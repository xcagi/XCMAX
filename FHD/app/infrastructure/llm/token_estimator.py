"""Compatibility export for cognition-domain token estimation helpers."""

from __future__ import annotations

import json

from app.domain.neuro.cognition.token_estimator import estimate_messages_tokens, estimate_tokens

__all__ = ["estimate_tokens", "estimate_messages_tokens", "estimate_context_tokens"]


def estimate_context_tokens(messages) -> int:
    """Shared conservative preflight; actual usage remains the provider receipt.

    Count framing and tool arguments as well as content. Unsupported tokenizer
    identities must never be presented as exact model-specific accounting.
    """
    if not messages:
        return 0
    from langchain_core.messages import convert_to_messages
    from langchain_core.messages.utils import count_tokens_approximately

    encoded = json.dumps(messages, ensure_ascii=False, default=str).encode()
    return (
        max(
            int(count_tokens_approximately(convert_to_messages(messages))),
            estimate_messages_tokens(messages),
            (len(encoded) + 3) // 4,
        )
        + 4 * len(messages)
        + 3
    )
