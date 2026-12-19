"""Process-wide gateway state, created in the app lifespan."""

from dataclasses import dataclass

from agentgate.budgets import BudgetLedger
from agentgate.config import Config
from agentgate.providers.base import Provider
from agentgate.redaction.engine import Redactor
from agentgate.trace.recorder import Recorder
from agentgate.trace.sequencer import RunSequencer
from agentgate.trace.store import TraceStore


@dataclass
class GatewayState:
    config: Config
    providers: dict[str, Provider]
    store: TraceStore
    recorder: Recorder
    redactor: Redactor | None  # None when redaction is disabled in config
    budgets: BudgetLedger
    sequencer: RunSequencer
