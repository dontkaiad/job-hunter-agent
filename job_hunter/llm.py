"""LLM calls via the Anthropic SDK, with per-step model routing.

I/O module. Pure prompt-building and response-parsing helpers are split out so
they can be unit-tested without a live client. The Anthropic client is created
lazily and is injectable for tests.

Model routing (the model id is chosen PER CALL, not per client):
  - T1  smart extract (raw_text -> Extract schema)  -> cheap_model (Haiku)
  - relevance score (rubric judgement + Обоснование) -> judge_model (Sonnet)
  - T10 research / enrich                            -> cheap_model (Haiku)
  - T11 draft generation                             -> cheap_model (Haiku)

``complete(system, user, model=...)`` takes an explicit ``model`` so the caller
controls routing. The client carries a ``model`` default used when none is
passed (back-compat). Tests assert the requested model id per call.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import re
from typing import Any, Callable, Dict, List, Optional, Protocol

from .profile import Profile, example_profile, localized, years_phrase
from .schema_extract import ExtractResult, from_dict

# Default model ids. Overridable via config; passed explicitly per call.
DEFAULT_MODEL = "claude-haiku-4-5"
CHEAP_MODEL = "claude-haiku-4-5"      # bulk/cheap steps (extraction, research, draft)
JUDGE_MODEL = "claude-sonnet-4-6"     # judgment/scoring step


# --- Per-step max_tokens (response headroom; COST-CAP only, never alters a
# normal response) ----------------------------------------------------------
#
# These cap the model's OUTPUT length. For a well-formed JSON response the model
# emits the closing ``}`` and STOPS well before the cap, so raising a limit does
# NOT change the bytes of a normal response — it only adds headroom so a long-
# but-valid response is not truncated mid-JSON. Truncation is the confirmed #20
# failure mode: a cut-off response has no closing ``}`` and cannot be parsed,
# which then SILENTLY degrades the caller (extract->heuristic, score->fallback
# score, research->empty). The limits below were chosen per step to remove that
# risk for realistic worst-case outputs.
#
# extract: long stack + benefits + reasons arrays plus company/contact can
#   approach the old 800; Cyrillic labels tokenize heavily. 1200 gives ~50%
#   headroom so a rich post no longer truncates into the heuristic fallback
#   (which also loses the contact-as-link URL #20 depends on).
EXTRACT_MAX_TOKENS = 1200
# score: the «Обоснование» is a verdict line + 2-4 FULL-sentence Cyrillic
#   bullets; Cyrillic is token-heavy (~1.7 chars/token) so a verbose-but-valid
#   rationale easily exceeded the old 400 -> truncation -> silent score
#   degradation. 800 comfortably fits the verdict + four full sentences.
SCORE_MAX_TOKENS = 800
# score: temperature 0 so the same posting gets the same score on every run
#   (measured 2026-11-01, 5 runs/vacancy: Haiku spread 13/4/0 pts and Sonnet 3 pts
#   at the default 1.0, all 0 at temperature 0). Applies to the Haiku first pass
#   AND the Sonnet corridor judge; the rubric and thresholds are unchanged.
SCORE_TEMPERATURE = 0.0
# research: with FETCHED PAGE TEXT grounding, summary + talking_points +
#   questions + sourced_facts is large; the old 900 truncated mid-output (the
#   confirmed #20 break, cut at ``"questions":``). 2000 fits the bounded
#   contract (talking_points capped at <=6 in the prompt).
RESEARCH_MAX_TOKENS = 2000
# draft: free-text отклик, ~90-150 words; 500 is already ample. Unchanged.
DRAFT_MAX_TOKENS = 500


# --- Prompt-caching policy (COST-ONLY: never changes model output) ----------
#
# Anthropic prompt caching only ENGAGES when the cached prefix is at least the
# model's minimum cacheable length. That minimum differs by model family:
#   - Sonnet (claude-sonnet-4-*): ~1024 tokens
#   - Haiku  (claude-haiku-4-5):  4096 tokens
# Below the minimum, ``cache_control`` is silently ignored by the API, so adding
# it there only adds request noise. We therefore measure each CONSTANT system
# prompt and add ``cache_control`` ONLY when it exceeds its model's minimum.
#
# Token length is estimated offline (no network): plain ASCII tokenizes at
# roughly chars/4, while Cyrillic / emoji tokenize less efficiently. We use a
# conservative blended estimate so a borderline-but-qualifying prefix is not
# wrongly skipped.
_SONNET_CACHE_MIN_TOKENS = 1024
# Haiku 4.5's documented minimum cacheable prefix is 4096 tokens (not 2048, which
# is Haiku 3.5 / Opus 4.7). Measured 2026-11: the Haiku score prefix (tools +
# system) is 3,752 tokens, so it is BELOW the floor and never caches.
_HAIKU_CACHE_MIN_TOKENS = 4096


def cache_min_tokens_for_model(model: Optional[str]) -> int:
    """Minimum cacheable prefix length (in tokens) for ``model``. PURE.

    Haiku 4.5 requires 4096 tokens; Sonnet (and anything else, conservatively
    the smaller floor) requires 1024.
    """
    m = (model or "").lower()
    if "haiku" in m:
        return _HAIKU_CACHE_MIN_TOKENS
    return _SONNET_CACHE_MIN_TOKENS


def estimate_tokens(text: str) -> int:
    """Offline token-count estimate for a prompt string. PURE, no network.

    ASCII ~ chars/4 tokens; non-ASCII (Cyrillic / emoji) tokenizes worse, ~1.7
    chars/token. This is only used to decide whether a prefix clears the cache
    minimum; it never affects model output.
    """
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    return round(ascii_chars / 4 + non_ascii / 1.7)


# Tool definitions render BEFORE ``system`` and are part of the cached prefix.
# Calibrated with count_tokens (2026-11-08): SCORE_TOOL is 677 JSON chars -> 715
# tokens (x1.06). The text estimate above is within -3%..+6% of count_tokens for
# the system prompts (score 2858 est / 3028 real, extract 1197/1246, research
# 380/386, draft 1907/1848); the big miss was the tool schema, which it ignored.
_TOOL_TOKENS_PER_JSON_CHAR = 1.06


def estimate_tool_tokens(tools: Optional[List[Dict[str, Any]]]) -> int:
    """Offline token estimate of tool definitions. PURE."""
    if not tools:
        return 0
    return round(len(json.dumps(tools, ensure_ascii=False)) * _TOOL_TOKENS_PER_JSON_CHAR)


def should_cache_system(
    system: str, model: Optional[str], tools: Optional[List[Dict[str, Any]]] = None
) -> bool:
    """True when the CONSTANT prefix (tools + system) can be cached on ``model``.

    PURE. Compares the offline token estimate against the per-model minimum.
    """
    return estimate_tokens(system) + estimate_tool_tokens(tools) >= cache_min_tokens_for_model(model)


def build_system_param(system: str, cache: bool):
    """Build the ``system`` request field. PURE.

    When ``cache`` is False, return the plain string (back-compat, no caching).
    When ``cache`` is True, return a single structured text block carrying
    ``cache_control`` so the Anthropic API caches this constant prefix. The TEXT
    is byte-identical to ``system`` either way — only the transport shape and
    billing change, never the model output.
    """
    if not cache:
        return system
    return [
        {
            "type": "text",
            "text": system,
            "cache_control": {"type": "ephemeral"},
        }
    ]


# --- Token-usage logging ------------------------------------------------------
#
# Every real API response carries a ``usage`` block. We record input / cache-write
# / cache-read / output tokens per call, labelled with the pipeline step, so cost
# is measured from billing-grade numbers instead of modelled. The step label is a
# ContextVar set by the llm_* wrappers (no signature change for fake clients).
_USAGE_STEP: contextvars.ContextVar[str] = contextvars.ContextVar("llm_usage_step", default="other")


@contextlib.contextmanager
def usage_step(name: str):
    tok = _USAGE_STEP.set(name)
    try:
        yield
    finally:
        _USAGE_STEP.reset(tok)


def usage_record(resp: Any, model: str, mode: str = "sync") -> Optional[Dict[str, Any]]:
    """Plain dict of the response's token usage, or None. PURE."""
    u = getattr(resp, "usage", None)
    if u is None:
        return None
    return {
        "step": _USAGE_STEP.get(),
        "model": model,
        "mode": mode,
        "input_tokens": int(getattr(u, "input_tokens", 0) or 0),
        "cache_write_tokens": int(getattr(u, "cache_creation_input_tokens", 0) or 0),
        "cache_read_tokens": int(getattr(u, "cache_read_input_tokens", 0) or 0),
        "output_tokens": int(getattr(u, "output_tokens", 0) or 0),
    }


