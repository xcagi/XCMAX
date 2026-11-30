from pathlib import Path

ROOT = Path.cwd()
MODROOT = ROOT / "成都修茈科技有限公司" / "MODstore_deploy"


def replace(rel: str, old: str, new: str) -> None:
    path = MODROOT / rel
    text = path.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"{rel}: expected one exact repair target, found {count}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


replace(
    "modstore_server/branch_janitor.py",
    ") -> subprocess.CompletedProcess:\n    return subprocess.run(\n",
    ") -> subprocess.CompletedProcess[str]:\n    return subprocess.run(\n",
)

replace(
    "modstore_server/auto_approve_policy.py",
    "from typing import Any, Dict, Optional, Sequence, Tuple\n\nfrom modstore_server.operational_errors import RECOVERABLE_ERRORS\n",
    "from typing import Any, Dict, Optional, Sequence, Tuple, cast\n\nfrom sqlalchemy.engine import CursorResult\n\nfrom modstore_server.operational_errors import RECOVERABLE_ERRORS\n",
)
replace(
    "modstore_server/auto_approve_policy.py",
    '''        changed = session.execute(
            update(EmployeeChangeRequest)
            .where(
                EmployeeChangeRequest.id == int(change_request_id),
                EmployeeChangeRequest.status == "pending",
            )
            .values(
                status="failed",
                error=f"narrow_ci_failed:{str(failed_step or 'unknown')}"[:2000],
            )
        )
        session.commit()
    return changed.rowcount == 1
''',
    '''        changed = cast(
            CursorResult[Any],
            session.execute(
                update(EmployeeChangeRequest)
                .where(
                    EmployeeChangeRequest.id == int(change_request_id),
                    EmployeeChangeRequest.status == "pending",
                )
                .values(
                    status="failed",
                    error=f"narrow_ci_failed:{str(failed_step or 'unknown')}"[:2000],
                )
            ),
        )
        session.commit()
    return changed.rowcount == 1
''',
)

replace(
    "modstore_server/change_merge.py",
    "    from modstore_server.services.llm import chat_dispatch_via_session\n",
    '''    from modstore_server.services.llm import (
        chat_dispatch_via_platform_only,
        resolve_platform_bench_llm,
    )
''',
)
replace(
    "modstore_server/change_merge.py",
    '''    async def propose() -> str:
        chunks = []
        async for chunk in chat_dispatch_via_session(
            messages=[{"role": "user", "content": prompt}],
            provider="auto",
            model="auto",
            stream=False,
        ):
            if isinstance(chunk, str):
                chunks.append(chunk)
            elif isinstance(chunk, dict) and isinstance(chunk.get("content"), str):
                chunks.append(chunk["content"])
        return "".join(chunks)
''',
    '''    async def propose() -> str:
        provider, model = resolve_platform_bench_llm()
        if not provider or not model:
            raise RuntimeError("platform LLM is not configured for merge review")
        response = await chat_dispatch_via_platform_only(
            provider,
            model,
            [{"role": "user", "content": prompt}],
        )
        if response.get("ok") is not True:
            raise RuntimeError(str(response.get("error") or "model merge failed"))
        content = response.get("content")
        if not isinstance(content, str):
            raise ValueError("model returned an invalid merge candidate")
        return content
''',
)

