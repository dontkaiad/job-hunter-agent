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

import collections
import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

REQUIRED, OPTIONAL, UNKNOWN = "required", "optional", "unknown"
STATED, PARTIAL, NOT_STATED, UNCHECKED = "stated", "partial", "not_stated", "unchecked"
_PLUS, _OTHER, _DUTIES = "plus", "other", "duties"          # heading kinds, besides REQUIRED
_WISH = "wish"                                               # «our wishes for candidates»: asked for, not demanded

MIN_QUOTE_CHARS = 8          # shorter than this matches too many places
MAX_QUOTE_SHOWN = 160
MAX_BLOCK_CHARS = 1800       # beyond this ❔ lines, then ➖ lines, go under «…и ещё N»; ⚠️ lines always stay
                             # (the safety net's lines count towards neither limit: they hide nothing)
HARD_BLOCK_CHARS = 2400      # ⚠️ lines alone above this: their quotes are shortened
_QUOTE_STEPS = (MAX_QUOTE_SHOWN, 100, 70, 45)
MAX_CARD_CHARS = 2600        # block + the model's opinion in a Telegram card
MIN_OPINION_CHARS = 200
MAX_PROFILE_LINE_SHOWN = 80

# --- headings ----------------------------------------------------------------

_HEADINGS: Dict[str, Tuple[str, ...]] = {
    REQUIRED: (
        "требования к кандидату", "требования", "что ожидаем от кандидата", "что ожидаем от кандидатов",
        "что мы ожидаем", "что ожидаем", "мы ждём, что вы",
        "что нужно для позиции", "что нужно",
        "кто нам подходит", "requirements", "required", "what you'll need", "what you will need",
        "must-haves", "must-have", "must have", "what we look for", "about you",
    ),
    # «wishes» are not «requirements»: an item there is «asked for» (unknown how mandatory) unless the item itself says so
    _WISH: ("наши пожелания к кандидатам", "пожелания к кандидатам"),
    _PLUS: ("будет плюсом", "будет преимуществом", "nice-to-have", "nice to have", "desired", "preferred"),
    # tasks, duties, conditions, the company: a quote from here is not a requirement and is left out
    _DUTIES: (
        "чем предстоит заниматься", "что предстоит делать", "чем вы будете заниматься", "что предстоит",
        "ваши задачи", "какие задачи вас ждут", "вам предстоит", "задачи", "обязанности", "условия работы",
        "условия", "что мы предлагаем", "что предлагаем", "мы предлагаем", "о компании", "о роли", "о проекте",
        "responsibilities", "what you will build", "what you'll build", "what you'll do", "what you will do",
        "in this role you will", "what we offer", "benefits", "compensation", "about us", "the role", "why join",
        "о нас", "кто мы", "about the company", "about the team", "who we are",
    ),
    # these only END the section before them; their items get «the posting does not say»
    _OTHER: (
        "что важно", "стек", "дополнительные контакты", "контакт для отклика", "контакты", "формат работы",
        "формат", "зарплата", "локация", "location", "language", "travel", "interview process", "the bar",
        "this role is not for", "you might thrive in this role if you", "qualifications", "how we work",
        "how you work", "how to apply", "to apply",
        # hiring steps and the application form
        "этапы найма", "этапы отбора", "этапы собеседований", "этапы интервью", "процесс найма", "процесс отбора",
        "как проходит отбор", "как проходит найм", "как откликнуться", "форма отклика", "для отклика", "анкета",
        "частые вопросы", "our hiring process", "hiring process", "our recruitment process", "recruitment process",
        "interview stages", "application process", "selection process", "next steps", "faq",
    ),
}


def _phrase_re(phrase: str) -> "re.Pattern[str]":
    body = re.escape(phrase).replace("'", "['’]").replace(r"\ ", r"[ \t]+").replace("ё", "[её]")
    return re.compile(r"(?<![^\W_])(?<!-)" + body + r"(?![^\W_]|-)", re.IGNORECASE)    # «_» ends a word here


_HEADING_RES: Tuple[Tuple["re.Pattern[str]", str, str], ...] = tuple(
    (_phrase_re(p), kind, p)
    for p, kind in sorted(((p, k) for k, ps in _HEADINGS.items() for p in ps), key=lambda x: -len(x[0]))
)


