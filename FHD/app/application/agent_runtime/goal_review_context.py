"""Lossless wire compaction for immutable independent-review evidence."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from app.infrastructure.llm.model_context_windows import ModelLimits


def review_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def review_input_size(messages: list[dict[str, str]], schema: dict[str, Any]) -> int:
    # UTF-8 byte count bounds byte-level tokenizers and includes punctuation,
    # numeric cells and the schema sent separately in Responses text.format.
    return sum(len(item["content"].encode("utf-8")) + 16 for item in messages) + len(
        review_json(schema).encode("utf-8")
    )


def review_input_limit(context_window: int, input_ceiling: int, output_tokens: int) -> int:
    return ModelLimits(
        context_window=context_window,
        input_ceiling=input_ceiling or context_window,
    ).input_budget(output_tokens)


def fold_review_evidence(payload: dict[str, Any]) -> dict[str, Any]:
    """Share exact content while keeping each receipt, evidence ID and source address."""
    rows = payload["evidence"]
    counts: Counter[str] = Counter()
    blocks_by_text: dict[str, list[dict[str, str]]] = {}
    documents = (payload.get("file_evidence") or {}).values()
    for document in documents:
        blocks = document["blocks"]
        source = (payload.get("source_catalogue") or {}).get(
            f"attachment:{document.get('sha256')}", {}
        )
        preview = source.get("text")
        if not preview:
            continue
        offset = 0
        parts: list[dict[str, str]] = []
        for block_id, text in blocks.items():
            position = preview.find(text, offset)
            if position < offset or preview[offset:position].strip():
                break
            parts.append({"block_id": block_id, "before": preview[offset:position]})
            offset = position + len(text)
        else:
            if len(parts) > 1 and not preview[offset:].strip():
                parts.append({"after": preview[offset:]})
                blocks_by_text[preview] = parts

    def census(value: Any) -> None:
        if isinstance(value, (dict, list, str)):
            encoded = review_json(value)
            if len(encoded.encode("utf-8")) >= 52:
                counts[encoded] += 1
        if isinstance(value, dict):
            for item in value.values():
                census(item)
        if isinstance(value, list):
            for item in value:
                census(item)

    for row in rows:
        census(row)
    shareable = (
        "original_request",
        "source_catalogue",
        "response",
        "response_blocks",
        "file_evidence",
    )
    for key in shareable:
        census(payload.get(key))
    pool: dict[str, Any] = {}
    references: dict[str, str] = {}

    def fold(value: Any, *, share: bool = True) -> Any:
        if isinstance(value, str) and value in blocks_by_text:
            return {"receipt_text_parts": blocks_by_text[value]}
        if share and isinstance(value, (dict, list, str)):
            encoded = review_json(value)
            if counts[encoded] > 1:
                if encoded not in references:
                    key = f"d{len(references) + 1}"
                    references[encoded] = key
                    pool[key] = fold(value, share=False)
                return {"receipt_value_ref": references[encoded]}
        if isinstance(value, dict):
            folded = {key: fold(item) for key, item in value.items()}
            # Reserve wire markers for the projection, even when an original
            # tool returned an object with those exact keys.
            if folded.keys() in (
                {"receipt_value_ref"},
                {"receipt_rows", "fields", "constants"},
                {"receipt_sparse_rows", "fields", "constants", "defaults"},
                {"receipt_literal"},
                {"receipt_text_parts"},
            ):
                return {"receipt_literal": folded}
            return folded
        if isinstance(value, list):
            if (
                len(value) > 1
                and isinstance(value[0], dict)
                and all(isinstance(item, dict) and item.keys() == value[0].keys() for item in value)
            ):
                columns = [
                    key for key in value[0] if len({review_json(item[key]) for item in value}) > 1
                ]
                dense = {
                    "fields": columns,
                    "constants": fold(
                        {key: value[0][key] for key in value[0] if key not in columns}
                    ),
                    "receipt_rows": [[fold(item[key]) for key in columns] for item in value],
                }
                matrix = dense["receipt_rows"]
                if len(matrix) < 16 or not columns:
                    return dense
                defaults = [
                    json.loads(Counter(review_json(v) for v in column).most_common(1)[0][0])
                    for column in zip(*matrix, strict=True)
                ]
                sparse = {
                    "fields": columns,
                    "constants": dense["constants"],
                    "defaults": defaults,
                    "receipt_sparse_rows": [
                        {
                            str(i): v
                            for i, v in enumerate(row)
                            if review_json(v) != review_json(defaults[i])
                        }
                        for row in matrix
                    ],
                }
                return sparse if len(review_json(sparse)) < len(review_json(dense)) else dense
            return [fold(item) for item in value]
        return value

    # Receipt and evidence identifiers remain visible on every top-level row.
    evidence = [fold(row, share=False) for row in rows]
    return {
        **payload,
        **{key: fold(payload[key]) for key in shareable if key in payload},
        "evidence": evidence,
        "receipt_values": pool,
        "receipt_encoding": (
            "receipt_value_ref 引用 receipt_values 中同名原值，可以递归展开。"
            "receipt_rows 的每行按 fields 顺序与 constants 合成一个原始对象；"
            "receipt_sparse_rows 用 defaults 作底，按每行 0 起始的字段序号覆盖，再合并 constants。"
            "receipt_literal 的外层仅表示保留其内部键名。"
            "receipt_text_parts 按顺序拼接 before、对应的文件原文块和末尾 after。"
            "各回执仍使用自身 evidence_id，保留来源中的原行和原单元格地址。"
            "核验输出使用 Responses 请求的结构化输出 schema。"
        ),
    }
