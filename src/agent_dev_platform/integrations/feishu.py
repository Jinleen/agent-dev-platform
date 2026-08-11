from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from agent_dev_platform.models import FeishuCard


class FeishuClient(Protocol):
    def send_card(self, card: FeishuCard) -> None:
        """Send a Feishu card."""


@dataclass
class MemoryFeishuClient:
    sent_cards: list[FeishuCard] = field(default_factory=list)

    def send_card(self, card: FeishuCard) -> None:
        card.validate()
        self.sent_cards.append(card)
