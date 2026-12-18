"""Process-wide gateway state, created in the app lifespan."""

from dataclasses import dataclass

from agentgate.config import Config
from agentgate.providers.base import Provider
from agentgate.trace.recorder import Recorder
from agentgate.trace.store import TraceStore


@dataclass
class GatewayState:
    config: Config
    providers: dict[str, Provider]
    store: TraceStore
    recorder: Recorder
