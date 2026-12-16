"""Three-state provider health, reset-header parsing & daily-quota persistence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
import json
from pathlib import Path
import re
import time

from jarvis.intelligence.providers.errors import (
    ProviderAuthError,
    ProviderInvalidRequest,
    ProviderRateLimited,
    ProviderResponseError,
    ProviderTimeout,
    ProviderUnavailable,
)

_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)", re.IGNORECASE)

_DAILY_QUOTA_MARKERS = (
    "daily",
    "per day",
    "requests per day",
    "rpd",
    "daily quota",
    "quota exhausted",
)


class TaskCapability(StrEnum):
    """Explicit task capability classification for routing."""

    FAST = "fast"
    REASONING = "reasoning"
    LONG_CONTEXT = "long_context"
    GENERAL = "general"
    PRIVATE = "private"
    TOOL_LOOP = "tool_loop"


class ProviderHealthState(StrEnum):
    """Three-state health classification for routing eligibility."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    COOLING_DOWN = "cooling_down"


class CooldownReason(StrEnum):
    """Distinguishes temporary rate limits from exhausted daily quotas."""

    NONE = "none"
    RATE_LIMIT = "rate_limit"
    DAILY_QUOTA = "daily_quota"
    UNAVAILABLE = "unavailable"


@dataclass
class ProviderHealthRecord:
    """Per-provider health, latency, and cooldown state."""

    provider_id: str
    state: ProviderHealthState = ProviderHealthState.HEALTHY
    cooldown_reason: CooldownReason = CooldownReason.NONE
    cooldown_until_monotonic: float | None = None
    daily_quota_reset_utc: float | None = None
    ewma_latency_ms: float = 0.0
    consecutive_failures: int = 0
    total_requests: int = 0
    total_failures: int = 0


