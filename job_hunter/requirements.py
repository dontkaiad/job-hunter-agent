"""How mandatory a requirement is — decided here, in code, never by the model. PURE.

The scorer only QUOTES the requirements the candidate misses. For each quote:

1. find it in the posting (exact substring after normalisation, no fuzzy matching: a paraphrase
   must not pass);
2. a marker on the item itself («будет плюсом», «обязательно») wins;
3. otherwise the section it stands in: a requirements heading or a plus heading;
4. otherwise (another section, no headings) the posting does not say.

The text the user reads is rendered here too, so it carries no internal labels, and the free-text
sentences of the model that still judge severity are dropped (and returned, to be logged).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

REQUIRED, OPTIONAL, UNKNOWN = "required", "optional", "unknown"
_PLUS, _OTHER = "plus", "other"          # heading kinds, besides REQUIRED

MIN_QUOTE_CHARS = 8          # shorter than this matches too many places
MAX_QUOTE_SHOWN = 160
MAX_REASONING_CHARS = 2800   # the card goes into one Telegram message
MAX_FIT_SHOWN = 300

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


# --- the model's free text ---------------------------------------------------

# Judging how mandatory something is belongs to the code above: a sentence of the model that does it is
# dropped. Only the downplaying direction and the internal labels are listed.
_SEVERITY_TALK = re.compile(
    r"не\s+(?:\w+\s+)?критич|некритич|"
    r"не\s+(?:является\s+|жестк\w+\s+|жёстк\w+\s+|hard[- ]?)?блок|не\s+блокир|"
    r"не\s+треб(?:уется|ует|ующ)|не\s+(?:является\s+)?обязател|необязател|"
    r"(?:можно|может\s+быть|быстро|легко)\s+(?:быть\s+)?(?:осво|осваива|адаптир)|"
    r"осво\w+\s+(?:быстро|на\s+месте|на\s+ходу)|"
    r"мягк(?:ое|ий|ая|ие|им|о)\b|желательн|будет\s+плюсом|как\s+плюс|"
    r"\bnot\s+(?:a\s+)?(?:hard[- ])?(?:blocker|disqualifier)\b|\bnot\s+blocking\b|\bnon-?blocking\b|"
    r"\bnot\s+(?:strictly\s+)?(?:required|critical|mandatory|necessary)\b|"
    r"\b(?:does|do|did)(?:\s+not|n['’]t)\s+(?:require|demand)\b|"
    r"\bno\s+(?:\w+\s+){0,3}requirements?(?![\w-])|"
    r"\bnice[- ]to[- ]have\b|\bdesired\b|\boptional\b|\b(?:can|could)\s+be\s+learned\b|"
    r"\blearn(?:ed)?\s+on\s+the\s+job\b|\b(?:soft|hard)\s+requirement|"
    # «a soft expectation», «no hard blockers», «no formal degree or seniority proof required»
    r"\bsoft\s+(?:expectation|preference)|\bno\s+(?:[\w-]+\s+){0,2}blockers?\b|(?:нет|без)\s+(?:\w+\s+){0,2}блокер|"
    r"\bno\s+(?:[\w-]+\s+){0,6}(?:is\s+|are\s+)?required\b(?=\s*(?:$|[.;,)]))",
    re.IGNORECASE)
# «hard» / «soft» in Latin letters in any case are the prompt's internal labels («как hard», «HARD-секция»);
# «hard-coded» and «software» are not.
_LABELS = re.compile(r"(?<![A-Za-z-])(?:hard|soft)(?![A-Za-z]|-[A-Za-z])", re.IGNORECASE)


def severity_talk(sentence: str) -> Optional[str]:
    """The words that made ``sentence`` a severity claim, or None."""
    m = _SEVERITY_TALK.search(sentence or "") or _LABELS.search(sentence or "")
    return m.group(0) if m else None


# How the system works is not for the reader: guards, scoring rules, thresholds from the profile.
_INTERNAL_TALK = re.compile(
    r"\b(?:deterministic|separate)\s+(?:[\w-]+\s+){0,2}(?:guard|check|filter)\b|\b(?:geo|salary|location)[- ]guard|"
    r"\bdoes\s+not\s+affect\s+(?:[\w-]+\s+){0,2}scor|\bnot\s+scored\b|\brole[- ]fit\s+scoring\b|"
    r"\bprofile\s+(?:flags|floor|threshold)\b|\bsalary\s+floor\b|\bcandidate['’]s\s+floor\b|"
    r"детерминированн\w+\s+(?:гард|проверк)|гео[- ]?гард|отдельн\w+\s+(?:гард|проверк)|"
    r"не\s+влия\w+\s+на\s+скор|в\s+скор\w*\s+не\s+учит|минимальн\w+\s+порог|порог\w*\s+(?:из\s+)?(?:профил|зарплат)",
    re.IGNORECASE)


def internal_talk(sentence: str) -> Optional[str]:
    """The words that made ``sentence`` talk about the system's own mechanics, or None."""
    m = _INTERNAL_TALK.search(sentence or "")
    return m.group(0) if m else None


# --- the text the user reads -------------------------------------------------

