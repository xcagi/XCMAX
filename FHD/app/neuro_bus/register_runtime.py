"""
Single startup path: NeuroBus start + NeuroDomain registry + *_domain_handlers.
"""

from __future__ import annotations

import logging

from app.neuro_bus.bus import NeuroBus, get_neuro_bus
from app.neuro_bus.bus_setup import setup_neuro_bus
from app.neuro_bus.register_all_neuro_domains import register_all_neuro_domains
from app.neuro_bus.runtime_diagnostics import log_subscription_snapshot

logger = logging.getLogger(__name__)

_registered_bus: NeuroBus | None = None


async def register_neuro_runtime() -> NeuroBus:
    global _registered_bus
    await setup_neuro_bus()
    bus = get_neuro_bus()
    if _registered_bus is not bus:
        register_all_neuro_domains()
        from app.mod_sdk.neuro_bus_handler_registry import register_domain_handlers_for_runtime

        handler_result = await register_domain_handlers_for_runtime(bus)
        if handler_result:
            logger.info("NeuroBus domain handlers: %s", handler_result.get("execution_path"))
    from app.application.enterprise_cognition.projection import (
        register_enterprise_subscriptions,
    )

    register_enterprise_subscriptions(bus)
    from app.application.local_file_access.observations import register_file_observation_consumer

    register_file_observation_consumer(bus)
    log_subscription_snapshot(bus)
    logger.info("Neuro runtime registered; DomainRegistry=%s", bus.registered_domains)
    _registered_bus = bus
    return bus
