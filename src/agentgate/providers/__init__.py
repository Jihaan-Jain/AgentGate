"""Upstream provider adapters."""

import os

from agentgate.config import Config, ConfigError
from agentgate.netguard import EgressGuard
from agentgate.providers.base import Provider
from agentgate.providers.mock import MockProvider
from agentgate.providers.openai_compat import OpenAICompatProvider


def build_providers(config: Config, guard: EgressGuard | None = None) -> dict[str, Provider]:
    guard = guard or EgressGuard(config.network.allow_private)
    providers: dict[str, Provider] = {}
    for name, cfg in config.providers.items():
        if not cfg.enabled:
            continue
        if cfg.type == "mock":
            providers[name] = MockProvider()
            continue
        api_key = None
        if cfg.api_key_env:
            api_key = os.environ.get(cfg.api_key_env)
            if not api_key:
                raise ConfigError(f"providers.{name}: env var {cfg.api_key_env} is not set")
        assert cfg.base_url is not None  # noqa: S101  guaranteed by ProviderConfig
        providers[name] = OpenAICompatProvider(
            cfg.base_url, api_key, cfg.connect_timeout, cfg.read_timeout, guard
        )
    return providers
