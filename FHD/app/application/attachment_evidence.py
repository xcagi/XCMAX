"""Owner-scoped attachment metadata and saved previews for the canonical runtime.

This compatibility adapter never interprets the user's goal or selects tools.
Registered upload references are resolved separately by runtime goal admission.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from app.application.attachment_artifacts.store import ArtifactStore
from app.utils.operational_errors import BOUNDARY_ERRORS

logger = logging.getLogger(__name__)
_DISABLED_VALUES = {"0", "false", "off", "no"}


def evidence_enabled() -> bool:
    raw = str(os.getenv("XCAGI_ATTACHMENT_EVIDENCE", "") or "").strip().lower()
    return raw not in _DISABLED_VALUES


def evidence_system_block(evidence: str) -> str:
    text = str(evidence or "").strip()
    if not text:
        return ""
    return (
        "【附件证据】以下是附件元数据和有限预览，不代表已读取完整文件。"
        "只依据该证据中的数字作答，不要编造；不能据预览作全量统计。"
        "完整读取和分析须由当前任务使用已登记的附件引用完成。\n"
        f"{text}\n"
        "【证据结束】"
    )


async def collect_evidence(
    message: str,
    artifact_ids: list[str],
    *,
    store: ArtifactStore | None = None,
    user_id: str = "",
    memory_context: dict[str, Any] | None = None,
    limit_calls: int = 3,
    max_chars: int = 4000,
) -> dict[str, Any]:
    """Read only requested, owned records; the legacy goal arguments are inert.

    ``message``, ``user_id``, ``memory_context`` and ``limit_calls`` remain for
    compatibility. The scoped store owns authorization; the runtime owns model
    decisions, memory recall and tool execution.
    """
    result: dict[str, Any] = {"evidence": "", "trace": [], "artifacts": []}
    if store is None:
        return result
    raw_ids = artifact_ids if isinstance(artifact_ids, (list, tuple, set)) else []
    records = []
    for artifact_id in dict.fromkeys(str(item).strip() for item in raw_ids if str(item).strip()):
        try:
            record = store.get(artifact_id)
        except BOUNDARY_ERRORS:
            logger.debug("attachment preview unavailable", exc_info=True)
            continue
        if record is not None:
            records.append(record)
    if not records:
        return result
    result["manifest"] = [
        {"id": record.id, "name": record.name, "suffix": record.suffix} for record in records
    ]
    if not evidence_enabled():
        return result
    sections = [
        f"【工件 {record.name} / 预览】\n"
        + json.dumps(
            {
                "sheets": [
                    {
                        **sheet.to_dict(),
                        "truncated": sheet.truncated or sheet.row_count > len(sheet.rows_preview),
                    }
                    for sheet in record.sheets
                ]
            },
            ensure_ascii=False,
        )
        for record in records
    ]
    return {
        **result,
        "evidence": "\n\n".join(sections)[: max(0, int(max_chars))],
        "artifacts": [record.id for record in records],
    }
