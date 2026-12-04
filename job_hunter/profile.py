"""Candidate-profile loader.

The candidate's PERSONAL data lives in a YAML profile, NOT in the source code.
This keeps the public repo free of any real person's details while letting the
real user run the bot with their own profile.

Resolution order (``load_profile``):
  1. ``config/profile.local.yaml``  — the REAL profile (GITIGNORED, never committed)
  2. ``config/profile.example.yaml``— a generic, fictional placeholder (committed)

The example file is what ships publicly and is what the test-suite loads, so the
suite is green WITHOUT any personal data present.

This module is mostly pure: ``parse_profile`` turns an already-loaded mapping
into a :class:`Profile`; the only I/O is reading the YAML file in
``load_profile``. The returned :class:`Profile` is then injected into the prompt
builders (see ``job_hunter.llm.build_score_system`` / ``build_draft_system``)
and into the pipeline/agents wiring.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

# Resolve the config/ directory relative to the repo root (one level above this
# package), so the loader works regardless of the current working directory.
_PKG_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_PKG_DIR)
_CONFIG_DIR = os.path.join(_REPO_ROOT, "config")

LOCAL_PROFILE_PATH = os.path.join(_CONFIG_DIR, "profile.local.yaml")
EXAMPLE_PROFILE_PATH = os.path.join(_CONFIG_DIR, "profile.example.yaml")


@dataclass(frozen=True)
class DraftSignature:
    """GitHub + one more reference line appended verbatim to every draft.

    ``github`` is a literal URL (no scheme). ``resume`` is the SECOND LINE of the signature, kept under its
    historical name: a literal line such as a personal site ("Site: example.test") or a resume PLACEHOLDER the
    operator swaps at send time. Never a fabricated URL.
    """

    github: str = "github.com/example"
    resume: str = "[resume: link]"

    def block(self) -> str:
        """The signature block appended to a draft (PURE)."""
        return f"GitHub: {self.github}\n{self.resume}"


@dataclass(frozen=True)
class DraftIntro:
    """The sentence about the candidate that follows the application sentence in the fixed intro of every
    draft ("I'm an engineer with N years of experience ..."). Written per language in the
    PRIVATE profile (the years live there, never in public code); generic placeholders by default."""

    ru: str = "Я инженер, работаю с ИИ."
    en: str = "I'm an engineer working with AI."


@dataclass(frozen=True)
class WorkParagraph:
    """One variant of the cover letter by role type: «who I am» (``who_*``) and the paragraph «what I
    build, with what, what matters to me» (``ru`` / ``en``) that goes with it. ``role`` lets code choose
    by the vacancy's title; otherwise the model picks by ``fits``."""

    id: str
    ru: str
    en: str
    who_ru: str = ""
    who_en: str = ""
    fits: str = ""
    role: str = ""
    must_include: Tuple[str, ...] = ()      # achievement ids every letter of this variant carries


@dataclass(frozen=True)
class Achievement:
    """A ready-made phrase of the cover letter, one per language. Code inserts it verbatim."""

    id: str
    ru: str
    en: str
    in_letters: bool = True      # false: kept in the profile, never put into a letter


