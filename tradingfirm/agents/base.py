from __future__ import annotations

from typing import Any

from ..bus import MessageBus


class Agent:
    """A desk in the firm. Talks to the rest of the firm only through the bus."""
    name = "agent"
    role = ""

    def __init__(self, bus: MessageBus):
        self.bus = bus

    def publish(self, topic: str, payload: Any) -> None:
        self.bus.publish(topic, payload, self.name)
