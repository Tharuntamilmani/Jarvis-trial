"""OpenRouter free-tier cloud provider (Phase B)."""

from __future__ import annotations

from typing import Any

import httpx

from jarvis.config import Settings
from jarvis.intelligence.providers.openai_compat import OpenAICompatibleCloudProvider

CREDENTIAL_NAME = "openrouter_api_key"


class OpenRouterProvider(OpenAICompatibleCloudProvider):
    """Cloud OpenRouter provider targeting ``:free`` / ``openrouter/free`` models."""

    id = "openrouter"
    credential_name = CREDENTIAL_NAME

    def __init__(
        self,
        settings: Settings,
        *,
        credentials: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            api_base=settings.openrouter_api_base,
            default_model=settings.openrouter_model,
            # Conservative hint: openrouter/free dynamically routes across free models.
            context_size_hint=32_768,
            extra_headers={"X-Title": "JARVIS"},
            credentials=credentials,
            transport=transport,
        )