@dataclass(frozen=True)
class Profile:
    """Loaded candidate profile. Pure data; injected into prompts + wiring."""

    role: str = ""
    target_grade: str = ""
    experience_note: str = ""
    hands_on: List[str] = field(default_factory=list)
    in_development: List[str] = field(default_factory=list)
    # Things the candidate does NOT do and must never be presented as experience (private; empty by default).
    never_claim: List[str] = field(default_factory=list)
    stack: List[str] = field(default_factory=list)
    languages: str = ""
    location_priority: List[str] = field(default_factory=list)
    gender: str = "unspecified"
    salary_floor_eur: float = 1000.0
    # Apply verdict (verdict.py). None / empty = the corresponding flags are never set.
    salary_floor_rub: Optional[float] = None
    years_experience: Dict[str, float] = field(default_factory=dict)   # {"it": n, "ai": n}
    draft_signature: DraftSignature = field(default_factory=DraftSignature)
    draft_intro: DraftIntro = field(default_factory=DraftIntro)
    # the results-first letter (letter.py): its only source of achievements and numbers, and its ending
    achievements: List[Achievement] = field(default_factory=list)
    letter_ending: Dict[str, str] = field(default_factory=dict)      # {"ru": ..., "en": ...}
    letter_work: List[WorkParagraph] = field(default_factory=list)   # variants of «what I do», by role type
    # Candidate eligibility constraints (private; see job_hunter/geo.py). Empty by default.
    eligibility: Any = None
    # Candidate-specific scoring wording (private; see config/profile.example.yaml). Empty = the
    # generic defaults in job_hunter/llm.py.
    score_location_rubric: str = ""
    score_low_fit_extra: List[str] = field(default_factory=list)
    calibration_anchors: List[str] = field(default_factory=list)
    calibration_anchors_v2: List[str] = field(default_factory=list)
    # Market benchmark chips for the dashboard sidebar: [{"label": "...", "value": "..."}]. Private; empty by default.
    market_benchmarks: List[Dict[str, str]] = field(default_factory=list)
    # Optional caption and source list for the "Ориентир по рынку" block of the market page (private; empty by default).
    market_benchmark_subtitle: str = ""
    market_benchmark_sources: List[str] = field(default_factory=list)
    # The same profile in Russian, for a Russian posting (score prompt v3): role, target_grade, experience_note,
    # languages (text) and hands_on, in_development, stack (lists). A missing field falls back to the English one.
    ru: Dict[str, Any] = field(default_factory=dict)
    # An example of a GOOD rationale bullet, in the person's own terms ({"ru": ..., "en": ...}). Private; empty = generic.
    score_example_good: Dict[str, str] = field(default_factory=dict)
    # The path the profile was loaded from (None when built directly).
    source_path: Optional[str] = None

    @property
    def ai_years(self) -> Optional[float]:
        """Years of AI experience: what a posting's required years are compared with."""
        return self.years_experience.get("ai")


def _as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_years(value: Any) -> Dict[str, float]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): n for k, n in ((k, _as_number(v)) for k, v in value.items()) if n is not None}


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _as_benchmarks(value: Any) -> List[Dict[str, str]]:
    """[{label, value, note}] chips; anything malformed (no value) is dropped. ``note`` is kept only when non-empty. PURE."""
    out: List[Dict[str, str]] = []
    for item in value if isinstance(value, (list, tuple)) else []:
        if isinstance(item, Mapping) and _as_str(item.get("value")):
            chip = {"label": _as_str(item.get("label")), "value": _as_str(item.get("value"))}
            if _as_str(item.get("note")):
                chip["note"] = _as_str(item.get("note"))
            out.append(chip)
    return out


def _as_raw(value: Any) -> str:
    """Like _as_str but keeps the text byte-exact (prompt fragments carry their own newlines)."""
    return "" if value is None else str(value)


def _as_raw_list(value: Any) -> List[str]:
    """A list of prompt lines kept byte-exact (leading indentation matters)."""
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v) for v in value if str(v).strip()]


_RU_TEXT = ("role", "target_grade", "experience_note", "languages")
_RU_LISTS = ("hands_on", "in_development", "stack")


def _parse_ru(raw: Any) -> Dict[str, Any]:
    """The Russian version of the profile: only the known fields, empty ones dropped. PURE."""
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[str, Any] = {}
    for key in _RU_TEXT:
        if _as_str(raw.get(key)):
            out[key] = _as_str(raw.get(key))
    for key in _RU_LISTS:
        if _as_list(raw.get(key)):
            out[key] = _as_list(raw.get(key))
    return out


def _as_str_map(raw: Any) -> Dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    return {k: _as_str(raw.get(k)) for k in ("ru", "en") if _as_str(raw.get(k))}


