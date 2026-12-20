"""Synchronous message bus. Agents never call each other directly; they publish
and subscribe to topics, and every decision-level message is journaled."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Callable

# High-volume topics that are counted but not written to the journal.
QUIET_TOPICS = {"snapshot", "signal"}


class MessageBus:
    def __init__(self, journal_path: str | Path | None = None):
        self._subs: dict[str, list[Callable[[Any], None]]] = defaultdict(list)
        self.counts: Counter[str] = Counter()
        self._journal = open(journal_path, "w") if journal_path else None

    def subscribe(self, topic: str, handler: Callable[[Any], None]) -> None:
        self._subs[topic].append(handler)

    def publish(self, topic: str, payload: Any, sender: str) -> None:
        self.counts[topic] += 1
        if self._journal and topic not in QUIET_TOPICS:
            body = asdict(payload) if is_dataclass(payload) else payload
            self._journal.write(json.dumps(
                {"topic": topic, "from": sender, "payload": body}, default=str) + "\n")
        for handler in self._subs[topic]:
            handler(payload)

    def close(self) -> None:
        if self._journal:
            self._journal.close()
            self._journal = None
