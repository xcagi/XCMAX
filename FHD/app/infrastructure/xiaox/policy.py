"""The fixed local executor's deployment contract and independent model route.

New tasks use Xiaox. Missing qualification blocks admission; it never selects a
retired model/tool loop. Previously persisted business graphs retain their own
host-owned continuation path.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import platform
import stat
import time
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from app.infrastructure.llm.response_completion import strict_json_loads, termination_reason
from app.utils.security.safe_download_path import resolve_under_allowed_dirs

CODEX_VERSION = "0.171.0"
QUALIFICATION_CHECKS = (
    "responses_stream",
    "multi_turn_tools",
    "openai_network_denied",
    "business_receipt_verified",
    # These require observed upstream evidence, not merely a pinned request.model.
    "upstream_failover_disabled",
    "response_model_identity",
    # One real run on this exact route/version must force local compaction,
    # restart the runtime, resume the same task and prove no effect was replayed.
    "forced_compaction_restart_same_task_no_replay",
    # A completed first step must be read back before the dependent second step
    # is executed in the resumed process, then independently verified again.
    "multi_step_restart_continuation",
)


class RuntimePolicyError(ValueError):
    """A configured runtime is unavailable or has not been qualified."""

    public_message = "运行配置尚未通过核验，请检查模型设置或联系部署管理员。"


def qualification_host_identity() -> dict[str, str]:
    """Bind evidence to the actual host source and platform, not mutable rollout metadata."""
    from app.build_identity import verified_source_sha

    try:
        sha = verified_source_sha()
    except ValueError as exc:
        raise RuntimePolicyError(
            "Runtime host build identity is unavailable or inconsistent"
        ) from exc
    return {"git_sha": sha, "system": platform.system(), "machine": platform.machine()}


class QualificationUpgradeRequired(RuntimePolicyError):
    """The exact route passed older checks but needs the new real probe once."""


class _DefaultResponseModel(str):
    """Distinguish an omitted model binding from an explicitly invalid empty one."""


_DEFAULT_RESPONSE_MODEL = _DefaultResponseModel()


def _read_evidence(path: Path, root: Path, maximum: int) -> bytes:
    """Bound and hash the same regular-file snapshot, rejecting redirected paths."""
    try:
        if not path.is_absolute() or not root.is_absolute() or root.is_symlink():
            raise ValueError("invalid evidence path")
        relative = path.relative_to(root)
        if ".." in relative.parts:
            raise ValueError("invalid evidence path")
        for parent in (path, *path.parents):
            if parent.is_symlink():
                raise ValueError("redirected evidence path")
            if parent == root:
                break
        safe = resolve_under_allowed_dirs(str(path), [root])
        descriptor = os.open(
            safe, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
                raise ValueError("invalid evidence file")
            raw = stream.read(maximum + 1)
            after = os.fstat(stream.fileno())
            named = safe.lstat()
            fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
            if (
                len(raw) > maximum
                or not stat.S_ISREG(named.st_mode)
                or any(getattr(before, key) != getattr(after, key) for key in fields)
                or any(getattr(after, key) != getattr(named, key) for key in fields)
                or safe.resolve() != safe
            ):
                raise ValueError("evidence changed during read")
        return raw
    except (OSError, ValueError) as exc:
        raise RuntimePolicyError("Runtime qualification evidence cannot be verified") from exc


def qualification_refresh_due(attempt: dict) -> bool:
    """Expire successful admission evidence without replaying failed/unknown probes."""
    try:
        seconds = int(os.environ.get("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", "86400"))
    except ValueError:
        seconds = 86400
    if seconds == 0:
        return False
    seconds = max(600, min(seconds, 604800))
    verified = attempt.get("qualified_at")
    if isinstance(verified, bool) or not isinstance(verified, (int, float)):
        return True
    return (
        attempt.get("state") != "passed"
        or not math.isfinite(verified)
        or not -300 <= time.time() - verified < seconds
    )


def read_qualification_attempt(path: Path, qualification: Path) -> dict:
    if not path.exists() and not qualification.exists():
        try:
            with os.scandir(path.parent) as entries:
                if not any(entry.name.startswith("attempt-") for entry in entries):
                    return {}
        except FileNotFoundError:
            return {}
    try:
        with path.open(encoding="utf-8") as stream:
            result = json.loads(stream.read(65_537))
        if isinstance(result, dict) and result.get("state") in {"passed", "failed"}:
            return result
        if isinstance(result, dict) and result.get("state") == "started":
            return {
                **result,
                "state": "interrupted",
                "error_code": "runtime_qualification_interrupted",
            }
    except (OSError, ValueError):
        pass
    # A missing journal beside prior probe evidence, truncation or a crash cannot
    # prove that no paid request was sent. A valid current certificate is reused first.
    return {"state": "interrupted", "error_code": "runtime_qualification_interrupted"}


def _verify_evidence(receipt: dict, certificate: Path) -> list[dict[str, Any]]:
    refs, digests = receipt["evidence_refs"], receipt.get("evidence_sha256")
    if (
        not 1 <= len(refs) <= 8
        or len(set(refs)) != len(refs)
        or not isinstance(digests, dict)
        or set(digests) != set(refs)
    ):
        raise RuntimePolicyError("Runtime qualification evidence digests are missing")
    verified = []
    for ref in refs:
        raw = _read_evidence(Path(ref), certificate.parent, 1_048_576)
        if hashlib.sha256(raw).hexdigest() != digests[ref]:
            raise RuntimePolicyError("Runtime qualification evidence digest mismatch")
        try:
            evidence = strict_json_loads(raw)
        except (UnicodeError, ValueError) as exc:
            raise RuntimePolicyError("Runtime qualification evidence cannot be decoded") from exc
        if (
            not isinstance(evidence, dict)
            or evidence.get("schema") != "xcmax.runtime-qualification-evidence.v1"
            or evidence.get("ok") is not True
            or any(
                evidence.get(key) != receipt[key]
                for key in ("route_identity", "host_identity", "codex_version", "checks")
            )
        ):
            raise RuntimePolicyError("Runtime qualification evidence binding mismatch")
        verified.append(evidence)
    return verified


def _positive(value: Any, name: str, maximum: int) -> int:
    if type(value) is not int or not 0 < value <= maximum:
        raise RuntimePolicyError(f"Invalid runtime {name}")
    return value


def independent_gateway_url(raw: str) -> str:
    url = urlsplit(raw)
    host = (url.hostname or "").lower().rstrip(".")
    if (
        not host
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or url.scheme not in {"http", "https"}
        or (url.scheme == "http" and host not in {"127.0.0.1", "::1", "localhost"})
        or any(
            host == domain or host.endswith("." + domain)
            for domain in ("openai.com", "chatgpt.com", "openai.azure.com")
        )
    ):
        raise RuntimePolicyError("Xiaox requires an explicit independent HTTPS or loopback gateway")
    return raw.rstrip("/")


@dataclass(frozen=True)
class ModelRoute:
    base_url: str
    model: str
    provider_id: str
    upstream_vendor: str
    context_window: int
    max_output_tokens: int
    api_key_env: str = field(default="", repr=False)
    max_model_calls: int = 24
    max_request_bytes: int = 4_194_304
    response_model: str = _DEFAULT_RESPONSE_MODEL
    failover_policy: Literal["disabled"] = "disabled"
    gateway_kind: Literal["responses", "litellm", "market"] = "responses"
    # Account credentials stay in the current request, never in persisted metadata.
    credential: str = field(default="", repr=False, compare=False)
    route_token: str = field(default="", repr=False, compare=False)
    config_revision: str = ""
    key_source: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", independent_gateway_url(self.base_url))
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (self.model, self.provider_id, self.upstream_vendor)
        ) or not isinstance(self.api_key_env, str):
            raise RuntimePolicyError("An explicit model, provider and upstream vendor are required")
        if self.response_model is _DEFAULT_RESPONSE_MODEL:
            object.__setattr__(self, "response_model", self.model)
        if (
            type(self.response_model) is not str
            or not self.response_model
            or any(
                char.isspace() or ord(char) < 32 or ord(char) == 127 for char in self.response_model
            )
        ):
            raise RuntimePolicyError("response_model must be one exact nonempty model identity")
        if type(self.failover_policy) is not str or self.failover_policy != "disabled":
            raise RuntimePolicyError("Runtime upstream failover must be disabled")
        if type(self.gateway_kind) is not str or self.gateway_kind not in {
            "responses",
            "litellm",
            "market",
        }:
            raise RuntimePolicyError("gateway_kind must be responses, litellm or market")
        if self.gateway_kind == "market":
            for name in ("credential", "route_token", "config_revision", "key_source"):
                value = getattr(self, name)
                if (
                    not isinstance(value, str)
                    or not value
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)
                ):
                    raise RuntimePolicyError(
                        "Authenticated account runtime configuration is incomplete"
                    )
            if self.api_key_env:
                raise RuntimePolicyError(
                    "Account runtime credentials cannot use process environment"
                )
        if self.upstream_vendor.strip().lower() in {"openai", "azure-openai", "azure_openai"}:
            raise RuntimePolicyError("The independent runtime cannot require an OpenAI model")
        for name, maximum in (
            ("context_window", 10_000_000),
            ("max_output_tokens", 1_000_000),
            ("max_model_calls", 1000),
            ("max_request_bytes", 16_777_216),
        ):
            _positive(getattr(self, name), name, maximum)
        if self.max_output_tokens >= self.context_window:
            raise RuntimePolicyError("Output capacity must leave room for model input")

    @property
    def input_token_budget(self) -> int:
        return self.context_window - self.max_output_tokens

    @property
    def identity(self) -> str:
        values = {
            key: getattr(self, key)
            for key in (
                "base_url",
                "model",
                "provider_id",
                "upstream_vendor",
                "context_window",
                "max_output_tokens",
                "max_model_calls",
                "max_request_bytes",
                "response_model",
                "failover_policy",
                "gateway_kind",
            )
        }
        values["codex_version"] = CODEX_VERSION
        if self.gateway_kind == "market":
            values.update(config_revision=self.config_revision, key_source=self.key_source)
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()

    def token(self) -> str:
        if self.gateway_kind == "market":
            return self.credential
        if not self.api_key_env:
            if urlsplit(self.base_url).hostname not in {"127.0.0.1", "::1", "localhost"}:
                raise RuntimePolicyError("Remote gateway credential is not configured")
            return ""
        value = os.environ.get(self.api_key_env, "").strip()
        if not value:
            raise RuntimePolicyError("Configured gateway credential is unavailable")
        return value

    def headers(self, request_id: str) -> dict[str, str]:
        """Bind the original account snapshot and one outbound request identity."""
        token = self.token()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if self.gateway_kind == "market":
            headers.update({"X-XCMax-Route-Token": self.route_token, "Idempotency-Key": request_id})
        return headers

    def runtime_identity(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "route_identity": self.identity,
            "model": self.model,
            "response_model": self.response_model,
            "failover_policy": self.failover_policy,
            "gateway_kind": self.gateway_kind,
            "upstream_vendor": self.upstream_vendor,
            "independent": True,
            "max_model_calls": self.max_model_calls,
            **(
                {"config_revision": self.config_revision, "key_source": self.key_source}
                if self.gateway_kind == "market"
                else {}
            ),
        }


VISION_PROBE_COLORS = {
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
    "black": (0, 0, 0),
    "white": (255, 255, 255),
}
VISION_PROBE_SIZE = (192, 144)


def encode_vision_challenge() -> str:
    import secrets

    from PIL import Image, ImageDraw

    image = Image.new("RGB", VISION_PROBE_SIZE)
    draw = ImageDraw.Draw(image)
    challenge = list(VISION_PROBE_COLORS.values()) * 2
    secrets.SystemRandom().shuffle(challenge)
    for index, color in enumerate(challenge):
        x, y = index % 4 * 48, index // 4 * 48
        draw.rectangle((x, y, x + 47, y + 47), fill=color)
    raw = BytesIO()
    image.save(raw, format="PNG")
    return base64.b64encode(raw.getvalue()).decode("ascii")


def vision_observation_verified(observed: dict, route: ModelRoute) -> bool:
    from PIL import Image

    from app.infrastructure.llm.response_completion import termination_reason
    from app.infrastructure.xiaox.model_gateway import response_usage

    encoded, response = observed.get("vision_image"), observed.get("vision_response")
    if not (
        isinstance(encoded, str)
        and len(encoded) <= 8192
        and isinstance(response, dict)
        and isinstance(observed.get("response_id"), str)
        and observed["response_id"]
        and response.get("id") == observed["response_id"]
        and response.get("model") == route.response_model
        and termination_reason(response) == "completed"
        and isinstance(observed.get("usage"), dict)
        and response_usage(response) == observed["usage"]
        and isinstance(response.get("output"), list)
    ):
        return False
    palette = {rgb: color for color, rgb in VISION_PROBE_COLORS.items()}
    try:
        with Image.open(BytesIO(base64.b64decode(encoded, validate=True))) as image:
            if image.format != "PNG" or image.mode != "RGB" or image.size != VISION_PROBE_SIZE:
                return False
            expected = [
                palette[image.getpixel((48 * x + 24, 48 * y + 24))]
                for y in range(3)
                for x in range(4)
            ]
    except (OSError, ValueError, KeyError, Image.DecompressionBombError):
        return False
    answer = " ".join(
        part["text"]
        for message in response["output"]
        if isinstance(message, dict)
        and message.get("type") == "message"
        and isinstance(message.get("content"), list)
        for part in message["content"]
        if isinstance(part, dict)
        and part.get("type") == "output_text"
        and isinstance(part.get("text"), str)
    )
    return answer.lower().split() == expected


@dataclass(frozen=True)
class RuntimeSettings:
    engine: str = "xiaox"
    surfaces: tuple[str, ...] = ("chat", "employee")
    route: ModelRoute | None = None
    runtime_root: Path | None = None
    codex_bin: str | None = None
    turn_timeout_seconds: int = 300
    qualification_file: Path | None = None
    authorized_fallbacks: tuple[RuntimeSettings, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.authorized_fallbacks, tuple) or len(self.authorized_fallbacks) > 2:
            raise RuntimePolicyError("At most two explicit authorized fallback routes are allowed")
        if not self.authorized_fallbacks:
            return
        if self.route is None or self.runtime_root is None:
            raise RuntimePolicyError("Authorized fallback routes require the original runtime")
        identities = {self.route.identity}
        for candidate in self.authorized_fallbacks:
            if (
                not isinstance(candidate, RuntimeSettings)
                or candidate.authorized_fallbacks
                or candidate.route is None
                or candidate.runtime_root != self.runtime_root
                or candidate.engine != self.engine
                or candidate.codex_bin != self.codex_bin
            ):
                raise RuntimePolicyError("Fallback routes must share one runtime without nesting")
            if "market" in (self.route.gateway_kind, candidate.route.gateway_kind) and not (
                self.route.gateway_kind == candidate.route.gateway_kind == "market"
                and self.route.key_source == candidate.route.key_source == "platform"
                and self.route.base_url == candidate.route.base_url
                and self.route.credential == candidate.route.credential
            ):
                raise RuntimePolicyError(
                    "Account fallback requires one authorized platform account"
                )
            if candidate.route.identity in identities:
                raise RuntimePolicyError("Authorized fallback routes must be distinct")
            identities.add(candidate.route.identity)
            if any(
                getattr(candidate.route, name) < getattr(self.route, name)
                for name in (
                    "input_token_budget",
                    "max_output_tokens",
                    "max_request_bytes",
                    "max_model_calls",
                )
            ):
                raise RuntimePolicyError("Fallback capacity cannot shrink the original task")

    def authorized_route_identities(self) -> list[str]:
        identities = []
        for settings in (self, *self.authorized_fallbacks):
            if settings.route is None:
                raise RuntimePolicyError("Xiaox model route is required")
            identities.append(settings.route.identity)
        return identities

    def qualified_routes(self) -> tuple[ModelRoute, ...]:
        routes = []
        for settings in (self, *self.authorized_fallbacks):
            route = settings.require_qualified()
            route.token()
            routes.append(route)
        return tuple(routes)

    def require_qualified(self) -> ModelRoute:
        return self._qualified_evidence()[0]

    def qualification_digest(self) -> str:
        certificate = self.qualification_file
        if certificate is None:
            return ""
        try:
            return hashlib.sha256(
                _read_evidence(certificate, certificate.parent, 65_536)
            ).hexdigest()
        except RuntimePolicyError:
            return ""

    def qualification_ack_recoverable(self, attempt: dict) -> bool:
        """After require_qualified, match a new certificate to its original lost ACK.

        An unchanged old PASS cannot clear an unknown model request or authorize
        another paid qualification. The caller owns the original journal lock.
        """
        return (
            self.route is not None
            and attempt.get("state") == "interrupted"
            and not attempt.get("pending_request_id")
            and attempt.get("route_identity") == self.route.identity
            and attempt.get("host_identity") == qualification_host_identity()
            and isinstance(attempt.get("qualification_before_sha256"), str)
            and self.qualification_digest() not in {"", attempt["qualification_before_sha256"]}
        )

    def vision_qualification_file(self) -> Path:
        if self.qualification_file is None:
            raise RuntimePolicyError("Xiaox gateway qualification is missing")
        return self.qualification_file.parent / "vision" / self.qualification_file.name

    def _qualified_evidence(
        self, certificate: Path | None = None
    ) -> tuple[ModelRoute, list[dict[str, Any]]]:
        certificate = certificate or self.qualification_file
        if self.route is None or certificate is None:
            raise RuntimePolicyError(
                "Xiaox gateway qualification is missing; runtime was not started"
            )
        try:
            receipt = strict_json_loads(_read_evidence(certificate, certificate.parent, 65_536))
        except (OSError, ValueError) as exc:
            raise RuntimePolicyError("Xiaox gateway qualification cannot be read") from exc
        if (
            not isinstance(receipt, dict)
            or receipt.get("schema") != "xcmax.runtime-qualification.v1"
            or receipt.get("route_identity") != self.route.identity
            or receipt.get("codex_version") != CODEX_VERSION
            or receipt.get("host_identity") != qualification_host_identity()
            or receipt.get("model_kind") != "real"
            or not isinstance(receipt.get("evidence_refs"), list)
            or not receipt["evidence_refs"]
            or any(not isinstance(ref, str) or not ref.strip() for ref in receipt["evidence_refs"])
            or not isinstance(receipt.get("checks"), dict)
            or any(receipt["checks"].get(key) != "PASS" for key in QUALIFICATION_CHECKS[:-1])
        ):
            raise RuntimePolicyError("Exact route has not passed independent runtime qualification")
        evidence = _verify_evidence(receipt, certificate)
        if QUALIFICATION_CHECKS[-1] not in receipt["checks"]:
            raise QualificationUpgradeRequired(
                "Exact route requires multi-step runtime qualification"
            )
        if receipt["checks"][QUALIFICATION_CHECKS[-1]] != "PASS":
            raise RuntimePolicyError("Exact route has not passed independent runtime qualification")
        return self.route, evidence

    def qualification_capabilities(self) -> dict[str, Any]:
        """Read the original qualified evidence; catalog declarations cannot grant PASS."""
        from jsonschema.exceptions import SchemaError, ValidationError
        from jsonschema.validators import validator_for
        from referencing import Registry
        from referencing.exceptions import Unresolvable

        from app.infrastructure.xiaox.model_gateway import response_usage

        route, evidence = self._qualified_evidence()
        try:
            _, vision_evidence = self._qualified_evidence(self.vision_qualification_file())
            evidence.extend(vision_evidence)
        except RuntimePolicyError:
            pass  # The independently qualified base route remains available.
        result: dict[str, Any] = {
            "tools": "PASS",  # require_qualified verified multi_turn_tools on this exact route.
            "vision": "UNKNOWN",
            "schema": "UNKNOWN",
            "context": "UNKNOWN",
            "configured_input_tokens": route.input_token_budget,
            "observed_input_tokens": 0,
        }
        for item in evidence:
            models = item.get("models")
            if not isinstance(models, list) or len(models) > 64:
                continue
            for observed in models:
                if not isinstance(observed, dict) or not (
                    observed.get("completed") is True
                    and observed.get("single_attempt") is True
                    and observed.get("model") == route.response_model
                ):
                    continue
                if observed.get("phase") == "vision" and vision_observation_verified(
                    observed, route
                ):
                    result["vision"] = "PASS"
                usage = observed.get("usage")
                tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
                if type(tokens) is int and 0 < tokens <= route.context_window:
                    result["context"] = "PASS"
                    result["observed_input_tokens"] = max(result["observed_input_tokens"], tokens)
                schema, response = observed.get("output_schema"), observed.get("schema_response")
                if (
                    not isinstance(schema, dict)
                    or not isinstance(response, dict)
                    or not (
                        response.get("model") == route.response_model
                        and response.get("status") == "completed"
                        and isinstance(observed.get("response_id"), str)
                        and response.get("id") == observed["response_id"]
                        and isinstance(usage, dict)
                        and response_usage(response) == usage
                        and termination_reason(response) == "completed"
                    )
                ):
                    continue
                output = response.get("output")
                if not isinstance(output, list):
                    continue
                text = "".join(
                    part["text"]
                    for message in output
                    if isinstance(message, dict)
                    for part in (
                        message["content"] if isinstance(message.get("content"), list) else []
                    )
                    if isinstance(part, dict)
                    and part.get("type") == "output_text"
                    and isinstance(part.get("text"), str)
                )
                try:
                    validator = validator_for(schema)
                    validator.check_schema(schema)
                    validator(schema, registry=Registry()).validate(strict_json_loads(text))
                except (
                    ValueError,
                    TypeError,
                    RecursionError,
                    SchemaError,
                    ValidationError,
                    Unresolvable,
                ):
                    continue
                result["schema"] = "PASS"
        return result

    def require_vision(self) -> None:
        if self.qualification_capabilities()["vision"] != "PASS":
            raise QualificationUpgradeRequired("Independent vision evidence is required")

    def require_capabilities(self, required: tuple[str, ...]) -> None:
        if not required:
            return
        matrix = self.qualification_capabilities()
        missing = [name for name in required if matrix.get(name) != "PASS"]
        if missing:
            raise RuntimePolicyError("Unverified model capabilities: " + ", ".join(missing))


def _qualification_path(value: Any, root: Path) -> Path | None:
    qualification = Path(value).expanduser() if value else None
    if qualification is not None and (
        not qualification.is_absolute()
        or not qualification.is_relative_to(root)
        or not qualification.relative_to(root).parts
        or ".." in qualification.relative_to(root).parts
        or root.is_symlink()
        or not qualification.resolve().is_relative_to(root.resolve())
    ):
        raise RuntimePolicyError("Xiaox qualification_file must be inside the private runtime_root")
    return qualification


def runtime_settings() -> RuntimeSettings:
    location = os.environ.get("XCAGI_AGENT_RUNTIME_CONFIG", "").strip()
    if not location:
        return RuntimeSettings()
    try:
        data = json.loads(Path(location).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("expected object")
        engine = data.get("engine", "xiaox")
        if type(engine) is not str or engine not in ("codex", "xiaox"):
            raise RuntimePolicyError(
                "Native agent loops are retired; configure the fixed Xiaox executor"
            )
        # Legacy deployment label selects the same executor; never rewrite the config.
        engine = "xiaox"
        surfaces = data.get("surfaces", ["chat", "employee"])
        if not isinstance(surfaces, list) or sorted(surfaces) != ["chat", "employee"]:
            raise RuntimePolicyError("The fixed executor must own both chat and employee tasks")
        route = ModelRoute(**data["route"])
        root = Path(data["runtime_root"]).expanduser() if data.get("runtime_root") else None
        if root is None or not root.is_absolute():
            raise RuntimePolicyError("Xiaox requires an absolute private runtime_root")
        qualification = _qualification_path(data.get("qualification_file"), root)
        candidates = data.get("authorized_fallbacks", [])
        if not isinstance(candidates, list) or len(candidates) > 2:
            raise RuntimePolicyError("At most two explicit authorized fallback routes are allowed")
        fallbacks = []
        for candidate in candidates:
            if (
                not isinstance(candidate, dict)
                or set(candidate) != {"route", "qualification_file"}
                or not candidate["qualification_file"]
            ):
                raise RuntimePolicyError(
                    "Fallback configuration needs only route and qualification_file"
                )
            fallbacks.append(
                RuntimeSettings(
                    route=ModelRoute(**candidate["route"]),
                    runtime_root=root,
                    codex_bin=data.get("codex_bin"),
                    qualification_file=_qualification_path(candidate["qualification_file"], root),
                )
            )
        return RuntimeSettings(
            engine=engine,
            surfaces=tuple(surfaces),
            route=route,
            runtime_root=root,
            codex_bin=data.get("codex_bin"),
            turn_timeout_seconds=_positive(data.get("turn_timeout_seconds", 180), "timeout", 3570),
            qualification_file=qualification,
            authorized_fallbacks=tuple(fallbacks),
        )
    except (OSError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, RuntimePolicyError):
            raise
        raise RuntimePolicyError("Agent runtime deployment configuration is invalid") from exc


def resume_ready_xiaox_runs(
    *,
    repository: Any,
    stopped: Any = lambda: False,
    limit: int = 50,
    cursor: dict[str, str] | None = None,
) -> int:
    """Queue original threads after approval/readback, independently of HTTP GETs."""
    import copy
    import logging
    import time

    from sqlalchemy import and_, or_

    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.agent_orchestrator.run_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
    from app.infrastructure.xiaox.lifecycle import canonical_digest
    from app.infrastructure.xiaox.queued_runtime import enqueue_resume, stage_queued_request
    from app.infrastructure.xiaox.receipt_projection import (
        _continuation_ready,
        projection_allowed,
        refresh_xiaox_receipts,
    )
    from app.infrastructure.xiaox.receipts import resume_error
    from app.utils.operational_errors import RECOVERABLE_ERRORS

    logger = logging.getLogger(__name__)
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        return 0
    with repository.transaction(read_only=True) as db:
        query = db.query(AgentRunRecord).filter(
            AgentRunRecord.intent == "xiaox.runtime",
            AgentRunRecord.status.in_(("waiting_user", "running", "unknown", "blocked")),
        )
        if cursor:
            query = query.filter(
                or_(
                    AgentRunRecord.updated_at > cursor["updated_at"],
                    and_(
                        AgentRunRecord.updated_at == cursor["updated_at"],
                        AgentRunRecord.run_id > cursor["run_id"],
                    ),
                )
            )
        records = (
            query.order_by(AgentRunRecord.updated_at, AgentRunRecord.run_id)
            .limit(max(0, min(limit, 200)))
            .all()
        )
        candidates = [
            (repository._record_to_run(record), record.updated_at, record.run_id)
            for record in records
        ]
    if not candidates and cursor is not None:
        cursor.clear()
    count = 0
    store = XiaoxBindingStore(repository)
    scan_deadline = time.monotonic() + 6.0
    for candidate, updated_at, candidate_id in candidates:
        if stopped() or time.monotonic() >= scan_deadline:
            break
        if cursor is not None:
            cursor.update(updated_at=updated_at, run_id=candidate_id)
        if candidate is None:
            continue
        try:
            current = refresh_xiaox_receipts(candidate, repository=repository)
            binding = store.get(current.run_id)
            metadata = binding.metadata
            if not projection_allowed(current) or metadata.get("waiting_input"):
                continue
            rows = store.receipt_snapshot(current.run_id)
            binding = store.get(current.run_id)
            if not _continuation_ready(binding.run, rows) or resume_error(store, binding, rows):
                continue
            key = "receipt_" + canonical_digest(
                {"goal": binding.run.metadata.get("runtime_goal_digest"), "receipts": rows}
            )
            if key in (binding.run.metadata.get("runtime_requests") or {}):
                continue

            def enqueue(parent: Any, current_metadata: dict[str, Any]) -> None:
                if len(parent.metadata.get("runtime_requests") or {}) >= 256:
                    raise XiaoxBindingError("request_limit", "原任务续跑次数已达到上限")
                if current_metadata.get("waiting_input"):
                    raise XiaoxBindingError("binding_conflict", "原任务仍等待用户补充")
                parent.metadata.setdefault("runtime_requests", {})[key] = {
                    "digest": canonical_digest(rows),
                    "state": "admitted",
                    "created_at": utc_now_iso(),
                    "source": "verified_child_receipts",
                }
                stage_queued_request(
                    parent,
                    key,
                    {
                        "task": parent.message,
                        "input_data": copy.deepcopy(parent.metadata.get("_xiaox_input_data")),
                        "history": copy.deepcopy(parent.metadata.get("_xiaox_history")),
                        "answer_to_waiting_input": False,
                    },
                )

            enqueue_resume(store, binding.run, enqueue, receipt_continuation=True)
            count += 1
        except XiaoxBindingError:
            continue
        except RECOVERABLE_ERRORS:
            logger.warning("原 Xiaox 任务续跑尚待核对", exc_info=True)
    return count
