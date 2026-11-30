from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.domain.app_pure.excel_imports import _norm_model, _parse_price
from app.domain.shared_services.tools_workflow_excel_ocr_ops import _registered_router_excel_import


def test_parse_price_accepts_common_legacy_values() -> None:
    assert _parse_price(None) == 0.0
    assert _parse_price("") == 0.0
    assert _parse_price("1,234.50") == 1234.5
    assert _parse_price("bad") == 0.0


def test_norm_model_uses_existing_or_generated_value() -> None:
    assert _norm_model(" abc-1 ") == "ABC-1"
    assert _norm_model("", "Widget A", "Spec 1") == "Widget-A-Spec-1"


@pytest.mark.parametrize(
    "outcome",
    [
        "confirmed",
        "later_lookup_failed",
        "lost_response",
        "outcome_unknown",
        "requires_reconciliation",
        "reconciliation_required",
        "unknown_outcome",
    ],
)
def test_price_update_receipt_retains_committed_effects(tmp_path, monkeypatch, outcome):
    """A legacy import keeps the original receipt when a price write is unsettled."""
    customers, products = MagicMock(), MagicMock()
    customers.match_purchase_unit.return_value = {"id": 1}
    records = [{"unit_name": "u", "product_name": "first", "unit_price": 12.5}]
    if outcome != "confirmed":
        records += [{"unit_name": "u", "product_name": name} for name in ("later", "unattempted")]
    pending = {"original-import": {"records": records}}
    monkeypatch.setattr("app.bootstrap.get_products_service", lambda: products)
    monkeypatch.setattr("app.bootstrap.get_customer_app_service", lambda: customers)
    monkeypatch.setattr(
        "app.application.get_ai_chat_app_service",
        lambda: SimpleNamespace(_pending_excel_imports=pending),
    )
    database = sqlite3.connect(tmp_path / "committed-price.db")
    try:
        database.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, price REAL)")
        database.execute("INSERT INTO products VALUES (1, 'first', 5.0)")
        database.commit()

        def lookup(**params):
            if params["keyword"] != "first":
                return {"success": False, "message": "lookup unavailable"}
            product_id, name, price = database.execute("SELECT * FROM products").fetchone()
            return {"success": True, "data": [{"id": product_id, "name": name, "price": price}]}

        def update(product_id, data):
            database.execute(
                "UPDATE products SET price = ? WHERE id = ?", (data["price"], product_id)
            )
            database.commit()
            if outcome == "lost_response":
                raise TimeoutError("price committed but response lost")
            if outcome in {"outcome_unknown", "requires_reconciliation", "reconciliation_required"}:
                return {"success": True, outcome: True}
            if outcome == "unknown_outcome":
                return {"success": True, "outcome": "unknown"}
            return {"success": True}

        products.get_products.side_effect = lookup
        products.update_product.side_effect = update
        result = _registered_router_excel_import(
            "execute_import", {"pending_import_id": "original-import"}, {}, "normal", ""
        )
        assert database.execute("SELECT id, price FROM products").fetchall() == [(1, 12.5)]
        products.update_product.assert_called_once_with(1, {"price": 12.5, "unit_price": 12.5})
        products.create_product.assert_not_called()
        customers.create.assert_not_called()
        confirmed = outcome in {"confirmed", "later_lookup_failed"}
        assert result["updated_price_count"] == int(confirmed)
        assert result["data"]["result"]["updated_prices"] == int(confirmed)
        assert result["imported_count"] == 0
        assert result["skipped_count"] == int(confirmed)
        assert products.get_products.call_count == (2 if outcome == "later_lookup_failed" else 1)
        assert result["outcome_unknown"] is not confirmed
        if outcome == "confirmed":
            assert result["success"] is True and result["outcome"] == "success"
            assert result["reconciliation_required"] is False
            assert pending == {}
        else:
            assert result["success"] is False
            assert result["outcome"] == ("failed" if confirmed else "unknown")
            assert result["requires_reconciliation"] is True
            assert result["reconciliation_required"] is True
            assert result["safe_to_retry"] is False
            assert result["retryable"] is False
            assert pending == {"original-import": {"records": records}}
    finally:
        database.close()