replace(
    "modstore_server/employee_change_request_service.py",
    "from typing import Any, Dict\n\nfrom modstore_server.employee_change_request_submission import (\n",
    "from typing import Any, Dict, cast\n\nfrom sqlalchemy.engine import CursorResult\n\nfrom modstore_server.employee_change_request_submission import (\n",
)
replace(
    "modstore_server/employee_change_request_service.py",
    "                attempt = {\n",
    "                attempt: Dict[str, Any] = {\n",
)
replace(
    "modstore_server/employee_change_request_service.py",
    '''        result = session.execute(
            update(EmployeeChangeRequest)
            .where(
                EmployeeChangeRequest.id == cid,
                EmployeeChangeRequest.status == "applying",
                EmployeeChangeRequest.diff_blob == expected_blob,
            )
            .values(status=status, diff_blob=blob, error=error[:2000], **values)
        )
        if result.rowcount != 1:
''',
    '''        persist_result = cast(
            CursorResult[Any],
            session.execute(
                update(EmployeeChangeRequest)
                .where(
                    EmployeeChangeRequest.id == cid,
                    EmployeeChangeRequest.status == "applying",
                    EmployeeChangeRequest.diff_blob == expected_blob,
                )
                .values(status=status, diff_blob=blob, error=error[:2000], **values)
            ),
        )
        if persist_result.rowcount != 1:
''',
)
replace(
    "modstore_server/employee_change_request_service.py",
    '''                result = session.execute(
                    update(EmployeeChangeRequest)
                    .where(
                        EmployeeChangeRequest.id == cid,
                        EmployeeChangeRequest.status == "pending",
                        EmployeeChangeRequest.diff_blob == raw_blob,
                    )
                    .values(
                        status="applying",
                        diff_blob=expected_blob,
                        error="",
                        approved_by_user_id=actor or None,
                        approved_at=datetime.now(UTC),
                    )
                )
                if result.rowcount != 1:
''',
    '''                claim_result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(EmployeeChangeRequest)
                        .where(
                            EmployeeChangeRequest.id == cid,
                            EmployeeChangeRequest.status == "pending",
                            EmployeeChangeRequest.diff_blob == raw_blob,
                        )
                        .values(
                            status="applying",
                            diff_blob=expected_blob,
                            error="",
                            approved_by_user_id=actor or None,
                            approved_at=datetime.now(UTC),
                        )
                    ),
                )
                if claim_result.rowcount != 1:
''',
)
replace(
    "modstore_server/employee_change_request_service.py",
    '''                    changed = session.execute(
                        update(EmployeeChangeRequest)
                        .where(
                            EmployeeChangeRequest.id == cid,
                            EmployeeChangeRequest.status == "pending",
                            EmployeeChangeRequest.diff_blob == raw_blob,
                        )
                        .values(
                            status="conflicted" if isinstance(exc, ChangeConflict) else "failed",
                            error=error[:2000],
                        )
                    )
                    session.commit()
                    terminal_recorded = changed.rowcount == 1
''',
    '''                    settlement_result = cast(
                        CursorResult[Any],
                        session.execute(
                            update(EmployeeChangeRequest)
                            .where(
                                EmployeeChangeRequest.id == cid,
                                EmployeeChangeRequest.status == "pending",
                                EmployeeChangeRequest.diff_blob == raw_blob,
                            )
                            .values(
                                status=(
                                    "conflicted" if isinstance(exc, ChangeConflict) else "failed"
                                ),
                                error=error[:2000],
                            )
                        ),
                    )
                    session.commit()
                    terminal_recorded = settlement_result.rowcount == 1
''',
)
replace(
    "modstore_server/employee_change_request_service.py",
    '''        result = {
            "ok": False,
            "error": error,
            "requires_reconciliation": uncertain,
            "retryable": not claimed and isinstance(exc, BlockingIOError),
        }
        if isinstance(exc, ChangeConflict) and strategy == "llm_merge" and not write_started:
            result["merge_candidate"] = resolve_conflict(cid, strategy)
        return result
''',
    '''        failure_result: Dict[str, Any] = {
            "ok": False,
            "error": error,
            "requires_reconciliation": uncertain,
            "retryable": not claimed and isinstance(exc, BlockingIOError),
        }
        if isinstance(exc, ChangeConflict) and strategy == "llm_merge" and not write_started:
            failure_result["merge_candidate"] = resolve_conflict(cid, strategy)
        return failure_result
''',
)

replace(
    "tests/test_change_merge.py",
    r'''def test_llm_error_does_not_return_the_later_version(monkeypatch):
    from modstore_server.change_merge import llm_merge_contents

    async def unavailable(**kwargs):
        raise ValueError("model unavailable")
        yield "unreachable"

    monkeypatch.setattr("modstore_server.services.llm.chat_dispatch_via_session", unavailable)
    with pytest.raises(ValueError):
        llm_merge_contents("original", "other work", "later proposal", "note.txt")


def test_llm_candidate_receives_complete_versions(monkeypatch):
    from modstore_server.change_merge import llm_merge_contents

    seen = []

    async def propose(**kwargs):
        seen.append(kwargs["messages"])
        yield "review candidate\n"

    monkeypatch.setattr("modstore_server.services.llm.chat_dispatch_via_session", propose)
    text = "x" * 4500 + "END_OF_VALID_WORK"
    assert llm_merge_contents(text, text, text, "note.txt") == "review candidate\n"
    assert seen[0][0]["content"].count("END_OF_VALID_WORK") == 3
''',
    r'''def test_llm_error_does_not_return_the_later_version(monkeypatch):
    from modstore_server.change_merge import llm_merge_contents

    async def unavailable(*args, **kwargs):
        raise ValueError("model unavailable")

    monkeypatch.setattr(
        "modstore_server.services.llm.resolve_platform_bench_llm",
        lambda: ("test-provider", "test-model"),
    )
    monkeypatch.setattr(
        "modstore_server.services.llm.chat_dispatch_via_platform_only", unavailable
    )
    with pytest.raises(ValueError):
        llm_merge_contents("original", "other work", "later proposal", "note.txt")


def test_llm_candidate_receives_complete_versions(monkeypatch):
    from modstore_server.change_merge import llm_merge_contents

    seen = []

    async def propose(provider, model, messages, **kwargs):
        seen.append(messages)
        return {"ok": True, "content": "review candidate\n"}

    monkeypatch.setattr(
        "modstore_server.services.llm.resolve_platform_bench_llm",
        lambda: ("test-provider", "test-model"),
    )
    monkeypatch.setattr(
        "modstore_server.services.llm.chat_dispatch_via_platform_only", propose
    )
    text = "x" * 4500 + "END_OF_VALID_WORK"
    assert llm_merge_contents(text, text, text, "note.txt") == "review candidate\n"
    assert seen[0][0]["content"].count("END_OF_VALID_WORK") == 3
''',
)
