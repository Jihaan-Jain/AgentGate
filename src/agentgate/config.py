"""YAML config loading and pydantic validation."""

from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    PositiveFloat,
    PositiveInt,
    ValidationError,
    model_validator,
)


class ConfigError(Exception):
    """Raised when the config file is missing or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProviderConfig(_Strict):
    type: Literal["mock", "openai_compat"]
    base_url: str | None = None
    api_key_env: str | None = None
    enabled: bool = True
    connect_timeout: PositiveFloat = 5.0
    read_timeout: PositiveFloat = 120.0

    @model_validator(mode="after")
    def _check_url(self) -> Self:
        if self.type == "openai_compat" and not self.base_url:
            raise ValueError("openai_compat provider needs base_url")
        if self.base_url and not self.base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must use http or https")
        return self


class ModelConfig(_Strict):
    provider: str
    model: str
    usd_per_1k_in: NonNegativeFloat = 0.0
    usd_per_1k_out: NonNegativeFloat = 0.0


class GatewayKey(_Strict):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    key_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class TraceConfig(_Strict):
    db_path: str = "data/agentgate.db"
    queue_size: PositiveInt = 10_000


class Config(_Strict):
    version: Literal[1] = 1
    gateway_keys: list[GatewayKey] = []
    providers: dict[str, ProviderConfig]
    models: dict[str, ModelConfig]
    trace: TraceConfig = TraceConfig()

    @model_validator(mode="after")
    def _check_refs(self) -> Self:
        for alias, model in self.models.items():
            if model.provider not in self.providers:
                raise ValueError(f"models.{alias}: unknown provider '{model.provider}'")
        return self


def load_config(path: str | Path) -> Config:
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid config {path}:\n{exc}") from exc