_CURRENCY = "$€£₽₸"
# an amount right after the word, with the currency on either side of the number
_MONEY_AFTER = re.compile(r"[ \t]*(?:(?:от|до|from|up to)[ \t]+)?(?:[$€£₽₸][ \t]?\d|\d[\d \u00a0.,k–-]*[$€£₽₸])", re.IGNORECASE)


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
    if _MONEY_AFTER.match(after):                                    # flat text: «… Условия $8 000 …»
        return True
    follows = after.lstrip(" \t")[:1]
    if (len(words) >= 2 or "-" in found) and (follows.isupper() or follows.isdigit()):
        return True                                  # flat text: «Must-haves 5+ years», «Nice to have Experience»
    before = text[:start].rstrip(" \t")
    before_bare = re.sub(r"[^\w.!?…:/\n]+$", "", before)
    opens = not before_bare or before_bare[-1] in ".!?…:\n" or before_bare.endswith("//")
    rest = after.lstrip(" \t")
    return opens and (not rest or rest[0].isupper() or rest[0].isdigit() or rest[0] in "\n•-—–(" + _CURRENCY
                      or rest.startswith("http"))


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
    r"буд(?:ет|ут)\s+(?:большим\s+)?(?:плюсом|преимуществом)|плюсом\s+будет|как\s+плюс|желательн|приветству[ею]тся|"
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
            rank = {REQUIRED: 0, _PLUS: 1, _WISH: 1}.get(section["kind"] if section else None, 2)
            places.append((rank, order, start, end, text, headings, section))
    if not places:
        short = len(_needle(quote)) < MIN_QUOTE_CHARS and any(_spans(_needle(quote), t) for t in texts if t)
        return {"found": False, "short": short, "severity": UNKNOWN, "source": None, "heading": None,
                "quote": quote.strip()}
    _, _, start, end, text, headings, section = min(places, key=lambda p: p[:3])
    found = {"found": True, "quote": " ".join(text[start:end].split()), "heading": section["name"] if section else None,
             "section_kind": section["kind"] if section else None}
    marker = _item_marker(text, start, end, headings)
    if marker:
        return {**found, "severity": marker, "source": "item"}
    kind = section["kind"] if section else None
    if kind == REQUIRED:
        return {**found, "severity": REQUIRED, "source": "section"}
    if kind == _PLUS:
        return {**found, "severity": OPTIONAL, "source": "section"}
    if kind == _WISH:
        return {**found, "severity": UNKNOWN, "source": "section"}      # asked for, not said to be mandatory
    return {**found, "severity": UNKNOWN, "source": None}


# --- does a line read as a requirement? --------------------------------------

# words a requirement uses and a task normally does not
_REQUIREMENT_WORDS = re.compile(
    r"(?<!\w)(?:опыт\w*|лет|знани\w*|знать|умени\w*|уметь|умеете|владени\w*|владеть|понимани\w*|навык\w*|образовани\w*)(?!\w)|"
    r"\b(?:experience[d]?|years?|knowledge|familiarity|proficien\w+|understanding\s+of|ability\s+to|skills?)\b",
    re.IGNORECASE)
# the same words inside the names of things one builds
_NOT_ABOUT_THE_CANDIDATE = re.compile(
    r"баз\w*\s+знаний|knowledge[\s-]+(?:base\w*|graphs?|management)|(?:user|customer|developer|product|player)\s+experience",
    re.IGNORECASE)


def reads_as_requirement(text: str) -> bool:
    """Does ``text`` ask something of the candidate: «опыт», «лет», «знание», "years", "required", "must",
    a plus or a mandatory marker, a degree? PURE."""
    cleaned = _NOT_ABOUT_THE_CANDIDATE.sub(" ", text or "")
    return any(rx.search(cleaned) for rx in
               (_REQUIREMENT_WORDS, _MANDATORY_MARK, _PLUS_MARK, _NOT_MANDATORY, _YEARS_OR_DEGREE))


