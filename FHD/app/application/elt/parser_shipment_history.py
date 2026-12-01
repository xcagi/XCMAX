"""Recognize headerless shipment-history rows as customer-product candidates.

Many customer workbooks keep a delivery-note layout beside a long running ledger
without column headers.  The ledger is useful for product master data, but it
must never be mistaken for a new delivery-note execution target.
"""

from __future__ import annotations

import re
from typing import Any

from app.application.elt.parser_shipment_history_dates import (
    number as _number,
)
from app.application.elt.parser_shipment_history_dates import (
    source_date as _source_date,
)
from app.application.elt.parser_shipment_history_dates import (
    source_date_from_values as _source_date_from_values,
)
from app.application.elt.parser_structure import clean_cell_text, semantic_key
from app.application.elt.parser_types import ParsedRow

_SHIPMENT_SHEET_RE = re.compile(r"(?:出货|发货|送货)", re.I)
_FINANCE_SHEET_RE = re.compile(r"(?:回款|付款|收款|对账|欠款|余额|账龄|明细账)", re.I)
_CUSTOMER_SUFFIX_RE = re.compile(
    r"(?:有限责任公司|有限公司|公司|家私|家具|商贸|贸易|建材|装饰)", re.I
)
_PARENTHETICAL_RE = re.compile(r"[（(][^）)]*[）)]")
# Notes such as "未签单" are often written in the model-number column of a
# running shipment ledger.  They describe the order, not a sellable SKU.  This
# list is deliberately narrow and only matches complete, well-known status
# annotations, so a real Chinese model number is still preserved for review.
_NON_MODEL_ANNOTATION_RE = re.compile(
    r"^(?:未(?:签单|下单|发货)|(?:单)?下错(?:了)?|(?:已)?作废|取消|无(?:型号|编号|产品型号))$",
    re.I,
)


def customer_alias_key(value: Any) -> str:
    """Return a conservative key for matching a ledger alias to one note customer."""
    text = clean_cell_text(value)
    text = _PARENTHETICAL_RE.sub("", text)
    text = _CUSTOMER_SUFFIX_RE.sub("", text)
    return re.sub(r"[\s\-_/\\·,.，。:：]+", "", text).lower()


def _looks_like_product(value: Any) -> bool:
    text = clean_cell_text(value)
    if len(text) < 2 or len(text) > 160:
        return False
    return bool(re.search(r"[\u4e00-\u9fffA-Za-z]", text))


def _looks_like_model(value: Any) -> bool:
    text = clean_cell_text(value)
    if not text or re.fullmatch(r"\d+号?", text) or _NON_MODEL_ANNOTATION_RE.fullmatch(text):
        return False
    return bool(re.search(r"[\u4e00-\u9fffA-Za-z0-9]", text))


def _nearby_model_number(values: tuple[Any, ...], product_index: int) -> tuple[str, int]:
    """Return a defensible model immediately before a headerless product row.

    A plain number normally remains unsafe: historical ledgers often put a
    delivery sequence (for example ``1号``) next to the product.  Some real
    ledgers place a *numeric* product code one cell closer to the product,
    though (``1号 | 9804 | … | PE白底漆``).  Preserve that code only when the
    surrounding row independently proves the preceding field is an order
    marker.  This avoids collapsing separate numeric models into a single
    name-only product during latest-record selection.
    """

    nearby = [
        (index + 1, text)
        for index in range(product_index - 1, max(0, product_index - 5), -1)
        if (text := clean_cell_text(values[index]))
    ]
    for offset, (column, text) in enumerate(nearby):
        if _looks_like_model(text):
            return text, column
        if (
            offset == 0
            and re.fullmatch(r"\d{3,12}", text)
            and any(re.fullmatch(r"\d{1,4}号", earlier) for _, earlier in nearby[1:])
        ):
            return text, column
    return "", 0