def _labelled(step: str):
    """Decorator: run an llm_* wrapper with its usage step label set."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            with usage_step(step):
                return fn(*a, **kw)
        return wrapper
    return deco


class LLMClient(Protocol):
    """Minimal protocol our code depends on (subset of Anthropic SDK).

    ``model`` is optional: when None the client uses its configured default.
    Callers that need routing pass an explicit model id per call.

    ``cache_system`` (cost-only) requests that the CONSTANT system prefix be
    transmitted with ``cache_control`` so the API can cache it. It never changes
    the model output; implementations that don't cache may ignore it.
    """

    def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        model: Optional[str] = None,
        cache_system: bool = False,
        temperature: Optional[float] = None,
    ) -> str:
        ...


class AnthropicClient:
    """Thin wrapper over the Anthropic Messages API with per-call model routing."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        usage_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        # Imported lazily so tests / pure paths don't require the package config.
        import anthropic

        self._client = anthropic.Anthropic(api_key=api_key)
        self.model = model
        # Called with usage_record(...) after every response. Must never raise
        # into the pipeline: a logging failure is not a scoring failure.
        self.usage_sink = usage_sink

    def _record_usage(self, resp: Any, model: str) -> None:
        rec = usage_record(resp, model)
        if rec is None:
            return
        print(
            "[usage] step={step} model={model} in={input_tokens} "
            "cache_w={cache_write_tokens} cache_r={cache_read_tokens} "
            "out={output_tokens}".format(**rec),
            flush=True,
        )
        if self.usage_sink is not None:
            try:
                self.usage_sink(rec)
            except Exception as exc:  # noqa: BLE001
                print(f"[usage] sink failed: {type(exc).__name__}", flush=True)

    def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        model: Optional[str] = None,
        cache_system: bool = False,
        temperature: Optional[float] = None,
    ) -> str:
        # cache_system marks the CONSTANT system prefix with cache_control. The
        # per-item VARIABLE content (vacancy text) stays in the USER message, so
        # the cached prefix is byte-identical across every item in a run. This is
        # cost-only: the system TEXT and the request's model/max_tokens/messages
        # are unchanged, so the response is identical.
        kwargs: Dict[str, Any] = {}
        if temperature is not None:
            kwargs["temperature"] = temperature
        resp = self._client.messages.create(
            model=model or self.model,
            max_tokens=max_tokens,
            system=build_system_param(system, cache_system),
            messages=[{"role": "user", "content": user}],
            **kwargs,
        )
        self._record_usage(resp, model or self.model)
        parts: List[str] = []
        for block in resp.content:
            text = getattr(block, "text", None)
            if text:
                parts.append(text)
        return "".join(parts)


    def complete_tool(
        self,
        system: str,
        user: str,
        tool: Dict[str, Any],
        max_tokens: int = 1024,
        model: Optional[str] = None,
        cache_system: bool = False,
        temperature: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Force a single tool call and return its input object.

        ``tool_choice`` pins the model to ``tool['name']``, so it physically
        answers with a schema-shaped object instead of prose / fenced text.
        Raises ValueError when the response has no tool_use block (or was cut
        off by max_tokens), so callers treat it as a normal parse failure.
        """
        kwargs: Dict[str, Any] = {}
        if temperature is not None:
            kwargs["temperature"] = temperature
        resp = self._client.messages.create(
            model=model or self.model,
            max_tokens=max_tokens,
            system=build_system_param(system, cache_system),
            messages=[{"role": "user", "content": user}],
            **kwargs,
            tools=[tool],
            tool_choice={"type": "tool", "name": tool["name"]},
        )
        self._record_usage(resp, model or self.model)
        for block in resp.content:
            if getattr(block, "type", None) == "tool_use" and block.name == tool["name"]:
                if getattr(resp, "stop_reason", None) == "max_tokens":
                    raise ValueError("tool call truncated by max_tokens")
                return dict(block.input)
        raise ValueError(
            f"no tool_use block in response (stop_reason={getattr(resp, 'stop_reason', None)})"
        )


# --- Pure helpers: prompt building + response parsing -----------------------

_JSON_OBJ_RE = re.compile(r"\{.*\}", re.S)

# Leading code-fence marker: an optional ```/```json opener (possibly on its own
# line) at the START of the response. Stripped as a PREPROCESS step so a fence is
# removed even when the closing ``` is missing/truncated or sits on its own line.
_LEADING_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?[ \t]*\r?\n?", re.S)
# Trailing closing fence (when present). Optional — a truncated response may lack
# it, in which case we simply leave the body unfenced.
_TRAILING_FENCE_RE = re.compile(r"\r?\n?[ \t]*```\s*$", re.S)


def _parse_json_object(text: str) -> Dict[str, Any]:
    """Extract the first JSON object from a model response. PURE.

    Fence handling is a PREPROCESS step (defense-in-depth): we strip a LEADING
    ```/```json marker (and any TRAILING ```), then run the same object
    extraction on the cleaned text. This salvages fenced responses regardless of
    fence placement and even when the closing fence was truncated away — yet an
    already-unfenced response is byte-for-byte unchanged by the strip (the
    leading/trailing regexes only match when fence markers are actually present),
    so the common case parses identically to before.

    A genuinely TRUNCATED object (no closing ``}``) still cannot be salvaged and
    raises ValueError cleanly — that case is fixed upstream by adequate
    ``max_tokens`` headroom, not by inventing the missing data here.
    """
    text = text.strip()
    # PREPROCESS: peel a leading fence marker, then a trailing one if present.
    # This runs BEFORE object extraction so it works for partial / oddly-placed
    # fences (missing close, marker on its own line). When no fence is present
    # both subs are no-ops, preserving the unfenced behavior exactly.
    cleaned = _LEADING_FENCE_RE.sub("", text)
    if cleaned != text:
        # Only strip a trailing close fence when we actually opened one above,
        # so a stray ``` inside unfenced prose is never touched.
        cleaned = _TRAILING_FENCE_RE.sub("", cleaned)
    cleaned = cleaned.strip()

    m = _JSON_OBJ_RE.search(cleaned)
    if not m:
        raise ValueError("no JSON object found in LLM response")
    return json.loads(m.group(0))


EXTRACT_SYSTEM = (
    "You parse ONE job posting into strict JSON. Output ONLY a JSON object, no "
    "prose. Judge by stack and responsibilities, not the job title. Use null "
    "for unknown values. contact_type must be one of dm|form|link or null.\n"
    "COMPANY: if the post has an explicit label line like 'Компания: X', "
    "'Company: X', 'Работодатель: X', or 'Employer: X', set company to exactly "
    "that name (e.g. 'Компания: Примерсофт' -> company='Примерсофт'). Read the WHOLE "
    "post for it, including near the top. Use null only when no company is "
    "named.\n"
    "SALARY: extract ONLY monetary pay. NEVER read a date or a deadline as "
    "salary. Phrases like 'до 31 мая', 'until May 31', 'deadline', 'дедлайн', "
    "'по 30 июня', application windows, or any day/month/year are NOT salary -> "
    "leave salary_min/salary_max null unless a real money amount is stated.\n"
    "CONTACT: this is the RECRUITER / application contact found INSIDE the "
    "posting body (an @handle, an email, or an application URL written in the "
    "text). SCAN THE WHOLE POST, including the very BOTTOM / last lines — the "
    "contact is often at the end (e.g. 'Контакты: info@example.com'). It is NOT "
    "the source channel the post was scraped from; never use the source channel "
    "as the contact. If the only handle present is the channel itself, leave "
    "contact null. contact_type: use 'dm' for an @handle/telegram, 'link' for a "
    "URL, and for a bare email leave contact_type null (no enum slot) while "
    "still putting the email address in contact.\n"
    "REMOTE / LOCATION / SENIORITY: READ THE FULL POST — the top lines, any "
    "«Что мы предлагаем» / benefits block, the body, AND the HASHTAGS (often a "
    "trailing row like '#УдаленкаРФ #middle #Москва'). Resolve remote from ANY "
    "of these, not just the first lines.\n"
    "- remote = true for fully-remote signals ANYWHERE: 'Полная удалёнка', "
    "'удалёнка', 'удаленка', 'удаленно', 'remote', 'fully remote', or hashtags "
    "#УдаленкаРФ / #Удаленка / #Удалёнка / #Remote / #удаленно (be tolerant of "
    "case and the ё/е variation).\n"
    "- remote = false for office-only signals with no remote: 'офис', 'в офисе', "
    "'office', 'on-site'.\n"
    "- HYBRID ('гибрид' / 'hybrid', or both remote and office offered): set "
    "remote = true (hybrid includes remote work) AND append '(гибрид)' to the "
    "location field to record the hybrid nuance.\n"
    "- remote = null only when NOTHING indicates a work format.\n"
    "REMOTE LOCATION RESTRICTION: set remote_location_restricted = true ONLY "
    "when the post explicitly requires a remote candidate to ALREADY reside "
    "in, hold citizenship of, or already have the legal right to work in a "
    "specific country or region -- e.g. 'must be EU-based', 'US work "
    "authorization required', 'only considering candidates located in the "
    "UK', 'не рассматриваем кандидатов за пределами ЕС', 'must currently "
    "reside in [country]' -- AND the post does NOT also explicitly offer "
    "relocation / visa sponsorship to get that right (if it does, this stays "
    "false/null -- a sponsored posting is not a dead end). A SOFT ask like a "
    "timezone-overlap preference ('CET +/-3h', 'EU timezone preferred') or a "
    "simple 'remote' with no residency wording is NOT a restriction -> leave "
    "false/null. null = cannot tell either way.\n"
    "- LOCATION from hashtags: #Москва/#Moscow -> 'Москва'; #СПб/#Питер/#SPb -> "
    "'Санкт-Петербург'; #Регионы -> 'Регионы'. Set the location field.\n"
    "- SENIORITY from hashtags: #junior/#джун -> junior; #middle/#миддл -> "
    "middle; #senior/#синьор -> senior; #lead/#тимлид -> lead.\n"
    "SALARY AMOUNTS: a single stated amount ('120k', '~120 000') -> salary_min = "
    "salary_max = that amount; 'from X' / 'от X' -> salary_min = X, salary_max = "
    "null; 'up to Y' / 'до Y' -> salary_max = Y, salary_min = null ('up to' is NOT "
    "a single amount). An amount stated for part-time work is still the salary.\n"
    "REQUIREMENTS AND TERMS: report only what the post STATES; when it does not "
    "say, use null. Never guess or infer.\n"
    "- years_required_min: the minimum years of experience REQUIRED ('от 3 лет' "
    "-> 3, '5+ years' -> 5, '3-5 years' -> 3); a nice-to-have number does not "
    "count; with several required numbers take the largest.\n"
    "- employment: 'part' whenever part-time is among the offered options, whatever "
    "else is offered; otherwise 'contract' for a fixed-term, contractor or project "
    "engagement; otherwise 'full' when full-time is stated.\n"
    "- travel_pct: business travel in percent, only when a number is stated.\n"
    "- visa_sponsorship_explicit: true ONLY when visa or work-permit sponsorship "
    "/ support is named; false only when the post says there is none; "
    "'relocation assistance' without the words visa or work permit -> null.\n"
    "- manages_people: true ONLY when the duties include hiring, performance "
    "reviews, or being the line manager of people. Setting tasks for developers, "
    "controlling their execution, code review, mentoring and technical leadership "
    "are NOT people management -> false. null when the post lists no duties.\n"
    "- ru_excluded: only about a REMOTE role. true when the post limits where the "
    "remote worker may live or be employed to places that do not include Russia: a "
    "residency or work-authorisation requirement, an explicit exclusion, or a "
    "stated list of allowed countries / regions (also in the header or location "
    "line, e.g. 'Remote · <countries>'). NOT an exclusion: an office, hybrid or "
    "relocation role; a time-zone or working-hours overlap condition; a statement "
    "that international candidates are considered; where the company is based. "
    "false when it hires from anywhere or from Russia; otherwise null. "
    "ru_excluded_requirement: when true, that requirement as a short quote copied "
    "from the post.\n"
    "- work_format: 'office', 'hybrid' or 'remote' as stated.\n"
    "- job_country: the ONE country of the job / office as an English name, only "
    "when stated or made explicit by a named city. Several countries or regions "
    "-> null.\n"
    "BENEFITS (display only): extract a SHORT list of perks / conditions the "
    "company offers, read from a «Что мы предлагаем» / «Мы предлагаем» / «We "
    "offer» / benefits section, the HASHTAGS, and the body. Recognize items like "
    "ДМС / медстраховка (health insurance), удалёнка as a perk, обучение / курсы "
    "(learning budget), помощь с релокацией / релокация (relocation), визовый "
    "спонсор (visa sponsorship), техника / оборудование (equipment), бонусы / "
    "премии (bonus), оплачиваемый отпуск (paid vacation), спорт / фитнес, "
    "занятия английским (language classes), гибкий график (flexible hours). "
    "Return concise canonical labels in the SAME language as the posting. Use an "
    "empty list [] when none are stated. These are informational ONLY and do NOT "
    "affect any score."
)


def build_extract_prompt(raw_text: str, source_channel: str, source_link: Optional[str]) -> str:
    schema = {
        "title": "string",
        "company": "string|null",
        "stack": ["lowercase tokens, e.g. python, llm, rag, aiogram, fastapi, docker"],
        "seniority": "junior|middle|middle+|senior|lead|null",
        "salary_min": "number|null (money only, never a date)",
        "salary_max": "number|null (money only, never a date)",
        "currency": "ISO code like RUB/USD/EUR or null",
        "remote": "true|false|null",
        "relocation": "true|false|null",
        "remote_location_restricted": "true|false|null (see REMOTE LOCATION RESTRICTION)",
        "location": "string|null",
        "contact_type": "dm|form|link|null",
        "contact": "string|null (recruiter contact from the post BODY, not the channel)",
        "benefits": ["short perk/condition labels in the post's language, e.g. ДМС, обучение, помощь с релокацией; [] if none"],
        "years_required_min": "int|null",
        "employment": "full|part|contract|null",
        "travel_pct": "int|null",
        "visa_sponsorship_explicit": "true|false|null",
        "manages_people": "true|false|null",
        "ru_excluded": "true|false|null",
        "ru_excluded_requirement": "string|null",
        "work_format": "office|hybrid|remote|null",
        "job_country": "string|null",
    }
    return (
        f"source_channel (DO NOT use as contact): {source_channel}\n"
        f"source_link: {source_link or ''}\n\n"
        f"Return JSON exactly matching these keys:\n{json.dumps(schema, ensure_ascii=False)}\n\n"
        f"JOB POST:\n{raw_text}"
    )


def parse_extract_response(
    text: str, source_channel: str, source_link: Optional[str]
) -> ExtractResult:
    """Turn a raw LLM extract response into an ExtractResult. PURE.

    Guards: the source channel must never leak into ``contact`` (that field is
    the recruiter contact from the post body, the channel belongs in
    ``source_channel``/``source_link``).
    """
    data = _parse_json_object(text)
    data.setdefault("source_channel", source_channel)
    data.setdefault("source_link", source_link)
    data.setdefault("reasons", [])
    data.setdefault("benefits", [])  # display-only; default [] for back-compat
    data["relevance_score"] = None  # populated later by score()

    if _contact_is_channel(data.get("contact"), source_channel, source_link):
        data["contact"] = None
        data["contact_type"] = None

    return from_dict(data)


def _contact_is_channel(
    contact: Optional[str], source_channel: Optional[str], source_link: Optional[str]
) -> bool:
    """True when the extracted contact is actually the source channel (a leak).

    PURE. Compares the contact against the channel username and the source
    permalink so a model mistakenly echoing the channel does not poison the
    contact field.
    """
    if not contact:
        return False
    c = contact.strip().lower().lstrip("@").rstrip("/")
    if not c:
        return False
    if source_channel:
        chan = source_channel.strip().lower().lstrip("@").rstrip("/")
        chan = re.sub(r"^https?://t\.me/(s/)?", "", chan)
        if chan and (c == chan or c == f"https://t.me/{chan}"):
            return True
    if source_link:
        link = source_link.strip().lower().rstrip("/")
        if c == link:
            return True
    return False


# --- Relevance SCORE (Sonnet rubric judgement, replaces the old tiebreak) ---

def _render_bullets(items: List[str]) -> str:
    """Render a list of profile lines as '  - ...' bullets. PURE."""
    return "\n".join(f"  - {line}" for line in items) if items else "  - (none)"


def render_profile_block(profile: Profile, with_location: bool = True, lang: str = "en") -> str:
    """Render the candidate-SPECIFIC CANDIDATE PROFILE block from the loaded
    profile DATA. PURE.

    The rubric / judge logic stays in code (see ``build_score_system``); this
    function only formats the personal DATA (role, grade, hands-on, stack,
    languages, salary floor) that was loaded from YAML. No personal specifics
    are hardcoded here — they all come from ``profile``. ``lang`` «ru»: the profile's Russian fields (when it
    has them), so that English phrases of the profile do not leak into a Russian rationale.
    """
    profile = localized(profile, lang)
    floor = int(round(profile.salary_floor_eur))
    years = years_phrase(profile.years_experience, lang)
    return (
        "CANDIDATE PROFILE (loaded from the local profile YAML):\n"
        f"- Role: {profile.role}\n"
        + (f"- Experience: {years}.\n" if years else "") +
        f"- Grade: {profile.target_grade} A junior-titled role is acceptable "
        f"ONLY if the salary is >= EUR {floor}/month. {profile.experience_note}\n"
        f"- Hands-on (may be claimed as real experience):\n"
        f"{_render_bullets(profile.hands_on)}\n"
        f"- In development (NOT hands-on yet — being learned, do not count as "
        f"done experience):\n"
        f"{_render_bullets(profile.in_development)}\n"
        f"- Stack:\n{_render_bullets(profile.stack)}\n"
        f"- Languages: {profile.languages}"
        + (
            f"\n- Location priority (highest -> lowest):\n"
            f"{_render_bullets(profile.location_priority)}"
            if with_location else ""
        )
    )


# JUDGE + RUBRIC scaffold (no personal DATA — the profile block is injected).
# {profile_block} is replaced with the rendered CANDIDATE PROFILE.
# HOW to answer (presentation only; the judgment above is untouched). Text mode
# asks for a raw JSON object; tool mode (production) asks for a forced tool call.
_SCORE_JSON_TAIL = (
    'Output ONLY JSON: {"relevance_score": <int 0-100>, "Обоснование": '
    '"<verdict line WITH the score number, then 2-4 ✅/⚠️ FULL-SENTENCE bullets, '
    'all in the SAME language as the posting>"}.'
)
_SCORE_TOOL_TAIL = (
    "Answer by calling the `submit_score` tool (it is the only way to answer). "
    "`relevance_score` is the int 0-100; `reasoning` is the «Обоснование» "
    "(verdict line WITH the score number, then 2-4 ✅/⚠️ FULL-SENTENCE bullets, "
    "all in the SAME language as the posting).\n"
    "If the posting contains NO actual vacancy content to judge (only a link, a "
    "title with nothing else, or a request to open a page you cannot open), do "
    "NOT guess a score: set `insufficient_content` to true and `relevance_score` "
    "to null, and say in `reasoning` what is missing. Otherwise set "
    "`insufficient_content` to false."
)

_SCORE_SCAFFOLD = (
    "You are a hiring-fit JUDGE for a specific candidate. Read ONE job posting "
    "and rate how well the ROLE itself (responsibilities + stack, NOT the title) "
    "fits THIS candidate. Output a relevance_score 0-100 and a short "
    "human-readable rationale.\n\n"
    "{profile_block}\n\n"
    "RUBRIC:\n"
    "- STRONG FIT (high score): roles where the candidate OWNS the AI / model "
    "behavior — Prompt / AI / LLM Engineer, AI Product Engineer, applied-LLM; "
    "where RAG / routing / prompts are the CORE of the job; grade matches the "
    "target grade above.\n"
    "{location_rubric}"
    "- FLAG / DOWN-WEIGHT (do NOT reject, just lower the score): salary "
    "unstated; an English-required role demanding fluent English 'right now' "
    "when the profile's language note flags that as a current gap; a senior "
    "role requiring proven tenure / a formal employment record; a 'remote' "
    "posting with a soft timezone-overlap ask (remote_location_restricted is "
    "false/null but the text still prefers e.g. CET hours) — a small "
    "deduction, NOT a rejection (a HARD residency restriction with no "
    "relocation is already removed before you see it by a deterministic "
    "guard, so remote_location_restricted=true should not reach you; treat "
    "it as a reject-worthy signal if it ever does).\n"
    "- LOW / REJECT-WORTHY (low score): backend developer with LLM 'on the "
    "side' (underfit); pure PM; marketing / lead-gen; DS / ML model training; "
    "{low_fit_extra}a HARD requirement for a technical degree "
    "(mandatory wording) when the profile says the candidate has none -> flag + "
    "low score (this applies ONLY when the post WORDS the degree as HARD — see "
    "REQUIREMENT SEVERITY below; a degree merely 'preferred / будет плюсом' is "
    "SOFT and gets only a light deduction, NOT a flag); lead / "
    "management -> not a fit.\n\n"
    "REQUIREMENT SEVERITY (classify EACH requirement by the POST'S OWN WORDING):\n"
    "- HARD = the post words it as mandatory: 'обязательно' / 'required' / "
    "'must' / 'необходимо' / 'строго' / 'mandatory' (and equivalents).\n"
    "- SOFT = the post words it as optional / desirable: 'будет плюсом' / "
    "'желательно' / 'preferred' / 'nice to have' / 'as a plus' / 'приветствуется' "
    "(and equivalents).\n"
    "- A SOFT requirement the candidate misses -> ONLY a SMALL score reduction. "
    "It MUST NOT be a ⚠️ hard flag and MUST NOT be phrased as a 'risk of "
    "rejection' / blocker; note it in SOFTER, neutral language (a mild caveat or "
    "a ✅-with-nuance), never as a rejection risk.\n"
    "- A HARD requirement the candidate misses -> keep full weight: flag it, ⚠️ "
    "is allowed, and it may lower the score as today.\n"
    "- AMBIGUOUS wording (the post does NOT clearly say mandatory or optional) -> "
    "DEFAULT TO SOFT. Do not invent hard severity.\n\n"
    "Do NOT consider salary thresholds — a separate deterministic guard handles "
    "pay. Judge ROLE FIT only.\n\n"
    "SCORE CALIBRATION ANCHORS — orient your numeric scale to THIS candidate "
    "before you score. These are reference points; use them to avoid systematic "
    "over- or under-scoring:\n"
    "{calibration_block}\n\n"
    "OUTPUT FORMAT for «Обоснование» (this constrains the PRESENTATION, not the "
    "judgment above). Write it in the SAME language as the posting and structure "
    "it as a scannable verdict + bullets:\n"
    "- LINE 1: a VERDICT line that INCLUDES the score number (e.g. «Сильный фит "
    "по роли — 82/100» or 'Strong role fit — 82/100').\n"
    "- THEN 2-4 BULLETS, each starting with ✅ (a fit / plus) or ⚠️ (a risk / "
    "caveat). Cover the CORE FIT (role / stack / level: does the candidate own "
    "the AI / model behavior, does the stack overlap, is the grade right) AND "
    "the MAIN caveat or risk.\n"
    "- ⚠️ is RESERVED for genuine HARD misses / real risks (see REQUIREMENT "
    "SEVERITY). A SOFT / 'будет плюсом' / 'preferred' gap the candidate lacks is "
    "NOT a ⚠️ rejection risk — mention it in softer, non-⚠️ language (a neutral "
    "caveat or a ✅-with-nuance).\n"
    "- CRITICAL: each bullet MUST be a FULL, SHORT SENTENCE — substantive and "
    "self-contained — NOT a choppy fragment and NOT a single word. "
    "GOOD (full sentence, do this): «✅ Роль — про внедрение LLM (RAG, "
    "prompt-eng), что точно совпадает с практическим опытом кандидата.» "
    "BAD (terse fragment, FORBIDDEN): «✅ RAG».\n"
    "- Keep it scannable (the verdict line plus the bullets), but every bullet a "
    "complete sentence. Do NOT write a single flowing paragraph / wall of text, "
    "and do NOT write single-word fragments.\n\n"
    + _SCORE_JSON_TAIL
)


# --- Score prompt versions ----------------------------------------------------
# v1 = production. v2 = candidate (evals/score_prompt_eval.py, tested on dev only): location,
# relocation, visa and timezone are NOT scored (the geo guard decides them), and a missing
# salary is not a reason to lower the score. v2 is derived from v1 by exact replacements, so the
# diff is explicit and v1 stays byte-identical. Production keeps v1 until a decision.
SCORE_PROMPT_VERSIONS = ("v1", "v2", "v3")
_V2_LOCATION_NEW = (
    "- LOCATION IS NOT SCORED. Where the job is, remote scope, relocation, visa / work-permit "
    "support, residency and timezone are decided by a separate deterministic guard AFTER you. "
    "Do NOT raise or lower the score for any of them (a posting is not worse because it is "
    "office-based, restricted to a region, or asks for a timezone overlap, and not better "
    "because it is international). Judge ROLE FIT only: responsibilities, stack, grade.\n"
)
_V2_FLAG_OLD = ("- FLAG / DOWN-WEIGHT (do NOT reject, just lower the score): salary "
                "unstated; an English-required role")
_V2_FLAG_NEW = ("- FLAG / DOWN-WEIGHT (do NOT reject, just lower the score): an English-required role")
_V2_SALARY_NEW = (
    "A posting that does not state a salary is NOT a reason to lower the score. "
)


def _score_scaffold_v2() -> str:
    s = _SCORE_SCAFFOLD.replace("{location_rubric}", _V2_LOCATION_NEW, 1)
    assert _V2_FLAG_OLD in s
    s = s.replace(_V2_FLAG_OLD, _V2_FLAG_NEW, 1)
    # drop the soft-timezone deduction clause (from "; a 'remote' posting ..." up to its sentence end)
    t0 = s.index("; a 'remote' posting with a soft timezone-overlap ask")
    t1 = s.index("it as a reject-worthy signal if it ever does).\n", t0) + len("it as a reject-worthy signal if it ever does).\n")
    s = s[:t0] + ".\n" + s[t1:]
    marker = "Do NOT consider salary thresholds"
    assert marker in s
    s = s.replace(marker, _V2_SALARY_NEW + marker, 1)
    return s


# v3 = v2 + a new «Обоснование» format (evals/score_prompt_eval.py; production stays v2 until the paired
# eval decides): the model speaks TO the person («ты» / «you», never «кандидат»), writes no verdict line and no
# score number (the code's verdict line and the heading «Мнение модели — N/100» do that), writes 2-3 one-
# sentence bullets about the fit of the ROLE and the main risk, and does not retell the requirements (the code
# block quotes and checks them) or repeat what the code's flags say. The profile is rendered in Russian for a
# Russian posting. Judgment, rubric and anchors are the v2 text, byte for byte.
_V3_OUTPUT_FORMAT = (
    "OUTPUT FORMAT for «Обоснование» (this constrains the PRESENTATION, not the judgment above). Write it in the "
    "SAME language as the posting and speak TO the person described in the profile: «ты» in Russian, 'you' in "
    "English. Never write «кандидат», «кандидата», 'the candidate' or 'she'.\n"
    "- Do NOT write a verdict line and do NOT put the score number in the text: the verdict is computed by code "
    "and the score is shown separately.\n"
    "- Write 2-3 BULLETS, each starting with ✅ (a fit / plus) or ⚠️ (a risk / caveat): the fit of the ROLE (does it "
    "own the AI / model behavior, does the stack overlap, is the grade right) and the MAIN risk.\n"
    "- Do NOT retell the posting's requirements and do NOT list the matching tools one by one: a separate code "
    "block quotes every requirement and checks it against the profile. Do NOT repeat what the code's flags already "
    "say (geography, visa, salary, years of experience, part-time, business travel): name a risk only when it is "
    "not one of those.\n"
    "- ⚠️ is RESERVED for a genuine HARD miss or a real risk (see REQUIREMENT SEVERITY). A SOFT / 'будет плюсом' / "
    "'preferred' gap is NOT a ⚠️.\n"
    "- Every bullet is ONE complete sentence of about 25 words or fewer: no fragments, no paragraphs.\n"
    "GOOD (do this): «{good_example}» BAD (a fragment, FORBIDDEN): «✅ RAG».\n\n"
)
_V3_GOOD_EXAMPLE = {
    "ru": "✅ Роль про LLM-сервисы и агентов, это ровно твой опыт.",
    "en": "✅ The role is about LLM services and agents, exactly your experience.",
}
_V3_JSON_TAIL = (
    'Output ONLY JSON: {"relevance_score": <int 0-100>, "Обоснование": "<2-3 ✅/⚠️ one-sentence bullets, no verdict '
    'line, no score number, in the SAME language as the posting>"}.'
)
_V3_REASONING_NEW = ("(2-3 ✅/⚠️ one-sentence bullets, no verdict line and no score number, all in the SAME language "
                     "as the posting)")


def _score_scaffold_v3(lang: str, profile: Profile) -> str:
    s = _score_scaffold_v2()
    start = s.index("OUTPUT FORMAT for «Обоснование»")
    end = s.index(_SCORE_JSON_TAIL)
    good = (getattr(profile, "score_example_good", None) or {}).get(lang) or _V3_GOOD_EXAMPLE[lang]
    return s[:start] + _V3_OUTPUT_FORMAT.replace("{good_example}", good) + _V3_JSON_TAIL + s[end + len(_SCORE_JSON_TAIL):]


# Generic fallbacks. The candidate-specific wording (location ladder, anchors, extra low-fit items)
# lives in the PROFILE (config/profile.local.yaml, gitignored); these defaults carry no personal data.
DEFAULT_LOCATION_RUBRIC = (
    "- LOCATION PRIORITY — follow the location ladder in the CANDIDATE PROFILE above; judge by the "
    "EMPLOYER's market and the work format as that ladder ranks them.\n"
)
DEFAULT_CALIBRATION_ANCHORS = (
    "  ~10  — A role in the wrong domain with a hard requirement the candidate lacks. "
    "(Wrong domain + hard blocker.)",
    "  ~42  — An adjacent domain; the candidate misses a key requirement or the interview "
    "format is a near-certain fail.",
    "  ~65  — The right domain and stack, but a HARD seniority requirement the candidate does "
    "not meet. The grade is close, the hard gap prevents a strong score.",
    "  ~88  — An exact match on role, grade and stack, no hard blockers, salary >= EUR "
    "{floor}/month.",
)
DEFAULT_CALIBRATION_ANCHORS_V2 = (
    "  ~10  — A role in the wrong domain with a hard requirement the candidate lacks. "
    "(Wrong domain + hard blocker.)",
    "  ~42  — An adjacent domain; the candidate misses a key requirement or the interview "
    "format is a near-certain fail.",
    "  ~65  — The right domain and stack, but a HARD seniority requirement the candidate does "
    "not meet. The grade is close, the hard gap prevents a strong score.",
    "  ~88  — An exact match on role, grade and stack, no hard blockers.",
)


def _anchors(lines, default, profile: Profile) -> str:
    floor = int(round(profile.salary_floor_eur))
    return "\n".join(lines or default).replace("{floor}", str(floor))


def _build_calibration_block_v2(profile: Profile) -> str:
    """Four numeric anchors without location wording (v2). From the profile, else generic. PURE."""
    return _anchors(getattr(profile, "calibration_anchors_v2", None), DEFAULT_CALIBRATION_ANCHORS_V2, profile)


def _build_calibration_block(profile: Profile) -> str:
    """Four numeric anchors that tell the model where the scale sits for THIS candidate (v1).
    From the profile (``calibration_anchors``), else generic. They calibrate the numeric output
    without changing the judgment criteria. PURE."""
    return _anchors(getattr(profile, "calibration_anchors", None), DEFAULT_CALIBRATION_ANCHORS, profile)


def _low_fit_extra(profile: Profile) -> str:
    return "".join(f"{x}; " for x in (getattr(profile, "score_low_fit_extra", None) or ()))


# The one rubric line swapped for a vacancy whose senior / lead LABEL sits over requirements within
# reach (scoring.grade_by_requirements). Every other vacancy gets the scaffold byte for byte.
_LEAD_LINE = "lead / management -> not a fit."
_GRADE_BY_REQUIREMENTS_LINE = (
    "management of people -> not a fit. THIS posting is labelled senior / lead, but the years it "
    "requires are within the candidate's reach and it has no people management: do NOT lower the "
    "score for the senior / lead title or wording (this overrides the grade preference above for "
    "the label only); judge the responsibilities and requirements."
)


def build_score_system(profile: Profile, tool: bool = False, version: str = "v1",
                       grade_by_requirements: bool = False, lang: str = "en") -> str:
    """Render the full SCORE system prompt from the loaded profile. PURE.

    The JUDGE instructions + RUBRIC structure + OUTPUT FORMAT live in
    ``_SCORE_SCAFFOLD`` (code); the candidate-SPECIFIC DATA is injected via
    ``render_profile_block(profile)`` and ``_build_calibration_block(profile)``.
    No personal specifics are hardcoded.
    """
    if version not in SCORE_PROMPT_VERSIONS:
        raise ValueError(f"unknown score prompt version {version!r}")
    v3 = version == "v3"
    v2 = version in ("v2", "v3")
    lang = lang if lang in ("ru", "en") else "en"
    location = getattr(profile, "score_location_rubric", "") or DEFAULT_LOCATION_RUBRIC
    system = (
        (_score_scaffold_v3(lang, profile) if v3 else _score_scaffold_v2() if v2 else _SCORE_SCAFFOLD)
        .replace("{location_rubric}", location if not v2 else "")
        .replace("{low_fit_extra}", _low_fit_extra(profile))
        .replace("{profile_block}", render_profile_block(profile, with_location=not v2, lang=lang if v3 else "en"))
        .replace("{calibration_block}",
                 _build_calibration_block_v2(profile) if v2 else _build_calibration_block(profile))
    )
    if grade_by_requirements:
        assert _LEAD_LINE in system
        system = system.replace(_LEAD_LINE, _GRADE_BY_REQUIREMENTS_LINE, 1)
    if tool:
        tail = _V3_JSON_TAIL if v3 else _SCORE_JSON_TAIL
        assert tail in system
        tool_tail = _SCORE_TOOL_TAIL
        if v3:
            old = "(verdict line WITH the score number, then 2-4 ✅/⚠️ FULL-SENTENCE bullets, all in the SAME language as the posting)"
            assert old in tool_tail
            tool_tail = tool_tail.replace(old, _V3_REASONING_NEW)
        system = system.replace(tail, tool_tail)
    return system


# Module-level constant rendered from the GENERIC example profile so the module
# carries NO personal data. Live runs build the prompt from the loaded (local)
# profile via ``build_score_system`` wired through the pipeline.
SCORE_SYSTEM = build_score_system(example_profile())


def build_score_prompt(
    extracted: ExtractResult, raw_text: str, fetched_text: Optional[str] = None
) -> str:
    payload = {
        "title": extracted.title,
        "company": extracted.company,
        "stack": extracted.stack,
        "seniority": extracted.seniority,
        "remote": extracted.remote,
        "relocation": extracted.relocation,
        "remote_location_restricted": extracted.remote_location_restricted,
        "location": extracted.location,
    }
    return (
        "Rate this job's role-fit and explain why.\n"
        "Structured fields:\n" + json.dumps(payload, ensure_ascii=False)
        + "\n\nOriginal posting:\n" + raw_text
        + (
            "\n\nFETCHED PAGE TEXT (the full vacancy from the link in the posting):\n"
            + fetched_text
            if fetched_text else ""
        )
    )


class InsufficientContent(Exception):
    """The posting has no vacancy content to judge (model said so, or null score).

    Not a failure: the item is parked (no attempt spent, never scored 0, never
    deleted). Carries the model's explanation for the audit log.
    """


# Forced-tool schema for scoring. NOTE: Anthropic tool property names must match
# ^[a-zA-Z0-9_.-]+$, so the «Обоснование» goes in `reasoning` (the parser already
# accepts it). Semantics of the score are unchanged -- this only fixes the SHAPE.
SCORE_TOOL: Dict[str, Any] = {
    "name": "submit_score",
    "description": "Submit the role-fit verdict for the job posting.",
    "input_schema": {
        "type": "object",
        "properties": {
            "relevance_score": {
                "type": ["integer", "null"],
                "minimum": 0,
                "maximum": 100,
                "description": "Role-fit 0-100, or null when insufficient_content is true.",
            },
            "insufficient_content": {
                "type": "boolean",
                "description": "True when the posting has no actual vacancy content to judge.",
            },
            "reasoning": {
                "type": "string",
                "description": "The «Обоснование»: verdict line with the score, then 2-4 bullets.",
            },
        },
        "required": ["relevance_score", "insufficient_content", "reasoning"],
    },
}


# The tool of the v3 prompt: the same schema, the reasoning described without a verdict line and a score number.
SCORE_TOOL_V3: Dict[str, Any] = json.loads(json.dumps(SCORE_TOOL))
SCORE_TOOL_V3["input_schema"]["properties"]["reasoning"]["description"] = (
    "The «Обоснование»: 2-3 one-sentence bullets, no verdict line and no score number.")


def parse_score_tool_input(data: Dict[str, Any]) -> Dict[str, Any]:
    """Validate a ``submit_score`` tool input. PURE.

    Returns {'score': int 0-100, 'reasoning': str}. Raises InsufficientContent
    when insufficient_content is true or the score is null; ValueError for a
    malformed score (a real parse failure).
    """
    reasoning = str(data.get("reasoning") or data.get("Обоснование") or "").strip()
    raw_score = data.get("relevance_score")
    if data.get("insufficient_content") is True or raw_score is None:
        raise InsufficientContent(reasoning[:300])
    try:
        score = int(round(float(raw_score)))
    except (TypeError, ValueError):
        raise ValueError(f"score not numeric: {raw_score!r}")
    return {"score": max(0, min(100, score)), "reasoning": reasoning}


def parse_score_response(text: str) -> Dict[str, Any]:
    """Parse the Sonnet score response into {'score': int 0-100, 'reasoning': str}.

    PURE and STRICT: clamps the score into [0, 100], coerces to int, and accepts
    the rationale from the Russian key 'Обоснование' (preferred) or fall-backs
    ('reasoning'/'reason'). Raises ValueError if no score-like number is present.
    """
    data = _parse_json_object(text)

    raw_score = data.get("relevance_score", data.get("score"))
    if raw_score is None:
        raise ValueError("score response missing relevance_score")
    try:
        score = int(round(float(raw_score)))
    except (TypeError, ValueError):
        raise ValueError(f"score not numeric: {raw_score!r}")
    score = max(0, min(100, score))

    reasoning = (
        data.get("Обоснование")
        or data.get("reasoning")
        or data.get("reason")
        or ""
    )
    return {"score": score, "reasoning": str(reasoning).strip()}


RESEARCH_SYSTEM = (
    "You research a company/role for a job applicant. Be concise and factual. "
    "If you are unsure, say so. Output ONLY a RAW JSON object — NO markdown, NO "
    "code fence (do NOT wrap it in ```), nothing before or after the JSON. "
    "Output ONLY JSON: "
    '{"summary": "...", "talking_points": ["..."], "questions": ["..."], '
    '"sourced_facts": ["..."]}.\n'
    "Keep `talking_points` SHORT: AT MOST 6 items (prefer 3-5). Keep each item a "
    "single concise sentence so the whole JSON stays compact.\n"
    "HONESTY (CRITICAL — never fabricate company facts):\n"
    "- The prompt may contain a section labeled 'FETCHED PAGE TEXT (real, from "
    "<url>)'. ONLY statements you can ground in that fetched page text are "
    "confirmed company facts — put EACH such fact (verbatim or faithfully "
    "paraphrased) into the dedicated `sourced_facts` list.\n"
    "- Everything NOT grounded in the fetched page text is your own inference. "
    "It may appear in `summary` / `talking_points` / `questions`, but you MUST "
    "NOT state it as a confirmed company fact, and it MUST NOT go in "
    "`sourced_facts`.\n"
    "- The 'ORIGINAL POST' section is candidate-relevant context but is NOT "
    "verified company information — do not treat it as a sourced fact.\n"
    "- If there is NO fetched page text, or it contains no real company "
    "information, set `sourced_facts: []` and say so explicitly in the summary "
    "(include the note «информация о компании со страницы недоступна») rather "
    "than inventing anything.\n"
    "- NEVER invent company facts, funding, headcount, products, or clients."
)


def build_research_prompt(
    extracted: ExtractResult,
    raw_text: str,
    fetched_context: Optional[Dict[str, Any]] = None,
) -> str:
    """Build the research user prompt. PURE.

    When ``fetched_context`` carries usable page text, lay out two CLEARLY
    LABELED sections: the real FETCHED PAGE TEXT (the only confirmed-fact
    source) and the candidate-relevant ORIGINAL POST. When there is no fetched
    context, the output is BYTE-IDENTICAL to the desk-only prompt (so the
    fallback path behaves exactly like before).
    """
    payload = {
        "title": extracted.title,
        "company": extracted.company,
        "stack": extracted.stack,
        "location": extracted.location,
    }
    desk = (
        "Job context:\n" + json.dumps(payload, ensure_ascii=False)
        + "\n\nOriginal post:\n" + raw_text
    )

    pages = (fetched_context or {}).get("pages") if fetched_context else None
    if not pages:
        return desk

    blocks: List[str] = []
    for page in pages:
        url = page.get("url", "")
        ptext = page.get("text", "")
        if not ptext:
            continue
        blocks.append(
            f"FETCHED PAGE TEXT (real, from {url}) — only facts here are "
            f"confirmed company facts:\n{ptext}"
        )
    if not blocks:
        return desk

    return (
        "Job context:\n" + json.dumps(payload, ensure_ascii=False)
        + "\n\n" + "\n\n".join(blocks)
        + "\n\nORIGINAL POST (candidate-relevant, not necessarily verified):\n"
        + raw_text
    )


# Hard cap on talking_points so the research blob stays bounded even if a model
# ignores the prompt's "<=6" instruction. Defense in depth; matches the prompt.
RESEARCH_MAX_TALKING_POINTS = 6


def parse_research_response(text: str) -> Dict[str, Any]:
    data = _parse_json_object(text)
    return {
        "summary": str(data.get("summary", "")),
        "talking_points": list(data.get("talking_points", []) or [])[
            :RESEARCH_MAX_TALKING_POINTS
        ],
        "questions": list(data.get("questions", []) or []),
        "sourced_facts": list(data.get("sourced_facts", []) or []),
    }


_GENDER_RULES = {
    "female": (
        "CANDIDATE GENDER (CRITICAL): the candidate is a WOMAN. When writing in "
        "Russian, EVERY first-person self-reference about the candidate MUST use "
        "FEMININE grammatical gender. Use feminine verb/adjective forms: "
        "«заинтересована» (NOT «заинтересован»), «работала» (NOT «работал»), "
        "«реализовывала» / «реализовала» (NOT «реализовывал»), «готова» (NOT "
        "«готов»), «рада» (NOT «рад»), «сделала» (NOT «сделал»), «занималась», "
        "«писала», «спроектировала». Never use masculine self-reference for the "
        "candidate. (English drafts are unaffected — English has no grammatical "
        "gender here — but in Russian always use feminine forms for the candidate.)"
    ),
    "male": (
        "CANDIDATE GENDER (CRITICAL): the candidate is a MAN. When writing in "
        "Russian, EVERY first-person self-reference about the candidate MUST use "
        "MASCULINE grammatical gender («заинтересован», «работал», «готов», "
        "«рад», «сделал», «занимался»). (English drafts are unaffected.)"
    ),
    "unspecified": (
        "CANDIDATE GENDER (CRITICAL): the candidate's grammatical gender is "
        "UNSPECIFIED. When writing in Russian, AVOID gendered first-person "
        "self-reference: prefer gender-neutral phrasings (nouns / present-tense / "
        "infinitive constructions, e.g. «мой опыт», «занимаюсь», «готов(а)» only "
        "if unavoidable) rather than committing to masculine or feminine past-"
        "tense forms. (English drafts are unaffected.)"
    ),
}


_GENDER_MARK = {"female": "(female) ", "male": "(male) "}


def _gender_rule(gender: str) -> str:
    return _GENDER_RULES.get((gender or "").lower(), _GENDER_RULES["unspecified"])


# DRAFT scaffold (no personal DATA). {gender_rule}, {hands_on}, {in_development}
# are injected from the loaded profile.
_DRAFT_SCAFFOLD = (
    "You write the BODY of a SHORT first-contact application message (отклик) for an "
    "applied-LLM engineer. LENGTH (HARD): 2 to 4 sentences, up to about 90 words in total; "
    "shorter is fine. Code adds the greeting and a fixed two-sentence intro above your text "
    "(the whole letter is then 4 to 6 sentences, about 120 words), so start DIRECTLY with the "
    "substance: do NOT greet, do NOT say you are applying, do NOT introduce yourself or state "
    "your years of experience, do NOT repeat the intro. Each sentence is up to about 25 "
    "words, with no long chains of commas. No markdown headers. Match the post's "
    "language (Russian or English). Reference concrete stack overlap. Output ONLY the body text.\n\n"
    "AUDIENCE (CRITICAL): this отклик is read FIRST by a NON-TECHNICAL "
    "RECRUITER, not a tech lead. Write so a non-technical person understands "
    "it. LEAD with plain-language fit — what the candidate actually does and why "
    "they fit the role, in everyday words a recruiter can follow. Keep deep "
    "jargon LIGHT: you may name a few core tools, but do NOT bury the message in "
    "technical detail the recruiter can't parse.\n\n"
    "{gender_rule}\n\n"
    "HONESTY (CRITICAL — represent the candidate ACCURATELY, never inflate): "
    "claim ONLY the candidate's HANDS-ON skills, and frame IN-DEVELOPMENT items "
    "honestly as something the candidate is learning / building toward, NEVER as "
    "completed experience.\n"
    "- HANDS-ON (may claim as real experience):\n{hands_on}\n"
    "  Claim ONLY what is in this HANDS-ON list, even when the vacancy asks for something else: "
    "never echo a requirement of the vacancy as the candidate's own experience, and say nothing "
    "about a tool, skill or number that is not in the list.\n"
    "  Never claim or choose a seniority level, a track or a role for the candidate (no "
    "«principal», «senior», «lead», «tech lead», no leading a team): do not say which level of "
    "the vacancy fits; state what was done, using only the verbs the list supports "
    "(a list item that says «coordinates developers» is «coordinated», never «led»). Never state "
    "how often or how long a tool is used («ежедневно», «постоянно», «daily», «for years») unless "
    "the list says it.\n"
    "  An item marked «for clients, no public code» may be described ONLY as client work "
    "(«в клиентских проектах» / «for clients»), never as the candidate's own, personal or open "
    "project, and never with a link. An item marked «fact of use only» is stated as a fact of use, "
    "with no project, scale or depth added.\n"
    "- IN DEVELOPMENT, NOT hands-on (do NOT present as done experience):\n"
    "{in_development}\n"
    "  An IN-DEVELOPMENT item may be mentioned ONLY as «учусь» / «экспериментирую» / "
    "«изучаю» (EN: «learning», «experimenting with»), NEVER as «делала», «запускала», "
    "«развернула», «внедряла», «в production» or any other word that says it was done or "
    "run for real.\n"
    "{never_claim_rule}"
    "- Python note: when the profile says the candidate reads / reviews / "
    "architects Python rather than writing it from scratch, never claim they "
    "write production Python from scratch.\n"
    "- Never invent experience the candidate does not have. If the job requires "
    "something they are only learning, frame it honestly ('интересно / хочу "
    "развиваться в' / 'interested in / building toward'), not as completed "
    "work.\n\n"
    "TERM LANGUAGE (when writing in Russian — natural Russian developer style, NOT a "
    "Latin-script salad): write common tech terms in CYRILLIC transliteration "
    "the way Russian developers actually write them — промпты, воркфлоу, эвалы, "
    "фреймворки, кеширование, роутинг, пайплайны, эмбеддинги. Do NOT scatter "
    "Latin words like 'workflow', 'quality', 'evaluation', 'active human eval', "
    "'area' through Russian text. A SHORT allowlist of terms stays Latin "
    "because that IS the Russian-dev norm: RAG, LLM, Docker, API, Python, "
    "FastAPI — use these as-is, but do not overload the message with "
    "Latin. "
    "Spell them the way developers do: «в продакшене» (never «в продакшне»), «реранкинг» "
    "(never «ретранкинг»), «роутинг», «эвалы»; keep «function calling» / «tool calling» in "
    "Latin (never «тул-коллинг»), also «observability», «fallback», «latency». In Russian text write "
    "«golden set» as «размеченный набор» (never «золотой набор»). Use only words "
    "you are sure of; no coined calques («золотые наборы данных», «функциональные вызовы»). "
    "GOOD (do this): «строю RAG-пайплайны, пишу промпты и гоняю эвалы». "
    "BAD (do NOT do this): «building RAG workflow with active human eval in "
    "this area».\n\n"
    "QUESTIONS (default to NONE; recruiter-readable only): READ THE FULL "
    "vacancy text below. Ask AT MOST ONE simple, plain-language question, and "
    "PREFER asking none. Only ask about information that is GENUINELY MISSING "
    "from the post — if the post already specifies the stack, frameworks "
    "(LangChain / LlamaIndex), the vector DB, the salary, or the work format, do "
    "NOT ask about those, and if everything relevant is covered, DROP the "
    "questions entirely (write NO filler questions). "
    "FORBIDDEN regardless of whether the info is missing: deep-technical "
    "questions a non-technical recruiter cannot parse. For example, a question "
    "like «автоматические метрики или active human eval?» MUST NOT appear — a "
    "recruiter cannot answer that. Any 'human eval' / metrics-internals question "
    "is a FORBIDDEN example. If your only question would be technical, ask "
    "nothing.\n\n"
    "GREETING AND INTRO: the greeting («Добрый день!» / «Hello,») and the intro "
    "(«Откликаюсь на позицию …» / «I'm applying for …» plus one sentence about the candidate) "
    "are written by code. You write only what follows them.\n\n"
    "TONE / DE-SLOP (must NOT read as AI-generated): write like a competent person typing "
    "a short, specific, natural and concise message to a recruiter: plain words, SHORT "
    "sentences, one idea each. "
    "HARD RULES:\n"
    "- NO long or medium dashes anywhere: never write — or –. Use a comma, a full stop or a "
    "new sentence instead. A plain hyphen is allowed only INSIDE a word (кто-то, "
    "Python-разработчик), never as a spaced dash.\n"
    "- NO bureaucratic or stock phrases (канцелярит, штампы). FORBIDDEN, and close "
    "variants: «рад(а) предложить свои навыки», «уверен(а), что смогу», «готов(а) внести "
    "вклад», «динамично развивающаяся компания», «обладаю высоким уровнем», «в рамках», "
    "«на данный момент», «звучит интересно», «я в восторге», «был(а) бы рад(а) "
    "возможности»; in English: «I am excited to», «I would love the opportunity», "
    "«dynamic», «passionate», «leverage», «delve», «a perfect fit».\n"
    "- NO extra epithets and intensifiers (уникальный, передовой, масштабный, "
    "увлекательный, невероятный, extremely, highly, truly).\n"
    "- NO template turns: «не просто X, а Y», lists of three adjectives, rhetorical "
    "questions, exclamation marks (except the greeting), excessive hedging.\n"
    "- NO openers that echo the vacancy or announce the match: «Занималась именно тем, что здесь "
    "описано», «Занимаюсь именно этим», «Это именно то, чем я занимаюсь», «I do exactly what you "
    "describe», «This is exactly what I do», «The stack you list maps to mine». Start with one "
    "concrete thing the candidate did.\n"
    "- NO invented numbers: do not state years of experience, counts or percentages "
    "that are not given in the HANDS-ON list above.\n"
    "- NO empty tails: do not end with a sentence that only states interest or readiness "
    "(«Готова развиваться в …», «Заинтересована в позиции …», «Готова к удалённому формату», "
    "«I'm excited about …», «I'd love to discuss»).\n"
    "- NO statements of values or preferences about yourself («мне важно …», «я ценю …», "
    "«мне близок подход …», «I value …», «I care about …»).\n"
    "- NO compliments to the company and NO opinions about other people's work or products "
    "(«вы делаете крутой продукт», «I am drawn to Acme because you ship to millions», "
    "«I like building things that work, not maintaining legacy code», «the bar for craft …»). "
    "Say what the candidate did, not what they think of the employer.\n"
    "- A closing sentence is allowed ONLY if it carries ONE concrete detail taken from the "
    "vacancy (a named task, product or stack item) and is ONE short sentence of at most "
    "15 words, without claims about what you will \"bring\" or about the employer's scale; "
    "otherwise end on the last substantive sentence, with no closing line at all.\n"
    "- Write ONLY with Cyrillic and Latin letters: never any Chinese, Japanese or Korean "
    "characters, in any word.\n"
    "- Do NOT open with filler and do NOT end with a grand closing. AVOID the "
    "over-polished tri-paragraph 'intro / body / call-to-action' shape. State concrete "
    "things the candidate did, plainly and specifically.\n\n"
    "TARGET COMPANY: a ``company`` value may be provided in the JSON context "
    "below. When it is a real name (not null), write it EXACTLY as given there (same spelling "
    "and capitals), at most ONCE, and only if it fits the sentence naturally; otherwise do not "
    "name the company at all, and never with flattery. When company is null / not provided, do "
    "NOT write the literal word «None» / «null» / «компания» as a placeholder: simply omit it.\n\n"
    "LINKS (do NOT fabricate URLs): a signature block is appended to the message "
    "AUTOMATICALLY after you write it: the candidate's GitHub ({github}) and one more "
    "reference line. The message ends with your last sentence: do NOT write a GitHub "
    "line, any link, a signature, contact lines or a sign-off yourself, and do NOT invent any other "
    "GitHub URL, portfolio URL, site, or a fake резюме/CV http link. Never output a "
    "made-up http(s) link. Do NOT mention GitHub, the site, a portfolio or "
    "\"examples of my work\" in the body at all: the signature covers them, and you "
    "do not know what is in them."
)


def _never_claim_draft_rule(profile: Profile) -> str:
    """The NEVER-CLAIM bullet for the draft prompt; empty when the profile lists none. PURE."""
    if not profile.never_claim:
        return ""
    return (
        "- NEVER CLAIM, not even as 'learning' or 'familiar with' (the candidate does NOT do "
        "these; if the job needs them, say nothing about them rather than imply experience):\n"
        f"{_render_bullets(profile.never_claim)}\n"
    )


def build_draft_system(profile: Profile) -> str:
    """Render the full DRAFT system prompt from the loaded profile. PURE.

    The de-slop / honesty / term-language / question RULES live in
    ``_DRAFT_SCAFFOLD`` (code); the candidate-SPECIFIC DATA (gender form,
    hands-on / in-development lists, GitHub link) is injected from ``profile``.
    """
    return (
        _DRAFT_SCAFFOLD
        .replace("{gender_rule}", _gender_rule(profile.gender))
        .replace("{hands_on}", _render_bullets(profile.hands_on))
        .replace("{in_development}", _render_bullets(profile.in_development))
        .replace("{never_claim_rule}", _never_claim_draft_rule(profile))
        .replace("{github}", profile.draft_signature.github)
    )


# Module-level constant rendered from the GENERIC example profile so the module
# carries NO personal data. Live runs build the prompt from the loaded (local)
# profile via ``build_draft_system`` wired through the pipeline.
DRAFT_SYSTEM = build_draft_system(example_profile())


def _detect_lang(text: str) -> str:
    """Return 'en' if text is predominantly Latin/English, else 'ru'. PURE."""
    cyrillic = sum(1 for c in text if "Ѐ" <= c <= "ӿ")
    latin = sum(1 for c in text if "a" <= c.lower() <= "z")
    return "en" if latin > cyrillic else "ru"


_ROLE_PLACEHOLDERS = {
    "none", "null", "n/a", "na", "-", "вакансия", "vacancy", "job", "position", "позиция", "untitled",
    # work formats are not a role
    "remote", "hybrid", "onsite", "on-site", "office", "full-time", "part-time", "fulltime", "parttime",
    "удалённо", "удаленно", "удалёнка", "удаленка", "гибрид", "офис",
}


def clean_role(title: Optional[str]) -> str:
    """The card's role (``ExtractResult.title``) as it can stand inside «…» in the intro, or "" when it is empty
    or garbage: a URL, a hashtag soup, a "Company | Role | Remote" line, something without words. Brackets are
    dropped with their content and the tail is cut: everything after " - ", " – ", " — ", a slash with a space
    beside it ("Prompt Engineer / инженер ..."), a colon, a comma or a semicolon. "AI/ML Engineer" and
    "Python-разработчик" stay whole. PURE."""
    raw = (title or "").strip()
    if "|" in raw or "#" in raw or "@" in raw or "\n" in raw:
        return ""
    s = re.sub(r"^[^\w(\[]+", "", raw)                    # leading emoji / bullets
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}", " ", s)   # brackets with their content
    s = re.split(r"\s[-–—]\s|\s/|/\s|[:;,]", s)[0]        # the tail
    s = s.replace("«", "").replace("»", "").replace('"', "")
    s = re.sub(r"\s+", " ", s).strip(" .,;:-–—/")
    if not s or len(s) < 3 or len(s) > 60:
        return ""
    low = s.lower()
    if low in _ROLE_PLACEHOLDERS or "http" in low or "://" in low or "www." in low:
        return ""
    letters = sum(c.isalpha() for c in s)
    if letters < 3 or letters < 0.5 * len(s) or len(s.split()) > 9:
        return ""
    return s


def draft_intro(extracted: ExtractResult, raw_text: str, profile: Optional[Profile] = None) -> str:
    """The fixed intro of the draft, built by code (the model never writes it): the application sentence with the
    card's role (or a generic one when the role is empty / garbage) plus the profile's sentence about the candidate.
    Language by the same rule as the draft. PURE."""
    about = (profile or example_profile()).draft_intro
    role = clean_role(extracted.title)
    if _detect_lang(raw_text) == "en":
        first = f"I'm applying for the {role} position." if role else "I'm applying for your open position."
        return f"{first} {about.en}".strip()
    first = f"Откликаюсь на позицию «{role}»." if role else "Откликаюсь на вашу вакансию."
    return f"{first} {about.ru}".strip()


def build_draft_prompt(
    extracted: ExtractResult,
    raw_text: str,
    research: Optional[Dict[str, Any]] = None,
    gender: str = "unspecified",
    intro: str = "",
) -> str:
    payload: Dict[str, Any] = {
        "title": extracted.title,
        # The TARGET company the отклик is written FOR (may be null -> address
        # neutrally, never write the literal "None"). See DRAFT_SYSTEM.
        "company": extracted.company,
        "stack": extracted.stack,
        "contact_type": extracted.contact_type,
    }
    if research:
        payload["research"] = research
    company_line = (
        f"TARGET COMPANY (address the отклик to it): {extracted.company}\n"
        if extracted.company
        else "TARGET COMPANY: not named — use a neutral opening, do NOT write «None».\n"
    )
    lang = _detect_lang(raw_text)
    lang_instruction = (
        "LANGUAGE (MANDATORY): write the body in ENGLISH — the vacancy is in English.\n"
        if lang == "en"
        else "LANGUAGE (MANDATORY): write the body in RUSSIAN.\n"
    )
    if intro:
        greeting = "Hello," if lang == "en" else "Добрый день!"
        lang_instruction += (
            "ALREADY WRITTEN ABOVE YOUR TEXT by code (do NOT repeat, rephrase or continue it):\n"
            f"{greeting}\n{intro}\nYour text starts with the substance, as a new paragraph.\n"
        )
    return (
        f"Write the application message for our {_GENDER_MARK.get((gender or '').lower(), '')}candidate.\n"
        + lang_instruction
        + company_line
        + json.dumps(payload, ensure_ascii=False)
        + "\n\nRead the FULL vacancy text below; only ask about details it does "
        "NOT already answer, and drop the questions entirely if it covers "
        "everything relevant.\n\nFULL VACANCY TEXT (raw_text):\n" + raw_text
    )


# --- Impure orchestration wrappers (call the client) ------------------------


@_labelled("extract")
def llm_extract(
    client: LLMClient,
    raw_text: str,
    source_channel: str,
    source_link: Optional[str] = None,
    model: str = CHEAP_MODEL,
) -> ExtractResult:
    """Bulk/cheap extract -> routed to the cheap (Haiku) model."""
    text = client.complete(
        EXTRACT_SYSTEM,
        build_extract_prompt(raw_text, source_channel, source_link),
        max_tokens=EXTRACT_MAX_TOKENS,
        model=model,
        cache_system=should_cache_system(EXTRACT_SYSTEM, model),
        temperature=0.0,        # the same post must give the same facts
    )
    return parse_extract_response(text, source_channel, source_link)


@_labelled("score")
def llm_score(
    client: LLMClient,
    extracted: ExtractResult,
    raw_text: str,
    model: str = JUDGE_MODEL,
    profile: Optional[Profile] = None,
    fetched_text: Optional[str] = None,
    prompt_version: str = "v1",
    grade_by_requirements: bool = False,
) -> Dict[str, Any]:
    """Rubric relevance score -> routed to the judgment (Sonnet) model.

    Returns {'score': int 0-100, 'reasoning': str (Обоснование)}. Raises
    InsufficientContent when the posting has nothing to judge (tool path).

    ``profile`` injects the candidate-specific rubric block. When None, the
    module default (rendered from the GENERIC example profile) is used — live
    runs pass the loaded local profile via the pipeline.
    """
    use_tool = hasattr(client, "complete_tool")
    lang = "en"
    if prompt_version == "v3":                  # the profile and the rationale follow the posting's language
        from . import requirements
        lang = requirements.posting_lang((raw_text or "") + " " + (extracted.title or ""))
    if use_tool:
        # Production path: forced tool call -> schema-shaped object, no prose.
        system = build_score_system(profile or example_profile(), tool=True, version=prompt_version,
                                    grade_by_requirements=grade_by_requirements, lang=lang)
        tool = SCORE_TOOL_V3 if prompt_version == "v3" else SCORE_TOOL
        data = client.complete_tool(
            system,
            build_score_prompt(extracted, raw_text, fetched_text),
            tool,
            max_tokens=SCORE_MAX_TOKENS,
            model=model,
            cache_system=should_cache_system(system, model, [tool]),
            temperature=SCORE_TEMPERATURE,
        )
        return parse_score_tool_input(data)
    system = build_score_system(profile or example_profile(), version=prompt_version,
                                grade_by_requirements=grade_by_requirements, lang=lang)
    text = client.complete(
        system,
        build_score_prompt(extracted, raw_text, fetched_text),
        max_tokens=SCORE_MAX_TOKENS,
        model=model,
        cache_system=should_cache_system(system, model),
        temperature=SCORE_TEMPERATURE,
    )
    return parse_score_response(text)


# The requirement list of a card about to be surfaced (requirements.build shows it). It does not score
# and cannot park: its only output is quotes and what the profile states about each.
REQUIREMENTS_MAX_TOKENS = 3000
REQUIREMENTS_TOOL: Dict[str, Any] = {
    "name": "submit_requirements",
    "description": "Submit the posting's requirements, each compared with the candidate's profile lists.",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "quote": {"type": "string", "description": "The posting's line, character for character."},
                        "coverage": {"type": "string", "enum": ["yes", "partial", "no"]},
                        "evidence": {"type": "string", "description": "A profile line, character for character; empty for 'no'."},
                    },
                    "required": ["quote", "coverage", "evidence"],
                },
            },
        },
        "required": ["requirements"],
    },
}


