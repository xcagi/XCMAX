"""Regression guards for retired runtime helpers and compatibility shims."""

from importlib import import_module, util
from pathlib import Path


def test_retired_conversation_helpers_cannot_return():
    root = Path(__file__).resolve().parents[2]
    retired = (
        root / "app/domain/shared_services/conversation/api.py",
        root / "app/domain/shared_services/conversation/api_llm.py",
        root / "app/domain/shared_services/conversation/handlers.py",
    )

    assert [str(path.relative_to(root)) for path in retired if path.exists()] == []


def test_application_compat_modules_reexport_domain_symbols():
    compat_chat = import_module("app.application.ai_chat_helpers")
    canonical_chat = import_module("app.domain.app_pure.ai_chat_helpers")
    for name in (
        "build_shipment_preview_response_dict",
        "normalize_batch_messages_payload",
        "recognize_intents",
    ):
        assert getattr(compat_chat, name) is getattr(canonical_chat, name)

    compat_runner = import_module("app.application.employee_pack_runner")
    canonical_runner = import_module("app.domain.app_pure.employee_pack_runner")
    for name in ("execute_employee_pack_tool", "try_execute_employee_planner_tool"):
        assert getattr(compat_runner, name) is getattr(canonical_runner, name)


def test_sales_modules_remain_importable():
    for module in (
        "app.application.sales.idempotency",
        "app.application.sales.references",
        "app.application.sales.validation",
    ):
        assert util.find_spec(module) is not None