def _line_candidate(values: tuple[Any, ...]) -> dict[str, Any] | None:
    """Find ``name, tins, spec, kg, price, amount`` in a headerless row."""
    best: dict[str, Any] | None = None
    for index in range(len(values) - 5):
        product_name = clean_cell_text(values[index])
        if not _looks_like_product(product_name):
            continue
        quantity_tins = _number(values[index + 1])
        specification = _number(values[index + 2])
        quantity_kg = _number(values[index + 3])
        price = _number(values[index + 4])
        amount = _number(values[index + 5])
        if any(
            value is None for value in (quantity_tins, specification, quantity_kg, price, amount)
        ):
            continue
        assert quantity_tins is not None
        assert specification is not None
        assert quantity_kg is not None
        assert price is not None
        assert amount is not None
        if quantity_tins <= 0 or specification <= 0 or quantity_kg <= 0 or price < 0:
            continue
        kg_error = abs(quantity_kg - quantity_tins * specification)
        amount_error = abs(amount - quantity_kg * price)
        if kg_error > max(2.0, abs(quantity_kg) * 0.03):
            continue
        if amount_error > max(5.0, abs(amount) * 0.03):
            continue
        model_number, model_column = _nearby_model_number(values, index)
        score = 10 + (2 if model_number else 0)
        candidate = {
            "product_name": product_name,
            "model_number": model_number,
            "model_column": model_column,
            "quantity_tins": quantity_tins,
            "specification": specification,
            "quantity_kg": quantity_kg,
            "price": price,
            "amount": amount,
            "first_column": index + 1,
            "last_column": index + 6,
            "score": score,
        }
        if best is None or candidate["score"] > best["score"]:
            best = candidate
    return best


def _canonical_customer(raw_name: str, canonical_by_alias: dict[str, str]) -> str:
    alias = customer_alias_key(raw_name)
    return canonical_by_alias.get(alias, raw_name)


def is_ledger_customer_name(value: str) -> bool:
    return bool(
        value
        and _number(value) is None
        and not _source_date(value)
        and not re.fullmatch(r"\d{1,2}月\d{1,2}日?", value)
    )


