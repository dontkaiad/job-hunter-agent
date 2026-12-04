"""PURE assembly of the apply verdict for one card: flags -> yes | maybe | no, its texts and the sort.

The verdict is computed WHEN A CARD IS READ, never stored: "already applied" and "declined before"
change with decisions about other cards, and a stored value would go stale. The flag rules themselves
are in scoring.py, the repeat matching in repeats.py.
"""

from __future__ import annotations

import re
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


_OPINION = {"ru": "Мнение модели", "en": "The model's opinion"}
_DIVERGE = {"ru": "Почему расходятся", "en": "Why they differ"}
_HIGHLIGHT = {"ru": "✅ Что подчеркнуть", "en": "✅ What to stress"}
_VERDICT_LINE = re.compile(r"\d{1,3}\s*/\s*100\s*[.!]?\s*$")


def _opinion_body(text: Optional[str]) -> str:
    """The model's text without its own verdict line («… — 72/100»): the verdict is the code's, the score is
    shown in the opinion's heading. A text without such a line is returned as it is. PURE."""
    lines = (text or "").strip().split("\n")
    if lines and _VERDICT_LINE.search(lines[0]):
        lines = lines[1:]
    return "\n".join(lines).strip()


def compose_reasoning(v: Verdict, llm_reasoning: Optional[str], highlight: Optional[str],
                      requirement_block: Optional[str] = None, card_limit: Optional[int] = None, *,
                      score: Optional[float] = None, threshold: Optional[float] = None) -> str:
    """«Обоснование» as shown, in this order: the code's verdict line (with its main reason), the other flags,
    the model's opinion under its own heading with the score (and, when the code's verdict and the score
    point different ways, why), for a «yes» the thing to emphasise, and the requirement block last, folded.
    The flag that is the reason in the first line is not repeated below. PURE; the stored text is not changed.
    ``card_limit``: a Telegram card; only the opinion is cut when everything does not fit."""
    lang = "en" if (requirement_block or "").startswith(requirements._EN_TITLES) else (
        requirements.posting_lang(llm_reasoning) if llm_reasoning else "ru")
    lines = [v.headline]
    reason_flag = next((f for f in v.flags if f.text == v.reason), None)
    lines += [("ℹ️ " if f.kind == scoring.FLAG_BADGE else "⚠️ ") + f.text for f in v.flags if f is not reason_flag]

    opinion = _opinion_body(llm_reasoning)
    tail: List[str] = []
    if highlight and v.verdict == scoring.VERDICT_YES:
        tail.append(f"{_HIGHLIGHT[lang]}: {highlight}")
    if requirement_block:
        tail.append(requirement_block)
    if opinion:                      # no text of the model: no heading either, nothing to introduce
        heading = _OPINION[lang] + (f" — {scoring.clamp_score(score):g}/100" if score is not None else "")
        lines.append("")
        lines.append(heading)
        if score is not None and threshold is not None and v.verdict != (
                scoring.VERDICT_NO if scoring.clamp_score(score) < threshold else scoring.VERDICT_YES):
            lines.append(f"{_DIVERGE[lang]}: {v.reason}")
        if card_limit is not None:
            used = len("\n".join(lines + tail)) + 2
            opinion = requirements.clip(opinion, max(requirements.MIN_OPINION_CHARS, card_limit - used))
        lines.append(opinion)
    if tail:
        lines.append("")
        lines += tail
    return "\n".join(lines)


def sort_surfaced(rows: Sequence, *, state: Callable, verdict_of: Callable, score: Callable) -> list:
    """Reorder ONLY the cards awaiting a decision: yes, maybe, no, by score inside a group. Every
    other row keeps its position. PURE."""
    def key(row):
        value = score(row)
        return (scoring.VERDICT_RANK.get(verdict_of(row), 0), value is None, -(value or 0))

    ordered = iter(sorted((r for r in rows if state(r) == SURFACED), key=key))
    return [next(ordered) if state(r) == SURFACED else r for r in rows]
