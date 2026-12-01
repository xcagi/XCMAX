"""Replacement guard for retired conversation API helper modules."""

from pathlib import Path


def test_retired_conversation_api_helpers_cannot_return():
    root = Path(__file__).resolve().parents[2]
    retired = (
        root / "app/domain/shared_services/conversation/api.py",
        root / "app/domain/shared_services/conversation/api_llm.py",
        root / "app/domain/shared_services/conversation/handlers.py",
    )

    assert [str(path.relative_to(root)) for path in retired if path.exists()] == []
