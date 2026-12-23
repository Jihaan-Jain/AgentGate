"""Process-wide gateway state, created in the app lifespan."""

from dataclasses import dataclass, field

from agentgate.backends import Budgets, Occurrences, Sequencer
from agentgate.config import Config
from agentgate.metrics import Metrics
from agentgate.providers.base import Provider
from agentgate.redaction.engine import Redactor
from agentgate.replay import Occurrences as MemoryOccurrences
from agentgate.trace.recorder import Recorder
from agentgate.trace.store import SqlTraceStore


@dataclass
class GatewayState:
    config: Config
    providers: dict[str, Provider]
    store: SqlTraceStore
    recorder: Recorder
    redactor: Redactor | None  # None when redaction is disabled in config
    budgets: Budgets
    sequencer: Sequencer
    occurrences: Occurrences = field(default_factory=MemoryOccurrences)
    response_scanner: Redactor | None = None  # None when response_scan.mode is off
    metrics: Metrics | None = None  # None when server.metrics is off
    draining: bool = False  # set at shutdown; /readyz then answers 503
