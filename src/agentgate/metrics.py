"""Prometheus metrics. Labels are bounded (key id, model alias, status); never content.

Each app gets its own registry, so tests and multiple apps in one process don't collide.
"""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from agentgate.trace.models import Step

_LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120)


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        labels = ("key_id", "model", "status")
        self.requests = Counter("agentgate_requests", "Chat completion steps by outcome",
                                labels, registry=self.registry)
        self.latency = Histogram("agentgate_request_latency_seconds",
                                 "Gateway latency per step, including the provider",
                                 ("model",), buckets=_LATENCY_BUCKETS, registry=self.registry)
        self.tokens = Counter("agentgate_tokens", "Prompt + completion tokens billed",
                              ("key_id", "model"), registry=self.registry)
        self.cost = Counter("agentgate_cost_usd", "Estimated spend in USD",
                            ("key_id", "model"), registry=self.registry)
        self.redactions = Counter("agentgate_redactions", "Redacted values by direction",
                                  ("direction", "entity_type"), registry=self.registry)
        self.injections = Counter("agentgate_injection_flags", "Prompt-injection rule hits",
                                  ("rule",), registry=self.registry)
        self.trace_queue = Gauge("agentgate_trace_queue_depth", "Steps waiting to be written",
                                 registry=self.registry)
        self.trace_dropped = Gauge("agentgate_trace_dropped", "Steps dropped: queue full",
                                   registry=self.registry)
        self.trace_failed = Gauge("agentgate_trace_write_failed", "Steps the DB rejected",
                                  registry=self.registry)

    def observe(self, step: Step) -> None:
        model = step.model_alias or step.model_requested
        self.requests.labels(step.gateway_key_id, model, step.status).inc()
        if step.latency_ms is not None:
            self.latency.labels(model).observe(step.latency_ms / 1000)
        tokens = step.prompt_tokens + step.completion_tokens
        if tokens:
            self.tokens.labels(step.gateway_key_id, model).inc(tokens)
        if step.cost_usd:
            self.cost.labels(step.gateway_key_id, model).inc(step.cost_usd)
        for direction, events in (("request", step.redactions),
                                  ("response", step.response_redactions)):
            for event in events:
                self.redactions.labels(direction, event.entity_type).inc(event.count)
        for finding in step.injection_findings:
            self.injections.labels(finding.rule).inc()

    def render(self, queue_depth: int, dropped: int, failed: int) -> bytes:
        self.trace_queue.set(queue_depth)
        self.trace_dropped.set(dropped)
        self.trace_failed.set(failed)
        return generate_latest(self.registry)
