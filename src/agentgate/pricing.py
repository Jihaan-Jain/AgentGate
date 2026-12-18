"""Per-model USD cost calculation from config."""

from agentgate.config import ModelConfig


def cost_usd(model: ModelConfig, prompt_tokens: int, completion_tokens: int) -> float:
    cost = (prompt_tokens * model.usd_per_1k_in + completion_tokens * model.usd_per_1k_out) / 1000
    return round(cost, 8)
