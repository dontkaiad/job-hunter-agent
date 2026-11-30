"""PURE: lenient prefilter + score clamp/threshold + deterministic salary guard.

No I/O, no network, no clock. This module no longer computes a hand-tuned
weighted score: the relevance_score is produced by the Sonnet rubric judge
(see llm.py ``llm_score`` invoked from pipeline.py). What stays PURE here:

  1. ``prefilter`` — a LENIENT deterministic gate that drops ONLY obvious
     non-jobs (empty/junk text, clearly-not-a-vacancy). High recall: when in
     doubt, KEEP. This is NOT the relevance scorer.
  2. ``clamp_score`` — validate/clamp the LLM score into 0..100 (int).
  3. ``passes_threshold`` — deterministic surfaced-vs-rejected cut at T applied
     to the (already clamped) LLM score.
  4. ``salary_guard_reject`` — the HARD deterministic salary floor: regardless
     of the LLM score, if the salary top is known and below the candidate's
     EUR/month-gross floor (from the loaded profile) -> reject. Both the salary
     top AND the EUR floor are converted to a COMMON currency (RUB) by the I/O
     layer (fx.py) upstream; this function receives the two already-converted
     RUB values and only compares them, so the floor works regardless of the
     posting's currency.
  5. ``location_guard_reject`` — the HARD deterministic location/visa floor:
     regardless of the LLM score, an office-only vacancy with no relocation/visa
     support is physically unavailable to the candidate (no right to work there
     without sponsorship) -> reject, no matter how well the stack matches.

Scale: relevance_score in 0..100. Surface threshold T = 60.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .schema_extract import ExtractResult

# --- Tunables ---------------------------------------------------------------

SURFACE_THRESHOLD = 50          # fallback T (the live value is Config.surface_threshold): at/above -> surfaced

# Confidence corridor: Haiku scores in [SCORE_CORRIDOR_LO, SCORE_CORRIDOR_HI]
# trigger a full judge re-score (score becomes final from judge model).
# Intentionally wider than the threshold on both sides — catches vacancies Haiku
# might mis-score in either direction near the decision boundary.
# Overridable via SCORE_CORRIDOR_LO / SCORE_CORRIDOR_HI env vars (see config.py).
SCORE_CORRIDOR_LO = 40
SCORE_CORRIDOR_HI = 60

# Hard salary floor (EUR / month GROSS equivalent). The ACTUAL floor is loaded
# from the candidate profile (``Profile.salary_floor_eur`` in
# config/profile.*.yaml) and flows through the pipeline to ``salary_guard_reject``
# as ``floor_rub``; it is NOT hardcoded here. This module-level value is only a
# GENERIC fallback default used when no profile floor is supplied. The comparison
# is done in a common currency (RUB) so it holds for any posting currency: the
# I/O layer (fx.py) converts BOTH the posting's salary top AND the EUR floor to
# RUB via the live rate table, and ``salary_guard_reject`` compares the two RUB
# numbers. Salary fields (salary_min/max) are interpreted as MONTHLY.
DEFAULT_SALARY_FLOOR_EUR = 1000.0

# Back-compat alias (callers/tests historically referenced this name). It is the
# GENERIC default, NOT a real candidate figure — the live floor comes from the
# profile.
MIN_SALARY_EUR_PER_MONTH = DEFAULT_SALARY_FLOOR_EUR

# Minimum amount of "real" text for a post to even look like a vacancy. Below
# this the post is almost certainly junk (a sticker caption, a one-word ping).
_MIN_MEANINGFUL_CHARS = 25

# Default floor of "real" text (after stripping URLs/emoji/punctuation) below
# which a post is a link-only stub. Overridable via Config.link_only_min_chars.
DEFAULT_LINK_ONLY_MIN_CHARS = 40

_URL_RE = re.compile(
    r"(?:https?://|www\.|t\.me/)\S+|\b[\w.-]+\.(?:com|io|in|org|net|ru|app)/\S*",
    re.I,
)
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]")


def substantive_text_len(raw_text: Optional[str]) -> int:
    """Length of the post's content after dropping URLs, emoji, punctuation and
    whitespace. PURE."""
    t = _URL_RE.sub("", raw_text or "")
    t = _EMOJI_RE.sub("", t)
    t = re.sub(r"[^\w\s]", "", t)
    return len(re.sub(r"\s+", "", t))


def is_link_only(raw_text: Optional[str], min_chars: int = DEFAULT_LINK_ONLY_MIN_CHARS) -> bool:
    """True for a stub post that is (almost) only a link: no text to score. PURE.

    Requires a URL in the text AND fewer than ``min_chars`` substantive chars.
    Empty text is handled by ``text_prefilter`` (junk drop), so it is not a
    link-only stub here.
    """
    if not (raw_text or "").strip():
        return False
    # "Link-only" means there IS a link: a short URL-less post still goes to the
    # LLM (it may be a genuine one-liner vacancy).
    if not _URL_RE.search(raw_text or ""):
        return False
    return substantive_text_len(raw_text) < min_chars


# Signals that a post is clearly NOT a vacancy. Kept deliberately SMALL so the
# prefilter stays lenient (high recall). Only unambiguous non-jobs are dropped.
_NON_JOB_PATTERNS = [
    r"\bищу работу\b",            # candidate looking for work (not a vacancy)
    r"\bлищу работу\b",
    r"\bresume\b.*\bлищу\b",
    r"\bищу вакансию\b",
    r"#резюме\b",
    r"#resume\b",
    r"\bopen to work\b",
]
_NON_JOB_RE = re.compile("|".join(_NON_JOB_PATTERNS), re.I)


@dataclass
class PrefilterResult:
    keep: bool
    reason: Optional[str] = None  # why dropped (None when kept)


def text_prefilter(raw_text: Optional[str]) -> PrefilterResult:
    """LENIENT deterministic gate over RAW TEXT ALONE. PURE, no ExtractResult.

    The T1 entrypoint: runs BEFORE the paid extract LLM call (pipeline.py
    ``_do_extract``), so it can only see ``raw_text`` — there is no
    ExtractResult yet. Same rules ``prefilter`` applies post-extract; factored
    out so both callers share one set of thresholds/patterns.
    """
    stripped = (raw_text or "").strip()

    if not stripped:
        return PrefilterResult(False, "empty/no text")

    # Strip whitespace to count real characters (a wall of newlines is junk).
    meaningful = re.sub(r"\s+", "", stripped)
    if len(meaningful) < _MIN_MEANINGFUL_CHARS:
        return PrefilterResult(False, "too short to be a vacancy")

    if _NON_JOB_RE.search(stripped):
        return PrefilterResult(False, "looks like a candidate 'looking for work' post")

    return PrefilterResult(True, None)


# AI/ML/LLM topic signal for the T1 topic gate (see ``topic_prefilter``).
# Small and deliberately generic — this is a RECALL-first keyword list, not a
# classifier: it only needs to catch obvious off-topic noise (frontend-only,
# plain DevOps, etc.), not exhaustively describe the AI field. Case-insensitive
# substring match against title + a short prefix of the body.
_AI_TOPIC_KEYWORDS = [
    "ai", "ml", "llm", "gpt", "genai", "gen ai",
    "machine learning", "artificial intelligence", "deep learning",
    "nlp", "rag", "prompt", "prompt engineering", "data science",
    "data scientist", "computer vision", "neural network",
    "искусственный интеллект", "машинное обучение", "нейросет",
    # Added 2026-11-17 (Case 0005): 17 topic-gated vacancies that later scored >= 40 were
    # all missed for vocabulary or window reasons. "agent(s)" is the biggest gap (11 of 17,
    # mostly "agents in production" in hn_hiring); "ии" is the Russian AI acronym (only ever a
    # whole word: the \b boundaries keep it out of "компании"/"решении"). Kept as plain
    # words, not narrowed to "ai agent": narrowing lost 6 of the 17.
    "agent", "agents", "agentic", "claude", "openai", "anthropic",
    "ии", "llms", "transformers", "embeddings",
]
# Length of the raw-text prefix probed (title is checked separately, in full). 500 -> 1500 on
# 2026-11-17: hn_hiring posts open with a long company header, and the first old-list word sits
# at 556-1824 chars in 7 of the 17 missed vacancies (5 of them within 1500). The whole text
# was measured too: it catches no extra one of the 17 and passes 28 more cards in 8 days
# than 1500 does.
_TOPIC_PROBE_CHARS = 1500
# \b-wrapped: short acronyms like "ai"/"ml"/"rag" are common substrings of
# ordinary words ("email", "html", "average") and would false-positive
# without word boundaries.
_AI_TOPIC_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in _AI_TOPIC_KEYWORDS) + r")\b", re.I
)


def topic_prefilter(raw_text: Optional[str], title: Optional[str] = None) -> PrefilterResult:
    """Cheap AI/ML/LLM topic signal over RAW TEXT (title + the first 1500 characters).

    NOT a relevance judge — it is a recall-first keyword gate meant to catch
    only the OBVIOUS off-topic case (e.g. a frontend-only or plain-DevOps
    posting with zero AI/ML/LLM vocabulary anywhere near the top). A legit
    AI-team posting titled "Backend Engineer" that mentions the stack further
    down, or uses vocabulary not in the list, is expected to still pass —
    false negatives here are a cost problem (one skipped Haiku call), false
    positives are a correctness problem (a real fit silently dropped), so this
    stays lenient by design. See pipeline._do_extract for how the caller
    currently treats a miss (dry-run log vs. real drop, per Deps.topic_gate_enforce).
    """
    text = raw_text or ""
    probe = ((title or "") + " " + text[:_TOPIC_PROBE_CHARS]).strip()
    if not probe:
        return PrefilterResult(True, None)
    if _AI_TOPIC_RE.search(probe):
        return PrefilterResult(True, None)
    return PrefilterResult(False, "no AI/ML/LLM keyword in title/prefix")


# Share of topic-gated vacancies (extract_mode ``heuristic:topic``) that still get the Haiku
# score; the rest are not scored at all (pipeline._do_score). The sample is what keeps the
# gate's recall measurable (Case 0005): scored topic cards feed the 100 % shadow copy.
# Measured 2026-11-17: 0 of 384 reached 40 in 8 days, 8 of 557 (1.4 %) since 17 October.
TOPIC_SCORE_SAMPLE_SHARE = 0.28


def topic_score_in_sample(item_id: int, share: float) -> bool:
    """Is this topic-gated vacancy in the scored sample? PURE and STABLE.

    The decision is a hash of the item id, not a random draw: the same vacancy gets the same
    answer on every harvest and every restart, so a card is never scored on one run and
    skipped on the next, and a re-run of the harvest cannot change the sample. ``share``
    >= 1 scores everything (the old behaviour: the rollback), <= 0 scores nothing.
    """
    if share >= 1.0:
        return True
    if share <= 0.0:
        return False
    import hashlib

    digest = hashlib.sha256(f"topic-score-sample:{item_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2 ** 64 < share


def prefilter(extracted: ExtractResult, raw_text: Optional[str] = None) -> PrefilterResult:
    """LENIENT deterministic gate. Returns keep=True for anything plausible.

    Drops ONLY obvious non-jobs:
      - empty / whitespace-only / too-short text (junk, stickers, pings),
      - posts that are clearly a candidate's own "looking for work" notice.

    Everything else is KEPT for the Sonnet relevance judge. This is NOT the
    relevance scorer — borderline jobs MUST survive here.
    """
    text = (raw_text if raw_text is not None else "") or ""
    # Fall back to the title when no raw text is supplied (keeps it usable from
    # places that only have the structured result).
    probe = text if text.strip() else (extracted.title or "")
    return text_prefilter(probe)


def input_hash(raw_text: Optional[str], fetched_text: Optional[str] = None) -> str:
    """Hash of EVERYTHING the scorer would read for a vacancy (post text + fetched page
    text). PURE. An `insufficient` verdict is only worth re-asking when this changes."""
    import hashlib

    return hashlib.sha1(
        f"{raw_text or ''}\x00{fetched_text or ''}".encode("utf-8")
    ).hexdigest()


def clamp_score(value) -> int:
    """Validate + clamp a model score into an int in [0, 100]. PURE.

    Non-numeric / None -> 0 (treated as the safest low score). The Sonnet parser
    in llm.py already coerces; this is a defensive second clamp at the scoring
    boundary so a bad value can never escape into the threshold logic.
    """
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, n))


def passes_threshold(score_value, threshold: Optional[float] = None) -> bool:
    """T4 vs T3: at/above T -> surfaced, below -> rejected. PURE. T comes from config
    (Config.surface_threshold); the module constant is only the fallback."""
    return clamp_score(score_value) >= (SURFACE_THRESHOLD if threshold is None else threshold)


def salary_guard_reject(
    salary_max_rub: Optional[float],
    floor_rub: Optional[float],
) -> bool:
    """Deterministic HARD salary floor (SCORING.md). PURE.

    Compares two amounts ALREADY converted to a common currency (RUB) by the
    I/O layer (fx.py): the KNOWN top of the posting's salary range and the
    candidate's EUR/month-gross floor (from the profile). Returns True (=>
    reject) ONLY when the salary top is known and strictly below the floor.
    Independent of the LLM score — it overrides it.

    Unknown salary (``salary_max_rub`` is None) is NOT a reject. If the floor
    could not be converted (``floor_rub`` is None, e.g. FX unavailable) the
    guard cannot fire and returns False — better to surface for a human than to
    reject on a missing rate.
    """
    if salary_max_rub is None or floor_rub is None:
        return False
    return salary_max_rub < floor_rub


def location_guard_reject(remote: Optional[bool], relocation: Optional[bool]) -> bool:
    """Deterministic HARD location/visa floor. PURE.

    An office/offline vacancy with no relocation or visa-sponsorship signal is
    physically unavailable to the candidate — there is no right to work in
    that country without sponsorship — regardless of how well the stack
    matches. Independent of the LLM score — it overrides it, same as
    ``salary_guard_reject``.

    Triggers only when ``remote`` is CONFIRMED False: both the heuristic
    extractor (extract.py) and the LLM extract prompt only set remote=False
    on an explicit office/on-site signal, never as a default ("remote = null
    only when NOTHING indicates a work format") — so False here is never a
    stand-in for "unknown". Unknown remote (``None``) does NOT trigger the
    guard.

    ``relocation`` is treated as absent unless explicitly True. Its "no
    signal" state in this codebase is ``None`` (the heuristic extractor only
    ever returns True or None; the LLM prompt has no equivalent "false only
    when explicitly ruled out" instruction for this field the way it does for
    remote) — so a typical office post that simply never mentions
    relocation/visa support extracts as ``relocation=None``, and that MUST
    still trip the guard, or it would only ever fire on the rare post that
    explicitly says "no relocation".
    """
    return remote is False and relocation is not True


def remote_restriction_reject(
    remote: Optional[bool],
    relocation: Optional[bool],
    remote_location_restricted: Optional[bool],
) -> bool:
    """Deterministic HARD reject for "remote" postings gated by residency. PURE.

    ``location_guard_reject`` only ever trips on ``remote is False`` (an
    office/on-site posting) — a posting marked remote=True NEVER trips it,
    even when the post explicitly requires the candidate to already live in /
    already hold the right to work in a specific country or region ("must be
    EU-based", "US work authorization required"). That is exactly as
    unavailable to a candidate who is not already there as an office job with
    no relocation support, but the office guard is blind to it (#noise
    report: Kai — "jobs where someone like me is wanted but no relocation is
    offered" were slipping through because they were coded remote=True).

    Trips ONLY when ``remote_location_restricted`` is explicitly True (a soft
    timezone preference is extracted as False/None, never True — see
    llm.EXTRACT_SYSTEM) AND the post does not ALSO offer relocation=True (a
    restricted-but-sponsored posting is still reachable, so it's spared).
    Unknown (``None``) on either field does NOT trip the guard — same
    fail-open-to-a-human posture as the salary/location guards above.
    """
    return bool(remote) and remote_location_restricted is True and relocation is not True


# --- The apply verdict: flags over the score -----------------------------------
# The score says how well a vacancy FITS; the verdict says whether to APPLY. It is computed by code
# from stated facts and the candidate's own numbers (the model never decides it). One pure function
# per flag; each returns a Flag or None. An unknown fact never sets a flag.

VERDICT_YES, VERDICT_MAYBE, VERDICT_NO = "yes", "maybe", "no"
VERDICT_RANK = {VERDICT_YES: 0, VERDICT_MAYBE: 1, VERDICT_NO: 2}

FLAG_BLOCK = "block"        # any one -> no
FLAG_SOFT = "soft"          # one -> maybe, SOFT_FLAGS_FOR_NO or more -> no
FLAG_BADGE = "badge"        # shown, never counted
FLAG_CAP = "cap"            # something was not checked: never above maybe, not counted towards no

SOFT_FLAGS_FOR_NO = 2
SALARY_FROM_BLOCK_RATIO = 0.6   # a «from X» below this share of the floor blocks, above it is soft
YEARS_GAP_TOLERANCE = 1     # a posting may ask for this many years more than the candidate has
TRAVEL_BADGE_PCT = 30

_CURRENCY_ALIASES = {"₽": "RUB", "RUR": "RUB", "€": "EUR"}
_CURRENCY_SIGNS = {"RUB": "₽", "EUR": "€"}


@dataclass(frozen=True)
class Flag:
    code: str
    kind: str       # FLAG_BLOCK | FLAG_SOFT | FLAG_CAP | FLAG_BADGE
    text: str


def _money(amount: float, currency: str) -> str:
    return f"{amount:,.0f}".replace(",", " ") + f" {_CURRENCY_SIGNS[currency]}"


def _comparable_pay(amount, currency, floor_rub, floor_eur, extract_mode):
    """(monthly amount, floor, currency) when this figure may be compared with a floor, else None.

    Only RUB and EUR, each against its own floor: nothing is converted. A yearly figure is read as
    monthly through the market benchmark's thresholds; hourly rates and garbage are unknown. Amounts
    from the heuristic (regex) extractor are never used."""
    from .market_worth import monthly_top_rub

    if amount is None or (extract_mode or "").startswith("heuristic"):
        return None
    cur = (currency or "").upper().strip()
    cur = _CURRENCY_ALIASES.get(cur, cur)
    floor = {"RUB": floor_rub, "EUR": floor_eur}.get(cur)
    if not floor:
        return None
    # The identity "conversion" keeps a EUR figure in EUR: only the period rules are wanted here.
    monthly = monthly_top_rub(None, amount, cur, lambda value, _currency: value)
    return None if monthly is None else (monthly, floor, cur)


def salary_below_floor_flag(salary_min, salary_max, currency, floor_rub, floor_eur, extract_mode) -> Optional[Flag]:
    """BLOCKING: the top of the range (a single amount has min == max) is below the floor, or only a
    lower bound is stated and it is under SALARY_FROM_BLOCK_RATIO of the floor."""
    from_only = salary_max is None
    pay = _comparable_pay(salary_min if from_only else salary_max, currency, floor_rub, floor_eur, extract_mode)
    if pay is None:
        return None
    monthly, floor, cur = pay
    if from_only:
        if monthly >= floor * SALARY_FROM_BLOCK_RATIO:
            return None
        return Flag("salary_below_floor", FLAG_BLOCK,
                    f"Вилка от {_money(monthly, cur)}, это меньше {SALARY_FROM_BLOCK_RATIO:.0%} "
                    f"твоего порога {_money(floor, cur)}")
    if monthly >= floor:
        return None
    return Flag("salary_below_floor", FLAG_BLOCK,
                f"Зарплата {_money(monthly, cur)} ниже твоего порога {_money(floor, cur)}")


def salary_from_below_floor_flag(salary_min, salary_max, currency, floor_rub, floor_eur,
                                 extract_mode) -> Optional[Flag]:
    """SOFT: only a lower bound is stated, between SALARY_FROM_BLOCK_RATIO of the floor and the floor
    (the unstated top may clear it). Further below it is salary_below_floor_flag."""
    if salary_max is not None:
        return None
    pay = _comparable_pay(salary_min, currency, floor_rub, floor_eur, extract_mode)
    if pay is None or pay[0] >= pay[1] or pay[0] < pay[1] * SALARY_FROM_BLOCK_RATIO:
        return None
    monthly, floor, cur = pay
    return Flag("salary_from_below_floor", FLAG_SOFT,
                f"Вилка от {_money(monthly, cur)}, верх не указан, порог {_money(floor, cur)}")


# A requirement worded about hours is not a residency requirement (the model reads it as one),
# unless it also names a place or asks for residency / a work permit.
_TIME_ZONE_RE = re.compile(r"\b(?:utc|gmt|cet)(?![a-z])|time[\s-]*zones?|\boverlap\w*|часов\w+\s+пояс\w*", re.I)

# Countries and regions. Abbreviations are case-sensitive («us» is a pronoun), names are not.
_PLACE = (
    r"(?<!\w)(?:U\.S\.(?:A\.)?|(?:US|USA|EU|UK|EEA|UAE|EMEA|APAC|LATAM|США|ЕС|РФ)(?!\w)|(?i:"
    r"united states|united kingdom|great britain|britain|british|north america|south america|latin america|"
    r"americas?|american|europe|european|asia|africa|canada|canadian|mexico|brazil|argentina|colombia|"
    r"germany|france|netherlands|belgium|luxembourg|switzerland|austria|italy|spain|portugal|ireland|"
    r"poland|czech|romania|bulgaria|greece|hungary|serbia|montenegro|cyprus|turkey|latvia|lithuania|estonia|"
    r"sweden|norway|denmark|finland|israel|georgia|armenia|kazakhstan|india|china|japan|singapore|australia|"
    r"сша|европ\w*|америк\w*|великобритани\w*)(?!\w))"
)
_PLACE_RE = re.compile(_PLACE)
# A place word that only NAMES a time zone («US ET», «EU timezone», «European hours», «overlap with US
# East») is part of the hours wording, not a place the candidate has to be in.
_PLACE_AS_TIME_ZONE_RE = re.compile(
    _PLACE + r"(?=\s+(?:(?i:east|west)(?:\s+(?i:coast))?\s+)?(?:(?:ET|EST|EDT|CT|CST|CDT|MT|PT|PST|PDT|CET|CEST|"
    r"GMT|UTC|BST)(?!\w)|(?i:eastern|pacific|central|time[\s-]*zones?|(?:working\s+|business\s+|office\s+)?hours|"
    r"overlap)))"
    r"|(?i:overlap\w*(?:\s+\w+)?\s+with\s+(?:the\s+)?)" + _PLACE + r"(?:\s+(?i:east|west|coast))*"
)
_RESIDENCY_RE = re.compile(
    r"based\s+in|\bresid(?:e|es|ing|ent|ents|ency|ence)\b|located\s+in|work\s+authori[sz]ation|"
    r"authori[sz]ed\s+to\s+work|right\s+to\s+work|work\s+permit|citizen|резидент|прожива|гражданств|"
    r"разрешени\w+\s+на\s+работу", re.I)


def _only_about_hours(requirement: str) -> bool:
    """About time zones / overlapping hours and nothing about where the candidate must be. PURE."""
    if not _TIME_ZONE_RE.search(requirement) or _RESIDENCY_RE.search(requirement):
        return False
    return not _PLACE_RE.search(_PLACE_AS_TIME_ZONE_RE.sub(" ", requirement))


def geo_excluded_flag(ru_excluded: Optional[bool], requirement: Optional[str], work_format: Optional[str],
                      relocation: Optional[bool]) -> Optional[Flag]:
    """SOFT, and only for a REMOTE role without relocation. The model's ``ru_excluded`` is its least
    reliable answer (it reads office, relocation and time-zone wording as exclusions): code checks the
    two plainer facts it reads well, and the flag alone only makes a card «maybe». It was blocking;
    a mini-eval on real postings got it right on 7 of 8 cards abroad, under the 9/10 bar for that."""
    if ru_excluded is not True or work_format != "remote" or relocation is True:
        return None
    if requirement and _only_about_hours(requirement):
        return None
    what = requirement or "требуют резидентство или право на работу в другой стране"
    return Flag("geo_excluded", FLAG_SOFT, f"Не берут из РФ: {what}")


# the extraction fields the geography flags read; a card extracted before them has no such keys
GEO_FIELDS = ("ru_excluded", "job_country", "work_format")


def geo_unchecked_flag(extraction_keys, geo_verdict: Optional[str]) -> Optional[Flag]:
    """CAP: nobody checked where the candidate has to be. Either the stored extraction lacks a key of
    GEO_FIELDS (a null value is an answer, a missing key is not), or the geo guard left no verdict (it
    never ran, or its call failed)."""
    if geo_verdict and all(key in extraction_keys for key in GEO_FIELDS):
        return None
    return Flag("geo_unchecked", FLAG_CAP, "Гео не проверено")


def already_applied_flag(when) -> Optional[Flag]:
    """``when``: the datetime of an earlier application to the same vacancy (repeats.py)."""
    if when is None:
        return None
    return Flag("already_applied", FLAG_BLOCK, f"Откликалась {when:%d.%m}")


def years_gap_flag(years_required_min: Optional[int], ai_years: Optional[float]) -> Optional[Flag]:
    """Compared with the AI experience, not the total IT one."""
    if years_required_min is None or ai_years is None or years_required_min <= ai_years + YEARS_GAP_TOLERANCE:
        return None
    return Flag("years_gap", FLAG_SOFT, f"Просят {years_required_min}+ лет, у тебя {ai_years:g}")


def visa_unclear_flag(work_format: Optional[str], abroad: Optional[bool],
                      visa_sponsorship_explicit: Optional[bool]) -> Optional[Flag]:
    """Office / hybrid abroad without an explicit visa or work-permit offer. ``abroad``: geo.is_abroad."""
    if work_format not in ("office", "hybrid") or abroad is not True or visa_sponsorship_explicit is True:
        return None
    return Flag("visa_unclear", FLAG_SOFT, "Про визу не сказано")


def previously_declined_flag(when, reason: Optional[str]) -> Optional[Flag]:
    if when is None:
        return None
    text = f"Отклоняла {when:%d.%m}"
    return Flag("previously_declined", FLAG_SOFT, f"{text}: {reason}" if reason else text)


def part_time_badge(employment: Optional[str]) -> Optional[Flag]:
    return Flag("part_time", FLAG_BADGE, "Part-time") if employment == "part" else None


def travel_badge(travel_pct: Optional[int]) -> Optional[Flag]:
    if travel_pct is None or travel_pct < TRAVEL_BADGE_PCT:
        return None
    return Flag("travel", FLAG_BADGE, f"Командировки до {travel_pct}%")


_SENIOR_LEAD_RE = re.compile(
    r"(?<!\w)(senior|sr\.|lead|team ?lead|tech ?lead|ведущ\w*|старш\w*|синьор\w*|сеньор\w*|"
    r"тимлид\w*|техлид\w*|лид)(?!\w)",
    re.I,
)


# Words of hiring and of evaluating people. «1:1» is deliberately absent: tech leads without any
# hiring run them too.
_PEOPLE_MARKERS_RE = re.compile(
    r"(?<!\w)(?:на[йе]м\w*|наним\w*|подбор\w*|собеседовани\w*|формирова\w*\s+(?:\w+\s+)?команд\w*|"
    r"оцен\w+\s+(?:\w+\s+)?сотрудник\w*|увол(?:ьн|ит|ил)\w*|hiring\b|"
    r"interview(?:ing)?\s+(?:\w+\s+)?candidates\b|performance\s+reviews?\b|direct\s+reports?\b|headcount\b)",
    re.I,
)


# The company's own advert («we're hiring», «Acme is hiring») says nothing about the role's duties.
_HIRING_ADVERT_RE = re.compile(r"\b(?:we['’]re|we are|is)\s+hiring\b", re.I)


def has_people_marker(text: Optional[str]) -> bool:
    """Does the posting speak of hiring or of evaluating people (as a duty, not as the company's
    advert)? PURE."""
    plain = _HIRING_ADVERT_RE.sub(" ", (text or "").replace("ё", "е").replace("Ё", "Е"))
    return bool(_PEOPLE_MARKERS_RE.search(plain))


def grade_by_requirements(title: Optional[str], seniority: Optional[str], years_required_min: Optional[int],
                          manages_people: Optional[bool], ai_years: Optional[float], text: Optional[str]) -> bool:
    """A senior / lead LABEL over requirements within reach: the score prompt must not penalise the
    label (llm.build_score_system). Needs a stated number of years: nothing is assumed.

    People management counts only when the model says True AND the posting (``text``: the post and
    the fetched page) has a hiring / evaluation word: the model alone reads task setting and code
    review as management."""
    if years_required_min is None or ai_years is None:
        return False
    if manages_people is True and has_people_marker(text):
        return False
    if years_required_min > ai_years + YEARS_GAP_TOLERANCE:
        return False
    return bool(_SENIOR_LEAD_RE.search(f"{title or ''} {seniority or ''}"))


def compute_verdict(flags, score: Optional[float], threshold: float):
    """(verdict, main reason). PURE.

    no: any blocking flag, SOFT_FLAGS_FOR_NO or more soft ones, or a score below the surface
    threshold (an unscored card is not "below"). maybe: exactly one soft flag, or any cap flag. yes: the
    rest. The reason is the first of: blocking flag, soft flag, score, cap flag."""
    blocking = [f for f in flags if f.kind == FLAG_BLOCK]
    soft = [f for f in flags if f.kind == FLAG_SOFT]
    cap = [f for f in flags if f.kind == FLAG_CAP]
    low = score is not None and clamp_score(score) < threshold
    if blocking or len(soft) >= SOFT_FLAGS_FOR_NO or low:
        verdict = VERDICT_NO
    elif soft or cap:
        verdict = VERDICT_MAYBE
    else:
        verdict = VERDICT_YES
    if blocking:
        reason = blocking[0].text
    elif soft:
        reason = soft[0].text
    elif low:
        reason = f"скор {clamp_score(score)} ниже порога {threshold:g}"
    elif cap:
        reason = cap[0].text
    else:
        reason = "стоп-факторов нет"
    return verdict, reason