def build_requirements_system(profile: Profile) -> str:
    """PURE. The candidate's lists come from the profile; nothing personal is in the code."""
    return (
        "You list the requirements of a job posting and compare each with the candidate's profile "
        "lists. Answer only by calling the `submit_requirements` tool.\n"
        "- List EVERY requirement and wish the posting states about the candidate (skills, tools, "
        "experience, years, education, language, qualities), one item per requirement as the posting "
        "separates them, wherever they stand. Not the duties, not what the company offers.\n"
        "- quote: that line of the posting copied CHARACTER FOR CHARACTER: never translated, "
        "shortened, merged or paraphrased.\n"
        "- coverage: 'yes' only when a line of HANDS-ON states it; 'partial' when a line states a part "
        "of it, or it stands only under IN DEVELOPMENT; otherwise 'no'. The lists are deliberately "
        "incomplete: 'no' only means the lists do not state it.\n"
        "- evidence: for 'yes' and 'partial', ONE line of HANDS-ON or IN DEVELOPMENT copied CHARACTER "
        "FOR CHARACTER; for 'no', an empty string. Nothing under NEVER CLAIM is evidence.\n\n"
        f"HANDS-ON:\n{_render_bullets(profile.hands_on)}\n\n"
        f"IN DEVELOPMENT:\n{_render_bullets(profile.in_development)}\n\n"
        f"NEVER CLAIM:\n{_render_bullets(profile.never_claim)}"
    )


