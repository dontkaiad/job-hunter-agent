"""The posting's requirements, shown by code. PURE (no model, no DB).

A separate cheap call (llm.llm_requirements) only QUOTES every requirement and says whether the
profile lists state it. Everything the user reads is decided and written here:

1. the quote is found in the posting (exact substring after normalisation, no fuzzy matching);
2. how mandatory it is: a marker on the item itself, else the section heading, else the posting does
   not say;
3. «stated in the profile» is believed only when the evidence is a verbatim piece of a profile list
   and the tools named in the requirement are in the hands-on list.

The profile is deliberately incomplete and is not a measure of the candidate's skills: the text says
«not stated in the profile», never that the candidate lacks something.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

REQUIRED, OPTIONAL, UNKNOWN = "required", "optional", "unknown"
STATED, PARTIAL, NOT_STATED, UNCHECKED = "stated", "partial", "not_stated", "unchecked"
_PLUS, _OTHER = "plus", "other"          # heading kinds, besides REQUIRED

MIN_QUOTE_CHARS = 8          # shorter than this matches too many places
MAX_QUOTE_SHOWN = 160
MAX_BLOCK_CHARS = 1800       # the card (block + the model's opinion) goes into one Telegram message
MAX_CARD_CHARS = 3000
MIN_OPINION_CHARS = 400

# --- headings ----------------------------------------------------------------

_HEADINGS: Dict[str, Tuple[str, ...]] = {
    REQUIRED: (
        "требования к кандидату", "требования", "что ожидаем от кандидата", "что ожидаем от кандидатов",
        "что мы ожидаем", "что ожидаем", "мы ждём, что вы",
        "что нужно для позиции", "что нужно", "наши пожелания к кандидатам", "пожелания к кандидатам",
        "кто нам подходит", "requirements", "required", "what you'll need", "what you will need",
        "must-haves", "must-have", "must have", "what we look for", "about you",
    ),
    _PLUS: ("будет плюсом", "будет преимуществом", "nice-to-have", "nice to have", "desired", "preferred"),
    # these only END the section before them; their items get «the posting does not say»
    _OTHER: (
        "чем предстоит заниматься", "что предстоит делать", "чем вы будете заниматься", "что предстоит",
        "что важно", "ваши задачи", "какие задачи вас ждут", "вам предстоит", "задачи", "обязанности", "условия работы", "условия", "что мы предлагаем",
        "что предлагаем", "мы предлагаем", "стек", "дополнительные контакты", "контакт для отклика",
        "контакты", "о компании", "о роли", "о проекте", "формат работы", "формат", "зарплата", "локация",
        "location", "language", "compensation", "responsibilities", "what you will build",
        "what you'll build", "what you'll do", "what you will do", "what we offer", "benefits", "travel", "interview process", "the bar",
        "this role is not for", "in this role you will", "you might thrive in this role if you",
        "qualifications", "about us", "the role", "why join", "how we work", "how you work", "how to apply", "to apply",
    ),
}


def _phrase_re(phrase: str) -> "re.Pattern[str]":
    body = re.escape(phrase).replace("'", "['’]").replace(r"\ ", r"[ \t]+").replace("ё", "[её]")
    return re.compile(r"(?<![^\W_])(?<!-)" + body + r"(?![^\W_]|-)", re.IGNORECASE)    # «_» ends a word here


_HEADING_RES: Tuple[Tuple["re.Pattern[str]", str, str], ...] = tuple(
    (_phrase_re(p), kind, p)
    for p, kind in sorted(((p, k) for k, ps in _HEADINGS.items() for p in ps), key=lambda x: -len(x[0]))
)


def _is_heading(text: str, start: int, end: int, phrase: str) -> bool:
    """Is the phrase found at [start, end) a heading, not a word in a sentence? Flattened pages keep
    headings inside the paragraph, so a heading need not have a line of its own."""
    found = text[start:end]
    if not found[0].isupper():
        return False
    after = text[end:end + 80]
    if re.match(r"[ \t]*[:_]", after):
        return True
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line = text[line_start:len(text) if line_end < 0 else line_end]
    if re.sub(r"[\W_]+", "", line).casefold() == re.sub(r"[\W_]+", "", found).casefold():
        return True
    words = found.split()
    if len(words) >= 2 and all(w[0].isupper() for w in words):        # «Nice To Have», «What We Look For»
        return True
    follows = after.lstrip(" \t")[:1]
    if (len(words) >= 2 or "-" in found) and (follows.isupper() or follows.isdigit()):
        return True                                  # flat text: «Must-haves 5+ years», «Nice to have Experience»
    before = text[:start].rstrip(" \t")
    before_bare = re.sub(r"[^\w.!?…:/\n]+$", "", before)
    opens = not before_bare or before_bare[-1] in ".!?…:\n" or before_bare.endswith("//")
    rest = after.lstrip(" \t")
    return opens and (not rest or rest[0].isupper() or rest[0].isdigit() or rest[0] in "\n•-—–(" or rest.startswith("http"))


def find_headings(text: str) -> List[Dict[str, Any]]:
    """Headings of the posting in order: {start, end, kind, name (as written)}."""
    taken: List[Tuple[int, int]] = []
    out: List[Dict[str, Any]] = []
    for rx, kind, phrase in _HEADING_RES:                              # longest phrase first
        for m in rx.finditer(text):
            s, e = m.start(), m.end()
            if any(s < te and e > ts for ts, te in taken) or not _is_heading(text, s, e, phrase):
                continue
            taken.append((s, e))
            out.append({"start": s, "end": e, "kind": kind, "name": " ".join(text[s:e].split())})
    return sorted(out, key=lambda h: h["start"])


def _section_at(headings: Sequence[Dict[str, Any]], pos: int) -> Optional[Dict[str, Any]]:
    current = None
    for h in headings:
        if h["start"] > pos:
            break
        current = h
    return current


# --- finding the quote -------------------------------------------------------

_BULLETS = "•●▪■□◦‣∙·▶►✔✓☑✅❖➤→*➖➕"
_CHARS = {**dict.fromkeys("«»“”„", '"'), **dict.fromkeys("’‘ʼ`", "'"), **dict.fromkeys("–—−‑‒\u2010\u2015", "-"), "ё": "е"}


def _normalise(text: str) -> Tuple[str, List[int]]:
    """Case, ё, spaces and line breaks, quote / dash / apostrophe variants and list bullets made equal.
    Returns the normalised text and, for each of its characters, the index in the original."""
    out: List[str] = []
    index: List[int] = []
    line_start = True
    for i, char in enumerate(text):
        for c in unicodedata.normalize("NFKC", char).casefold():
            if c in "️​‌‍":
                continue
            c = _CHARS.get(c, c)
            if c == "\n":
                line_start, c = True, " "
            elif c in _BULLETS or (line_start and c == "-"):
                c = " "
            if c.isspace():
                if out and out[-1] != " ":
                    out.append(" ")
                    index.append(i)
                continue
            out.append(c)
            index.append(i)
            line_start = False
    return "".join(out).rstrip(), index


def _needle(quote: str) -> str:
    return _normalise(quote or "")[0].strip(" .;:,\"'")


def _spans(needle: str, text: str) -> List[Tuple[int, int]]:
    if not needle:
        return []
    hay, index = _normalise(text or "")
    spans = []
    pos = hay.find(needle)
    while pos >= 0:
        end = pos + len(needle)
        cut_left = pos > 0 and hay[pos - 1].isalnum() and needle[0].isalnum()
        cut_right = end < len(hay) and hay[end].isalnum() and needle[-1].isalnum()
        if not (cut_left or cut_right):
            spans.append((index[pos], index[end - 1] + 1))
        pos = hay.find(needle, pos + 1)
    return spans


def find_quote(quote: str, text: str) -> List[Tuple[int, int]]:
    """Every place [start, end) of ``text`` that reads as ``quote``. Whole words only; a quote shorter
    than MIN_QUOTE_CHARS matches too many places to be placed."""
    needle = _needle(quote)
    return _spans(needle, text) if len(needle) >= MIN_QUOTE_CHARS else []


# --- the item's own marker ---------------------------------------------------

_NOT_MANDATORY = re.compile(
    r"не\s+(?:является\s+|явля\w+\s+)?(?:строго\s+)?(?:обязател|необходим)|необязател|"
    r"\bnot\s+(?:strictly\s+)?(?:required|mandatory|necessary)\b", re.IGNORECASE)
_PLUS_MARK = re.compile(
    r"будет\s+(?:большим\s+)?(?:плюсом|преимуществом)|плюсом\s+будет|как\s+плюс|желательн|приветствуется|"
    r"\bpreferred\b|\bnice[- ]to[- ]have\b|\b(?:a|an)\s+(?:\w+\s+)?plus\b|\bbonus\b|\bdesired\b|\boptional\b",
    re.IGNORECASE)
_MANDATORY_MARK = re.compile(
    r"обязател|необходим|\bстрого\b|\brequired\b|\bmust\b|\bmandatory\b", re.IGNORECASE)
_ITEM_BREAK = ".!?;\n•●▪◦‣"


def _item_marker(text: str, start: int, end: int, headings: Sequence[Dict[str, Any]]) -> Optional[str]:
    """OPTIONAL / REQUIRED when the item itself says so. Words in parentheses do not count («(предпочтительно
    МГУ …)» is about universities) and neither do headings (those are the section)."""
    chars = list(text)
    for m in re.finditer(r"\([^()]*\)", text):
        chars[m.start():m.end()] = " " * (m.end() - m.start())
    for h in headings:
        chars[h["start"]:h["end"]] = " " * (h["end"] - h["start"])
    masked = "".join(chars)
    left = start
    while left > 0 and start - left < 40 and masked[left - 1] not in _ITEM_BREAK:
        left -= 1
    right = end
    while right < len(masked) and right - end < 60 and masked[right] not in _ITEM_BREAK:
        right += 1
    item = masked[left:right]
    if _NOT_MANDATORY.search(item) or _PLUS_MARK.search(item):
        return OPTIONAL
    return REQUIRED if _MANDATORY_MARK.search(item) else None


def classify(quote: str, texts: Sequence[Optional[str]]) -> Dict[str, Any]:
    """{found, severity: required|optional|unknown, source: item|section|None, heading, quote}.

    ``texts`` are the post and the fetched page; sections never run from one into the other. When the
    quote stands in several places, the one in a requirements section is read first."""
    places = []
    for order, text in enumerate(t for t in texts if t):
        headings = find_headings(text)
        for start, end in find_quote(quote, text):
            section = _section_at(headings, start)
            rank = {REQUIRED: 0, _PLUS: 1}.get(section["kind"] if section else None, 2)
            places.append((rank, order, start, end, text, headings, section))
    if not places:
        short = len(_needle(quote)) < MIN_QUOTE_CHARS and any(_spans(_needle(quote), t) for t in texts if t)
        return {"found": False, "short": short, "severity": UNKNOWN, "source": None, "heading": None,
                "quote": quote.strip()}
    _, _, start, end, text, headings, section = min(places, key=lambda p: p[:3])
    found = {"found": True, "quote": " ".join(text[start:end].split()), "heading": section["name"] if section else None}
    marker = _item_marker(text, start, end, headings)
    if marker:
        return {**found, "severity": marker, "source": "item"}
    kind = section["kind"] if section else None
    if kind == REQUIRED:
        return {**found, "severity": REQUIRED, "source": "section"}
    if kind == _PLUS:
        return {**found, "severity": OPTIONAL, "source": "section"}
    return {**found, "severity": UNKNOWN, "source": None}


# --- is it stated in the profile? --------------------------------------------

_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[+#]+|[.\-][A-Za-z0-9+#]+)*[+#]*")
_GENERIC = frozenset(
    "ai ml llm llms nlp api apis it b2b b2c saas paas mvp ui ux hr qa pm english russian senior middle junior lead "
    "engineer engineering developer remote office hybrid hands".split())
# a skills list cannot back a number of years or a diploma, nor their absence
_YEARS_OR_DEGREE = re.compile(
    r"\d+\s*(?:[-–—]\s*\d+\s*)?\+?\s*(?:лет|года|год\b|years?|yrs)|(?:высш\w+|техническ\w+)\s+(?:\w+\s+)?образовани|"
    r"\bдиплом|\bdegree\b|\bbachelor|\bmaster['’]s", re.IGNORECASE)


def tool_names(quote: str) -> List[str]:
    """The tools and technologies a requirement names, as far as spelling shows it: MCP, FastAPI, C++,
    Node.js, and a capitalised Latin word (Docker, Django) unless it merely opens the sentence."""
    cyrillic = bool(re.search("[а-яё]", quote or "", re.IGNORECASE))
    quote = re.sub(r"\b([A-Z]{2,})\s*\((?:[A-Z][a-z]+\s*){2,}\)", r"\1", quote or "")   # «MCP (Model Context Protocol)»
    names: List[str] = []
    for m in _LATIN.finditer(quote or ""):
        word = m.group(0).rstrip(".-")
        parts = word.split("-")
        if word.lower() in _GENERIC or (len(parts) > 1 and parts[0].lower() in _GENERIC and parts[-1].islower()):
            continue                                   # «LLM-based», «AI-powered»
        before = quote[:m.start()].rstrip()
        opens = not before or before[-1] in ".!?:;•—–-("
        if (sum(c.isupper() for c in word) >= 2 or any(c in "+#." or c.isdigit() for c in word)
                or (word[0].isupper() and (cyrillic or not opens))):
            names.append(word)
    return list(dict.fromkeys(names))


def _names_it(name: str, lines: Sequence[str]) -> bool:
    return bool(re.search(r"(?<![\w+#])" + re.escape(name) + r"(?![\w+#])", "\n".join(lines), re.IGNORECASE))


def in_profile(evidence: str, lines: Sequence[str]) -> bool:
    """Is ``evidence`` a verbatim piece (whole words) of one of the profile lines?"""
    needle = _needle(evidence)
    return len(needle) >= 2 and any(_spans(needle, line) for line in lines or [])


def check_coverage(coverage: Any, quote: str, evidence: str, hands_on: Sequence[str],
                   in_development: Sequence[str] = ()) -> str:
    """stated | partial | not_stated | unchecked. The model's «yes» is only ever lowered."""
    if _YEARS_OR_DEGREE.search(quote or ""):
        return UNCHECKED
    if coverage not in ("yes", "partial"):
        return NOT_STATED
    hands = in_profile(evidence, hands_on)
    if not (hands or in_profile(evidence, in_development)):
        return NOT_STATED
    names = tool_names(quote)
    absent = [n for n in names if not _names_it(n, hands_on)]
    if names and len(absent) == len(names):
        return NOT_STATED
    return PARTIAL if absent or coverage == "partial" or not hands else STATED


