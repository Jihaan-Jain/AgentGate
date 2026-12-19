"""Policy evaluation and config validation with readable, line-numbered errors."""

from pathlib import Path

import pytest

from agentgate.config import ConfigError, PolicyConfig, fmt_loc, load_config
from agentgate.policy import evaluate

KEY = "0" * 64


def policy(*rules: dict, default: str = "allow") -> PolicyConfig:
    return PolicyConfig.model_validate({"default": default, "rules": list(rules)})


@pytest.mark.parametrize(
    ("rules", "default", "key", "team", "model", "allowed", "reason"),
    [
        ([], "allow", "k1", None, "m", True, "allowed by default policy"),
        ([], "deny", "k1", None, "m", False, "denied by default policy"),
        ([{"effect": "deny", "keys": ["k1"]}], "allow", "k1", None, "m", False, "rules[0]"),
        ([{"effect": "deny", "keys": ["k1"]}], "allow", "k2", None, "m", True, "default"),
        ([{"effect": "deny", "teams": ["ops"]}], "allow", "k1", "ops", "m", False, "rules[0]"),
        ([{"effect": "deny", "teams": ["ops"]}], "allow", "k1", None, "m", True, "default"),
        ([{"effect": "deny", "models": ["big"]}], "allow", "k1", None, "big", False, "rules[0]"),
        ([{"name": "ops-big", "effect": "deny", "teams": ["ops"], "models": ["big"]}],
         "allow", "k1", "ops", "small", True, "default"),
        ([{"name": "ops-big", "effect": "deny", "teams": ["ops"], "models": ["big"]}],
         "allow", "k1", "ops", "big", False, "'ops-big'"),
        ([{"name": "ci", "effect": "allow", "keys": ["k1"]}], "deny", "k1", None, "m", True,
         "'ci'"),
        # overlapping allow + deny: deny wins regardless of order
        ([{"effect": "allow", "keys": ["k1"]}, {"name": "no-big", "effect": "deny",
                                                "models": ["big"]}],
         "allow", "k1", None, "big", False, "'no-big'"),
        ([{"name": "no-big", "effect": "deny", "models": ["big"]},
          {"effect": "allow", "keys": ["k1"]}],
         "allow", "k1", None, "big", False, "'no-big'"),
    ],
)
def test_evaluate(rules, default, key, team, model, allowed, reason) -> None:
    decision = evaluate(policy(*rules, default=default), key, team, model)
    assert decision.allowed is allowed
    assert reason in decision.reason


BASE = f"""\
gateway_keys:
  - {{id: k1, key_sha256: "{KEY}", team: ops}}
providers:
  p: {{type: mock}}
models:
  m: {{provider: p, model: x}}
"""


def load(tmp_path: Path, extra: str) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(BASE + extra)
    load_config(path)


def test_valid_policy_loads(tmp_path: Path) -> None:
    load(tmp_path, "policy:\n  default: deny\n  rules:\n    - {effect: allow, teams: [ops]}\n")


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ("policy:\n  rules:\n    - {effect: maybe}\n",
         "line 9, policy.rules[0].effect"),
        ("policy:\n  rules:\n    - {effect: deny, keys: [ghost]}\n",
         "line 9, policy.rules[0].keys[0]: unknown key 'ghost'"),
        ("policy:\n  rules:\n    - {effect: deny, teams: [ghosts]}\n",
         "line 9, policy.rules[0].teams[0]: unknown team 'ghosts'"),
        ("policy:\n  rules:\n    - {effect: deny, models: [gpt-9]}\n",
         "line 9, policy.rules[0].models[0]: unknown model 'gpt-9'"),
        ("policy:\n  rules:\n    - {name: a, effect: deny, teams: [ops], models: [m]}\n"
         "    - {name: b, effect: allow, models: [m], teams: [ops]}\n",
         "line 10, policy.rules[1]: contradicts rule 'a'"),
        ("policy:\n  rules:\n    - {effect: deny, colour: red}\n",
         "policy.rules[0].colour: Extra inputs are not permitted"),
        ("redaction:\n  detectors: [email, ssn]\n",
         "line 8, redaction.detectors[1]: unknown detector 'ssn'"),
        ("network:\n  allow_private: [not-an-ip]\n",
         "network.allow_private"),
    ],
)
def test_invalid_config_names_line_and_field(tmp_path: Path, extra: str, expected: str) -> None:
    with pytest.raises(ConfigError) as err:
        load(tmp_path, extra)
    assert expected in str(err.value)


def test_duplicate_key_ids(tmp_path: Path) -> None:
    path = tmp_path / "d.yaml"
    path.write_text(BASE.replace(
        "gateway_keys:\n", f'gateway_keys:\n  - {{id: k1, key_sha256: "{KEY}"}}\n'))
    with pytest.raises(ConfigError, match=r"line 3, gateway_keys\[1\].id: duplicate key id"):
        load_config(path)


def test_invalid_yaml_syntax_names_line(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="line 7"):
        load(tmp_path, "policy: [unclosed\n")


def test_fmt_loc() -> None:
    assert fmt_loc(("policy", "rules", 2, "keys", 0)) == "policy.rules[2].keys[0]"
    assert fmt_loc(()) == "<root>"
