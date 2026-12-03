"""Extended tests for app.infrastructure.persistence.compat_db.writes — additional coverage."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.infrastructure.persistence.compat_db.writes import (
    _customer_pg_row_select_sql,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestCustomerPgRowSelectSql:
    def test_missing_id_raises_503(self):
        mock_insp = MagicMock()
        mock_insp.get_columns.return_value = [{"name": "unit_name"}]
        with pytest.raises(HTTPException) as exc_info:
            _customer_pg_row_select_sql(mock_insp)
        assert exc_info.value.status_code == 503

    def test_full_columns(self):
        mock_insp = MagicMock()
        mock_insp.get_columns.return_value = [
            {"name": "id"},
            {"name": "unit_name"},
            {"name": "contact_person"},
            {"name": "contact_phone"},
            {"name": "address"},
            {"name": "is_active"},
            {"name": "created_at"},
            {"name": "updated_at"},
        ]
        sql, sel = _customer_pg_row_select_sql(mock_insp)
        assert "id" in sql
        assert "unit_name" in sql
        assert len(sel) == 8
