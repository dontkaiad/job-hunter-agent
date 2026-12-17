"""Per-harvest spend limit: a card count and a dollar amount for ONE harvest.

After any idle spell (an empty balance, a paused harvest) the standing queue must not be cleared and paid
for in a single run. The harvest hands the model its cards freshest first and stops starting new ones once
the run has sent ``max_cards`` cards or spent ``max_usd``; the rest stays in its state and is picked up by
the next harvest (the same "leave it for later" as a credits/auth halt, no attempt spent).

Money is counted from the ``usage`` block the API returns for every response (the record that
``llm.usage_record`` builds), priced from the table below. An unpriced model is counted at the dearest row,
never as $0: a limit that undercounts is worse than none. PURE except the counters.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

# USD per million tokens. Same rows as evals/common.PRICES (a test keeps the two equal); only models the
# harvest can call are needed here.
PRICES: Dict[str, Dict[str, float]] = {
    "claude-haiku-4-5": {"input": 1.00, "cache_write": 1.25, "cache_read": 0.10, "output": 5.00},
    "claude-sonnet-4-6": {"input": 3.00, "cache_write": 3.75, "cache_read": 0.30, "output": 15.00},
    "claude-sonnet-5-5": {"input": 2.00, "cache_write": 2.50, "cache_read": 0.20, "output": 10.00},
}
_DEAREST = max(PRICES.values(), key=lambda p: p["output"])


def _row(model: Optional[str]) -> Dict[str, float]:
    if model in PRICES:
        return PRICES[model]
    for name, row in PRICES.items():
        if (model or "").startswith(name):     # a dated variant of a known id
            return row
    return _DEAREST


def call_usd(rec: Mapping[str, Any]) -> float:
    """USD for one ``llm.usage_record`` dict. PURE."""
    p = _row(rec.get("model"))
    return (
        int(rec.get("input_tokens") or 0) * p["input"]
        + int(rec.get("cache_write_tokens") or 0) * p["cache_write"]
        + int(rec.get("cache_read_tokens") or 0) * p["cache_read"]
        + int(rec.get("output_tokens") or 0) * p["output"]
    ) / 1_000_000


@dataclass
class HarvestLimit:
    """Counters and the stop rule for one harvest. One worker thread drives a harvest: no lock needed."""

    max_cards: int
    max_usd: float
    spent_usd: float = 0.0
    cards: int = 0          # cards that made at least one model call in this run
    left: int = 0           # cards not started because the limit was reached
    _spent_at_card_start: float = 0.0

    def on_usage(self, rec: Mapping[str, Any]) -> None:
        """Called for every API response (the client's usage sink)."""
        self.spent_usd += call_usd(rec)

    def reached(self) -> Optional[str]:
        """``"cards"`` / ``"usd"`` once no new card may start, else None.

        Checked BEFORE each card, so a run can pass the dollar limit by the cost of the one card in flight
        (a few cents); the card limit is exact."""
        if self.cards >= self.max_cards:
            return "cards"
        if self.spent_usd >= self.max_usd:
            return "usd"
        return None

    def begin_card(self) -> None:
        self._spent_at_card_start = self.spent_usd

    def end_card(self) -> None:
        if self.spent_usd > self._spent_at_card_start:
            self.cards += 1

    def summary_line(self) -> str:
        """The harvest summary line: «лимит: N карточек / $X, осталось M»."""
        return f"лимит: {self.cards} карточек / ${self.spent_usd:.2f}, осталось {self.left}"
