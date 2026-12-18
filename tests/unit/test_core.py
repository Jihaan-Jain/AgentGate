"""Config, auth, tokens, pricing and logging."""

import json
import logging
from pathlib import Path

import pytest

from agentgate.auth import authenticate, hash_key
from agentgate.config import Config, ConfigError, GatewayKey, ModelConfig, load_config
from agentgate.logs import JsonFormatter, configure_logging, log_event
from agentgate.pricing import cost_usd
from agentgate.providers import build_providers
from agentgate.providers.mock import MockProvider
from agentgate.tokens import count_tokens

REPO = Path(__file__).resolve().parents[2]


def test_shipped_config_is_valid() -> None:
    config = load_config(REPO / "config" / "agentgate.yaml")
    assert not config.providers["openai"].enabled  # no egress by default
    assert authenticate("Bearer ag-demo-key-change-me", config.gateway_keys) == "demo-agent"


@pytest.mark.parametrize(
    "yaml_text",
    [
        "providers: {}\nmodels: {m: {provider: nope, model: x}}",
        "providers: {p: {type: openai_compat}}\nmodels: {}",
        "providers: {p: {type: openai_compat, base_url: 'file:///etc'}}\nmodels: {}",
        "providers: {}\nmodels: {}\nsurprise: 1",
        "providers: [unclosed",
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, yaml_text: str) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(yaml_text)
    with pytest.raises(ConfigError):
        load_config(path)


def test_missing_config_file() -> None:
    with pytest.raises(ConfigError):
        load_config("does/not/exist.yaml")


def test_build_providers_requires_api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config.model_validate({
        "providers": {"o": {"type": "openai_compat", "base_url": "https://x/v1",
                            "api_key_env": "AG_TEST_KEY"}},
        "models": {},
    })
    monkeypatch.delenv("AG_TEST_KEY", raising=False)
    with pytest.raises(ConfigError, match="AG_TEST_KEY"):
        build_providers(config)
    monkeypatch.setenv("AG_TEST_KEY", "sk-x")
    assert set(build_providers(config)) == {"o"}


def test_build_providers_skips_disabled() -> None:
    config = Config.model_validate({
        "providers": {"m": {"type": "mock"}, "d": {"type": "mock", "enabled": False}},
        "models": {},
    })
    providers = build_providers(config)
    assert list(providers) == ["m"] and isinstance(providers["m"], MockProvider)


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer wrong", "Bearer "])
def test_auth_rejects(header: str | None) -> None:
    keys = [GatewayKey(id="a", key_sha256=hash_key("right"))]
    assert authenticate(header, keys) is None


def test_auth_accepts() -> None:
    keys = [GatewayKey(id="a", key_sha256=hash_key("x")),
            GatewayKey(id="b", key_sha256=hash_key("right"))]
    assert authenticate("Bearer right", keys) == "b"


def test_count_tokens_prefers_provider_usage() -> None:
    response = {"usage": {"prompt_tokens": 7, "completion_tokens": 3}}
    assert count_tokens([], response) == (7, 3, "provider")


def test_count_tokens_estimates_chars_over_four() -> None:
    messages = [
        {"role": "user", "content": "12345678"},
        {"role": "user", "content": [{"type": "text", "text": "abcd"}, {"type": "image_url"}]},
        "junk",
    ]
    response = {"usage": {"prompt_tokens": None}, "choices": [
        {"message": {"content": "abcde", "tool_calls": [
            {"function": {"name": "fn", "arguments": "{}"}}]}},
        "junk",
    ]}
    assert count_tokens(messages, response) == (3, 3, "estimated")
    assert count_tokens(messages, None) == (3, 0, "estimated")


def test_cost() -> None:
    model = ModelConfig(provider="p", model="m", usd_per_1k_in=1.0, usd_per_1k_out=2.0)
    assert cost_usd(model, 1000, 500) == 2.0


def test_log_event_drops_unsafe_fields(caplog: pytest.LogCaptureFixture) -> None:
    configure_logging()
    configure_logging()  # idempotent
    with caplog.at_level(logging.INFO, logger="agentgate"):
        try:
            raise RuntimeError("prompt text inside exception")
        except RuntimeError:
            logging.getLogger("agentgate").exception("x")
        log_event("step.finished", step_id="s1", prompt="SECRET", api_key="sk-live")
    lines = [JsonFormatter().format(r) for r in caplog.records]
    assert json.loads(lines[0])["exc_type"] == "RuntimeError"
    assert "prompt text" not in lines[0]
    data = json.loads(lines[1])
    assert data["event"] == "step.finished" and data["step_id"] == "s1"
    assert "SECRET" not in lines[1] and "sk-live" not in lines[1]