def in_requirements_section(text: str, position: int) -> bool:
    """Does ``position`` of ``text`` stand under a requirements or a plus heading? PURE."""
    section = _section_at(find_headings(text), position)
    return bool(section) and section["kind"] in (REQUIRED, _PLUS, _WISH)


# --- the safety net: insisting sentences nobody quoted ------------------------

# the words with which a posting insists
_INSISTS = re.compile(
    r"non[\s-]?negotiable|(?<![\w-])required(?![\w-])|(?<![\w-])must(?![\w'’-])|"
    r"(?<![а-яё])обязател(?:ен|ьн(?:о|а|ы|ое|ый|ая|ой|ые|ым|ых|ую)?)(?![а-яё])", re.IGNORECASE)
# … unless the same words say the opposite
_INSISTS_NOT = re.compile(
    _NOT_MANDATORY.pattern + r"|не\s+(?:\w+\s+)?обязател\w*|\bno\b[^.!?\n]{0,40}?\b(?:required|necessary)\b|"
    r"\b(?:isn|aren)['’]t\s+(?:strictly\s+)?(?:a\s+)?(?:required|must)\b|\bnot\s+a\s+must\b", re.IGNORECASE)
# a fetched page's own forms and scripts
_PAGE_NOISE = re.compile(
    r"required\s+fields?|fields?[^.\n]{0,30}\brequired\b|\*\s*required|required\s*\*|\bjavascript\b|\bcookies?\b",
    re.IGNORECASE)
_SENTENCE_BREAK = re.compile(r"\n+|[•●▪■◦‣▶►✔✓☑✅➖➕❖➤]+|(?<=[.!?…;])[ \t]+(?=[\"«“(]?[A-ZА-ЯЁ0-9])")
MIN_SENTENCE_WORDS = 3


def _sentences(text: str) -> List[Tuple[int, int]]:
    """[start, end) of every sentence or list item; headings are not part of any."""
    chars = list(text)
    for h in find_headings(text):
        chars[h["start"]:h["end"]] = "\n" * (h["end"] - h["start"])
    masked = "".join(chars)
    spans, left = [], 0
    for m in list(_SENTENCE_BREAK.finditer(masked)) + [None]:
        right = m.start() if m else len(masked)
        piece = masked[left:right]
        if piece.strip():
            spans.append((left + len(piece) - len(piece.lstrip(" \t:_-—–")), left + len(piece.rstrip())))
        left = m.end() if m else right
    return spans


def insisting_sentences(texts: Sequence[Optional[str]], quotes: Sequence[str]) -> List[Dict[str, Any]]:
    """[{word, text, at}] of the sentences that say non-negotiable / required / must / обязательно and that no
    quote covers: none holds the word itself or most of the sentence. ``at`` is where the word stands in
    ``text``. A negated word does not count.

    Only the requirements sections are read; when neither the post nor the page has one, only the text that
    stands under no heading. Hiring steps, the company, legal notices under a heading say «must» too. PURE."""
    out: List[Dict[str, Any]] = []
    seen = set()
    present = [t for t in texts if t]
    kinds = (REQUIRED, _WISH)                  # a wish section says «must» too: that is the post's own word
    wanted = kinds if any(h["kind"] in kinds for t in present for h in find_headings(t)) else (None,)
    for text in present:
        headings = find_headings(text)
        covered = [s for q in quotes for s in _spans(_needle(q), text)]
        for start, end in _sentences(text):
            sentence = text[start:end]
            if len(re.findall(r"\w+", sentence)) < MIN_SENTENCE_WORDS or _PAGE_NOISE.search(sentence):
                continue
            negated = [m.span() for m in _INSISTS_NOT.finditer(sentence)]
            word = next((m for m in _INSISTS.finditer(sentence)
                         if not any(m.start() < b and m.end() > a for a, b in negated)), None)
            if not word:
                continue
            at, to = start + word.start(), start + word.end()
            section = _section_at(headings, at)
            if (section["kind"] if section else None) not in wanted:
                continue
            if any(a < to and b > at for a, b in covered) or \
                    2 * sum(max(0, min(b, end) - max(a, start)) for a, b in covered) >= end - start:
                continue
            key = _needle(sentence)
            if key not in seen:
                seen.add(key)
                out.append({"word": word.group(0), "text": " ".join(sentence.split()),
                            "at": len(" ".join((sentence[:word.start()] + "x").split())) - 1})
    return out


