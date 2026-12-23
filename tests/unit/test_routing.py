"""Routing rules: every condition type, first-match order, validation errors."""

from pathlib import Path

import pytest

from agentgate.config import ConfigError, RoutingConfig, When, load_config
from agentgate.providers.base import ProviderError, ProviderTimeout, UpstreamHTTPError
from agentgate.routing import Features, fallback_reason, matches, route


def feats(tokens: int = 10, tools: bool = False, text: str = "hi",
          header: str | None = None) -> Features:
    return Features(tokens, tools, text, header)


@pytest.mark.parametrize(
    ("when", "f", "expected"),
    [
        ({"has_tools": True}, feats(tools=True), True),
        ({"has_tools": True}, feats(), False),
        ({"has_tools": False}, feats(), True),
        ({"prompt_tokens_gt": 100}, feats(tokens=101), True),
        ({"prompt_tokens_gt": 100}, feats(tokens=100), False),
        ({"prompt_tokens_lt": 20}, feats(tokens=19), True),
        ({"prompt_tokens_lt": 20}, feats(tokens=20), False),
        ({"keywords": ["prove", "refactor"]}, feats(text="Please REFACTOR this"), True),
        ({"keywords": ["prove"]}, feats(text="improvement"), False),  # whole words only
        ({"keywords": ["c++"]}, feats(text="write c++ code"), False),  # \b around symbols
        ({"route_header": "Strong"}, feats(header="strong"), True),
        ({"route_header": "strong"}, feats(header=None), False),
        ({"has_tools": True, "prompt_tokens_gt": 5}, feats(tools=True, tokens=3), False),
        ({"any": [{"has_tools": True}, {"keywords": ["prove"]}]}, feats(text="prove it"), True),
        ({"any": [{"has_tools": True}, {"keywords": ["prove"]}]}, feats(), False),
    ],
)
def test_conditions(when: dict, f: Features, expected: bool) -> None:
    assert matches(When.model_validate(when), f) is expected


CFG = RoutingConfig.model_validate({
    "default": "cheap",
    "rules": [
        {"name": "forced-cheap", "when": {"route_header": "cheap"}, "route": "cheap"},
        {"name": "tools", "when": {"has_tools": True}, "route": "strong"},
        {"when": {"keywords": ["prove"]}, "route": "strong"},
    ],
})


@pytest.mark.parametrize(
    ("f", "rule", "candidates"),
    [
        (feats(), "default", ("cheap",)),
        (feats(tools=True), "tools", ("strong", "cheap")),
        (feats(text="prove it"), "rules[2]", ("strong", "cheap")),
        # first match wins: the header rule is listed before the tools rule
        (feats(tools=True, header="cheap"), "forced-cheap", ("cheap",)),
    ],
)
def test_first_match_order(f: Features, rule: str, candidates: tuple[str, ...]) -> None:
    chosen = route(CFG, f)
    assert (chosen.rule, chosen.candidates) == (rule, candidates)


def test_features_of_payload() -> None:
    payload = {"messages": [
        {"role": "user", "content": "first"}, {"role": "assistant", "content": "x"},
        {"role": "user", "content": [{"type": "text", "text": "last"}, {"type": "image_url"}]},
    ], "functions": [{"name": "f"}]}
    f = Features.of(payload, "  Strong ")
    assert (f.has_tools, f.last_user_text, f.route_header) == (True, "last", "strong")
    assert Features.of({"messages": [{"role": "system", "content": 3}]}, None).last_user_text == ""


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (ProviderTimeout("t"), "timeout"),
        (UpstreamHTTPError(503, {}), "upstream_error"),
        (UpstreamHTTPError(429, {}), "upstream_error"),
        (UpstreamHTTPError(400, {}), None),
        (ProviderError("refused"), "connection_error"),
        (ValueError("x"), None),
    ],
)
def test_fallback_reason(exc: BaseException, reason: str | None) -> None:
    assert fallback_reason(exc) == reason


BASE = """\
providers:
  p: {type: mock}
models:
  cheap: {provider: p, model: a}
  strong: {provider: p, model: b}
routing:
"""


@pytest.mark.parametrize(
    ("routing", "expected"),
    [
        ("  default: nope\n", "line 7, routing.default: unknown model 'nope'"),
        ("  default: cheap\n  rules:\n    - {when: {has_tools: true}, route: gpt9}\n",
         "line 9, routing.rules[0].route: unknown model 'gpt9'"),
        ("  default: cheap\n  rules:\n    - {when: {}, route: strong}\n",
         "line 9, routing.rules[0].when: Value error, needs at least one condition"),
        ("  default: cheap\n  rules:\n    - {when: {keywords: ['  ']}, route: strong}\n",
         "keywords must not be blank"),
        ("  default: cheap\n  rules:\n    - {when: {mood: grumpy}, route: strong}\n",
         "line 9, routing.rules[0].when.mood: Extra inputs are not permitted"),
        ("  default: cheap\n  rules:\n    - {name: a, when: {has_tools: true}, route: strong}\n"
         "    - {name: a, when: {has_tools: false}, route: cheap}\n",
         "line 10, routing.rules[1].name: duplicate rule name 'a'"),
        ("  default: cheap\n  auto_model: cheap\n",
         "line 8, routing.auto_model: 'cheap' is also a model alias"),
        ("  default: cheap\n  fallback: {to: nope}\n",
         "line 8, routing.fallback.to: unknown model 'nope'"),
        ("  default: cheap\n  fallback: {to: strong, on_errors: [always]}\n",
         "routing.fallback.on_errors[0]"),
    ],
)
def test_invalid_routing_config(tmp_path: Path, routing: str, expected: str) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(BASE + routing)
    with pytest.raises(ConfigError) as err:
        load_config(path)
    assert expected in str(err.value)


def test_valid_routing_config(tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(BASE + "  default: cheap\n  rules:\n"
                    "    - {when: {any: [{has_tools: true}, {prompt_tokens_gt: 10}]},"
                    " route: strong}\n"
                    "  fallback: {to: strong}\n")
    routing = load_config(path).routing
    assert routing is not None and routing.auto_model == "agentgate/auto"