def _parse_reset_duration(raw: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    try:
        val = float(text)
        if val > 1_000_000_000:
            # Unix epoch timestamp
            return max(1.0, val - time.time())
        return max(1.0, val)
    except ValueError:
        pass

    total = 0.0
    matched = False
    for num_str, unit in _DURATION_PART_RE.findall(text):
        matched = True
        num = float(num_str)
        u = unit.lower()
        if u == "ms":
            total += num / 1000.0
        elif u == "s":
            total += num
        elif u == "m":
            total += num * 60.0
        elif u == "h":
            total += num * 3600.0
        elif u == "d":
            total += num * 86400.0
    return max(1.0, total) if matched else None


def parse_rate_limit_reset(
    headers: Mapping[str, str] | None = None,
    *,
    error_message: str = "",
    quota_message: str = "",
    default_cooldown: float = 60.0,
    daily_fallback_cooldown: float = 3600.0,
) -> tuple[CooldownReason, float]:
    """Extract cooldown reason and reset delay from provider headers/errors."""
    norm_headers = {k.lower(): str(v) for k, v in (headers or {}).items()}
    lowered_msg = error_message.lower()
    is_daily = quota_message in (
        "daily_request_quota",
        "daily_token_quota",
        "quota_exhausted",
    ) or any(marker in lowered_msg for marker in _DAILY_QUOTA_MARKERS)

    if (
        norm_headers.get("x-ratelimit-remaining-requests", "").strip() == "0"
        and is_daily
    ):
        is_daily = True

    parsed_delay: float | None = None
    for key in (
        "retry-after",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "x-ratelimit-reset",
    ):
        raw_val = norm_headers.get(key)
        if raw_val:
            parsed_delay = _parse_reset_duration(raw_val)
            if parsed_delay is not None:
                break

    if is_daily:
        return (
            CooldownReason.DAILY_QUOTA,
            parsed_delay if parsed_delay is not None else daily_fallback_cooldown,
        )
    return (
        CooldownReason.RATE_LIMIT,
        parsed_delay if parsed_delay is not None else default_cooldown,
    )


class ProviderHealthTracker:
    """In-memory health/latency tracker with persisted daily-quota cooldowns."""

    def __init__(
        self,
        *,
        degraded_latency_ms: float = 2500.0,
        degraded_error_threshold: int = 2,
        default_cooldown_seconds: float = 60.0,
        daily_quota_cooldown_seconds: float = 3600.0,
        quota_store_path: Path | None = None,
    ) -> None:
        self._degraded_latency_ms = degraded_latency_ms
        self._degraded_error_threshold = max(1, degraded_error_threshold)
        self._default_cooldown = max(1.0, default_cooldown_seconds)
        self._daily_fallback_cooldown = max(1.0, daily_quota_cooldown_seconds)
        self._quota_store_path = quota_store_path
        self._records: dict[str, ProviderHealthRecord] = {}
        self._version: int = 0
        self._load_persisted_quotas()

    @property
    def version(self) -> int:
        return self._version

    def get_record(self, provider_id: str) -> ProviderHealthRecord:
        rec = self._records.get(provider_id)
        if rec is None:
            rec = ProviderHealthRecord(provider_id=provider_id)
            self._records[provider_id] = rec
        return rec

    def effective_state(self, provider_id: str) -> ProviderHealthState:
        rec = self.get_record(provider_id)
        if rec.state is ProviderHealthState.COOLING_DOWN:
            now_mono = time.monotonic()
            now_utc = time.time()
            mono_expired = (
                rec.cooldown_until_monotonic is None
                or now_mono >= rec.cooldown_until_monotonic
            )
            utc_expired = (
                rec.daily_quota_reset_utc is None
                or now_utc >= rec.daily_quota_reset_utc
            )
            if mono_expired and utc_expired:
                was_daily = rec.cooldown_reason is CooldownReason.DAILY_QUOTA
                rec.state = ProviderHealthState.HEALTHY
                rec.cooldown_reason = CooldownReason.NONE
                rec.cooldown_until_monotonic = None
                rec.daily_quota_reset_utc = None
                rec.consecutive_failures = 0
                if was_daily:
                    self._save_persisted_quotas()
                self._version += 1
        return rec.state

    def record_success(
        self, provider_id: str, latency_ms: float
    ) -> ProviderHealthState:
        rec = self.get_record(provider_id)
        rec.total_requests += 1
        rec.consecutive_failures = 0
        rec.cooldown_reason = CooldownReason.NONE
        rec.cooldown_until_monotonic = None
        rec.daily_quota_reset_utc = None
        if rec.ewma_latency_ms <= 0.0:
            rec.ewma_latency_ms = max(0.0, latency_ms)
        else:
            rec.ewma_latency_ms = (0.3 * max(0.0, latency_ms)) + (
                0.7 * rec.ewma_latency_ms
            )
        rec.state = (
            ProviderHealthState.DEGRADED
            if rec.ewma_latency_ms > self._degraded_latency_ms
            else ProviderHealthState.HEALTHY
        )
        self._version += 1
        return rec.state

    def record_failure(
        self,
        provider_id: str,
        exc: Exception,
        *,
        headers: Mapping[str, str] | None = None,
        error_message: str = "",
    ) -> ProviderHealthState:
        rec = self.get_record(provider_id)
        # Auth errors and invalid requests must NOT degrade provider health.
        if isinstance(exc, (ProviderAuthError, ProviderInvalidRequest)):
            return self.effective_state(provider_id)

        rec.total_requests += 1
        rec.total_failures += 1
        rec.consecutive_failures += 1

        if isinstance(exc, ProviderRateLimited):
            eff_headers = (
                headers
                if headers is not None
                else getattr(exc, "rate_limit_headers", None)
            )
            quota_msg = getattr(exc, "quota_message", "")
            msg = error_message or ("" if quota_msg else str(exc))
            reason, delay = parse_rate_limit_reset(
                eff_headers,
                error_message=msg,
                quota_message=quota_msg,
                default_cooldown=max(self._default_cooldown, exc.retry_after),
                daily_fallback_cooldown=self._daily_fallback_cooldown,
            )
            if eff_headers is None and reason is CooldownReason.RATE_LIMIT:
                delay = max(delay, exc.retry_after)
            rec.state = ProviderHealthState.COOLING_DOWN
            rec.cooldown_reason = reason
            rec.cooldown_until_monotonic = time.monotonic() + delay
            if reason is CooldownReason.DAILY_QUOTA:
                rec.daily_quota_reset_utc = time.time() + delay
                self._save_persisted_quotas()
            self._version += 1
            return rec.state

        if isinstance(
            exc, (ProviderTimeout, ProviderUnavailable, ProviderResponseError)
        ):
            if rec.consecutive_failures >= self._degraded_error_threshold:
                rec.state = ProviderHealthState.DEGRADED
            self._version += 1
            return rec.state

        return self.effective_state(provider_id)

    def rank_candidates(self, candidates: Sequence[str]) -> list[str]:
        """Order Healthy first, then Degraded, excluding Cooling Down."""
        healthy: list[str] = []
        degraded: list[str] = []
        for pid in candidates:
            state = self.effective_state(pid)
            if state is ProviderHealthState.HEALTHY:
                healthy.append(pid)
            elif state is ProviderHealthState.DEGRADED:
                degraded.append(pid)
        return [*healthy, *degraded]

    def snapshot(self) -> dict[str, dict[str, object]]:
        return {
            pid: {
                "state": self.effective_state(pid).value,
                "cooldown_reason": rec.cooldown_reason.value,
                "ewma_latency_ms": round(rec.ewma_latency_ms, 2),
                "consecutive_failures": rec.consecutive_failures,
            }
            for pid, rec in self._records.items()
        }

    def _load_persisted_quotas(self) -> None:
        if self._quota_store_path is None or not self._quota_store_path.is_file():
            return
        try:
            raw = json.loads(self._quota_store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        now_utc = time.time()
        now_mono = time.monotonic()
        for pid, entry in raw.items():
            if not isinstance(pid, str) or not isinstance(entry, dict):
                continue
            reset_utc = entry.get("reset_at_utc")
            if isinstance(reset_utc, (int, float)) and reset_utc > now_utc:
                rec = self.get_record(pid)
                rec.state = ProviderHealthState.COOLING_DOWN
                rec.cooldown_reason = CooldownReason.DAILY_QUOTA
                rec.daily_quota_reset_utc = float(reset_utc)
                rec.cooldown_until_monotonic = now_mono + (float(reset_utc) - now_utc)

    def _save_persisted_quotas(self) -> None:
        if self._quota_store_path is None:
            return
        now_utc = time.time()
        payload = {
            pid: {
                "reason": CooldownReason.DAILY_QUOTA.value,
                "reset_at_utc": rec.daily_quota_reset_utc,
            }
            for pid, rec in self._records.items()
            if rec.state is ProviderHealthState.COOLING_DOWN
            and rec.cooldown_reason is CooldownReason.DAILY_QUOTA
            and rec.daily_quota_reset_utc is not None
            and rec.daily_quota_reset_utc > now_utc
        }
        try:
            self._quota_store_path.parent.mkdir(parents=True, exist_ok=True)
            self._quota_store_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True),
                encoding="utf-8",
            )
        except OSError:
            pass