# --- the block the user reads ------------------------------------------------

_WORDS = {
    "ru": {
        "title": "Требования из вакансии:",
        (REQUIRED, "section"): "⚠️ Требуют (раздел «{heading}»): «{quote}»",
        (REQUIRED, "item"): "⚠️ Требуют (сказано в самом пункте): «{quote}»",
        (OPTIONAL, "section"): "➖ Не обязательное (раздел «{heading}»): «{quote}»",
        (OPTIONAL, "item"): "➖ Не обязательное (сказано в самом пункте): «{quote}»",
        (UNKNOWN, None): "❔ Насколько обязательно, в тексте не сказано: «{quote}»",
        "missing": "❔ В тексте не нашёл такой цитаты: «{quote}»",
        "short": "❔ Цитата слишком короткая, раздел не определяю: «{quote}»",
        NOT_STATED: " — в профиле не указано.", PARTIAL: " — в профиле указано частично.", UNCHECKED: ".", STATED: ".",
        "count": "✅ Указано в профиле: {n} из {m}.",
        "more": "…и ещё пунктов требований: {n}.",
        "opinion": "— Мнение модели (требования может смягчать) —",
    },
    "en": {
        "title": "Requirements in the posting:",
        (REQUIRED, "section"): "⚠️ Required (section “{heading}”): “{quote}”",
        (REQUIRED, "item"): "⚠️ Required (the item says so): “{quote}”",
        (OPTIONAL, "section"): "➖ Not mandatory (section “{heading}”): “{quote}”",
        (OPTIONAL, "item"): "➖ Not mandatory (the item says so): “{quote}”",
        (UNKNOWN, None): "❔ The posting does not say how mandatory: “{quote}”",
        "missing": "❔ This quote is not in the posting: “{quote}”",
        "short": "❔ Too short a quote to place in a section: “{quote}”",
        NOT_STATED: " — not stated in the profile.", PARTIAL: " — partly stated in the profile.", UNCHECKED: ".",
        STATED: ".",
        "count": "✅ Stated in the profile: {n} of {m}.",
        "more": "…and {n} more requirement lines.",
        "opinion": "— The model's opinion (may soften requirements) —",
    },
}