_WORDS = {
    "ru": {
        (REQUIRED, "section"): "⚠️ Требуют (раздел «{heading}»): «{quote}».",
        (REQUIRED, "item"): "⚠️ Требуют (сказано в самом пункте): «{quote}».",
        (OPTIONAL, "section"): "➖ Не обязательное (раздел «{heading}»): «{quote}».",
        (OPTIONAL, "item"): "➖ Не обязательное (сказано в самом пункте): «{quote}».",
        (UNKNOWN, None): "❔ Насколько обязательно, в тексте не сказано: «{quote}».",
        "missing": "❔ В тексте не нашёл такой цитаты: «{quote}».",
        "short": "❔ Цитата слишком короткая, раздел не определяю: «{quote}».",
        "more": "…и ещё пунктов требований: {n}.",
        "verdict": ("Сильный фит по роли", "Хороший фит по роли", "Умеренный фит по роли", "Слабый фит по роли"),
    },
    "en": {
        (REQUIRED, "section"): "⚠️ Required (section “{heading}”): “{quote}”.",
        (REQUIRED, "item"): "⚠️ Required (the item says so): “{quote}”.",
        (OPTIONAL, "section"): "➖ Not mandatory (section “{heading}”): “{quote}”.",
        (OPTIONAL, "item"): "➖ Not mandatory (the item says so): “{quote}”.",
        (UNKNOWN, None): "❔ The posting does not say how mandatory: “{quote}”.",
        "missing": "❔ This quote is not in the posting: “{quote}”.",
        "short": "❔ Too short a quote to place in a section: “{quote}”.",
        "more": "…and {n} more requirement lines.",
        "verdict": ("Strong role fit", "Good role fit", "Moderate role fit", "Weak role fit"),
    },
}


def _bare(sentence: str) -> str:
    return re.sub(r"^[\s✅⚠️➖❔•\-—]+", "", sentence)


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


def verdict_line(score: int, lang: str = "ru") -> str:
    """The first line of the card text, written by code from the score alone. PURE."""
    words = _WORDS.get(lang, _WORDS["ru"])["verdict"]
    band = 0 if score >= 75 else 1 if score >= 60 else 2 if score >= 50 else 3
    return f"{words[band]} — {score}/100"


def compose(score: int, fit_stack: Any, fit_duties: Any, gaps: Any, texts: Sequence[Optional[str]],
            lang: str = "ru") -> Dict[str, Any]:
    """{reasoning, gaps: [classified], dropped: [{field, kind, text, matched}]} from the model's parts.

    A requirement line never disappears silently: when the text is too long the notes go first, then
    whole lines from the least important, and every hidden one is counted in «…и ещё N»."""
    words = _WORDS.get(lang, _WORDS["ru"])
    dropped: List[Dict[str, str]] = []

    def keep(field: str, sentence: str) -> bool:
        for kind, check in (("severity", severity_talk), ("internal", internal_talk)):
            matched = check(sentence)
            if matched:
                dropped.append({"field": field, "kind": kind, "text": sentence, "matched": matched})
                return False
        return True

    fits = []
    for field, value in (("fit_stack", fit_stack), ("fit_duties", fit_duties)):
        sentence = value.strip() if isinstance(value, str) else ""
        if sentence and keep(field, sentence):
            fits.append(clip(_bare(sentence), MAX_FIT_SHOWN))

    classified: List[Dict[str, Any]] = []
    for g in gaps if isinstance(gaps, list) else []:
        if not isinstance(g, dict) or not str(g.get("quote") or "").strip():
            continue
        item = classify(str(g["quote"]), texts)
        note = str(g.get("note") or "").strip()
        item["coverage"] = g.get("coverage") if g.get("coverage") in ("none", "partial") else "none"
        item["note"] = note if note and keep("note", note) else ""
        classified.append(item)

    def line(item: Dict[str, Any], with_note: bool) -> str:
        quote = clip(item["quote"].strip(" .;:"), MAX_QUOTE_SHOWN)
        if item["found"]:
            template = words[(item["severity"], item["source"])]
        else:
            template = words["short" if item.get("short") else "missing"]
        text = template.format(heading=(item["heading"] or "").strip(" :_"), quote=quote)
        return f"{text} {_bare(item['note']) if with_note else ''}".strip()

    order = {REQUIRED: 0, OPTIONAL: 1, UNKNOWN: 2}
    ranked = sorted(classified, key=lambda g: (not g["found"], order[g["severity"]]))

    def render(shown: int, noteless: int) -> str:
        lines = [verdict_line(score, lang)] + [f"✅ {s}" for s in fits]
        lines += [line(g, i < shown - noteless) for i, g in enumerate(ranked[:shown])]
        if len(ranked) > shown:
            lines.append(words["more"].format(n=len(ranked) - shown))
        return "\n".join(lines)

    shown, noteless = len(ranked), 0
    reasoning = render(shown, noteless)
    while len(reasoning) > MAX_REASONING_CHARS and shown:
        if noteless < shown:
            noteless += 1
        else:
            shown -= 1
            noteless = shown
        reasoning = render(shown, noteless)
    return {"reasoning": reasoning, "gaps": classified, "dropped": dropped}
