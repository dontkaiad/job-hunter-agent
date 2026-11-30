"""PURE assembly of the apply verdict for one card: flags -> yes | maybe | no, its texts and the sort.

The verdict is computed WHEN A CARD IS READ, never stored: "already applied" and "declined before"
change with decisions about other cards, and a stored value would go stale. The flag rules themselves
are in scoring.py, the repeat matching in repeats.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Container, Iterable, List, Optional, Sequence

from . import geo, repeats, requirements, scoring
from .schema_extract import ExtractResult
from .states import BACKLOG, SURFACED

# States where the apply decision is still open: only these get a verdict.
PENDING_STATES = (SURFACED, BACKLOG)
LABELS = {scoring.VERDICT_YES: "да", scoring.VERDICT_MAYBE: "под вопросом", scoring.VERDICT_NO: "нет"}


@dataclass(frozen=True)
class Verdict:
    verdict: str                    # yes | maybe | no
    reason: str                     # the main reason
    flags: List[scoring.Flag]       # blocking, soft, cap, badges

    @property
    def headline(self) -> str:
        return f"Откликаться: {LABELS[self.verdict]} — {self.reason}"

    @property
    def badges(self) -> List[str]:
        """What a list row shows next to the title: the badges and the repeat marks."""
        return [f.text for f in self.flags
                if f.kind == scoring.FLAG_BADGE or f.code in ("already_applied", "previously_declined")]


def evaluate(item_id: int, extracted: ExtractResult, extract_mode: Optional[str], score: Optional[float],
             profile, history: Iterable[repeats.PastDecision], now: datetime, threshold: float, *,
             stored: Container[str], geo_verdict: Optional[str]) -> Verdict:
    """``stored``: the keys of the stored extraction as they are (``extracted`` has every field, so it cannot
    tell a missing one); ``geo_verdict``: the geo guard's, as recorded on the card."""
    ex = extracted
    floor_rub = getattr(profile, "salary_floor_rub", None)
    floor_eur = getattr(profile, "salary_floor_eur", None)
    pay = (ex.salary_min, ex.salary_max, ex.currency, floor_rub, floor_eur, extract_mode)
    applied, declined = repeats.find_repeats(item_id, ex.company, ex.title, history, now)
    abroad = geo.is_abroad(ex.job_country, getattr(profile, "eligibility", None))
    found = [
        # order = priority of the main reason: blocking, soft, cap, badges
        scoring.salary_below_floor_flag(*pay),
        scoring.already_applied_flag(applied.at if applied else None),
        scoring.geo_excluded_flag(ex.ru_excluded, ex.ru_excluded_requirement, ex.work_format, ex.relocation),
        scoring.years_gap_flag(ex.years_required_min, getattr(profile, "ai_years", None)),
        scoring.visa_unclear_flag(ex.work_format, abroad, ex.visa_sponsorship_explicit),
        scoring.previously_declined_flag(declined.at if declined else None, declined.reason if declined else None),
        scoring.salary_from_below_floor_flag(*pay),
        scoring.geo_unchecked_flag(stored, geo_verdict),
        scoring.part_time_badge(ex.employment),
        scoring.travel_badge(ex.travel_pct),
    ]
    flags = [f for f in found if f is not None]
    result, reason = scoring.compute_verdict(flags, score, threshold)
    return Verdict(result, reason, flags)


def compose_reasoning(v: Verdict, llm_reasoning: Optional[str], highlight: Optional[str],
                      requirement_block: Optional[str] = None, card_limit: Optional[int] = None) -> str:
    """«Обоснование» as shown: the code's verdict line, the code's requirement block when there is one,
    the model's text as stored (under its own «opinion» heading below the block), for a «yes» the
    thing to emphasise, then the flag texts. PURE; the stored text is not changed."""
    lines = [v.headline]
    body = requirements.with_opinion(requirement_block, llm_reasoning, card_limit)
    if body:
        lines.append(body)
    if highlight and v.verdict == scoring.VERDICT_YES:
        lines.append(f"✅ Что подчеркнуть: {highlight}")
    lines += [("ℹ️ " if f.kind == scoring.FLAG_BADGE else "⚠️ ") + f.text for f in v.flags]
    return "\n".join(lines)


def sort_surfaced(rows: Sequence, *, state: Callable, verdict_of: Callable, score: Callable) -> list:
    """Reorder ONLY the cards awaiting a decision: yes, maybe, no, by score inside a group. Every
    other row keeps its position. PURE."""
    def key(row):
        value = score(row)
        return (scoring.VERDICT_RANK.get(verdict_of(row), 0), value is None, -(value or 0))

    ordered = iter(sorted((r for r in rows if state(r) == SURFACED), key=key))
    return [next(ordered) if state(r) == SURFACED else r for r in rows]
