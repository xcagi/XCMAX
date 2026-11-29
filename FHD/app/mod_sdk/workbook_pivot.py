"""Native XLSX pivots through the pinned Excelize Python binding."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook
from openpyxl.pivot.fields import Index
from openpyxl.pivot.table import AutoSortScope, PivotArea, Reference
from openpyxl.utils import range_boundaries


def _layout(book, phase):
    source = book[phase["source_sheet"]]
    target = book[phase["sheet"]]
    left, top, right, bottom = range_boundaries(phase["source_range"])
    out_left, out_top, out_right, out_bottom = range_boundaries(phase["range"])
    if (
        source is target
        or bottom <= top
        or bottom - top > 10000
        or right - left > 99
        or out_right - out_left != len(phase["values"])
        or out_bottom - out_top > 10001
        or max(right, out_right) > 16384
        or max(bottom, out_bottom) > 1048576
        or "!" in source.title
        or "!" in target.title
    ):
        raise ValueError("透视源和输出范围无效")
    headers = [source.cell(top, col).value for col in range(left, right + 1)]
    if any(not isinstance(value, str) or not value.strip() for value in headers) or (
        len(set(headers)) != len(headers)
    ):
        raise ValueError("透视源范围需要唯一的文本列标题")
    captions = [item["name"] for item in phase["values"]]
    if len(set(captions)) != len(captions) or phase["sort_by"] not in captions:
        raise ValueError("透视汇总列标题或排序字段无效")
    row_field = headers.index(phase["row_field"])
    fields = [headers.index(item["field"]) for item in phase["values"]]
    return source, target, (left, top, bottom), (out_left, out_top, out_bottom), row_field, fields


def validate_pivot(book, phase):
    _, target, _, (left, top, bottom), _, _ = _layout(book, phase)
    if any(
        cell.value is not None
        for row in target.iter_rows(
            min_row=top, max_row=bottom, min_col=left, max_col=left + len(phase["values"])
        )
        for cell in row
    ):
        raise ValueError("透视输出区域必须为空，防止覆盖现有数据")


def _group_totals(xlsx, source, bounds, row_field, fields):
    left, top, bottom = bounds
    groups: dict[str, list[Decimal]] = {}
    for row in range(top + 1, bottom + 1):
        label = source.cell(row, left + row_field).value
        if not isinstance(label, str) or not label or label.startswith("="):
            raise ValueError("透视行字段必须为非空文本")
        totals = groups.setdefault(label, [Decimal(0)] * len(fields))
        values: dict[int, Decimal] = {}
        for index, field in enumerate(fields):
            if field not in values:
                cell = source.cell(row, left + field)
                value = (
                    xlsx.calc_cell_value(source.title, cell.coordinate)
                    if cell.data_type == "f"
                    else cell.value
                )
                try:
                    values[field] = Decimal(str(value or 0))
                except InvalidOperation as exc:
                    raise ValueError(
                        f"透视源 {source.title}!{cell.coordinate} 不是可计算的数值"
                    ) from exc
                if not values[field].is_finite():
                    raise ValueError(f"透视源 {source.title}!{cell.coordinate} 不是有限数值")
            totals[index] += values[field]
    return groups


def add_native_pivots(path: Path, phases: list[dict]) -> None:
    from excelize import (
        PivotTableField,
        PivotTableOptions,
        PivotTableShowValuesAs,
        PivotTableShowValuesAsType,
        open_file,
    )

    from app.application.agent_orchestrator.workbook_recalculation import _inspect_package

    _inspect_package(path.read_bytes(), path.suffix.lower())
    with TemporaryDirectory(dir=path.parent, prefix="native-pivot-") as directory:
        staged = Path(directory) / path.name
        book = load_workbook(path)
        xlsx = open_file(str(path))
        layouts = []
        try:
            for phase in phases:
                validate_pivot(book, phase)
                source, target, src, dest, row_field, fields = _layout(book, phase)
                out_left, out_top, out_bottom = dest
                grouped = _group_totals(xlsx, source, src, row_field, fields)
                if out_top + len(grouped) + 2 > out_bottom:
                    raise ValueError("透视输出区域需要容纳分组和总计行")
                xlsx.add_pivot_table(
                    PivotTableOptions(
                        data_range=f"{source.title}!{phase['source_range']}",
                        pivot_table_range=f"{target.title}!{phase['range']}",
                        name=phase["name"],
                        rows=[PivotTableField(data=phase["row_field"])],
                        data=[
                            PivotTableField(
                                data=item["field"],
                                name=item["name"],
                                subtotal="Sum",
                                num_fmt=10 if item["display"] == "percent_of_total" else 0,
                                show_values_as=PivotTableShowValuesAs(
                                    type=(
                                        PivotTableShowValuesAsType.PivotTableShowValuesAsPercentOfGrandTotal
                                        if item["display"] == "percent_of_total"
                                        else PivotTableShowValuesAsType.PivotTableShowValuesAsNoCalculation
                                    )
                                ),
                            )
                            for item in phase["values"]
                        ],
                        row_grand_totals=True,
                        col_grand_totals=True,
                    )
                )
                layouts.append((phase, dest, row_field, grouped))
            xlsx.save_as(str(staged))
        finally:
            xlsx.close()
            book.close()
        book = load_workbook(staged)
        try:
            for phase, (left, top, _), row_field, grouped in layouts:
                target = book[phase["sheet"]]
                pivot = next(item for item in target._pivots if item.name == phase["name"])
                values = phase["values"]
                sort = [item["name"] for item in values].index(phase["sort_by"])
                field = pivot.pivotFields[row_field]
                field.sortType = "descending"
                field.autoSortScope = AutoSortScope(
                    pivotArea=PivotArea(
                        dataOnly=False,
                        outline=False,
                        fieldPosition=0,
                        references=[Reference(field=4294967294, selected=False, x=[Index(v=sort)])],
                    )
                )
                total = [sum(column, Decimal(0)) for column in zip(*grouped.values(), strict=True)]
                rows = sorted(grouped.items(), key=lambda row: (-row[1][sort], row[0]))
                header = top + 1
                for offset, name in enumerate(
                    [phase["row_field"], *(item["name"] for item in values)]
                ):
                    target.cell(header, left + offset, name)
                for row, (label, numbers) in enumerate([*rows, ("总计", total)], start=header + 1):
                    target.cell(row, left, label)
                    for index, (value, item) in enumerate(zip(numbers, values, strict=True)):
                        cell = target.cell(row, left + index + 1)
                        if item["display"] == "percent_of_total":
                            cell.value = float(value / total[index]) if total[index] else 0
                            cell.number_format = "0.00%"
                        else:
                            cell.value = float(value)
            book.save(staged)
        finally:
            book.close()
        staged.replace(path)


def pivot_matches(book, phase) -> bool:
    source, target, _, (left, top, bottom), row_field, fields = _layout(book, phase)
    pivot = next((item for item in target._pivots if item.name == phase["name"]), None)
    if pivot is None or pivot.location.ref != phase["range"].replace("$", ""):
        return False
    origin = pivot.cache.cacheSource.worksheetSource
    field = pivot.pivotFields[row_field]
    sort = [item["name"] for item in phase["values"]].index(phase["sort_by"])
    return (
        origin.sheet == source.title
        and origin.ref == phase["source_range"].replace("$", "")
        and pivot.rowFields[0].x == row_field
        and field.sortType == "descending"
        and field.autoSortScope.pivotArea.references[0].x[0].v == sort
        and len(pivot.dataFields) == len(fields)
        and all(
            native.fld == column
            and native.name == expected["name"]
            and native.subtotal == "sum"
            and (
                native.showDataAs == "percentOfTotal"
                if expected["display"] == "percent_of_total"
                else native.showDataAs == "normal"
            )
            for native, column, expected in zip(
                pivot.dataFields, fields, phase["values"], strict=True
            )
        )
        and target.cell(top + 1, left).value == phase["row_field"]
        and any(
            target.cell(row, left + sort + 1).data_type == "n"
            and target.cell(row, left + sort + 1).value is not None
            for row in range(top + 2, bottom + 1)
        )
    )