def resolve_shipment_history_customers(
    worksheet: Any,
    rows: list[ParsedRow],
    canonical_by_alias: dict[str, str],
    *,
    workbook_customer: str = "",
    unresolved_start: int = 0,
) -> dict[str, Any]:
    from app.application.elt.llm_assist import advise_ledger_customer_scope, elt_llm_enabled

    use_model = elt_llm_enabled()
    visible = getattr(worksheet, "sheet_state", "visible") == "visible"
    names = {
        row.row_number: canonical_by_alias[alias]
        for row in rows
        if is_ledger_customer_name(raw := row.provenance.get("customer_cell", ""))
        and (alias := customer_alias_key(raw)) in canonical_by_alias
    }
    pending = [row for row in rows if row.row_number not in names]
    result = None
    possible: dict[int, list[dict[str, Any]]] = {}
    if use_model and visible and pending:
        # Samples span the full appendix, including ledgers far beyond the
        # whole-workbook model input limit. Keep original row and column indices.
        step = max(1, (len(pending) + 11) // 12)
        sample_rows = {row.row_number for row in pending[::step]} | {pending[-1].row_number}
        sample_rows.update(range(1, 5))
        samples = {
            number: {
                column: text
                for column, value in enumerate(cells, 1)
                if 0 < len(text := clean_cell_text(value)) <= 40
            }
            for number, cells in enumerate(
                worksheet.iter_rows(max_col=min(worksheet.max_column or 24, 24), values_only=True),
                1,
            )
            if number in sample_rows
        }
        result = advise_ledger_customer_scope(worksheet.title, samples, workbook_customer)
        if result.used_llm and not result.degraded:
            confirmed: dict[int, set[str]] = {}
            for item in result.data.get("candidates", []):
                name, nr, col = item["name"], item["row"], item["column"]
                source = samples.get(nr, {}).get(col, "")
                local = is_ledger_customer_name(name) and name in source
                workbook_match = bool(name and name == workbook_customer and nr == col == 0)
                if local or workbook_match:
                    possible.setdefault(nr, []).append(
                        {"name": name, "source_sheet": worksheet.title, "source_row": nr}
                    )
                if item["confirmed"] and (workbook_match or (local and source == name)):
                    confirmed.setdefault(col, set()).add(name)
            if len(confirmed) == 1:
                col, confirmed_names = next(iter(confirmed.items()))
                if col:
                    pending_by_number = {row.row_number: row for row in pending}
                    for number, (value,) in enumerate(
                        worksheet.iter_rows(min_col=col, max_col=col, values_only=True), 1
                    ):
                        row = pending_by_number.get(number)
                        if row and (name := clean_cell_text(value)) in confirmed_names:
                            position = row.provenance.get("table_position", {})
                            if (
                                position.get("first_column", 0)
                                <= col
                                <= position.get("last_column", 0)
                            ):
                                continue
                            names[number] = name
                            if row.provenance.get("inferred_model_column") == col:
                                row.values.pop("model_number", None)
                elif set(names.values()) <= {workbook_customer}:
                    names.update(
                        {
                            row.row_number: workbook_customer
                            for row in pending
                            if row.provenance.get("source_date")
                            and row.provenance.get("has_text_before_product") is False
                        }
                    )
    unresolved = unresolved_start
    for row in rows:
        fallback = str(row.values.get("customer_name") or "").strip()
        name = names.get(row.row_number) or (
            fallback if not use_model and is_ledger_customer_name(fallback) else ""
        )
        canonical = _canonical_customer(name, canonical_by_alias) if name else ""
        row.values["customer_name"] = canonical if is_ledger_customer_name(canonical) else name
        row.provenance["customer_unresolved"] = not name
        if not name:
            unresolved += 1
            label = f"未识别客户{unresolved}"
            row.provenance["customer_display_name"] = label
            evidence = possible.get(row.row_number, []) + possible.get(0, [])
            options = list({item["name"]: item for item in evidence}.values())[:3]
            if options:
                row.provenance["customer_candidates"] = options
            detail = (
                "可能的客户：" + "、".join(item["name"] for item in options)
                if options
                else "原件证据不足，无法确认该行客户。"
            )
            row.provenance.setdefault("validation_issues", []).append(
                {
                    "code": "ELT_LEDGER_CUSTOMER_UNRESOLVED",
                    "field": "customer_name",
                    "severity": "error",
                    "message": f"{label}：{detail}",
                }
            )
    return {
        **(result.public_metadata() if result else {}),
        "mode": "ai" if use_model else "fallback",
        "resolved_rows": len(rows) - (unresolved - unresolved_start),
        "unresolved_rows": unresolved - unresolved_start,
    }


def parse_shipment_history_rows(
    worksheet: Any,
    *,
    canonical_by_alias: dict[str, str],
    max_rows: int,
    default_customer: str = "",
) -> list[ParsedRow]:
    """Parse a high-confidence historical shipment sheet for product-master preview only."""
    if _FINANCE_SHEET_RE.search(worksheet.title):
        return []

    rows: list[ParsedRow] = []
    last_customer_raw = ""
    for row_number, raw_values in enumerate(worksheet.iter_rows(values_only=True), start=1):
        values = tuple(raw_values)
        first = values[0] if values else ""
        # A per-customer workbook keys its ledger by date, never by customer name.
        dated = bool(_source_date(first))
        explicit_customer = "" if dated else clean_cell_text(first)
        if explicit_customer and _FINANCE_SHEET_RE.search(explicit_customer):
            continue
        candidate = _line_candidate(values)
        if candidate is None:
            continue
        if explicit_customer:
            last_customer_raw = explicit_customer
        customer_raw = explicit_customer or last_customer_raw or default_customer
        source_date, source_date_column = _source_date_from_values(values)
        customer_name = (
            _canonical_customer(customer_raw, canonical_by_alias) if customer_raw else ""
        )
        values_out = {
            "customer_name": customer_name,
            "name": candidate["product_name"],
            "specification": candidate["specification"],
            "price": candidate["price"],
        }
        if candidate["model_number"]:
            values_out["model_number"] = candidate["model_number"]
        rows.append(
            ParsedRow(
                sheet=worksheet.title,
                row_number=row_number,
                values=values_out,
                provenance={
                    "sheet": worksheet.title,
                    "row": row_number,
                    "source_kind": "shipment_history_ledger",
                    "original_fragment": {
                        "customer_name": customer_raw,
                        "model_number": candidate["model_number"],
                        "name": candidate["product_name"],
                        "quantity_tins": candidate["quantity_tins"],
                        "specification": candidate["specification"],
                        "quantity_kg": candidate["quantity_kg"],
                        "price": candidate["price"],
                        "amount": candidate["amount"],
                    },
                    "table_position": {
                        "row": row_number,
                        "first_column": candidate["first_column"],
                        "last_column": candidate["last_column"],
                    },
                    "customer_alias_source": customer_raw,
                    "customer_cell": explicit_customer if candidate["first_column"] > 1 else "",
                    "inferred_model_column": candidate["model_column"],
                    "has_text_before_product": any(
                        is_ledger_customer_name(text) and _looks_like_model(text)
                        for value in values[: candidate["first_column"] - 1]
                        if (text := clean_cell_text(value))
                    ),
                    "customer_unresolved": not customer_raw,
                    "source_date": source_date,
                    "source_date_column": source_date_column or None,
                },
            )
        )
        if len(rows) >= max_rows:
            break
    # A named delivery/history sheet may contain a small valid table.  An
    # unnamed companion sheet has to prove itself with several matching lines
    # so that a one-off note or reconciliation page cannot turn into product
    # master data by accident.
    if not _SHIPMENT_SHEET_RE.search(worksheet.title) and len(rows) < 3:
        return []
    return rows


def ledger_row_verification(
    rows: list[ParsedRow], state: dict[int, str], *, written_rows: int, target_type: str
) -> dict[str, Any]:
    """Row-by-row destination of companion ledger lines; a shortfall needs confirmation."""
    records: list[dict[str, Any]] = []
    for row in rows:
        fragment = row.provenance.get("original_fragment") or {}
        kg, price, amount = (
            _number(fragment.get("quantity_kg")),
            _number(fragment.get("price")),
            _number(fragment.get("amount")),
        )
        records.append(
            {
                "sheet": row.sheet,
                "row": row.row_number,
                "customer_name": row.values.get("customer_name")
                or row.provenance.get("customer_display_name", ""),
                "product": row.values.get("name") or "",
                "quantity_kg": kg,
                "price": price,
                "amount": amount,
                "amount_consistent": (
                    None
                    if kg is None or price is None or amount is None
                    else abs(kg * price - amount) <= max(0.05, abs(amount) * 0.01)
                ),
                "source_date": row.provenance.get("source_date") or "",
                "customer_unresolved": bool(row.provenance.get("customer_unresolved")),
                **(
                    {"customer_candidates": row.provenance["customer_candidates"]}
                    if row.provenance.get("customer_candidates")
                    else {}
                ),
                "status": state.get(id(row), "superseded_by_newer_record"),
            }
        )
    counts: dict[str, int] = {}
    for record in records:
        counts[record["status"]] = counts.get(record["status"], 0) + 1
    by_sheet: dict[str, int] = {}
    for record in records:
        by_sheet[record["sheet"]] = by_sheet.get(record["sheet"], 0) + 1
    return {
        "total_rows": len(records),
        "sheets": by_sheet,
        "status_counts": dict(sorted(counts.items())),
        "written_rows": written_rows,
        "customer_unresolved_rows": sum(record["customer_unresolved"] for record in records),
        "confirmation_required": target_type == "shipment_records" and len(records) > written_rows,
        "rows": records,
    }


def product_match_key(values: dict[str, Any]) -> tuple[str, str, str]:
    customer = str(values.get("customer_name") or "").strip()
    model = str(values.get("model_number") or "").strip()
    return (customer, "model" if model else "name", model or str(values.get("name") or "").strip())


def _header_field(value: Any) -> str:
    key = semantic_key(value)
    if key in {"编号", "型号", "产品编号", "产品型号", "货号"}:
        return "model_number"
    if key in {"品名", "名称", "产品", "产品名称", "货品名称", "商品名称"}:
        return "name"
    if key.startswith("规格") or key in {"净重", "每桶kg"}:
        return "specification"
    if key in {"数量", "数量件", "数量桶", "件数", "桶数"}:
        return "quantity_tins"
    if "单价" in key or "现金价" in key or key == "价格":
        return "price"
    if "金额" in key:
        return "amount"
    return ""


def _customer_column(values: tuple[Any, ...]) -> int | None:
    for index, value in enumerate(values, start=1):
        key = semantic_key(value)
        if key in {"客户", "客户名称", "购买单位", "购货单位", "家具厂名称", "家具厂"}:
            return index
    return None


def _field_mapping(values: tuple[Any, ...]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, value in enumerate(values, start=1):
        field = _header_field(value)
        if field and field not in mapping:
            mapping[field] = index
    return mapping


def _date_column(values: tuple[Any, ...]) -> int | None:
    for index, value in enumerate(values, start=1):
        key = semantic_key(value)
        if key in {"日期", "出货日期", "发货日期", "送货日期", "订单日期"}:
            return index
    return None


def parse_structured_shipment_history_rows(
    worksheet: Any,
    *,
    canonical_by_alias: dict[str, str],
    max_rows: int,
) -> list[ParsedRow]:
    """Read a headed shipment-history appendix with an explicit customer column."""
    if _FINANCE_SHEET_RE.search(worksheet.title):
        return []
    header_row = 0
    mapping: dict[str, int] = {}
    customer_column: int | None = None
    date_column: int | None = None
    for row_number, raw_values in enumerate(
        worksheet.iter_rows(max_row=60, values_only=True), start=1
    ):
        values = tuple(raw_values)
        fields = _field_mapping(values)
        customer = _customer_column(values)
        if customer and {"name", "specification", "quantity_tins", "price"} <= set(fields):
            header_row = row_number
            mapping = fields
            customer_column = customer
            date_column = _date_column(values)
            break
    if not header_row or customer_column is None:
        return []

    rows: list[ParsedRow] = []
    for row_number, raw_values in enumerate(
        worksheet.iter_rows(min_row=header_row + 1, values_only=True),
        start=header_row + 1,
    ):
        values = tuple(raw_values)
        customer_raw = clean_cell_text(
            values[customer_column - 1] if len(values) >= customer_column else ""
        )
        product_name = clean_cell_text(
            values[mapping["name"] - 1] if len(values) >= mapping["name"] else ""
        )
        quantity = _number(
            values[mapping["quantity_tins"] - 1] if len(values) >= mapping["quantity_tins"] else ""
        )
        specification = _number(
            values[mapping["specification"] - 1] if len(values) >= mapping["specification"] else ""
        )
        price = _number(values[mapping["price"] - 1] if len(values) >= mapping["price"] else "")
        if not customer_raw or not _looks_like_product(product_name):
            continue
        if (
            quantity is None
            or quantity <= 0
            or specification is None
            or specification <= 0
            or price is None
        ):
            continue
        model_number = clean_cell_text(
            values[mapping["model_number"] - 1]
            if mapping.get("model_number") and len(values) >= mapping["model_number"]
            else ""
        )
        values_out: dict[str, Any] = {
            "customer_name": _canonical_customer(customer_raw, canonical_by_alias),
            "name": product_name,
            "specification": specification,
            "price": price,
        }
        if _looks_like_model(model_number):
            values_out["model_number"] = model_number
        source_date = _source_date(
            values[date_column - 1] if date_column and len(values) >= date_column else ""
        )
        rows.append(
            ParsedRow(
                sheet=worksheet.title,
                row_number=row_number,
                values=values_out,
                provenance={
                    "sheet": worksheet.title,
                    "row": row_number,
                    "source_kind": "structured_shipment_history",
                    "header_rows": {"start": header_row, "end": header_row},
                    "customer_alias_source": customer_raw,
                    "customer_cell": customer_raw,
                    "customer_unresolved": not customer_raw,
                    "source_date": source_date,
                    "source_date_column": date_column,
                },
            )
        )
        if len(rows) >= max_rows:
            break
    return rows


def _title_customer(worksheet: Any, canonical_by_alias: dict[str, str]) -> str:
    title = " ".join(
        clean_cell_text(value)
        for row in worksheet.iter_rows(max_row=3, values_only=True)
        for value in row
        if clean_cell_text(value)
    )
    normalized_title = customer_alias_key(title)
    matches = [
        customer
        for alias, customer in canonical_by_alias.items()
        if alias and alias in normalized_title
    ]
    return matches[0] if len(set(matches)) == 1 else ""


def parse_quote_rows(
    worksheet: Any,
    *,
    canonical_by_alias: dict[str, str],
    max_rows: int,
) -> list[ParsedRow]:
    """Read a customer-specific price appendix when its fields are explicit."""
    if "报价" not in worksheet.title and "报价" not in " ".join(
        clean_cell_text(value)
        for row in worksheet.iter_rows(max_row=3, values_only=True)
        for value in row
    ):
        return []
    customer_name = _title_customer(worksheet, canonical_by_alias)
    if not customer_name:
        return []
    header_row = 0
    mapping: dict[str, int] = {}
    for row_number, raw_values in enumerate(
        worksheet.iter_rows(max_row=30, values_only=True), start=1
    ):
        candidate = _field_mapping(tuple(raw_values))
        if {"name", "specification", "price"} <= set(candidate):
            header_row, mapping = row_number, candidate
            break
    if not header_row:
        return []
    source_date, source_date_column = _source_date_from_values(
        tuple(value for row in worksheet.iter_rows(max_row=3, values_only=True) for value in row),
        max_columns=80,
    )
    rows: list[ParsedRow] = []
    for row_number, raw_values in enumerate(
        worksheet.iter_rows(min_row=header_row + 1, values_only=True),
        start=header_row + 1,
    ):
        values = tuple(raw_values)
        name = clean_cell_text(
            values[mapping["name"] - 1] if len(values) >= mapping["name"] else ""
        )
        model_number = (
            clean_cell_text(values[mapping["model_number"] - 1])
            if "model_number" in mapping and len(values) >= mapping["model_number"]
            else ""
        )
        specification = _number(
            values[mapping["specification"] - 1] if len(values) >= mapping["specification"] else ""
        )
        price = _number(values[mapping["price"] - 1] if len(values) >= mapping["price"] else "")
        if not _looks_like_product(name) or specification is None or price is None:
            continue
        rows.append(
            ParsedRow(
                sheet=worksheet.title,
                row_number=row_number,
                values={
                    "customer_name": customer_name,
                    **({"model_number": model_number} if model_number else {}),
                    "name": name,
                    "specification": specification,
                    "price": price,
                },
                provenance={
                    "sheet": worksheet.title,
                    "row": row_number,
                    "source_kind": "customer_quote",
                    "header_rows": {"start": header_row, "end": header_row},
                    "source_date": source_date,
                    "source_date_column": source_date_column or None,
                },
            )
        )
        if len(rows) >= max_rows:
            break
    return rows


__all__ = [
    "customer_alias_key",
    "ledger_row_verification",
    "parse_quote_rows",
    "parse_shipment_history_rows",
    "parse_structured_shipment_history_rows",
    "product_match_key",
]
