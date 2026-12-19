"""Applies detectors to every string in a request and masks matches.

Placeholders are numbered per entity type in order of first appearance, and the same value
gets the same placeholder within a request. Resending a growing chat history therefore
keeps earlier placeholders stable. Events hold positions, never values.
"""

from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel

from agentgate.redaction.detectors import DETECTORS, Detector

_SKIP_TOP_LEVEL = frozenset({"model"})


class RedactionEvent(BaseModel):
    path: str  # JSON path of the string, e.g. messages[0].content
    entity_type: str
    count: int
    spans: list[tuple[int, int]]  # [start, end) offsets in the original string


class _Placeholders:
    def __init__(self) -> None:
        self._by_value: dict[tuple[str, str], str] = {}
        self._counts: dict[str, int] = {}

    def get(self, entity: str, value: str) -> str:
        key = (entity, value)
        if key not in self._by_value:
            self._counts[entity] = self._counts.get(entity, 0) + 1
            self._by_value[key] = f"[{entity}_{self._counts[entity]}]"
        return self._by_value[key]


class Redactor:
    def __init__(self, detectors: Iterable[Detector] = DETECTORS) -> None:
        self._detectors = tuple(detectors)

    @classmethod
    def from_names(cls, names: Iterable[str] | None) -> "Redactor":
        if names is None:
            return cls()
        wanted = set(names)
        return cls(d for d in DETECTORS if d.name in wanted)

    def redact_payload(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], list[RedactionEvent]]:
        placeholders, events = _Placeholders(), list[RedactionEvent]()
        out = {
            k: v if k in _SKIP_TOP_LEVEL else self._walk(v, k, placeholders, events)
            for k, v in payload.items()
        }
        return out, events

    def _walk(self, value: Any, path: str, ph: _Placeholders, events: list[RedactionEvent]) -> Any:
        if isinstance(value, str):
            return self._redact_text(value, path, ph, events)
        if isinstance(value, dict):
            return {k: self._walk(v, f"{path}.{k}", ph, events) for k, v in value.items()}
        if isinstance(value, list):
            return [self._walk(v, f"{path}[{i}]", ph, events) for i, v in enumerate(value)]
        return value

    def _redact_text(
        self, text: str, path: str, ph: _Placeholders, events: list[RedactionEvent]
    ) -> str:
        chosen: list[tuple[int, int, Detector]] = []
        for det in self._detectors:  # priority order: earlier detectors claim spans first
            for match in det.pattern.finditer(text):
                start, end = match.span(det.group)
                if not det.validate(match.group(det.group)):
                    continue
                if all(end <= s or start >= e for s, e, _ in chosen):
                    chosen.append((start, end, det))
        if not chosen:
            return text
        chosen.sort(key=lambda c: c[0])
        parts, cursor = [], 0
        spans: dict[str, list[tuple[int, int]]] = {}
        for start, end, det in chosen:
            parts += [text[cursor:start], ph.get(det.entity, text[start:end])]
            cursor = end
            spans.setdefault(det.entity, []).append((start, end))
        parts.append(text[cursor:])
        events += [RedactionEvent(path=path, entity_type=entity, count=len(s), spans=s)
                   for entity, s in spans.items()]
        return "".join(parts)