def localized(profile: "Profile", lang: str) -> "Profile":
    """The profile with its Russian fields in place of the English ones when ``lang`` is «ru». PURE."""
    if lang != "ru" or not profile.ru:
        return profile
    import dataclasses
    return dataclasses.replace(profile, **{k: v for k, v in profile.ru.items() if k in _RU_TEXT + _RU_LISTS})


def years_phrase(years: Mapping[str, float], lang: str = "en") -> str:
    """«6 years in IT, 3+ years in AI» / «6 лет в IT, 3+ года в AI». The AI years are written with a plus.
    "" when neither is known. PURE."""
    def ru_years(n: int) -> str:
        return "год" if n % 10 == 1 and n % 100 != 11 else "года" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "лет"

    parts = []
    for key, label, plus in (("it", "IT", ""), ("ai", "AI", "+")):
        n = years.get(key)
        if n is None:
            continue
        whole = int(n)
        text = f"{n:g}{plus}"
        parts.append(f"{text} {ru_years(whole)} в {label}" if lang == "ru" else
                     f"{text} year{'s' if whole != 1 or plus else ''} in {label}")
    return ", ".join(parts)


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    # A single scalar -> one-element list.
    s = str(value).strip()
    return [s] if s else []


def _parse_eligibility(raw: Any):
    from .geo import parse_eligibility

    return parse_eligibility(raw)


def _parse_achievements(raw: Any) -> List[Achievement]:
    """Entries with an id and both phrases; anything else is dropped. PURE."""
    out, seen = [], set()
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, Mapping):
            continue
        aid, ru, en = (_as_str(entry.get(k)) for k in ("id", "ru", "en"))
        if aid and ru and en and aid not in seen:
            seen.add(aid)
            flag = entry.get("in_letters", True)
            out.append(Achievement(id=aid, ru=" ".join(ru.split()), en=" ".join(en.split()),
                                   # anything but a clear yes keeps the phrase out of letters
                                   in_letters=flag is True))
    return out


def _parse_letter_work(raw: Any) -> List[WorkParagraph]:
    """``letter.about_work``: entries with an id and both paragraphs. PURE."""
    entries = raw.get("about_work") if isinstance(raw, Mapping) else None
    out, seen = [], set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, Mapping):
            continue
        pid, ru, en = (_as_str(entry.get(k)) for k in ("id", "ru", "en"))
        who = entry.get("who") if isinstance(entry.get("who"), Mapping) else {}
        who_ru, who_en = (_as_str(who.get(k)) for k in ("ru", "en"))
        if pid and ru and en and who_ru and who_en and pid not in seen:
            seen.add(pid)
            out.append(WorkParagraph(id=pid, ru=" ".join(ru.split()), en=" ".join(en.split()),
                                     who_ru=" ".join(who_ru.split()), who_en=" ".join(who_en.split()),
                                     fits=_as_str(entry.get("for")), role=_as_str(entry.get("role")).lower(),
                                     must_include=tuple(_as_list(entry.get("must_include")))))
    return out


def _parse_letter_ending(raw: Any) -> Dict[str, str]:
    """{"ru", "en"} of ``letter.ending``; empty unless both are there. PURE."""
    ending = raw.get("ending") if isinstance(raw, Mapping) else None
    if not isinstance(ending, Mapping):
        return {}
    out = {k: str(ending.get(k) or "").strip() for k in ("ru", "en")}
    return out if all(out.values()) else {}


