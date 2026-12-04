"""Original HTTP model gateway with controlled provider and real local wallet."""

import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator.run_models import AgentRun
from app.infrastructure.billing import model_usage as ledger
from app.infrastructure.xiaox.model_gateway import router
from app.infrastructure.xiaox.policy import ModelRoute


class Store:
    def __init__(self, route):
        self.run = AgentRun(user_id="71", message="test")
        self.run.metadata["runtime_context"] = {"actor_id": "71", "tenant_id": "1"}
        self.run.metadata["xiaox_runtime"] = {
            "runtime_config": route.runtime_identity(),
            "deadline_at": time.time() + 60,
        }
        self.binding = SimpleNamespace(
            run=self.run,
            run_id=self.run.run_id,
            context=self.run.metadata["runtime_context"],
            metadata=self.run.metadata["xiaox_runtime"],
        )
        self.route_max_model_calls = route.max_model_calls

    def get(self, run_id):
        assert run_id == self.run.run_id
        return self.binding

    def authenticate(self, token, audience="mcp"):
        from app.infrastructure.xiaox.binding import XiaoxBindingError

        if token != "model-secret" or audience != "model":
            raise XiaoxBindingError("token_invalid", "wrong audience")
        return self.binding

    @contextmanager
    def scope(self, token, audience="mcp"):
        from app.infrastructure.llm.model_admission import model_rate_limit_scope

        with model_rate_limit_scope(self.binding.context):
            yield self.authenticate(token, audience)

    def update(self, run_id, mutation, **kwargs):
        assert run_id == self.run.run_id
        mutation(self.run, self.binding.metadata)
        return self.binding


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    from app.infrastructure.llm import model_admission

    # Every fixture is a fresh host/account. Faults in one independent request
    # scenario must not leave the next scenario's process-local circuit open.
    monkeypatch.setattr(model_admission, "_MODEL_BREAKERS", {})
    monkeypatch.setattr(model_admission, "_MODEL_INFLIGHT", 0)
    monkeypatch.setattr(model_admission, "_MODEL_ROUTE_INFLIGHT", {})
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    monkeypatch.setenv("MODEL_USAGE_WALLET_REQUIRED", "1")
    monkeypatch.setattr(
        "app.infrastructure.llm.model_admission.admit_model_call", lambda *a, **k: None
    )
    ledger.set_model_wallet_balance("71", 100)
    route = ModelRoute(
        base_url="http://127.0.0.1:9876/v1",
        model="local-agent",
        provider_id="enterprise",
        upstream_vendor="local",
        context_window=32000,
        max_output_tokens=4000,
    )
    store, calls = Store(route), []
    response = {
        "id": "resp_1",
        "model": route.response_model,
        "status": "completed",
        "output": [],
        "usage": {"input_tokens": 1500, "output_tokens": 500, "total_tokens": 2000},
    }

    def handler(request):
        # Cost must be reserved atomically before a request reaches the model.
        assert ledger.get_model_wallet("71")["balance_units"] == 68
        calls.append(request)
        if b'"stream":true' in request.content:
            import json

            data = json.dumps({"type": "response.completed", "response": response})
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=f"data: {data}\n\n"
            )
        return httpx.Response(200, json=response)

    app = FastAPI()
    app.state.xiaox_binding_store = store
    app.state.xiaox_model_route = route
    app.state.xiaox_run_id = store.run.run_id
    app.state.xiaox_http_client_factory = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        **kwargs,
    )
    app.include_router(router)
    with TestClient(app) as client:
        yield client, store, calls, response, app
