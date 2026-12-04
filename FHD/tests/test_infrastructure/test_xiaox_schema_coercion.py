"""execute_action 参数按 schema 规范化：数字字段的字符串字面量不再导致整体失败。"""

from __future__ import annotations

from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.infrastructure.xiaox.tools import coerce_schema_scalars

_SCHEMA = {
    "type": "object",
    "properties": {
        "limit": {"type": "integer"},
        "per_page": {"type": "integer"},
        "ratio": {"type": "number"},
        "keyword": {"type": "string"},
        "filters": {
            "type": "object",
            "properties": {"page_size": {"type": "integer"}},
        },
        "ids": {"type": "array", "items": {"type": "integer"}},
    },
}


def test_numeric_strings_coerced_for_integer_and_number_fields():
    result = coerce_schema_scalars(
        _SCHEMA,
        {"limit": "20", "per_page": " 5 ", "ratio": "0.5"},
    )
    assert result == {"limit": 20, "per_page": 5, "ratio": 0.5}


def test_string_fields_and_non_numeric_are_untouched():
    result = coerce_schema_scalars(_SCHEMA, {"keyword": "20", "limit": "20abc"})
    assert result == {"keyword": "20", "limit": "20abc"}


def test_nested_object_and_array_items_are_coerced():
    result = coerce_schema_scalars(_SCHEMA, {"filters": {"page_size": "10"}, "ids": ["1", 2, "x"]})
    assert result == {"filters": {"page_size": 10}, "ids": [1, 2, "x"]}


def test_anyof_branch_properties_are_merged():
    schema = {
        "anyOf": [
            {"type": "object", "properties": {"limit": {"type": "integer"}}},
        ]
    }
    assert coerce_schema_scalars(schema, {"limit": "7"}) == {"limit": 7}


def test_non_string_scalars_pass_through():
    assert coerce_schema_scalars({"type": "integer"}, 3) == 3
    assert coerce_schema_scalars({"type": "integer"}, None) is None


def test_purchase_return_preserves_valid_decimal_strings():
    spec = get_tool_action_spec("purchase", "post_return")
    assert spec is not None
    quantity = "10000000000000.0001"
    params = {
        "return_no": "APPROVED-RETURN",
        "inbound_id": "2",
        "approval_request_id": "3",
        "items": [{"inbound_item_id": "5", "quantity": quantity}],
    }
    result = coerce_schema_scalars(spec.input_schema, params)
    assert result == {
        "return_no": "APPROVED-RETURN",
        "inbound_id": 2,
        "approval_request_id": 3,
        "items": [{"inbound_item_id": 5, "quantity": quantity}],
    }