def parse_profile(data: Mapping[str, Any], source_path: Optional[str] = None) -> Profile:
    """Turn an already-loaded mapping into a :class:`Profile`. PURE.

    Unknown keys are ignored; missing keys fall back to the dataclass defaults.
    """
    sig_raw = data.get("draft_signature") or {}
    if not isinstance(sig_raw, Mapping):
        sig_raw = {}
    sig = DraftSignature(
        github=_as_str(sig_raw.get("github")) or DraftSignature.github,
        resume=_as_str(sig_raw.get("resume")) or DraftSignature.resume,
    )

    intro_raw = data.get("draft_intro") or {}
    if not isinstance(intro_raw, Mapping):
        intro_raw = {}
    intro = DraftIntro(
        ru=_as_str(intro_raw.get("ru")) or DraftIntro.ru,
        en=_as_str(intro_raw.get("en")) or DraftIntro.en,
    )

    floor_raw = data.get("salary_floor_eur")
    try:
        floor = float(floor_raw) if floor_raw is not None else Profile.salary_floor_eur
    except (TypeError, ValueError):
        floor = Profile.salary_floor_eur

    gender = _as_str(data.get("gender")).lower() or "unspecified"

    return Profile(
        role=_as_str(data.get("role")),
        target_grade=_as_str(data.get("target_grade")),
        experience_note=_as_str(data.get("experience_note")),
        hands_on=_as_list(data.get("hands_on")),
        in_development=_as_list(data.get("in_development")),
        never_claim=_as_list(data.get("never_claim")),
        stack=_as_list(data.get("stack")),
        languages=_as_str(data.get("languages")),
        location_priority=_as_list(data.get("location_priority")),
        gender=gender,
        salary_floor_eur=floor,
        salary_floor_rub=_as_number(data.get("salary_floor_rub")),
        years_experience=_as_years(data.get("years_experience")),
        draft_signature=sig,
        draft_intro=intro,
        achievements=_parse_achievements(data.get("achievements")),
        letter_ending=_parse_letter_ending(data.get("letter")),
        letter_work=_parse_letter_work(data.get("letter")),
        eligibility=_parse_eligibility(data.get("eligibility")),
        score_location_rubric=_as_raw(data.get("score_location_rubric")),
        score_low_fit_extra=_as_list(data.get("score_low_fit_extra")),
        calibration_anchors=_as_raw_list(data.get("calibration_anchors")),
        calibration_anchors_v2=_as_raw_list(data.get("calibration_anchors_v2")),
        market_benchmarks=_as_benchmarks(data.get("market_benchmarks")),
        market_benchmark_subtitle=_as_str(data.get("market_benchmark_subtitle")),
        market_benchmark_sources=_as_list(data.get("market_benchmark_sources")),
        ru=_parse_ru(data.get("ru")),
        score_example_good=_as_str_map(data.get("score_example_good")),
        source_path=source_path,
    )


def load_profile_file(path: str) -> Profile:
    """Read and parse a single YAML profile file. I/O."""
    import yaml

    with open(path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"profile file {path!r} must be a YAML mapping")
    return parse_profile(data, source_path=path)


def resolve_profile_path(
    local_path: str = LOCAL_PROFILE_PATH,
    example_path: str = EXAMPLE_PROFILE_PATH,
) -> str:
    """Return the local profile path if it exists, else the example path. PURE-ish.

    Only touches the filesystem to check existence.
    """
    if os.path.exists(local_path):
        return local_path
    return example_path


def load_profile(
    local_path: str = LOCAL_PROFILE_PATH,
    example_path: str = EXAMPLE_PROFILE_PATH,
) -> Profile:
    """Load the candidate profile: local (real) if present, else example.

    This is the single entry point the bot/pipeline call at startup.
    """
    return load_profile_file(resolve_profile_path(local_path, example_path))


# A lazily-cached example profile so the prompt module can render its module-level
# constants from the GENERIC profile without any I/O on every import in tests.
_EXAMPLE_CACHE: Dict[str, Profile] = {}


def example_profile() -> Profile:
    """The committed generic profile (used to render module-level prompt constants)."""
    cached = _EXAMPLE_CACHE.get("p")
    if cached is None:
        cached = load_profile_file(EXAMPLE_PROFILE_PATH)
        _EXAMPLE_CACHE["p"] = cached
    return cached
