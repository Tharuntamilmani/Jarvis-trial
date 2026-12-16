"""FastPathRouter: lock-free-read, bounded routing metadata cache & fast resolver.

Cooperates with :class:`jarvis.intelligence.router.LLMRouter` to eliminate
repeated provider registry scans, capability lookups, DPAPI configuration checks,
and candidate-pool allocations on warm-process requests while preserving 100%
of JARVIS security, privacy, and Groq single-use consent invariants.

Strictly prohibited from caching:
- User prompts, message history, RAG context, files, screenshots, or tool outputs.
- Request-specific consent decisions or authorization state.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
import threading
import time
from typing import TYPE_CHECKING, Any

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import ProviderHealthChanged
from jarvis.core.resource_orchestrator import OllamaModelState
from jarvis.intelligence.providers.base import (
    ChatRequest,
    LLMProvider,
    PrivacyLevel,
    ProviderCapabilities,
    StreamCancelled,
    StreamDone,
    StreamError,
    StreamStart,
    Token,
)
from jarvis.intelligence.providers.errors import ProviderInvalidRequest
from jarvis.intelligence.providers.health import ProviderHealthState, TaskCapability
from jarvis.intelligence.providers.registry import ProviderRegistry
from jarvis.security.credentials import CredentialStore

if TYPE_CHECKING:
    from jarvis.intelligence.router import LLMRouter, RouteOutcome, StreamRouted

_LOCAL_ONLY_CAPABILITIES = frozenset({TaskCapability.PRIVATE, TaskCapability.TOOL_LOOP})
_LOCAL_ALIASES = {"local": "ollama"}
_CLOUD_ALIASES = {"cloud": "groq"}
_MAX_LATENCY_SAMPLES = 1024


@dataclass(frozen=True)
class ProviderRouteMetadata:
    """Cached non-sensitive provider routing metadata."""

    provider_id: str
    provider: LLMProvider
    privacy: PrivacyLevel
    configured: bool
    capabilities: ProviderCapabilities
    default_model: str
    cached_at: float
    expires_at: float
    credential_generation: int = 0


@dataclass(frozen=True)
class LocalResourceHint:
    """Non-blocking snapshot of local Ollama readiness from ResourceOrchestrator."""

    ollama_loaded: bool
    ollama_state: OllamaModelState | None = None


@dataclass(frozen=True)
class _CandidateCacheEntry:
    ranked_ids: tuple[str, ...]
    health_version: int
    next_cooldown_expiry: float | None
    pool_config: tuple[str, ...]
    cloud_fallback_enabled: bool
    expires_at: float
    credential_generation: int = 0


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, int(pct * len(sorted_vals)) - 1))
    return sorted_vals[idx]


class FastPathRouter:
    """Lock-free-read, bounded routing metadata cache cooperating with LLMRouter."""

    def __init__(
        self,
        *,
        settings: Settings,
        providers: ProviderRegistry,
        bus: EventBus,
        resources: Any | None = None,
        router: LLMRouter | None = None,
        clock: Callable[[], float] = time.monotonic,
        metadata_ttl_seconds: float = 30.0,
        health_ttl_seconds: float = 5.0,
        max_cache_entries: int = 64,
        record_latencies: bool = False,
    ) -> None:
        self._settings = settings
        self._providers = providers
        self._bus = bus
        self._resources = resources
        self._router = router
        self._clock = clock
        self._metadata_ttl = max(0.0, float(metadata_ttl_seconds))
        self._health_ttl = max(0.0, float(health_ttl_seconds))
        self._max_entries = max(1, int(max_cache_entries))
        self._record_latencies = record_latencies
        self._hard_down_ttl = float(
            getattr(settings, "health_hard_down_ttl_seconds", 15.0)
        )

        self._lock = threading.Lock()
        self._provider_meta: OrderedDict[str, ProviderRouteMetadata] = OrderedDict()
        self._meta_snapshot: dict[str, ProviderRouteMetadata] = {}
        self._candidate_cache: OrderedDict[str, _CandidateCacheEntry] = OrderedDict()
        self._candidate_snapshot: dict[str, _CandidateCacheEntry] = {}
        self._local_route: tuple[str, LLMProvider] | None = None
        self._local_route_version: int = -1
        self._known_registry_version: int = -1
        self._known_credential_generation: int = -1
        self._known_ids_set: frozenset[str] = frozenset()

        self._cache_hits = 0
        self._cache_misses = 0
        self._candidate_hits = 0
        self._candidate_misses = 0
        self._invalidations = 0
        self._warm_latencies_ms: list[float] = []

        self._bus.subscribe(ProviderHealthChanged, self._on_health_changed)

    def attach_router(self, router: LLMRouter) -> None:
        """Bind the owning LLMRouter instance for complete/stream_chat delegation."""
        self._router = router

    def attach_resources(self, resources: Any) -> None:
        """Attach or update the ResourceOrchestrator reference."""
        self._resources = resources

    # -- Cache inspection & invalidation ---------------------------------------

    @property
    def cache_size(self) -> int:
        return len(self._meta_snapshot)

    def invalidate(self) -> None:
        """Invalidate all cached provider metadata, candidates, and local route."""
        with self._lock:
            self._provider_meta.clear()
            self._meta_snapshot = {}
            self._candidate_cache.clear()
            self._candidate_snapshot = {}
            self._local_route = None
            self._local_route_version = -1
            self._known_registry_version = -1
            self._known_credential_generation = -1
            self._known_ids_set = frozenset()
            self._invalidations += 1

    def invalidate_provider(self, provider_id: str) -> None:
        """Invalidate cached metadata for one provider and dependent candidate pools."""
        with self._lock:
            self._provider_meta.pop(provider_id, None)
            self._meta_snapshot = dict(self._provider_meta)
            self._candidate_cache.clear()
            self._candidate_snapshot = {}
            if self._local_route is not None and self._local_route[0] == provider_id:
                self._local_route = None
                self._local_route_version = -1
            self._invalidations += 1

    def _on_health_changed(self, event: ProviderHealthChanged) -> None:
        del event
        with self._lock:
            self._candidate_cache.clear()
            self._candidate_snapshot = {}
            self._invalidations += 1

    def _sync_registry_locked(self) -> frozenset[str]:
        reg_ver = self._providers.version
        cred_gen = CredentialStore.generation_for(self._settings)
        if cred_gen != self._known_credential_generation:
            self._known_credential_generation = cred_gen
            self._provider_meta.clear()
            self._meta_snapshot = {}
            self._candidate_cache.clear()
            self._candidate_snapshot = {}
        if reg_ver != self._known_registry_version:
            ids_tuple = self._providers.ids
            self._known_registry_version = reg_ver
            self._known_ids_set = frozenset(ids_tuple)
            self._local_route = None
            self._local_route_version = -1
            self._candidate_cache.clear()
            self._candidate_snapshot = {}
            for pid in list(self._provider_meta):
                if pid not in self._known_ids_set:
                    self._provider_meta.pop(pid, None)
            self._meta_snapshot = dict(self._provider_meta)
        return self._known_ids_set

    # -- Provider metadata & fast lookup ---------------------------------------

    def normalize_provider(self, provider: str | None) -> str | None:
        if provider is None:
            return None
        name = provider.strip().lower()
        if not name or name == "auto":
            return None
        name = _LOCAL_ALIASES.get(name, _CLOUD_ALIASES.get(name, name))
        if self._providers.version == self._known_registry_version:
            known = self._known_ids_set
        else:
            with self._lock:
                known = self._sync_registry_locked()
        if name not in known:
            from jarvis.intelligence.router import RoutingError

            raise RoutingError(f"unknown provider override: {provider!r}")
        return name

    def get_provider_metadata(self, provider_id: str) -> ProviderRouteMetadata:
        """Return cached non-sensitive metadata for ``provider_id``, refreshing on miss/TTL."""
        now = self._clock()
        reg_ver = self._providers.version
        cred_gen = CredentialStore.generation_for(self._settings)
        if (
            reg_ver == self._known_registry_version
            and cred_gen == self._known_credential_generation
        ):
            entry = self._meta_snapshot.get(provider_id)
            if entry is not None and now < entry.expires_at:
                self._cache_hits += 1
                return entry

        with self._lock:
            self._sync_registry_locked()
            entry = self._provider_meta.get(provider_id)
            if (
                entry is not None
                and now < entry.expires_at
                and entry.credential_generation == self._known_credential_generation
            ):
                current_provider = self._providers.get(provider_id)
                if current_provider is entry.provider:
                    self._provider_meta.move_to_end(provider_id)
                    self._cache_hits += 1
                    return entry
            self._cache_misses += 1
            captured_cred_gen = self._known_credential_generation

        provider = self._providers.get(provider_id)
        capabilities = getattr(provider, "capabilities", None)
        if capabilities is None:
            from jarvis.intelligence.router import RoutingError

            raise RoutingError(f"provider {provider_id!r} has no capabilities")
        raw_privacy = capabilities.privacy
        privacy = (
            raw_privacy
            if isinstance(raw_privacy, PrivacyLevel)
            else PrivacyLevel(str(raw_privacy))
        )
        configured = bool(provider.is_configured())
        default_model = str(getattr(provider, "_default_model", "") or "")
        refreshed = ProviderRouteMetadata(
            provider_id=provider_id,
            provider=provider,
            privacy=privacy,
            configured=configured,
            capabilities=capabilities,
            default_model=default_model,
            cached_at=now,
            expires_at=now + self._metadata_ttl,
            credential_generation=captured_cred_gen,
        )
        with self._lock:
            self._provider_meta[provider_id] = refreshed
            self._provider_meta.move_to_end(provider_id)
            while len(self._provider_meta) > self._max_entries:
                self._provider_meta.popitem(last=False)
            self._meta_snapshot = dict(self._provider_meta)
        return refreshed

    def resolve_local_route(self) -> tuple[str, LLMProvider] | None:
        """Return the primary local provider in O(1) without locks on warm hit."""
        reg_ver = self._providers.version
        if reg_ver == self._local_route_version:
            self._cache_hits += 1
            return self._local_route

        with self._lock:
            known = self._sync_registry_locked()
            if self._local_route_version == reg_ver:
                self._cache_hits += 1
                return self._local_route
            self._cache_misses += 1

        resolved: tuple[str, LLMProvider] | None = None
        if "ollama" in known:
            resolved = ("ollama", self.get_provider_metadata("ollama").provider)
        else:
            for pid in self._providers.ids:
                meta = self.get_provider_metadata(pid)
                if meta.privacy is PrivacyLevel.LOCAL:
                    resolved = (pid, meta.provider)
                    break

        with self._lock:
            self._local_route = resolved
            self._local_route_version = self._providers.version
        return resolved

    def is_local_hard_down(self, provider_id: str) -> bool:
        """Fast check for fresh hard connection refusal."""
        health, age = self._providers.cached_health(provider_id)
        if health is None or health.available:
            return False
        if age > self._hard_down_ttl:
            return False
        if getattr(health, "hard_down", False):
            return True
        detail = (health.detail or "").lower()
        return "unreachable" in detail or "connection refused" in detail

    def select_cloud_candidates(
        self, capability: TaskCapability = TaskCapability.GENERAL
    ) -> list[str]:
        """Return eligible cloud providers ordered by health then pool priority."""
        if not isinstance(capability, TaskCapability):
            raise ProviderInvalidRequest(f"invalid task capability: {capability!r}")
        if capability in _LOCAL_ONLY_CAPABILITIES:
            return []
        cloud_enabled = bool(getattr(self._settings, "cloud_fallback_enabled", True))
        if not cloud_enabled:
            return []

        pools = getattr(self._settings, "cloud_capability_pools", {})
        pool_tuple = tuple(pools.get(capability.value, ()))
        now = self._clock()
        tracker = self._providers.health_tracker
        reg_ver = self._providers.version
        health_ver = tracker.version
        cred_gen = CredentialStore.generation_for(self._settings)
        cap_key = capability.value

        cached = self._candidate_snapshot.get(cap_key)
        if (
            cached is not None
            and reg_ver == self._known_registry_version
            and cred_gen == self._known_credential_generation
            and cred_gen == cached.credential_generation
            and health_ver == cached.health_version
            and now < cached.expires_at
            and cached.cloud_fallback_enabled is cloud_enabled
            and cached.pool_config == pool_tuple
            and (
                cached.next_cooldown_expiry is None
                or time.monotonic() < cached.next_cooldown_expiry
            )
        ):
            self._candidate_hits += 1
            return list(cached.ranked_ids)

        with self._lock:
            known = self._sync_registry_locked()
            captured_cred_gen = self._known_credential_generation
            self._candidate_misses += 1

        eligible: list[str] = []
        for pid in pool_tuple:
            if pid not in known:
                continue
            meta = self.get_provider_metadata(pid)
            if meta.privacy is not PrivacyLevel.CLOUD:
                continue
            if not meta.configured:
                continue
            eligible.append(pid)

        eligible_tuple = tuple(eligible)
        ranked = tuple(tracker.rank_candidates(eligible_tuple))
        next_expiry: float | None = None
        for pid in eligible_tuple:
            rec = tracker.get_record(pid)
            if (
                rec.state is ProviderHealthState.COOLING_DOWN
                and rec.cooldown_until_monotonic is not None
            ):
                if next_expiry is None or rec.cooldown_until_monotonic < next_expiry:
                    next_expiry = rec.cooldown_until_monotonic

        entry = _CandidateCacheEntry(
            ranked_ids=ranked,
            health_version=tracker.version,
            next_cooldown_expiry=next_expiry,
            pool_config=pool_tuple,
            cloud_fallback_enabled=cloud_enabled,
            expires_at=now + self._health_ttl,
            credential_generation=captured_cred_gen,
        )
        with self._lock:
            self._candidate_cache[cap_key] = entry
            self._candidate_cache.move_to_end(cap_key)
            while len(self._candidate_cache) > self._max_entries:
                self._candidate_cache.popitem(last=False)
            self._candidate_snapshot = dict(self._candidate_cache)
        return list(ranked)

    def local_resource_hint(self, model_name: str = "") -> LocalResourceHint:
        """Query optional ResourceOrchestrator without blocking the event loop."""
        if self._resources is None:
            return LocalResourceHint(ollama_loaded=False, ollama_state=None)
        loaded = False
        state: OllamaModelState | None = None
        is_loaded_fn = getattr(self._resources, "is_ollama_model_loaded", None)
        if callable(is_loaded_fn) and model_name:
            loaded = bool(is_loaded_fn(model_name))
        get_state_fn = getattr(self._resources, "get_ollama_model_state", None)
        if callable(get_state_fn) and model_name:
            raw_state = get_state_fn(model_name)
            if isinstance(raw_state, OllamaModelState):
                state = raw_state
        return LocalResourceHint(ollama_loaded=loaded, ollama_state=state)

    # -- Execution delegation (zero duplicate work; preserves LLMRouter governance)

    def _record_latency_ms(self, elapsed_ms: float) -> None:
        with self._lock:
            self._warm_latencies_ms.append(elapsed_ms)
            if len(self._warm_latencies_ms) > _MAX_LATENCY_SAMPLES:
                del self._warm_latencies_ms[
                    : len(self._warm_latencies_ms) - _MAX_LATENCY_SAMPLES
                ]

    async def complete(
        self,
        request: ChatRequest,
        *,
        provider: str | None = None,
        model: str | None = None,
        capability: TaskCapability = TaskCapability.GENERAL,
    ) -> RouteOutcome:
        """Route a non-streaming request through the attached LLMRouter."""
        if self._router is None:
            raise RuntimeError("FastPathRouter has no attached LLMRouter")
        if not self._record_latencies:
            return await self._router.complete(
                request, provider=provider, model=model, capability=capability
            )
        t0 = time.perf_counter_ns()
        result = await self._router.complete(
            request, provider=provider, model=model, capability=capability
        )
        self._record_latency_ms((time.perf_counter_ns() - t0) / 1_000_000.0)
        return result

    async def stream_chat(
        self,
        request: ChatRequest,
        *,
        provider: str | None = None,
        model: str | None = None,
        capability: TaskCapability = TaskCapability.GENERAL,
    ) -> AsyncIterator[
        StreamRouted | StreamStart | Token | StreamDone | StreamError | StreamCancelled
    ]:
        """Route a streaming request through the attached LLMRouter."""
        if self._router is None:
            raise RuntimeError("FastPathRouter has no attached LLMRouter")
        if not self._record_latencies:
            async for event in self._router.stream_chat(
                request, provider=provider, model=model, capability=capability
            ):
                yield event
            return
        t0 = time.perf_counter_ns()
        recorded = False
        async for event in self._router.stream_chat(
            request, provider=provider, model=model, capability=capability
        ):
            if not recorded:
                recorded = True
                self._record_latency_ms((time.perf_counter_ns() - t0) / 1_000_000.0)
            yield event

    def metrics_snapshot(self) -> dict[str, Any]:
        """Return cache and optional warm-routing latency statistics."""
        with self._lock:
            samples = sorted(self._warm_latencies_ms)
            mean_ms = sum(samples) / len(samples) if samples else 0.0
            return {
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "candidate_cache_hits": self._candidate_hits,
                "candidate_cache_misses": self._candidate_misses,
                "invalidations": self._invalidations,
                "cache_size": len(self._meta_snapshot),
                "samples": len(samples),
                "p50_ms": _percentile(samples, 0.50),
                "p95_ms": _percentile(samples, 0.95),
                "p99_ms": _percentile(samples, 0.99),
                "mean_ms": mean_ms,
            }
