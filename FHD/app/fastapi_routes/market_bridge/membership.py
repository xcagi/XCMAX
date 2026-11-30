"""Optional membership reads and public plan fallback policy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from logging import Logger
from typing import Any

from app.application.market_bridge.protocols import ProxyJSON
from app.utils.operational_errors import RECOVERABLE_ERRORS


@dataclass
class Membership:
    proxy: ProxyJSON
    logger: Logger

    async def subscription_level(self, market_token: str, owner_user_id: int) -> int | None:
        """Read a current locked contract; historical tier names never imply L1–L6."""
        if not market_token.strip() or type(owner_user_id) is not int or owner_user_id <= 0:
            return None
        try:
            data = await self.proxy(
                "GET",
                "/api/payment/my-plan",
                authorization=market_token,
                return_error_payload=True,
                timeout=8.0,
                retries=0,
            )
            membership = data.get("membership") if isinstance(data, dict) else None
            if not isinstance(membership, dict) or data.get("__proxy_error__"):
                return None
            level = membership.get("subscription_level")
            if (
                membership.get("authorization_status") != "active"
                or membership.get("contract_version") != "xcagi.membership.v1"
                or type(membership.get("owner_user_id")) is not int
                or membership["owner_user_id"] != owner_user_id
                or not isinstance(membership.get("source_order_id"), str)
                or not membership["source_order_id"].strip()
                or type(level) is not int
                or not 1 <= level <= 6
            ):
                return None
            start_text, end_text = membership.get("valid_from"), membership.get("valid_until")
            if not isinstance(start_text, str) or not isinstance(end_text, str):
                return None
            start = datetime.fromisoformat(start_text.replace("Z", "+00:00"))
            end = datetime.fromisoformat(end_text.replace("Z", "+00:00"))
            if (
                start.tzinfo is not None
                and end.tzinfo is not None
                and start <= datetime.now(UTC) < end
            ):
                return level
        except RECOVERABLE_ERRORS:
            self.logger.warning("Current membership contract could not be verified", exc_info=True)
        return None

    async def tier(self, market_token: str) -> str | None:
        """登录后从修茈市场拉取当前用户会员等级 tier（free/vip/vip_plus/svip1..8）。

        市场登录响应不含会员等级，需单独调 ``GET /api/payment/my-plan``。
        任何失败均返回 None（不阻断登录）。
        """
        token = (market_token or "").strip()
        if not token:
            return None
        try:
            data = await self.proxy(
                "GET", "/api/payment/my-plan", authorization=token, return_error_payload=True
            )
        except RECOVERABLE_ERRORS:
            self.logger.warning("fetch_market_membership_tier 调用失败", exc_info=True)
            return None
        if not isinstance(data, dict) or data.get("__proxy_error__"):
            return None
        membership = data.get("membership")
        if isinstance(membership, dict):
            tier = str(membership.get("tier") or "").strip()
            return tier or None
        return None

    async def plans(self) -> Any:
        """会员套餐列表（代理市场公开接口 ``GET /api/payment/plans``）。

        供 ModelPaymentView 读取，替代前端硬编码；市场不可达时返回空列表，前端用本地 FALLBACK。
        """
        data = await self.proxy("GET", "/api/payment/plans", return_error_payload=True)
        if isinstance(data, dict) and (not data.get("__proxy_error__")):
            plans = data.get("plans")
            return {"success": True, "data": {"plans": plans if isinstance(plans, list) else []}}
        return {"success": True, "data": {"plans": []}}
