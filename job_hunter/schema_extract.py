"""PURE: the Extract output contract (DESIGN.md §4).

ExtractResult dataclass + validate / parse / serialize. No I/O.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Dict, List, Optional

# contact_type enum (SCORING.md): dm | form | link, unknown -> None.
CONTACT_TYPES = frozenset({"dm", "form", "link"})
EMPLOYMENT_TYPES = frozenset({"full", "part", "contract"})
WORK_FORMATS = frozenset({"office", "hybrid", "remote"})


@dataclass
class ExtractResult:
    """Structured fields parsed from a raw job post.

    Stored as JSON in ``work_items.extracted_json``. Unknown values are None.
    ``stack``, ``reasons`` and ``benefits`` are always present (possibly empty
    lists).

    ``benefits`` is a DISPLAY-ONLY list of canonical perks/conditions parsed
    from the post (the «Что мы предлагаем» block / hashtags / body). It lives
    in the extracted_json blob (NOT a DB column) and has ZERO scoring impact:
    it is never part of the score payload (see llm.build_score_prompt) and is
    not referenced by scoring.py.
    """

    title: str
    source_channel: str
    company: Optional[str] = None
    stack: List[str] = field(default_factory=list)
    seniority: Optional[str] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    currency: Optional[str] = None
    remote: Optional[bool] = None
    relocation: Optional[bool] = None
    # True ONLY when the post explicitly requires a remote candidate to
    # ALREADY reside in / hold the legal right to work in a specific country
    # or region (e.g. "must be EU-based", "US work authorization required")
    # and does NOT also offer relocation/visa support to get there. A soft
    # timezone-overlap preference is NOT this -> see llm.EXTRACT_SYSTEM.
    # Purely factual (no candidate-specific judgment); scoring.py's
    # remote_restriction_reject applies the candidate's own location to it.
    remote_location_restricted: Optional[bool] = None
    location: Optional[str] = None
    contact_type: Optional[str] = None
    contact: Optional[str] = None
    source_link: Optional[str] = None
    relevance_score: Optional[float] = None
    reasons: List[str] = field(default_factory=list)
    # Display-only perks/conditions (canonical labels in the post's language).
    # Default [] so old extracted_json rows without this key still load.
    benefits: List[str] = field(default_factory=list)
    # Requirements and terms the post states, read by the apply verdict (verdict.py) and, for
    # grade_by_requirements, by the score prompt. None = the post does not say (or an older row).
    # NOT part of the score payload.
    years_required_min: Optional[int] = None
    employment: Optional[str] = None                    # full | part | contract
    travel_pct: Optional[int] = None
    visa_sponsorship_explicit: Optional[bool] = None    # visa / work permit named explicitly
    manages_people: Optional[bool] = None               # hiring / reviews; mentoring alone is False
    ru_excluded: Optional[bool] = None                  # candidates from RF cannot be taken (remote role)
    ru_excluded_requirement: Optional[str] = None       # the post's wording of that requirement
    work_format: Optional[str] = None                   # office | hybrid | remote
    job_country: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)


# Field name -> (python type(s), allow_none)
_NUMERIC = (int, float)
_FIELD_SPEC = {
    "title": (str, False),
    "source_channel": (str, False),
    "company": (str, True),
    "seniority": (str, True),
    "salary_min": (_NUMERIC, True),
    "salary_max": (_NUMERIC, True),
    "currency": (str, True),
    "remote": (bool, True),
    "relocation": (bool, True),
    "remote_location_restricted": (bool, True),
    "location": (str, True),
    "contact_type": (str, True),
    "contact": (str, True),
    "source_link": (str, True),
    "relevance_score": (_NUMERIC, True),
    "years_required_min": (int, True),
    "employment": (str, True),
    "travel_pct": (int, True),
    "visa_sponsorship_explicit": (bool, True),
    "manages_people": (bool, True),
    "ru_excluded": (bool, True),
    "ru_excluded_requirement": (str, True),
    "work_format": (str, True),
    "job_country": (str, True),
}


def validate(result: ExtractResult) -> List[str]:
    """Return a list of validation warnings. Empty list = valid.

    Validation never raises for soft problems; it reports them. A few shape
    problems (wrong python types) ARE surfaced here as warnings so callers can
    decide. salary_min <= salary_max is a warning, not a hard reject (§4).
    """
    warnings: List[str] = []
    d = result.to_dict()

    for name, (types, allow_none) in _FIELD_SPEC.items():
        val = d.get(name)
        if val is None:
            if not allow_none:
                warnings.append(f"{name} must not be null")
            continue
        # bool is a subclass of int; guard numeric fields against bool.
        if types is _NUMERIC and isinstance(val, bool):
            warnings.append(f"{name} must be a number, got bool")
            continue
        if not isinstance(val, types):
            warnings.append(f"{name} has wrong type: {type(val).__name__}")

    for list_name in ("stack", "reasons", "benefits"):
        val = getattr(result, list_name)
        if not isinstance(val, list):
            warnings.append(f"{list_name} must be a list")
        elif not all(isinstance(x, str) for x in val):
            warnings.append(f"{list_name} must contain only strings")

    smin, smax = result.salary_min, result.salary_max
    if smin is not None and smax is not None and smin > smax:
        warnings.append("salary_min > salary_max")

    if result.contact_type is not None and result.contact_type not in CONTACT_TYPES:
        warnings.append(
            f"contact_type '{result.contact_type}' not in {sorted(CONTACT_TYPES)}"
        )

    return warnings


def is_valid(result: ExtractResult) -> bool:
    return not validate(result)


def _int_in(value: Any, lo: int, hi: int) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return number if lo <= number <= hi else None


def _bool_or_none(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _text_or_none(value: Any) -> Optional[str]:
    return (value.strip() or None) if isinstance(value, str) else None


def _one_of(value: Any, allowed: frozenset) -> Optional[str]:
    text = (_text_or_none(value) or "").lower()
    return text if text in allowed else None


# «Multiple (...)», «UK, USA», «France / Spain»: not ONE country, so not stated.
_SEVERAL_COUNTRIES_RE = re.compile(r"[,;/|()]|\b(?:multiple|several|various)\b", re.I)


def _one_country(value: Any) -> Optional[str]:
    text = _text_or_none(value)
    return None if text is None or _SEVERAL_COUNTRIES_RE.search(text) else text


# Model output for the requirement fields: anything unexpected is "not stated", never a guess. PURE.
_REQUIREMENT_CLEANERS = {
    "years_required_min": lambda v: _int_in(v, 0, 40),
    "employment": lambda v: _one_of(v, EMPLOYMENT_TYPES),
    "travel_pct": lambda v: _int_in(v, 0, 100),
    "visa_sponsorship_explicit": _bool_or_none,
    "manages_people": _bool_or_none,
    "ru_excluded": _bool_or_none,
    "ru_excluded_requirement": _text_or_none,
    "work_format": lambda v: _one_of(v, WORK_FORMATS),
    "job_country": _one_country,
}
REQUIREMENT_FIELDS = tuple(_REQUIREMENT_CLEANERS)


def with_requirements_from(base: ExtractResult, source: ExtractResult) -> ExtractResult:
    """``base`` with ALL requirement fields taken from ``source`` (empty ones included). PURE.

    Used when the page behind a link-only post is extracted: what was read from the bare post is a
    guess from its title and must not survive next to what the page states."""
    return replace(base, **{name: getattr(source, name) for name in REQUIREMENT_FIELDS})


def from_dict(data: Dict[str, Any]) -> ExtractResult:
    """Build an ExtractResult from a plain dict, tolerating missing keys.

    Unknown keys are ignored. Missing keys fall back to dataclass defaults.
    ``stack``/``reasons``/``benefits`` are coerced to lists (``benefits``
    defaults to [] for back-compat with old rows lacking the key).
    """
    known = {f for f in ExtractResult.__dataclass_fields__}  # type: ignore[attr-defined]
    kwargs: Dict[str, Any] = {k: v for k, v in data.items() if k in known}

    # Required fields with sane fallbacks so parse never explodes on noise.
    kwargs.setdefault("title", "")
    kwargs.setdefault("source_channel", "")

    for list_name in ("stack", "reasons", "benefits"):
        v = kwargs.get(list_name)
        if v is None:
            kwargs[list_name] = []
        elif isinstance(v, str):
            kwargs[list_name] = [v]
        elif not isinstance(v, list):
            kwargs[list_name] = list(v)

    for name, clean in _REQUIREMENT_CLEANERS.items():
        if name in kwargs:
            kwargs[name] = clean(kwargs[name])

    return ExtractResult(**kwargs)


def parse(text: str) -> ExtractResult:
    """Parse a JSON string into an ExtractResult."""
    return from_dict(json.loads(text))


def serialize(result: ExtractResult) -> str:
    return result.to_json()