def posting_lang(text: str) -> str:
    """'ru' or 'en' for the templates. A Russian posting is full of Latin tool names, so a share of
    Cyrillic is enough."""
    cyrillic = sum(1 for c in text if "Ѐ" <= c <= "ӿ")
    latin = sum(1 for c in text if "a" <= c.lower() <= "z")
    return "ru" if cyrillic and cyrillic >= 0.2 * (cyrillic + latin) else "en"


def clip(text: str, limit: int) -> str:
    """``text`` within ``limit`` characters, cut at the end of a sentence or a clause when one stands in the
    second half, else between words, never inside one; a cut text ends with «…». PURE."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    window = text[:limit]                    # one more than fits before «…», to see where the last word ends
    for marks in (r"[.!?](?=\s)", r"[;:,)](?=\s)|\s[—–-](?=\s)", r"\s"):
        ends = [m.end() for m in re.finditer(marks, window) if m.end() <= limit - 1 + (marks == r"\s")]
        if ends and (marks == r"\s" or ends[-1] >= limit // 2):
            return window[:ends[-1]].rstrip(" .,;:—–-(") + "…"
    return "…"                               # one unbroken word longer than the limit: nothing whole to show


def build(answer: Any, texts: Sequence[Optional[str]], hands_on: Sequence[str],
          in_development: Sequence[str] = ()) -> Dict[str, Any]:
    """{block, items} from the model's list. ``block`` is None when there is nothing to show.

    Shown: every requirement the profile does not fully state, the mandatory ones first, then a count of
    the stated ones. A line never disappears silently: what does not fit is counted in «…и ещё N»."""
    items: List[Dict[str, Any]] = []
    seen = set()
    for r in answer if isinstance(answer, list) else []:
        if not isinstance(r, dict) or not str(r.get("quote") or "").strip():
            continue
        item = classify(str(r["quote"]), texts)
        key = _needle(item["quote"])
        if key in seen:
            continue
        seen.add(key)
        evidence = str(r.get("evidence") or "").strip()
        item.update(model_coverage=str(r.get("coverage") or ""), evidence=evidence,
                    evidence_found=in_profile(evidence, list(hands_on) + list(in_development)),
                    coverage=check_coverage(r.get("coverage"), item["quote"], evidence, hands_on, in_development))
        items.append(item)
    if not items:
        return {"block": None, "items": []}

    words = _WORDS[posting_lang("\n".join(t for t in texts if t))]
    severity = {REQUIRED: 0, OPTIONAL: 1, UNKNOWN: 2}
    coverage = {NOT_STATED: 0, PARTIAL: 1, UNCHECKED: 2, STATED: 3}
    open_items = sorted((i for i in items if i["coverage"] != STATED),
                        key=lambda i: (not i["found"], severity[i["severity"]], coverage[i["coverage"]]))

    def line(item: Dict[str, Any]) -> str:
        if item["found"]:
            template = words[(item["severity"], item["source"])]
        else:
            template = words["short" if item.get("short") else "missing"]
        quote = clip(item["quote"].strip(" .;:"), MAX_QUOTE_SHOWN)
        return template.format(heading=(item["heading"] or "").strip(" :_"), quote=quote) + words[item["coverage"]]

    def render(shown: int) -> str:
        lines = [words["title"]] + [line(i) for i in open_items[:shown]]
        if len(open_items) > shown:
            lines.append(words["more"].format(n=len(open_items) - shown))
        lines.append(words["count"].format(n=sum(i["coverage"] == STATED for i in items), m=len(items)))
        return "\n".join(lines)

    shown = len(open_items)
    block = render(shown)
    while len(block) > MAX_BLOCK_CHARS and shown:
        shown -= 1
        block = render(shown)
    return {"block": block, "items": items}


def with_opinion(block: Optional[str], opinion: Optional[str]) -> Optional[str]:
    """The code's block first, the model's own text below it under its own heading. Only the opinion is
    cut when both do not fit one message. Without a block the opinion is returned as it is."""
    if not block:
        return opinion
    if not opinion:
        return block
    words = _WORDS["en" if block.startswith(_WORDS["en"]["title"]) else "ru"]
    limit = max(MIN_OPINION_CHARS, MAX_CARD_CHARS - len(block))
    return f"{block}\n\n{words['opinion']}\n{clip(opinion, limit)}"
