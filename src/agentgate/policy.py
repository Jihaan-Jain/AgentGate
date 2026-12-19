"""Policy evaluation: allow/deny rules by key, team and model.

A rule matches when every selector it sets matches (an unset selector matches anything).
Deny overrides allow; if nothing matches, `policy.default` applies.
"""

from dataclasses import dataclass

from agentgate.config import PolicyConfig, PolicyRule


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str


def _matches(rule: PolicyRule, key_id: str, team: str | None, model: str) -> bool:
    return (
        (rule.keys is None or key_id in rule.keys)
        and (rule.teams is None or (team is not None and team in rule.teams))
        and (rule.models is None or model in rule.models)
    )


def evaluate(policy: PolicyConfig, key_id: str, team: str | None, model: str) -> Decision:
    allowed_by = None
    for i, rule in enumerate(policy.rules):
        if not _matches(rule, key_id, team, model):
            continue
        if rule.effect == "deny":
            return Decision(False, f"denied by policy rule '{rule.label(i)}'")
        allowed_by = allowed_by or rule.label(i)
    if allowed_by:
        return Decision(True, f"allowed by policy rule '{allowed_by}'")
    if policy.default == "deny":
        return Decision(False, "denied by default policy")
    return Decision(True, "allowed by default policy")
