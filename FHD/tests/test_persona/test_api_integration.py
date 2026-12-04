# FHD/tests/test_persona/test_api_integration.py
"""现役会话配置的 persona 组合根集成测试。"""

from __future__ import annotations

import pytest

from app.utils.operational_errors import BOUNDARY_ERRORS


class TestApiPersonaIntegration:
    """会话服务与 persona 集成测试。"""

    @pytest.mark.asyncio
    async def test_persona_service_injected_into_conversation_service(self):
        """AIConversationService 可注入 PersonaService。"""
        from app.domain.shared_services.conversation.manager import AIConversationService

        try:
            service = AIConversationService()
        except BOUNDARY_ERRORS as exc:  # 外部依赖缺失时跳过
            pytest.skip(f"AIConversationService 初始化需要外部依赖: {exc}")
        # persona_service 默认为 None（未注入时走 fallback）
        assert hasattr(service, "persona_service")
        assert service.persona_service is None


def test_persona_wiring_attaches_to_existing_conversation(monkeypatch):
    from app.domain.shared_services.conversation import manager
    from app.infrastructure.persona import conversation_wiring

    service = manager.AIConversationService()
    persona = object()
    monkeypatch.setattr(manager, "_ai_conversation_service", service)
    monkeypatch.setattr(manager, "_persona_factory", None)
    monkeypatch.setattr(conversation_wiring, "_create_persona_service", lambda: persona)
    conversation_wiring.wire_conversation_persona()
    assert manager.get_ai_conversation_service() is service
    assert service.persona_service is persona
