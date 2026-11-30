"""Bounded pre-dispatch discussion and target routing."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from app.application.group_chat.constants import (
    CONTEXT_TURNS,
    SUPER_DISCUSSION_DEFAULT_ROUNDS,
    SUPER_DISCUSSION_MAX_ROUNDS,
    CompletionFn,
)
from app.application.group_chat.dispatch_targeting import DispatchPlan, DispatchTargeting
from app.application.group_chat.protocols import (
    MessageFactory,
    MessageStore,
    RouteDiscussion,
    SuperDiscussionReply,
)
from app.neuro_bus.tracer import traced
from app.utils.operational_errors import RECOVERABLE_ERRORS


class GroupDiscussion:
    def __init__(
        self,
        messages: MessageStore,
        make_row: MessageFactory,
        *,
        complete: CompletionFn,
        timeout: Callable[[], float],
        reply: SuperDiscussionReply,
        route: RouteDiscussion,
        prepare: Callable[[DispatchPlan, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
        policy: Callable[[list[dict[str, Any]]], tuple[dict[str, float] | None, dict[str, Any]]]
        | None = None,
    ) -> None:
        self.messages = messages
        self.make_row = make_row
        self.complete = complete
        self.timeout = timeout
        self.reply = reply
        self.route = route
        self.prepare = prepare
        self.policy = policy

    async def run_super_discussion_then_route(
        self,
        *,
        group: dict[str, Any],
        task: str,
        candidates: list[dict[str, Any]],
        user_id: int,
        history: list[dict[str, Any]],
        mentions: list[str] | None,
        persist: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        # One semantic interpretation over the current authorized roster. The
        # shared Codex gateway performs this call; there is no private agent loop.
        evidence: dict[str, Any] = {}
        selected, rationale = await self.route(
            group=group,
            task=task,
            candidates=candidates,
            discussion_turns=[],
            mentions=mentions,
            evidence=evidence,
        )
        names = "、".join(str(m.get("name") or m.get("employee_id") or "") for m in selected)
        row = self.make_row(
            user_id=user_id,
            group_id=str(group.get("id") or ""),
            role="ai",
            sender_id="ai-group-dispatcher",
            sender_name="工作流调度",
            sender_avatar="",
            body=DispatchTargeting.format_routing_decision_message(names, rationale),
            kind="routing_decision",
            status="completed" if selected else "blocked",
            payload={
                "task": task,
                "target_employee_ids": [m["employee_id"] for m in selected],
                "discussion_rounds": 0,
                "rationale": rationale,
                "decision": evidence,
            },
        )
        if persist:
            self.messages.append([row])
        return [row], selected

    @staticmethod
    def xiaoc_dispatch_assessment(*, task: str, candidates: list[dict[str, Any]]) -> str:
        names = "、".join(str(m.get("name") or m.get("employee_id") or "") for m in candidates)
        return f"【任务讨论】根据任务目标、能力描述、当前授权与可核验绩效选择负责人。\n候选：{names or '暂无授权员工'}\n分工必须有独立目标、依赖及验收条件。"

    @staticmethod
    def discussion_round_count() -> int:
        return max(1, min(SUPER_DISCUSSION_DEFAULT_ROUNDS, SUPER_DISCUSSION_MAX_ROUNDS))

    async def super_discussion_reply(
        self,
        *,
        group: dict[str, Any],
        member: dict[str, Any],
        task: str,
        history: list[dict[str, Any]],
        discussion_turns: list[dict[str, str]],
        round_index: int,
    ) -> str:
        me = str(member.get("name") or member.get("employee_id") or "超级员工")
        group_name = str(group.get("name") or "AI 群聊")
        roster = "、".join(
            str(m.get("name") or "") for m in group.get("members", []) if isinstance(m, dict)
        )
        transcript = "\n".join(
            f"{m.get('sender_name')}：{m.get('body')}" for m in history[-CONTEXT_TURNS:]
        )
        prior = "\n".join(
            f"{turn.get('name')}：{turn.get('body')}" for turn in discussion_turns[-6:]
        )
        system = f"你是群聊「{group_name}」里的超级员工「{me}」。群成员有：{roster}。\n这是执行前讨论阶段，只能做判断、拆解和建议，不要声称已经执行，不要调用 CLI，不要修改文件。\n讨论最多 1-2 轮，所以每次发言必须短、具体、可分工。\n先判断任务难度和工作量：简单任务建议只派一个最合适 CLI；只有跨领域或工作量大才多人并行，避免多人做同一件事。"
        user_content = f"【用户任务】\n{task}\n\n【群最近对话】\n{transcript or '无'}\n\n【前序讨论】\n{prior or '无'}\n\n第 {round_index} 轮，请以「{me}」身份给出你的执行判断：任务难不难、是否值得拆、你适合负责什么、需要谁配合、下一步如何派工。用 1-2 句话。"
        try:
            res = await asyncio.wait_for(
                self.complete(
                    [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user_content},
                    ]
                ),
                timeout=self.timeout(),
            )
        except TimeoutError:
            return GroupDiscussion.fallback_super_discussion_reply(
                group=group,
                member=member,
                task=task,
                round_index=round_index,
                reason="模型讨论超时",
            )
        except RECOVERABLE_ERRORS:
            return GroupDiscussion.fallback_super_discussion_reply(
                group=group,
                member=member,
                task=task,
                round_index=round_index,
                reason="我这边暂时不能参与讨论",
            )
        if isinstance(res, dict) and res.get("success") and str(res.get("content") or "").strip():
            content = str(res["content"]).strip()[:600]
            if not GroupDiscussion.discussion_reply_is_placeholder(content):
                return content
            return GroupDiscussion.fallback_super_discussion_reply(
                group=group,
                member=member,
                task=task,
                round_index=round_index,
                reason="模型回复过于空泛",
            )
        err = str((res or {}).get("error") or "").strip() if isinstance(res, dict) else ""
        return GroupDiscussion.fallback_super_discussion_reply(
            group=group,
            member=member,
            task=task,
            round_index=round_index,
            reason=err or "模型没有给出有效讨论",
        )

    @staticmethod
    def fallback_super_discussion_reply(
        *,
        group: dict[str, Any],
        member: dict[str, Any],
        task: str,
        round_index: int,
        reason: str = "",
    ) -> str:
        name = str(member.get("name") or member.get("employee_id") or "员工")
        description = str(member.get("description") or member.get("summary") or "暂无能力描述")
        return (
            f"{name}：当前声明能力为 {description}。任务匹配尚未完成，等待有效的执行合同。{reason}"[
                :600
            ]
        )

    @staticmethod
    def discussion_reply_is_placeholder(content: str) -> bool:
        text = str(content or "").strip()
        if not text:
            return True
        compact = text.replace(" ", "")
        if len(compact) <= 18 and any(k in compact for k in ("收到", "待命", "执行", "派工")):
            return True
        generic_markers = ("按职责待命", "等派工", "派到我", "收到", "先判断再派工")
        judgment_markers = (
            "判断",
            "简单",
            "中等",
            "较大",
            "难度",
            "工作量",
            "拆",
            "负责人",
            "适合",
            "风险",
            "建议",
        )
        has_judgment = any(k in text for k in judgment_markers)
        if len(compact) <= 34 and (not has_judgment):
            return True
        return any(k in text for k in generic_markers) and (not has_judgment)

    @traced("dispatch.semantic_match")
    async def route_after_discussion(
        self,
        *,
        group: dict[str, Any],
        task: str,
        candidates: list[dict[str, Any]],
        discussion_turns: list[dict[str, str]],
        mentions: list[str] | None,
        evidence: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        evidence = evidence if evidence is not None else {}
        evidence.update(status="blocked", reason="requirements_unavailable")
        candidates = DispatchTargeting.unique_dispatch_members(candidates)
        explicit = DispatchTargeting.explicit_member_ids(candidates, task, mentions)
        if explicit:
            candidates = [row for row in candidates if row["employee_id"] in explicit]
        if not candidates:
            return [], "当前没有满足授权和安装条件的候选员工。"
        try:
            descriptions = [
                {
                    key: row.get(key)
                    for key in (
                        "employee_id",
                        "name",
                        "description",
                        "summary",
                        "capabilities",
                        "requirements",
                        "limits",
                        "version",
                        "health_status",
                        "authorized_tool_ids",
                        "verified_qualifications",
                        "execution_environment",
                    )
                }
                for row in candidates
            ]
            system = (
                "你是小C的任务匹配步骤。根据候选员工的能力描述提取任务需求，"
                "输出 JSON，严格遵守给定 Schema。不能按品牌或姓名假定能力，"
                "不能授予权限或声称已执行。简单工作用一个 task；仅有明确独立目标才拆分，"
                "每项写清 outputs、acceptance、depends_on、共享写资源 resource_keys。"
                "capability_ids 与 required_tools 只能引用候选已有身份。"
                "semantic_scores 按描述匹配给出 0 到 1 分，不能拿自报成功作评分。"
                "预算及工时只是估计，执行仍受现有账本限制。\n"
                + json.dumps(DispatchPlan.model_json_schema(), ensure_ascii=False)
            )
            response = await asyncio.wait_for(
                self.complete(
                    [
                        {"role": "system", "content": system},
                        {
                            "role": "user",
                            "content": json.dumps(
                                {"task": task, "candidates": descriptions}, ensure_ascii=False
                            ),
                        },
                    ]
                ),
                timeout=self.timeout(),
            )
            if not isinstance(response, dict) or response.get("success") is not True:
                return [], "任务能力识别未返回有效结果；原任务等待恢复，未按姓名兜底派工。"
            text = str(response.get("content") or "").strip()
            plan = DispatchPlan.model_validate_json(text[text.index("{") : text.rindex("}") + 1])
            allowed_ids = {row["employee_id"] for row in candidates}
            if any(set(need.semantic_scores) - allowed_ids for need in plan.tasks):
                return [], "匹配结果包含当前授权候选之外的员工，已阻止派工。"
            if self.prepare is not None:
                candidates = await asyncio.to_thread(self.prepare, plan, candidates)
            weights: dict[str, float] | None = None
            receipt: dict[str, Any] = {}
            if self.policy is not None:
                weights, receipt = await asyncio.to_thread(self.policy, candidates)
            assignments, decision = DispatchTargeting.assign_plan(
                plan, candidates, weights=weights, policy_receipt=receipt
            )
            evidence.clear()
            evidence.update(decision)
            if not assignments:
                return [], "能力或资源条件尚未满足：" + str(
                    decision.get("reason") or decision["status"]
                )
            for assignment in assignments:
                assignment["dispatch_contract"]["parent_goal_sha256"] = hashlib.sha256(
                    task.encode()
                ).hexdigest()
            return assignments, plan.rationale or "按任务需求、独立核验绩效和当前容量择优。"
        except (TimeoutError, ValueError, ValidationError):
            return [], "任务能力合同未能完成或校验未通过，未启动执行。"
        except RECOVERABLE_ERRORS:
            return [], "能力匹配服务暂不可用，原任务等待恢复。"
