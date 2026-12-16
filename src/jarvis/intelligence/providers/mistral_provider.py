"""Mistral Experiment free-tier cloud provider (Phase B)."""

from __future__ import annotations

from typing import Any

import httpx

from jarvis.config import Settings
from jarvis.intelligence.providers.openai_compat import OpenAICompatibleCloudProvider

CREDENTIAL_NAME = "mistral_api_key"


class MistralProvider(OpenAICompatibleCloudProvider):
    """Cloud Mistral provider targeting Experiment free-tier models."""

    id = "mistral"
    credential_name = CREDENTIAL_NAME

    def __init__(
        self,
        settings: Settings,
        *,
        credentials: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            api_base=settings.mistral_api_base,
            default_model=settings.mistral_model,
            # Conservative hint; free-tier Experiment plan model limits vary.
            context_size_hint=32_768,
            credentials=credentials,
            transport=transport,
        )
