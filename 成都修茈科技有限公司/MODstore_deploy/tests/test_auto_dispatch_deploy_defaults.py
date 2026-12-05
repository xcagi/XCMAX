"""Deployment receipt policy starts disabled until expressly configured."""

from modstore_server.maintenance_loop.deployment import _deployment_scope


def test_deployment_receipts_and_production_default_to_disabled(monkeypatch):
    monkeypatch.delenv("MODSTORE_SELF_MAINTENANCE_DEPLOY_RECEIPTS_ENABLED", raising=False)
    monkeypatch.delenv("MODSTORE_SELF_MAINTENANCE_PRODUCTION_DEPLOY_ENABLED", raising=False)

    scope = _deployment_scope()
    assert scope["enabled"] is False
    assert scope["production_enabled"] is False


def test_enabling_receipts_requires_separate_production_switch(monkeypatch):
    monkeypatch.setenv("MODSTORE_SELF_MAINTENANCE_DEPLOY_RECEIPTS_ENABLED", "1")
    monkeypatch.delenv("MODSTORE_SELF_MAINTENANCE_PRODUCTION_DEPLOY_ENABLED", raising=False)

    assert _deployment_scope()["enabled"] is True
    assert _deployment_scope()["production_enabled"] is False
