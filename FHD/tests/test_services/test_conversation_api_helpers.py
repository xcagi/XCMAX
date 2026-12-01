"""Regression guards for retired runtime helpers and compatibility shells."""

from importlib import import_module, util
from pathlib import Path


def test_retired_runtime_helpers_and_application_shims_cannot_return():
    root = Path(__file__).resolve().parents[2]
    retired = (
        root / "app/domain/shared_services/conversation/api.py",
        root / "app/domain/shared_services/conversation/api_llm.py",
        root / "app/domain/shared_services/conversation/handlers.py",
        root / "app/application/account_tier_derivation.py",
        root / "app/application/ai_chat_helpers.py",
        root / "app/application/employee_pack_runner.py",
        root / "app/application/excel_template_decompose.py",
        root / "app/application/market_account_live.py",
        root / "app/application/sales/__init__.py",
    )

    assert [str(path.relative_to(root)) for path in retired if path.exists()] == []


def test_application_package_keeps_domain_module_exports():
    application = import_module("app.application")

    assert application.ai_chat_helpers is import_module(
        "app.domain.app_pure.ai_chat_helpers"
    )
    assert application.employee_pack_runner is import_module(
        "app.domain.app_pure.employee_pack_runner"
    )


def test_sales_modules_remain_importable_as_namespace_package():
    for module in (
        "app.application.sales.idempotency",
        "app.application.sales.references",
        "app.application.sales.validation",
    ):
        assert util.find_spec(module) is not None
