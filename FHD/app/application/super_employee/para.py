"""Scheduler HTTP transport, credential caching, and best-effort task polling."""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import httpx

from . import common
from .common import DEFAULT_PARA_API_URL, _utc_now
from .profiles import SuperEmployeeToolProfile
from .protocols import JsonObject, ParaPorts


class ParaRemoteError(RuntimeError):
    """The scheduler returned an unsuccessful or unusable control-plane response."""


class ParaClient:
    def __init__(
        self,
        profile: SuperEmployeeToolProfile,
        ports: ParaPorts | None = None,
        decode: Callable[[httpx.Response], JsonObject] | None = None,
        token_cache: dict[tuple[str, str], tuple[str, float]] | None = None,
        token_ttl: Callable[[], float] | None = None,
    ) -> None:
        self._p = profile
        self._decode = decode or self.json_response
        self._token_cache = common._PARA_TOKEN_CACHE if token_cache is None else token_cache
        self._token_ttl = token_ttl or (lambda: common._PARA_TOKEN_TTL)
        self._ports = ports or ParaPorts(
            client=self.default_http_client,
            api_url=self.para_api_url,
            token=self.para_token,
            request=self.para_request,
        )

    def default_http_client(self) -> httpx.Client:
        timeout = float(
            os.environ.get(f"{self._p.env_tool_prefix}_DISPATCH_TIMEOUT_SEC")
            or os.environ.get(f"{self._p.env_tool_prefix}_WEBHOOK_TIMEOUT_SEC")
            or "30"
        )
        return httpx.Client(timeout=timeout)

    def para_api_url(self) -> str:
        value = (
            (
                os.environ.get(f"{self._p.env_super_prefix}_PARA_API_URL")
                or os.environ.get("MODSTORE_PARA_API_URL")
                or os.environ.get("DEVFLEET_API_URL")
                or DEFAULT_PARA_API_URL
            )
            .strip()
            .rstrip("/")
        )
        if value.lower() in {"", "0", "false", "off", "none", "disabled"}:
            return ""
        return value

    def existing_token(self, api_url: str) -> str:
        """Read configured or unexpired credentials without creating a guest session."""
        token = (
            os.environ.get(f"{self._p.env_super_prefix}_PARA_TOKEN")
            or os.environ.get("MODSTORE_PARA_TOKEN")
            or os.environ.get("DEVFLEET_TOKEN")
            or ""
        ).strip()
        if token:
            return token
        cache_key = (api_url, self._p.env_super_prefix)
        cached = self._token_cache.get(cache_key)
        if cached and cached[1] > time.time():
            return cached[0]
        return ""

    def observe_devices(
        self, snapshots: dict[tuple[str, str], JsonObject] | None = None
    ) -> JsonObject:
        """Read only an already configured/authenticated scheduler; never log in.

        The caller may share a snapshot within one catalog projection. Nothing is
        persisted, and missing/failed observations never mean a device is ready.
        """
        observation: JsonObject = {
            "source": "ParaClient:/api/devices",
            "observed_at": _utc_now(),
            "status": "unknown",
            "devices": [],
        }
        api_url = self._ports.api_url()
        configured = any(
            os.environ.get(key)
            for key in (
                f"{self._p.env_super_prefix}_PARA_API_URL",
                "MODSTORE_PARA_API_URL",
                "DEVFLEET_API_URL",
            )
        )
        cached = self._token_cache.get((api_url, self._p.env_super_prefix))
        if not api_url or not (configured or (cached and cached[1] > time.time())):
            return {**observation, "reason": "no_authorized_endpoint"}
        observation["endpoint_digest"] = hashlib.sha256(api_url.encode()).hexdigest()
        token = self.existing_token(api_url)
        if not token:
            return {**observation, "reason": "no_existing_credential"}
        key = (api_url, token)
        if snapshots is not None and key in snapshots:
            return deepcopy(snapshots[key])
        try:
            with self._ports.client() as client:
                client.timeout = httpx.Timeout(2.0)
                client.follow_redirects = False
                body = self._ports.request(client, api_url, token, "GET", "/api/devices")
            devices = body.get("devices")
            if not isinstance(devices, list):
                observation["reason"] = "invalid_device_response"
            else:
                observation.update(
                    status="observed", devices=devices[:64], truncated=len(devices) > 64
                )
        except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError):
            # Request failure does not prove the executor itself is offline.
            observation["reason"] = "observation_unavailable"
        if snapshots is not None:
            snapshots[key] = deepcopy(observation)
        return observation

    def para_token(self, client: httpx.Client, api_url: str) -> str:
        token = self.existing_token(api_url)
        if token:
            return token
        cache_key = (api_url, self._p.env_super_prefix)
        resp = client.post(f"{api_url}/api/auth/guest", json={})
        body = self._decode(resp)
        if resp.status_code >= 400:
            self._token_cache.pop(cache_key, None)
            raise ParaRemoteError(
                self.error_message(body, f"Para guest 登录失败 ({resp.status_code})")
            )
        token = str(body.get("token") or body.get("access_token") or "").strip()
        if not token:
            self._token_cache.pop(cache_key, None)
            raise ParaRemoteError("Para guest 登录未返回 token")
        self._token_cache[cache_key] = (
            token,
            time.time() + self._token_ttl(),
        )
        return token

    def para_request(
        self,
        client: httpx.Client,
        api_url: str,
        token: str,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        resp = client.request(
            method,
            f"{api_url}{path}",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=json_body,
        )
        body = self._decode(resp)
        if resp.status_code >= 400:
            raise ParaRemoteError(
                self.error_message(body, f"Para API 请求失败 ({resp.status_code})")
            )
        return body

    def json_response(self, resp: httpx.Response) -> dict[str, Any]:
        try:
            body = resp.json() if resp.content else {}
        except ValueError:
            body = {"raw": resp.text[:1000]}
        return body if isinstance(body, dict) else {"data": body}

    def error_message(self, body: dict[str, Any], fallback: str) -> str:
        return str(body.get("error") or body.get("message") or fallback)[:500]

    def fetch_para_task(self, task_id: str) -> dict[str, Any] | None:
        api_url = self._ports.api_url()
        if not api_url or not task_id:
            return None
        try:
            with self._ports.client() as client:
                token = self._ports.token(client, api_url)
                body = self._ports.request(client, api_url, token, "GET", f"/api/tasks/{task_id}")
            task = body.get("task") if isinstance(body, dict) else None
            return task if isinstance(task, dict) else None
        except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError):
            return None
