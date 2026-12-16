"""Google Gemini AI Studio free-tier cloud provider (Phase B)."""

from __future__ import annotations

from typing import Any

import httpx

from jarvis.config import Settings
from jarvis.intelligence.providers.openai_compat import OpenAICompatibleCloudProvider

CREDENTIAL_NAME = "gemini_api_key"


class GeminiProvider(OpenAICompatibleCloudProvider):
    """Cloud Gemini provider via Google AI Studio OpenAI-compatible API."""

    id = "gemini"
    credential_name = CREDENTIAL_NAME

    def __init__(
        self,
        settings: Settings,
        *,
        credentials: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            api_base=settings.gemini_api_base,
            default_model=settings.gemini_model,
            # Conservative hint; actual project/model limits vary on free tier.
            context_size_hint=128_000,
            credentials=credentials,
            transport=transport,
        )
