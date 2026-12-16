"""Shared OpenAI-compatible cloud provider base (Phase B).

Enforces strict 2-message cloud payload isolation via ``build_cloud_payload``
and ``validate_cloud_dispatch`` at the adapter boundary, DPAPI key lookup,
Stage 2.1 streaming contracts, and zero secret leakage in logs/errors.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from typing import Any, AsyncIterator

import httpx

from jarvis.intelligence.cloud_payload import (
    PayloadValidationError,
    build_cloud_payload,
    serialize_cloud_body,
    validate_cloud_dispatch,
    validate_serialized_cloud_body,
)
from jarvis.intelligence.prompts import JARVIS_SYSTEM_PROMPT
from jarvis.intelligence.providers.base import (
    ChatRequest,
    ChatResponse,
    LLMProvider,
    ModelInfo,
    PrivacyLevel,
    ProviderCapabilities,
    ProviderHealth,
    StreamDone,
    StreamError,
    StreamStart,
    Token,
)
from jarvis.intelligence.providers.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderInvalidRequest,
    ProviderRateLimited,
    ProviderResponseError,
    ProviderTimeout,
    ProviderUnavailable,
)
from jarvis.monitoring.logging import get_logger
from jarvis.security.credentials import CredentialStore

log = get_logger(__name__)

_CONNECT_TIMEOUT = 5.0
_HEALTH_READ_TIMEOUT = 10.0
_CHAT_READ_TIMEOUT = 60.0
_WRITE_TIMEOUT = 10.0
_POOL_TIMEOUT = 5.0

_ALLOWLISTED_RATE_LIMIT_HEADERS = frozenset(
    {
        "retry-after",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "x-ratelimit-remaining-requests",
        "x-ratelimit-reset",
    }
)


def _extract_rate_limit_headers(headers: httpx.Headers) -> dict[str, str]:
    extracted: dict[str, str] = {}
    for key, value in headers.items():
        norm = key.strip().lower()
        if norm in _ALLOWLISTED_RATE_LIMIT_HEADERS and value.strip():
            extracted[norm] = value.strip()[:64]
    return extracted


def _classify_quota_message(response: httpx.Response) -> str:
    """Return a sanitized machine-readable quota class, or '' if unknown."""
    try:
        data = response.json()
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    err = data.get("error")
    err_dict = err if isinstance(err, dict) else {}
    code = str(err_dict.get("code") or err_dict.get("status") or "").lower()
    msg = str(err_dict.get("message") or "").lower()
    combined = f"{code} {msg}"

    if any(m in combined for m in ("requests per day", "rpd", "daily request")):
        return "daily_request_quota"
    if any(m in combined for m in ("tokens per day", "tpd", "daily token")):
        return "daily_token_quota"
    if "daily" in combined and any(
        m in combined for m in ("quota", "limit", "exceeded")
    ):
        return "daily_request_quota"
    if code in ("insufficient_quota", "quota_exceeded") or (
        "quota" in combined and "exhausted" in combined
    ):
        return "quota_exhausted"
    return ""


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        http_date = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if http_date is None:
        return None
    if http_date.tzinfo is None:
        http_date = http_date.replace(tzinfo=timezone.utc)
    return max((http_date - datetime.now(timezone.utc)).total_seconds(), 0.0)


class OpenAICompatibleCloudProvider(LLMProvider):
    """Shared async httpx OpenAI-compatible cloud provider with 2-message isolation."""

    id: str = "cloud"
    credential_name: str = ""

    def __init__(
        self,
        *,
        api_base: str,
        default_model: str,
        context_size_hint: int = 32_768,
        extra_headers: dict[str, str] | None = None,
        credentials: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_base = api_base.rstrip("/")
        self._default_model = default_model
        self._context_size_hint = context_size_hint
        self._extra_headers = dict(extra_headers or {})
        self._credentials = (
            credentials if credentials is not None else CredentialStore()
        )
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self.capabilities = ProviderCapabilities(
            streaming=True,
            tools=False,
            context_size=context_size_hint,
            privacy=PrivacyLevel.CLOUD,
        )

    def _api_key(self) -> str | None:
        raw = self._credentials.get(self.credential_name)
        if not raw or not str(raw).strip():
            return None
        return str(raw).strip()

    def _get_client(self, *, read_timeout: float) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self._api_base,
                timeout=httpx.Timeout(
                    connect=_CONNECT_TIMEOUT,
                    read=read_timeout,
                    write=_WRITE_TIMEOUT,
                    pool=_POOL_TIMEOUT,
                ),
                transport=self._transport,
            )
        return self._client

    def _headers(self, key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            **self._extra_headers,
        }

    def _build_sanitized_body(
        self, request: ChatRequest, *, stream: bool
    ) -> tuple[dict[str, object], str]:
        try:
            payload = build_cloud_payload(request, system_prompt=JARVIS_SYSTEM_PROMPT)
            validate_cloud_dispatch(
                payload,
                decision_fingerprint=payload.fingerprint,
                decision_request_id=payload.request_id,
                approved_system_prompt=JARVIS_SYSTEM_PROMPT,
                original_request=request,
            )
            body = serialize_cloud_body(
                payload, default_model=self._default_model, stream=stream
            )
            validate_serialized_cloud_body(
                body,
                payload=payload,
                default_model=self._default_model,
                stream=stream,
            )
        except PayloadValidationError as exc:
            raise ProviderInvalidRequest(str(exc)) from exc
        model = str(body["model"])
        return body, model

    def _map_status_error(self, response: httpx.Response) -> ProviderError:
        status = response.status_code
        if status in (401, 403):
            return ProviderAuthError(f"{self.id} authentication failed (HTTP {status})")
        if status == 429:
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            rl_headers = _extract_rate_limit_headers(response.headers)
            quota_msg = _classify_quota_message(response)
            return ProviderRateLimited(
                f"{self.id} rate limited (HTTP 429)",
                retry_after=retry_after,
                rate_limit_headers=rl_headers,
                quota_message=quota_msg,
            )
        if status in (400, 404, 422):
            return ProviderInvalidRequest(f"{self.id} rejected request (HTTP {status})")
        if status >= 500:
            return ProviderUnavailable(f"{self.id} server error (HTTP {status})")
        return ProviderResponseError(f"{self.id} unexpected HTTP {status}")

    async def health(self) -> ProviderHealth:
        key = self._api_key()
        if not key:
            return ProviderHealth(available=False, detail="not configured")
        try:
            client = self._get_client(read_timeout=_HEALTH_READ_TIMEOUT)
            resp = await client.get(
                "/models",
                headers={"Authorization": f"Bearer {key}", **self._extra_headers},
                timeout=_HEALTH_READ_TIMEOUT,
            )
        except (httpx.TimeoutException, httpx.HTTPError):
            return ProviderHealth(
                available=False,
                detail=f"{self.id} unreachable",
                models=(
                    ModelInfo(
                        id=self._default_model,
                        name=self._default_model,
                        context_size=self._context_size_hint,
                    ),
                ),
            )
        if resp.status_code in (401, 403):
            return ProviderHealth(available=False, detail="authentication failed")
        if resp.status_code >= 400:
            return ProviderHealth(available=False, detail=f"HTTP {resp.status_code}")
        return ProviderHealth(
            available=True,
            detail="ok",
            models=(
                ModelInfo(
                    id=self._default_model,
                    name=self._default_model,
                    context_size=self._context_size_hint,
                ),
            ),
        )

    async def chat(self, request: ChatRequest) -> ChatResponse:
        key = self._api_key()
        if not key:
            raise ProviderAuthError(f"{self.id} API key not configured")
        body, model = self._build_sanitized_body(request, stream=False)
        client = self._get_client(read_timeout=_CHAT_READ_TIMEOUT)
        try:
            resp = await client.post(
                "/chat/completions",
                headers=self._headers(key),
                json=body,
                timeout=request.timeout or _CHAT_READ_TIMEOUT,
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"{self.id} request timed out") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"{self.id} connection failed") from exc

        if resp.status_code >= 400:
            raise self._map_status_error(resp)

        try:
            data = resp.json()
            choice = data["choices"][0]
            content = str(choice["message"]["content"])
            finish_reason = str(choice.get("finish_reason") or "stop")
            tokens_used = int(data.get("usage", {}).get("total_tokens", 0))
            resp_model = str(data.get("model") or model)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderResponseError(
                f"{self.id} returned malformed JSON response"
            ) from exc

        return ChatResponse(
            content=content,
            model=resp_model,
            provider=self.id,
            tokens_used=tokens_used,
            finish_reason=finish_reason,
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[Any]:
        key = self._api_key()
        if not key:
            raise ProviderAuthError(f"{self.id} API key not configured")
        body, model = self._build_sanitized_body(request, stream=True)
        client = self._get_client(read_timeout=_CHAT_READ_TIMEOUT)
        seq = 0
        chunks: list[str] = []
        yield StreamStart(request_id=request.request_id, model=model)
        try:
            async with client.stream(
                "POST",
                "/chat/completions",
                headers=self._headers(key),
                json=body,
                timeout=request.timeout or _CHAT_READ_TIMEOUT,
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    err = self._map_status_error(resp)
                    yield StreamError(
                        request_id=request.request_id,
                        error=err,
                    )
                    return

                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw_payload = line[5:].strip()
                    if raw_payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(raw_payload)
                        delta = chunk["choices"][0].get("delta", {})
                        text = delta.get("content")
                        if text:
                            piece = str(text)
                            chunks.append(piece)
                            yield Token(
                                request_id=request.request_id, seq=seq, text=piece
                            )
                            seq += 1
                    except (ValueError, KeyError, IndexError, TypeError):
                        continue
                yield StreamDone(
                    request_id=request.request_id,
                    content="".join(chunks),
                    tokens_used=0,
                )
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException:
            yield StreamError(
                request_id=request.request_id,
                error=ProviderTimeout(f"{self.id} stream timed out"),
            )
        except httpx.HTTPError:
            yield StreamError(
                request_id=request.request_id,
                error=ProviderUnavailable(f"{self.id} stream connection failed"),
            )

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                id=self._default_model,
                name=self._default_model,
                context_size=self._context_size_hint,
            )
        ]

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