def excerpt(text: str, at: int, limit: int) -> str:
    """``text`` within ``limit``, keeping the word at ``at`` in sight: a long sentence is cut in front of it,
    between words. PURE."""
    if len(text) <= limit or at < limit // 2:
        return clip(text, limit)
    start = text.find(" ", at - limit // 3)
    start = start + 1 if 0 <= start < at else at
    return "…" + clip(text[start:], limit - 1)


# --- is it stated in the profile? --------------------------------------------

_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[+#]+|[.\-][A-Za-z0-9+#]+)*[+#]*")
_GENERIC = frozenset(
    "ai ml llm llms nlp api apis it b2b b2c saas paas mvp ui ux hr qa pm english russian senior middle junior lead "
    "engineer engineering developer remote office hybrid hands backend frontend fullstack".split())
# a skills list cannot back a number of years or a diploma, nor their absence
_YEARS_OR_DEGREE = re.compile(
    r"\d+\s*(?:[-–—]\s*\d+\s*)?\+?\s*(?:лет|года|год\b|years?|yrs)|(?:высш\w+|техническ\w+)\s+(?:\w+\s+)?образовани|"
    r"\bдиплом|\bdegree\b|\bbachelor|\bmaster['’]s", re.IGNORECASE)


# Tools usually written in lowercase («pytest», «aiogram»): spelling cannot tell them from an ordinary word, so a short list does.
_LOWERCASE_TOOLS = frozenset(
    "pytest aiogram asyncio uvicorn gunicorn nginx redis mongodb mysql sqlite celery django flask fastapi numpy pandas "
    "langchain langgraph openai anthropic kubernetes terraform ansible docker git jenkins grafana prometheus rabbitmq "
    "kafka elasticsearch ollama vllm pgvector alembic sqlalchemy pydantic httpx aiohttp postgres postgresql react vue "
    "angular typescript javascript python".split())
# «PostgreSQL, … например MongoDB», «LangChain, etc»: what follows is an example, not a further requirement
_EXAMPLE_MARK = re.compile(r"\b(?:e\.g\.|such as|etc\.?)(?!\w)|к\s+примеру|например|и\s+т\.\s?[дп]\.?", re.IGNORECASE)


def tool_names(quote: str) -> List[str]:
    """The tools and technologies a requirement names, as far as spelling shows it: MCP, FastAPI, C++,
    Node.js, a capitalised Latin word (Docker, Django) unless it merely opens the sentence, and the tools of
    ``_LOWERCASE_TOOLS`` in any case."""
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
                or (word[0].isupper() and (cyrillic or not opens)) or word.lower() in _LOWERCASE_TOOLS):
            names.append(word)
    return list(dict.fromkeys(names))


# Spellings of one tool. «REST» alone is matched in capitals only (the English word «rest» is everywhere).
_SYNONYMS: Tuple[Tuple[str, ...], ...] = (
    ("postgresql", "postgres"),
    ("rest api", "rest", "restful", "rest-api"),
    ("langchain", "langgraph"),
    ("kubernetes", "k8s"),
    ("node.js", "nodejs", "node"),
)
# «FastAPI/Django/Flask», «X or Y», «X и/или Y»: one of them is enough
_ALTERNATIVES = re.compile(r"[A-Za-z0-9+#.]\s*/\s*[A-Za-z]|\b(?:or|или)\b|и/или|and/or", re.IGNORECASE)


def _variants(name: str) -> List[str]:
    low = name.lower()
    for group in _SYNONYMS:
        if low in group:
            return list(group)
    return [low]


def _names_it(name: str, lines: Sequence[str]) -> bool:
    """Does one of the lines name the tool, under any of its spellings (whole words)?"""
    text = "\n".join(lines)
    for variant in _variants(name):
        capitals_only = variant == "rest" and name.isupper()
        needle = name if capitals_only else variant
        if re.search(r"(?<![\w+#])" + re.escape(needle) + r"(?![\w+#])", text, 0 if capitals_only else re.IGNORECASE):
            return True
    return False


def in_profile(evidence: str, lines: Sequence[str]) -> bool:
    """Is ``evidence`` a verbatim piece (whole words) of one of the profile lines?"""
    needle = _needle(evidence)
    return len(needle) >= 2 and any(_spans(needle, line) for line in lines or [])


def covered_names(quote: str, lines: Sequence[str]) -> List[str]:
    """The tools of ``quote`` that one of ``lines`` names (spelling variants count). The requirement counts as
    covered when all of them are, or one of them for «A/B/C» and «A or B». [] when it is not covered."""
    example = _EXAMPLE_MARK.search(quote or "")
    names = (tool_names(quote[:example.start()]) if example else []) or tool_names(quote)    # examples are not required
    found = [n for n in names if _names_it(n, lines)]
    if found and (len(found) == len(names) or _ALTERNATIVES.search(quote or "")):
        return found
    return []


def check_coverage(coverage: Any, quote: str, evidence: str, hands_on: Sequence[str],
                   in_development: Sequence[str] = (), core_terms: Sequence[str] = (),
                   growing_terms: Sequence[str] = ()) -> str:
    """stated | partial | not_stated | unchecked.

    The model's answer is checked against the profile lists, as before. On top of that the code reads the
    tools of the requirement itself: when the hands-on list or the competencies (core) name them, under any
    spelling, the requirement is stated whatever the model said; the competencies in growth (or the in-
    development list) make it partial. Years and a diploma are never checked."""
    if _YEARS_OR_DEGREE.search(quote or ""):
        return UNCHECKED
    if covered_names(quote, list(hands_on) + list(core_terms)):
        return STATED
    base = _model_coverage(coverage, quote, evidence, hands_on, in_development)
    if base == NOT_STATED and covered_names(quote, list(in_development) + list(growing_terms)):
        return PARTIAL
    return base


def _model_coverage(coverage: Any, quote: str, evidence: str, hands_on: Sequence[str],
                    in_development: Sequence[str]) -> str:
    """What the model's answer supports. It is only ever lowered here."""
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
        "title": "Требования:",
        "summary": "Требования: {n} из {m} указаны в профиле, {p} частично, {x} не указаны{u}.",
        "unchecked_note": ", {k} не проверяются кодом (годы, диплом)",
        (REQUIRED, "section"): "⚠️ Требуют (раздел «{heading}»): «{quote}»",
        (REQUIRED, "item"): "⚠️ Требуют (сказано в самом пункте): «{quote}»",
        (OPTIONAL, "section"): "➖ Не обязательное (раздел «{heading}»): «{quote}»",
        (OPTIONAL, "item"): "➖ Не обязательное (сказано в самом пункте): «{quote}»",
        (UNKNOWN, None): "❔ Насколько обязательно, в тексте не сказано: «{quote}»",
        (UNKNOWN, "section"): "• Просят (раздел «{heading}»): «{quote}»",
        "flagged": "⚠️ Сказано «{word}» (нашёл код): «{quote}»",
        "missing": "❔ В тексте не нашёл такой цитаты: «{quote}»",
        "short": "❔ Цитата слишком короткая, раздел не определяю: «{quote}»",
        NOT_STATED: " — в профиле не указано.", PARTIAL: " — в профиле указано частично.", UNCHECKED: ".", STATED: ".",
        "covered": "Что чем подтверждено (требование → строка профиля):",
        "covered_more": "…и ещё {n} (все в дашборде).",
        "more": "…и ещё пунктов требований: {n}.",
        "opinion": "— Мнение модели (требования может смягчать) —",
    },
    "en": {
        "title": "Requirements:",
        "summary": "Requirements: {n} of {m} stated in the profile, {p} partly, {x} not stated{u}.",
        "unchecked_note": ", {k} not checked by code (years, degree)",
        (REQUIRED, "section"): "⚠️ Required (section “{heading}”): “{quote}”",
        (REQUIRED, "item"): "⚠️ Required (the item says so): “{quote}”",
        (OPTIONAL, "section"): "➖ Not mandatory (section “{heading}”): “{quote}”",
        (OPTIONAL, "item"): "➖ Not mandatory (the item says so): “{quote}”",
        (UNKNOWN, None): "❔ The posting does not say how mandatory: “{quote}”",
        (UNKNOWN, "section"): "• Asked for (section “{heading}”): “{quote}”",
        "flagged": "⚠️ Says “{word}” (found by code): “{quote}”",
        "missing": "❔ This quote is not in the posting: “{quote}”",
        "short": "❔ Too short a quote to place in a section: “{quote}”",
        NOT_STATED: " — not stated in the profile.", PARTIAL: " — partly stated in the profile.", UNCHECKED: ".",
        STATED: ".",
        "covered": "What backs each (requirement → profile line):",
        "covered_more": "…and {n} more (all in the dashboard).",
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


def _has_requirements_section(texts: Sequence[Optional[str]]) -> bool:
    return any(h["kind"] in (REQUIRED, _PLUS, _WISH) for t in texts if t for h in find_headings(t))


def build(answer: Any, texts: Sequence[Optional[str]], hands_on: Sequence[str],
          in_development: Sequence[str] = (), core_terms: Sequence[str] = (),
          growing_terms: Sequence[str] = ()) -> Dict[str, Any]:
    """{block, items, skipped, flagged} from the model's list. ``block`` is None when there is nothing to show.

    ``flagged`` are the insisting sentences no shown quote covers (``insisting_sentences``): ⚠️ lines the code
    writes itself, with no word about the profile, because nobody checked them against it.

    A quote from the tasks / duties / conditions / company sections is not a requirement and goes to
    ``skipped`` (unless the item itself says how mandatory it is, or no requirements or plus section was
    recognised at all: then an unknown heading may hide the requirements and nothing is thrown away).
    Shown: every requirement the profile does not fully state, then a count of the stated ones (listed by
    ``covered_pairs``). A line never disappears silently and a ⚠️ line never disappears at all."""
    items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    seen = set()
    knows_requirements = _has_requirements_section(texts)
    for r in answer if isinstance(answer, list) else []:
        if not isinstance(r, dict) or not str(r.get("quote") or "").strip():
            continue
        item = classify(str(r["quote"]), texts)
        key = _needle(item["quote"])
        if key in seen:
            continue
        seen.add(key)
        if knows_requirements and item.get("section_kind") == _DUTIES and item["source"] != "item":
            skipped.append(item)
            continue
        evidence = str(r.get("evidence") or "").strip()
        item.update(model_coverage=str(r.get("coverage") or ""), evidence=evidence,
                    evidence_found=in_profile(evidence, list(hands_on) + list(in_development)),
                    coverage=check_coverage(r.get("coverage"), item["quote"], evidence, hands_on, in_development,
                                            core_terms, growing_terms))
        if item["coverage"] == STATED:
            item["profile_line"] = _backing_line(item["quote"], evidence, hands_on, core_terms)
        items.append(item)
    flagged = insisting_sentences(texts, [i["quote"] for i in items])
    if not items and not flagged:
        return {"block": None, "items": [], "skipped": skipped, "flagged": []}

    words = _WORDS[posting_lang("\n".join(t for t in texts if t))]
    coverage = {NOT_STATED: 0, UNCHECKED: 1}
    # what the user reads one by one: the requirements the profile does not state. The stated and the partly
    # stated ones are counted in the first line (the whole list is in the dashboard)
    open_items = sorted((i for i in items if i["coverage"] in coverage), key=lambda i: coverage[i["coverage"]])
    required = [i for i in open_items if i["found"] and i["severity"] == REQUIRED]
    optional = [i for i in open_items if i["found"] and i["severity"] == OPTIONAL]
    unsure = sorted((i for i in open_items if not (i["found"] and i["severity"] in (REQUIRED, OPTIONAL))),
                    key=lambda i: not i["found"])

    count = collections.Counter(i["coverage"] for i in items)
    summary = words["title"]
    if items:
        summary = words["summary"].format(
            n=count[STATED], m=len(items), p=count[PARTIAL], x=count[NOT_STATED],
            u=words["unchecked_note"].format(k=count[UNCHECKED]) if count[UNCHECKED] else "")

    def line(item: Dict[str, Any], limit: int) -> str:
        if item["found"]:
            template = words[(item["severity"], item["source"])]
        else:
            template = words["short" if item.get("short") else "missing"]
        quote = clip(item["quote"].strip(" .;:"), limit)
        return template.format(heading=(item["heading"] or "").strip(" :_"), quote=quote) + words[item["coverage"]]

    def render(n_optional: int, n_unsure: int, limit: int, safety: bool = True) -> str:
        lines = [summary] + [line(i, limit) for i in required]
        lines += [words["flagged"].format(word=f["word"].lower(), quote=excerpt(f["text"].strip(" .;:"), f["at"], limit))
                  for f in flagged if safety]
        lines += [line(i, limit) for i in optional[:n_optional] + unsure[:n_unsure]]
        hidden = len(optional) - n_optional + len(unsure) - n_unsure
        if hidden:
            lines.append(words["more"].format(n=hidden))
        return "\n".join(lines)

    def size(limit: int) -> int:                          # what counts towards the limits
        return len(render(n_optional, n_unsure, limit, safety=False))

    n_optional, n_unsure = len(optional), len(unsure)
    limit = MAX_QUOTE_SHOWN
    while size(limit) > MAX_BLOCK_CHARS and (n_optional or n_unsure):
        if n_unsure:
            n_unsure -= 1
        else:
            n_optional -= 1
    for shorter in _QUOTE_STEPS[1:]:
        if size(limit) <= HARD_BLOCK_CHARS:
            break
        limit = shorter
    block = render(n_optional, n_unsure, limit)
    return {"block": block, "items": items, "skipped": skipped, "flagged": flagged}


def _backing_line(quote: str, evidence: str, hands_on: Sequence[str], core_terms: Sequence[str]) -> str:
    """The profile line or competency term that backs a stated requirement: the model's evidence when it is a
    verbatim hands-on line, else the first line that names a tool of the requirement."""
    line = next((l for l in hands_on if in_profile(evidence, [l])), None)
    if line:
        return line
    names = covered_names(quote, list(hands_on) + list(core_terms)) or tool_names(quote)
    return next((l for l in list(hands_on) + list(core_terms) if any(_names_it(n, [l]) for n in names)), "")


def covered_pairs(items: Any) -> List[Dict[str, str]]:
    """[{quote, profile_line}] of the stated requirements, so that what backs each can be read. PURE."""
    return [{"quote": i["quote"].strip(" .;:"), "profile_line": i["profile_line"]}
            for i in items if isinstance(i, dict) and i.get("coverage") == STATED and i.get("profile_line")] \
        if isinstance(items, list) else []


def covered_lines(items: Any, lang: str, budget: int) -> List[str]:
    """The covered list for a card with ``budget`` characters left: a title and «quote → profile line»
    rows, the rest counted. Empty when nothing is covered or not even the title and one row fit."""
    pairs, words = covered_pairs(items), _WORDS.get(lang, _WORDS["ru"])
    rows = [f"• «{clip(p['quote'], MAX_PROFILE_LINE_SHOWN)}» → {clip(p['profile_line'], MAX_PROFILE_LINE_SHOWN)}" for p in pairs]
    for shown in range(len(rows), 0, -1):
        out = [words["covered"]] + rows[:shown]
        if shown < len(rows):
            out.append(words["covered_more"].format(n=len(rows) - shown))
        if len("\n".join(out)) <= budget:
            return out
    return []


_EN_TITLES = (_WORDS["en"]["title"], "Requirements in the posting:")      # the old title is still on stored cards


def with_opinion(block: Optional[str], opinion: Optional[str], limit: Optional[int] = None) -> Optional[str]:
    """The code's block first, the model's own text below it under its own heading. With ``limit`` (a
    Telegram card) only the opinion is cut when both do not fit; without a block it is returned as it is."""
    if not block:
        return opinion
    if not opinion:
        return block
    words = _WORDS["en" if block.startswith(_EN_TITLES) else "ru"]
    if limit is not None:
        opinion = clip(opinion, max(MIN_OPINION_CHARS, limit - len(block)))
    return f"{block}\n\n{words['opinion']}\n{opinion}"