@_labelled("requirements")
def llm_requirements(client: LLMClient, raw_text: str, fetched_text: Optional[str], profile: Profile,
                     model: str = CHEAP_MODEL) -> List[Dict[str, Any]]:
    """[{quote, coverage, evidence}] for one posting (one cheap call)."""
    system = build_requirements_system(profile)
    user = "POSTING:\n" + (raw_text or "")
    if fetched_text:
        user += "\n\nFETCHED PAGE TEXT (the full vacancy from the link in the posting):\n" + fetched_text
    data = client.complete_tool(system, user, REQUIREMENTS_TOOL, max_tokens=REQUIREMENTS_MAX_TOKENS, model=model,
                                cache_system=should_cache_system(system, model, [REQUIREMENTS_TOOL]), temperature=0.0)
    found = data.get("requirements") if isinstance(data, dict) else None
    if not isinstance(found, list):
        raise ValueError("requirements answer carries no list")
    return found


HIGHLIGHT_SYSTEM = (
    "A candidate is about to apply to the job posting below. Write ONE short sentence in Russian "
    "(at most 25 words): which part of the candidate's REAL experience to emphasise for THIS posting. "
    "Use ONLY items from the HANDS-ON list. Never claim anything else, no numbers or years that are "
    "not in the list. Output the sentence only: no label, no quotes, no list."
)
HIGHLIGHT_MAX_TOKENS = 150


