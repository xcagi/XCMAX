"""
对话服务模块

提供对话历史和会话管理的业务逻辑。
"""

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import AIConversation, AIConversationSession
from app.db.session import get_db
from app.domain.conversation.message_visibility import (
    EMPLOYEE_MEMORY_PREFIX,
    employee_memory_rows,
    employee_memory_session,
    is_employee_memory,
    ordered_public_sessions,
    public_messages,
)
from app.domain.shared_services.mobile_push import notify_user
from app.neuro_bus.event_publisher_mixin import NeuroEventPublisherMixin
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

# 已删除会话的排队回复是终态，但调度器仍会周期性扫描回执。记住这些会话，
# 让恢复循环直接跳过，而不是每轮都开事务再回滚。结论同时落 SQLite，
# 后端重启后无需再把历史会话整体重试一遍。
_DELETED_CONVERSATIONS: set[str] = set()
_DELETED_CONVERSATIONS_LOCK = threading.Lock()
_DELETED_CONVERSATIONS_MAX = 4096
_DELETED_STORE_LOCK = threading.RLock()
_DELETED_STORE: Any = None
_DELETED_STORE_DISABLED = False
_DELETED_STORE_TTL_SECONDS = 7 * 24 * 3600


def _deleted_store() -> Any:
    global _DELETED_STORE, _DELETED_STORE_DISABLED
    if _DELETED_STORE is not None or _DELETED_STORE_DISABLED:
        return _DELETED_STORE
    # 测试进程共享同一个数据目录，跨用例残留会让“已删除”结论串味；测试只用内存。
    if os.environ.get("PYTEST_CURRENT_TEST"):
        _DELETED_STORE_DISABLED = True
        return None
    with _DELETED_STORE_LOCK:
        if _DELETED_STORE is not None or _DELETED_STORE_DISABLED:
            return _DELETED_STORE
        try:
            import sqlite3

            from app.utils.path_io.path_utils import get_app_data_dir

            path = os.path.join(get_app_data_dir(), "deleted_conversations.sqlite3")
            conn = sqlite3.connect(path, timeout=5, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS deleted_conversations ("
                "session_id TEXT PRIMARY KEY, deleted_at REAL NOT NULL)"
            )
            conn.execute(
                "DELETE FROM deleted_conversations WHERE deleted_at < ?",
                (time.time() - _DELETED_STORE_TTL_SECONDS,),
            )
            conn.commit()
        except RECOVERABLE_ERRORS:
            _DELETED_STORE_DISABLED = True
            return None
        _DELETED_STORE = conn
        return _DELETED_STORE


def conversation_known_deleted(session_id: str) -> bool:
    if not session_id:
        return False
    with _DELETED_CONVERSATIONS_LOCK:
        if session_id in _DELETED_CONVERSATIONS:
            return True
    conn = _deleted_store()
    if conn is None:
        return False
    try:
        with _DELETED_STORE_LOCK:
            row = conn.execute(
                "SELECT 1 FROM deleted_conversations WHERE session_id=?", (session_id,)
            ).fetchone()
    except RECOVERABLE_ERRORS:
        return False
    if row is None:
        return False
    with _DELETED_CONVERSATIONS_LOCK:
        _DELETED_CONVERSATIONS.add(session_id)
    return True


def _remember_deleted_conversation(session_id: str) -> None:
    with _DELETED_CONVERSATIONS_LOCK:
        if len(_DELETED_CONVERSATIONS) >= _DELETED_CONVERSATIONS_MAX:
            _DELETED_CONVERSATIONS.clear()
        _DELETED_CONVERSATIONS.add(session_id)
    conn = _deleted_store()
    if conn is None:
        return
    try:
        with _DELETED_STORE_LOCK:
            conn.execute(
                "INSERT OR REPLACE INTO deleted_conversations (session_id, deleted_at) "
                "VALUES (?, ?)",
                (session_id, time.time()),
            )
            conn.commit()
    except RECOVERABLE_ERRORS:
        _ = None


class ConversationRevisionError(ValueError):
    """The conversation was deleted or changed after this turn started."""


def begin_conversation_write(db: Session) -> None:
    # SQLite ignores FOR UPDATE. Reserve its write transaction before reading.
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")


def lock_conversation_session(
    db: Session,
    *,
    session_id: str,
    user_id: int | None,
    expected_revision: int | None = None,
    create: bool = False,
    employee_memory: bool = False,
) -> AIConversationSession:
    if session_id.startswith(EMPLOYEE_MEMORY_PREFIX) != employee_memory:
        raise PermissionError("conversation session is reserved for employee memory")
    query = db.query(AIConversationSession).filter(AIConversationSession.session_id == session_id)
    session = query.with_for_update().first()
    if session is None:
        if not create or expected_revision not in (None, 0):
            raise ConversationRevisionError("conversation no longer exists")
        try:
            with db.begin_nested():
                session = AIConversationSession(
                    session_id=session_id,
                    user_id=user_id,
                    revision=0,
                    message_count=0,
                    created_at=datetime.now(),
                )
                db.add(session)
                db.flush()
        except IntegrityError:
            session = query.with_for_update().one()
    if session.user_id != user_id:
        raise PermissionError("conversation session belongs to another user")
    if session.deleted_at is not None:
        raise ConversationRevisionError("conversation was deleted")
    if expected_revision is not None and session.revision != expected_revision:
        raise ConversationRevisionError("conversation changed after this turn started")
    return session


class _MessageTitleParser(HTMLParser):
    """Extract title text from a bounded prefix without a backtracking tag regex."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _message_title(content: str) -> str:
    parser = _MessageTitleParser()
    # A title needs only 48 visible characters; arbitrary message bodies must
    # not make title extraction parse an unbounded malformed HTML fragment.
    parser.feed((content or "")[:4096])
    parser.close()
    plain = " ".join("".join(parser.parts).split())
    return f"{plain[:48]}…" if len(plain) > 48 else plain


def public_session_metadata(db, session: AIConversationSession):
    """Project legacy mixed sessions without rewriting old data or manual titles."""
    rows = db.query(AIConversation).filter(
        AIConversation.session_id == session.session_id,
        AIConversation.user_id == (str(session.user_id) if session.user_id is not None else None),
    )
    title, summary, count, updated = (
        session.title,
        session.summary,
        session.message_count,
        session.last_message_at,
    )
    if rows.filter(employee_memory_rows(db)).with_entities(AIConversation.id).first():
        users = rows.filter(AIConversation.role == "user").order_by(AIConversation.id)
        first_user = users.first()
        first_private_user = users.filter(employee_memory_rows(db)).first()
        if (
            first_user is not None
            and first_user is first_private_user
            and title == _message_title(first_user.content)
        ):
            title = None
        rows = rows.filter(public_messages(db))
        last = rows.order_by(AIConversation.id.desc()).first()
        summary, count, updated = (
            _message_title(last.content)[:120] if last else "",
            rows.count(),
            last.created_at if last else None,
        )
    if not (title or "").strip():
        first = rows.filter(AIConversation.role == "user").order_by(AIConversation.id).first()
        title = _message_title(first.content) if first else title
    return title, summary, count, updated


def queued_chat_binding(
    metadata: dict, *, include_legacy: bool = False
) -> tuple[str, str, str] | None:
    harness = metadata.get("business_harness") or {}
    summary = metadata.get("summary") or {}
    if not isinstance(harness, dict) or not isinstance(summary, dict):
        return None
    turn, run, scope = (harness.get(key) for key in ("turn_id", "run_id", "conversation_key"))
    if (
        harness.get("recall_bound") is True
        and (
            harness.get("queued_reply") is True
            or include_legacy
            and "queued_reply" not in harness
            and summary.get("status") == "queued"
        )
        and isinstance(turn, str)
        and turn
        and isinstance(run, str)
        and run
        and isinstance(scope, str)
        and scope
        and summary.get("turn_id") == turn
        and summary.get("run_id") == run
    ):
        return turn, run, scope
    return None


class ConversationService(NeuroEventPublisherMixin):
    """对话服务类"""

    def __init__(self):
        """初始化对话服务"""
        pass

    @staticmethod
    def _normalize_user_id(user_id: Any) -> int | None:
        """兼容历史 user_id 字段：非数字值回退为 None。"""
        if user_id is None:
            return None
        if isinstance(user_id, int):
            return user_id
        text = str(user_id).strip()
        if not text:
            return None
        if text.isdigit():
            return int(text)
        return None

    def save_message(
        self,
        session_id: str,
        user_id: str,
        role: str,
        content: str,
        intent: str = "",
        metadata: str = "",
        *,
        idempotency_key: str = "",
        expected_revision: int | None = None,
    ) -> int:
        from app.domain.conversation.client_metadata import strip_client_recall_binding

        return self.save_turn(
            session_id=session_id,
            user_id=user_id,
            expected_revision=expected_revision,
            messages=[
                {
                    "role": role,
                    "content": content,
                    "intent": intent,
                    "metadata": strip_client_recall_binding(metadata),
                    "idempotency_key": idempotency_key,
                }
            ],
        )[0]

    def save_turn(
        self,
        *,
        session_id: str,
        user_id: str,
        messages: list[dict[str, Any]],
        expected_revision: int | None = None,
        _employee_memory: bool = False,
    ) -> list[int]:
        """Commit a complete receipt atomically, fenced by the conversation revision."""
        owner = self._normalize_user_id(user_id)
        message_owner = str(user_id) if user_id is not None else None
        ids: list[int] = []
        notifications: list[tuple[int, int, str]] = []
        with get_db() as db:
            begin_conversation_write(db)
            session = lock_conversation_session(
                db,
                session_id=session_id,
                user_id=owner,
                expected_revision=expected_revision,
                create=True,
                employee_memory=_employee_memory,
            )
            for item in messages:
                role, content = str(item["role"]), str(item["content"])
                intent = str(item.get("intent") or "")
                metadata = item.get("metadata") or "{}"
                payload = json.loads(metadata)
                if not isinstance(payload, dict):
                    raise ValueError("conversation metadata must be a JSON object")
                if is_employee_memory(payload) != _employee_memory:
                    raise ValueError("employee memory must use its private session")
                key = str(item.get("idempotency_key") or "").strip()
                if len(key) > 256:
                    raise ValueError("conversation idempotency key is too long")
                if key:
                    payload["idempotency_key"] = key
                    # The session lock serializes duplicate writers. Search the whole
                    # indexed session, not just its last 100 messages.
                    marker = json.dumps({"idempotency_key": key}, ensure_ascii=False)[1:-1]
                    candidates = (
                        db.query(AIConversation)
                        .filter(
                            AIConversation.session_id == session_id,
                            AIConversation.user_id == message_owner,
                            AIConversation.conversation_metadata.contains(marker, autoescape=True),
                        )
                        .all()
                    )
                    prior = next(
                        (
                            row
                            for row in candidates
                            if json.loads(row.conversation_metadata or "{}").get("idempotency_key")
                            == key
                        ),
                        None,
                    )
                    if prior is not None:
                        if (prior.role, prior.content, prior.intent or "") != (
                            role,
                            content,
                            intent,
                        ):
                            saved_metadata = json.loads(prior.conversation_metadata)
                            binding = queued_chat_binding(payload)
                            if not (
                                role == prior.role == "assistant"
                                and binding is not None
                                and binding == queued_chat_binding(saved_metadata)
                                and payload["summary"].get("status") == "queued"
                                and saved_metadata.get("queued_ack_intent") == intent
                                and key.endswith(":" + uuid.uuid5(uuid.NAMESPACE_URL, content).hex)
                            ):
                                raise ValueError(
                                    "message retry does not match the original content"
                                )
                        ids.append(int(prior.id))
                        continue
                row = AIConversation(
                    session_id=session_id,
                    user_id=message_owner,
                    role=role,
                    content=content,
                    intent=intent,
                    conversation_metadata=json.dumps(payload, ensure_ascii=False, default=str),
                    created_at=datetime.now(),
                )
                db.add(row)
                db.flush()
                ids.append(int(row.id))
                if _employee_memory:
                    continue
                session.message_count = int(session.message_count or 0) + 1
                session.last_message_at = row.created_at
                session.summary = _message_title(content)[:120]
                if role == "user" and not session.title:
                    session.title = _message_title(content)
                if role == "assistant" and owner:
                    notifications.append((owner, int(row.id), content))
            db.commit()
        for notification_owner, message_id, content in notifications:
            try:
                notify_user(
                    user_id=notification_owner,
                    title="AI 助手",
                    body=content[:120],
                    data={
                        "message_id": str(message_id),
                        "session_id": session_id,
                        "source": "ai",
                        "route": f"xcagi://chat?session={session_id}",
                        "channel": "xcagi_chat",
                    },
                )
            except RECOVERABLE_ERRORS as exc:
                logger.warning("conversation push notify failed: %s", exc)
        return ids

    def settle_queued_reply(
        self,
        *,
        session_id: str,
        user_id: str,
        expected_revision: int,
        assistant: dict[str, Any],
        allow_retry_repair: bool = False,
        source_guard: Callable[[Session], AbstractContextManager[bool]] | None = None,
    ) -> int | None:
        """Replace the trusted queue acknowledgement under the original session fence."""
        replacement = json.loads(assistant["metadata"])
        binding = queued_chat_binding(replacement)
        if binding is None or replacement["summary"].get("status") == "queued":
            return None
        marker = json.dumps({"turn_id": binding[0]}, ensure_ascii=False)[1:-1]
        with get_db() as db:
            if source_guard is None:
                begin_conversation_write(db)
            with source_guard(db) if source_guard is not None else nullcontext(True) as current:
                if not current:
                    return None
                try:
                    session = lock_conversation_session(
                        db,
                        session_id=session_id,
                        user_id=self._normalize_user_id(user_id),
                        expected_revision=expected_revision,
                    )
                except ConversationRevisionError as exc:
                    # A deleted conversation is a terminal outcome for its queued
                    # reply: there is nothing left to replace, and retrying the
                    # settlement would roll back a transaction on every poll.
                    if str(exc) == "conversation was deleted":
                        _remember_deleted_conversation(session_id)
                        logger.info(
                            "skip queued reply settlement for deleted conversation %s", session_id
                        )
                        return None
                    raise
                messages = db.query(AIConversation).filter(
                    AIConversation.session_id == session_id,
                    AIConversation.user_id == user_id,
                    public_messages(db),
                )
                for row in messages.filter(
                    AIConversation.role == "assistant",
                    AIConversation.conversation_metadata.contains(marker, autoescape=True),
                ):
                    try:
                        prior = json.loads(row.conversation_metadata or "{}")
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(prior, dict) or queued_chat_binding(prior) != binding:
                        continue
                    prior_status = prior["summary"].get("status")
                    if prior_status == "queued" or (
                        allow_retry_repair
                        and (
                            prior_status in {"blocked", "failed", "unknown"}
                            or source_guard is not None
                            and prior_status
                            in {
                                "waiting_user",
                                "waiting_approval",
                                "waiting_auth",
                                "paused",
                                "running",
                            }
                        )
                        and replacement["summary"].get("status") == "completed"
                    ):
                        replacement["idempotency_key"] = prior["idempotency_key"]
                        replacement["queued_ack_intent"] = row.intent or ""
                        row.content = assistant["content"]
                        row.intent = assistant["intent"]
                        row.conversation_metadata = json.dumps(replacement, ensure_ascii=False)
                        if (
                            row.id
                            == messages.with_entities(AIConversation.id)
                            .order_by(AIConversation.id.desc())
                            .first()[0]
                        ):
                            session.summary = _message_title(row.content)[:120]
                        db.commit()
                        return int(row.id)
                    return None
        return None

    def save_employee_memory(
        self,
        session_id: str,
        *,
        user_id: str,
        tenant_id: str,
        employee_id: str,
        task: str,
        summary: str,
        metadata: str,
    ) -> None:
        self.save_turn(
            session_id=employee_memory_session(session_id, user_id, tenant_id, employee_id),
            user_id=user_id,
            messages=[
                {"role": role, "content": text, "intent": employee_id, "metadata": metadata}
                for role, text in (("user", task), ("assistant", summary))
                if text
            ],
            _employee_memory=True,
        )

    def get_employee_memory(
        self,
        session_id: str,
        *,
        user_id: str,
        tenant_id: str,
        employee_id: str,
        limit: int,
    ) -> list[tuple]:
        with get_db() as db:
            return self._recent_messages(
                db.query(AIConversation)
                .join(AIConversationSession)
                .filter(
                    AIConversation.session_id.in_(
                        (
                            session_id,
                            employee_memory_session(session_id, user_id, tenant_id, employee_id),
                        )
                    ),
                    AIConversationSession.user_id == int(user_id),
                    AIConversationSession.deleted_at.is_(None),
                    AIConversation.user_id == user_id,
                    employee_memory_rows(
                        db, employee_id=employee_id, tenant_id=tenant_id, user_id=user_id
                    ),
                ),
                limit,
            )

    @staticmethod
    def _recent_messages(query, limit: int) -> list[tuple]:
        messages = (
            query.order_by(AIConversation.created_at.desc(), AIConversation.id.desc())
            .limit(limit)
            .all()
        )
        return [
            (
                msg.id,
                msg.session_id,
                msg.user_id,
                msg.role,
                msg.content,
                msg.intent or "",
                msg.conversation_metadata or "",
                msg.created_at,
            )
            for msg in reversed(messages)
        ]

    def get_session_messages(
        self, session_id: str, limit: int = 50, *, user_id: Any = None
    ) -> list[tuple]:
        """
        获取最近的会话消息，再按时间正序返回。

        Args:
            session_id: 会话 ID
            limit: 返回数量限制
            user_id: 提供时同时校验会话所有者及消息所有者

        Returns:
            消息列表，每个元素是元组 (id, session_id, user_id, role, content, intent, metadata, created_at)
        """
        with get_db() as db:
            try:
                query = db.query(AIConversation).filter(
                    AIConversation.session_id == session_id, public_messages(db)
                )
                if user_id is not None:
                    owner = self._normalize_user_id(user_id)
                    if isinstance(user_id, bool) or owner is None or owner <= 0:
                        return []
                    query = query.join(
                        AIConversationSession,
                        AIConversationSession.session_id == AIConversation.session_id,
                    ).filter(
                        AIConversationSession.user_id == owner,
                        AIConversation.user_id == str(owner),
                    )
                return self._recent_messages(query, limit)
            except RECOVERABLE_ERRORS as e:
                logger.error("获取会话消息失败: %s", e)
                raise

    def get_sessions(self, user_id: str | None = None, limit: int = 20) -> list[tuple]:
        """
        获取会话列表

        Args:
            user_id: 用户 ID（可选）
            limit: 返回数量限制

        Returns:
            会话列表，每个元素是元组 (id, session_id, user_id, title, summary, message_count, last_message_at, created_at)
        """
        with get_db() as db:
            try:
                query = ordered_public_sessions(db)

                if user_id:
                    query = query.filter(
                        (AIConversationSession.user_id == user_id)
                        | (AIConversationSession.user_id.is_(None))
                    )

                sessions = query.limit(limit).all()

                result = []
                for session in sessions:
                    title, summary, count, updated = public_session_metadata(db, session)
                    result.append(
                        (
                            session.id,
                            session.session_id,
                            session.user_id,
                            title,
                            summary,
                            count,
                            updated,
                            session.created_at,
                        )
                    )
                return result
            except RECOVERABLE_ERRORS as e:
                logger.error("获取会话列表失败: %s", e)
                raise

    def update_session_title(
        self, session_id: str, title: str, *, user_id: str | None = None
    ) -> bool:
        """
        更新会话标题

        Args:
            session_id: 会话 ID
            title: 新标题

        Returns:
            是否更新成功
        """
        with get_db() as db:
            try:
                query = db.query(AIConversationSession).filter(
                    AIConversationSession.session_id == session_id,
                    AIConversationSession.deleted_at.is_(None),
                    ~AIConversationSession.session_id.startswith(EMPLOYEE_MEMORY_PREFIX),
                )
                if user_id is not None:
                    query = query.filter(AIConversationSession.user_id == user_id)
                session = query.first()

                if session:
                    session.title = title
                    db.commit()
                    return True
                return False
            except RECOVERABLE_ERRORS as e:
                db.rollback()
                logger.error("更新会话标题失败: %s", e)
                raise

    def delete_session(self, session_id: str, *, user_id: str | None = None) -> bool:
        with get_db() as db:
            begin_conversation_write(db)
            try:
                session = lock_conversation_session(
                    db,
                    session_id=session_id,
                    user_id=self._normalize_user_id(user_id),
                )
            except (ConversationRevisionError, PermissionError):
                return False
            db.query(AIConversation).filter(AIConversation.session_id == session_id).delete(
                synchronize_session=False,
            )
            session.revision = int(session.revision or 0) + 1
            session.deleted_at = datetime.now()
            session.title = session.summary = ""
            session.message_count = 0
            db.commit()
            return True

    def create_session(self, user_id: str = "default", title: str | None = None) -> str:
        """
        创建新会话

        Args:
            user_id: 用户 ID
            title: 会话标题（可选）

        Returns:
            新创建的会话 ID
        """
        with get_db() as db:
            try:
                session_id = str(uuid.uuid4())
                session = AIConversationSession(
                    session_id=session_id,
                    user_id=self._normalize_user_id(user_id),
                    title=title,
                    message_count=0,
                    last_message_at=datetime.now(),
                    created_at=datetime.now(),
                )
                db.add(session)
                db.commit()
                return session_id
            except RECOVERABLE_ERRORS as e:
                db.rollback()
                logger.error("创建会话失败：%s", e)
                raise


# 全局服务实例
_conversation_service: ConversationService | None = None


def get_conversation_service() -> ConversationService:
    """获取对话服务单例"""
    global _conversation_service
    if _conversation_service is None:
        _conversation_service = ConversationService()
    return _conversation_service


# NEURO-DDD: 为 Services 层类添加 instrumentation
from app.neuro_bus.neuro_service_instrumentation import instrument_service_layer_class

instrument_service_layer_class(
    ConversationService, "app.domain.shared_services.conversation_service"
)
