"""PURE: is this card a vacancy the candidate already decided on? (soft dedup for the apply verdict)

URL / source-link dedup misses a repost: the same role of the same company with a new link. Here two
cards match when the normalised company is the same and the normalised titles are similar enough,
within a time window. Nothing is dropped or merged: a match only adds a flag (verdict.py). The
journal rows come from store.list_decision_rows.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Iterable, Mapping, Optional, Tuple

from . import skip_reasons

WINDOW_DAYS = 120
TITLE_RATIO = 0.85

APPLIED = "applied"
DECLINED_BY_ME = "declined"

_LEGAL_FORMS = frozenset({"ооо", "ао", "пао", "зао", "ип", "llc", "ltd", "inc", "gmbh", "plc", "corp", "co"})
_NOT_WORD_RE = re.compile(r"[^\w+#]+")
_PLACEHOLDER_REASON = "human:"      # what advance() writes when no reason was typed


@dataclass(frozen=True)
class PastDecision:
    item_id: int
    company: Optional[str]
    title: Optional[str]
    kind: str                       # APPLIED | DECLINED_BY_ME
    at: datetime
    reason: Optional[str] = None


def _words(text: Optional[str]) -> list:
    return _NOT_WORD_RE.sub(" ", (text or "").casefold().replace("ё", "е")).split()


def normalize_company(company: Optional[str]) -> str:
    return " ".join(w for w in _words(company) if w not in _LEGAL_FORMS)


def normalize_title(title: Optional[str]) -> str:
    return " ".join(_words(title))


def find_repeats(item_id: int, company: Optional[str], title: Optional[str],
                 history: Iterable[PastDecision], now: datetime) -> Tuple[Optional[PastDecision], Optional[PastDecision]]:
    """(latest application, latest own decline) of ANOTHER card for the same vacancy. A card without
    a company or a title matches nothing."""
    firm, role = normalize_company(company), normalize_title(title)
    if not firm or not role:
        return None, None
    since = now - timedelta(days=WINDOW_DAYS)
    found = {APPLIED: None, DECLINED_BY_ME: None}
    for past in history:
        if past.item_id == item_id or past.at < since or normalize_company(past.company) != firm:
            continue
        if SequenceMatcher(None, role, normalize_title(past.title)).ratio() < TITLE_RATIO:
            continue
        if found[past.kind] is None or past.at > found[past.kind].at:
            found[past.kind] = past
    return found[APPLIED], found[DECLINED_BY_ME]


def _reason(text: Optional[str], chips: Optional[str]) -> Optional[str]:
    typed = (text or "").strip()
    if typed and not typed.startswith(_PLACEHOLDER_REASON):
        return typed
    # the chip labels without their leading emoji
    labels = [skip_reasons.CHIPS[c].split(" ", 1)[1] for c in skip_reasons.decode(chips or "")]
    return ", ".join(labels) or None


def from_row(row: Mapping[str, Any]) -> PastDecision:
    """One journal row (store.list_decision_rows) -> PastDecision. A move to `sent` is an application;
    every other row of that query is the candidate's own «no»."""
    try:
        data = json.loads(row["extracted_json"] or "{}")
        company, title = data.get("company"), data.get("title")
    except (ValueError, TypeError, AttributeError):
        company = title = None
    applied = row["to_state"] == "sent"
    return PastDecision(
        item_id=row["item_id"], company=company, title=title,
        kind=APPLIED if applied else DECLINED_BY_ME,
        at=datetime.fromisoformat(row["created_at"]),
        reason=None if applied else _reason(row["reason"], row["chips"]),
    )