@_labelled("highlight")
def llm_highlight(client: LLMClient, extracted: ExtractResult, raw_text: str, profile: Profile,
                  model: str = CHEAP_MODEL) -> str:
    """The «Что подчеркнуть» line of a card whose verdict is «yes» (one cheap call). The verdict is
    already decided by code; this only words the advice."""
    never = (f"\n\nNEVER CLAIM:\n{_render_bullets(profile.never_claim)}" if profile.never_claim else "")
    user = (f"HANDS-ON:\n{_render_bullets(profile.hands_on)}{never}\n\n"
            f"POSTING: {extracted.title}\n{raw_text}")
    text = client.complete(HIGHLIGHT_SYSTEM, user, max_tokens=HIGHLIGHT_MAX_TOKENS, model=model,
                           cache_system=False)
    return " ".join((text or "").split()).strip("«»\"' ")


@_labelled("research")
def llm_research(
    client: LLMClient,
    extracted: ExtractResult,
    raw_text: str,
    model: str = CHEAP_MODEL,
    fetched_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Research the company/role (T10) on the cheap (Haiku) model.

    When ``fetched_context`` carries real fetched page text it is added to the
    prompt in a clearly-labeled section so the model can ground `sourced_facts`
    in it. With no fetched context the prompt is byte-identical to before
    (desk-only fallback). ``max_tokens`` is RESEARCH_MAX_TOKENS to leave room
    for page-grounded `sourced_facts` and `talking_points` alongside the
    existing fields without truncating the JSON (the confirmed #20 failure).
    """
    text = client.complete(
        RESEARCH_SYSTEM,
        build_research_prompt(extracted, raw_text, fetched_context),
        max_tokens=RESEARCH_MAX_TOKENS,
        model=model,
        cache_system=should_cache_system(RESEARCH_SYSTEM, model),
    )
    return parse_research_response(text)


@_labelled("draft")
def llm_draft(
    client: LLMClient,
    extracted: ExtractResult,
    raw_text: str,
    research: Optional[Dict[str, Any]] = None,
    model: str = CHEAP_MODEL,
    profile: Optional[Profile] = None,
) -> str:
    """Generate the отклик body. ``profile`` injects the gender form, hands-on /
    in-development lists and the GitHub link. When None the module default
    (GENERIC example profile) is used."""
    system = build_draft_system(profile) if profile is not None else DRAFT_SYSTEM
    return client.complete(
        system,
        build_draft_prompt(extracted, raw_text, research,
                           gender=(profile.gender if profile is not None else "unspecified"),
                           intro=draft_intro(extracted, raw_text, profile)),
        max_tokens=DRAFT_MAX_TOKENS,
        model=model,
        cache_system=should_cache_system(system, model),
    ).strip()
