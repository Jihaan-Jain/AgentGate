"""YAML config loading and pydantic validation.

Errors name the YAML line and field, e.g. `line 12, policy.rules[1].models[0]: unknown model`.
"""

import ipaddress
from collections.abc import Iterator, Sequence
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
    field_validator,
    model_validator,
)

from agentgate.netguard import literal_host_problem
from agentgate.redaction.detectors import DETECTOR_NAMES

Loc = tuple[str | int, ...]
_NAME = r"^[A-Za-z0-9_.-]{1,64}$"


class ConfigError(Exception):
    """Raised when the config file is missing or invalid."""


class ConfigProblems(ValueError):
    """Cross-field problems, each with the location of the offending field."""

    def __init__(self, problems: list[tuple[Loc, str]]) -> None:
        super().__init__("; ".join(f"{fmt_loc(loc)}: {msg}" for loc, msg in problems))
        self.problems = problems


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


class BudgetConfig(_Strict):
    window_seconds: PositiveInt = 86_400
    max_tokens: PositiveInt | None = None
    max_cost_usd: PositiveFloat | None = None
    rpm: PositiveInt | None = None
    default_completion_tokens: PositiveInt = 512  # estimate when max_tokens is absent


class GatewayKey(_Strict):
    id: str = Field(pattern=_NAME)
    key_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    team: str | None = Field(default=None, pattern=_NAME)
    budget: BudgetConfig | None = None


class PolicyRule(_Strict):
    name: str | None = None
    effect: Literal["allow", "deny"]
    keys: list[str] | None = None
    teams: list[str] | None = None
    models: list[str] | None = None

    def label(self, index: int) -> str:
        return self.name or f"rules[{index}]"

    def selector(self) -> tuple[frozenset[str] | None, ...]:
        return tuple(None if v is None else frozenset(v)
                     for v in (self.keys, self.teams, self.models))


class PolicyConfig(_Strict):
    default: Literal["allow", "deny"] = "allow"
    rules: list[PolicyRule] = []


class RedactionConfig(_Strict):
    enabled: bool = True
    detectors: list[str] | None = None  # None = all


class NetworkConfig(_Strict):
    allow_private: list[str] = []

    @field_validator("allow_private")
    @classmethod
    def _networks(cls, values: list[str]) -> list[str]:
        for value in values:
            try:
                ipaddress.ip_network(value, strict=False)
            except ValueError as exc:
                raise ValueError(f"'{value}' is not an IP address or CIDR") from exc
        return values


class TraceConfig(_Strict):
    db_path: str = "data/agentgate.db"
    queue_size: PositiveInt = 10_000


class Config(_Strict):
    version: Literal[1] = 1
    gateway_keys: list[GatewayKey] = []
    providers: dict[str, ProviderConfig]
    models: dict[str, ModelConfig]
    policy: PolicyConfig = PolicyConfig()
    redaction: RedactionConfig = RedactionConfig()
    network: NetworkConfig = NetworkConfig()
    trace: TraceConfig = TraceConfig()

    @model_validator(mode="after")
    def _cross_check(self) -> Self:
        problems = list(_problems(self))
        if problems:
            raise ConfigProblems(problems)
        return self

    def key(self, key_id: str) -> GatewayKey:
        return next(k for k in self.gateway_keys if k.id == key_id)


def _problems(cfg: Config) -> Iterator[tuple[Loc, str]]:
    for alias, model in cfg.models.items():
        if model.provider not in cfg.providers:
            yield ("models", alias, "provider"), f"unknown provider '{model.provider}'"
    seen_ids: set[str] = set()
    for i, key in enumerate(cfg.gateway_keys):
        if key.id in seen_ids:
            yield ("gateway_keys", i, "id"), f"duplicate key id '{key.id}'"
        seen_ids.add(key.id)
    teams = {k.team for k in cfg.gateway_keys if k.team}
    known = {"keys": seen_ids, "teams": teams, "models": set(cfg.models)}
    selectors: dict[tuple[frozenset[str] | None, ...], tuple[str, str]] = {}
    for i, rule in enumerate(cfg.policy.rules):
        for field, names in known.items():
            for j, value in enumerate(getattr(rule, field) or []):
                if value not in names:
                    yield ("policy", "rules", i, field, j), f"unknown {field[:-1]} '{value}'"
        label, effect = selectors.setdefault(rule.selector(), (rule.label(i), rule.effect))
        if effect != rule.effect:
            yield ("policy", "rules", i), (
                f"contradicts rule '{label}': same keys/teams/models with opposite effect")
    for j, name in enumerate(cfg.redaction.detectors or []):
        if name not in DETECTOR_NAMES:
            yield ("redaction", "detectors", j), (
                f"unknown detector '{name}' (known: {', '.join(sorted(DETECTOR_NAMES))})")
    for name, provider in cfg.providers.items():
        if provider.enabled and provider.base_url:
            problem = literal_host_problem(provider.base_url, cfg.network.allow_private)
            if problem:
                yield ("providers", name, "base_url"), problem


def fmt_loc(loc: Sequence[str | int]) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out or "<root>"


def _line_of(node: yaml.Node | None, loc: Loc) -> int | None:
    line = None
    for part in loc:
        if isinstance(node, yaml.MappingNode):
            pair = next(((k, v) for k, v in node.value if k.value == str(part)), None)
            if pair is None:
                break
            line, node = pair[0].start_mark.line + 1, pair[1]
        elif isinstance(node, yaml.SequenceNode) and isinstance(part, int) \
                and part < len(node.value):
            node = node.value[part]
            line = node.start_mark.line + 1
        else:
            break
    return line


def _format(path: str | Path, exc: ValidationError, tree: yaml.Node | None) -> str:
    lines = [f"invalid config {path}:"]
    for err in exc.errors():
        cause = (err.get("ctx") or {}).get("error")
        items = cause.problems if isinstance(cause, ConfigProblems) else [(err["loc"], err["msg"])]
        for loc, msg in items:
            line = _line_of(tree, tuple(loc))
            where = f"line {line}, " if line else ""
            lines.append(f"  {where}{fmt_loc(loc)}: {msg}")
    return "\n".join(lines)


def load_config(path: str | Path) -> Config:
    try:
        text = Path(path).read_text(encoding="utf-8")
        raw, tree = yaml.safe_load(text), yaml.compose(text)
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_format(path, exc, tree)) from exc
