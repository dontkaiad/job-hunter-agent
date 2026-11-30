"""A cover letter about results, assembled from the profile's ready texts. The model writes nothing.

The private profile holds the achievements, a few variants by role type («who I am» with the paragraph
that goes with it) and the ending. The model only chooses: two or three achievements, the variant when
the vacancy's title does not decide it, and one short task of the vacancy to quote. Code chooses the
variant by title where it can, checks the quote word for word against the vacancy, writes the greeting,
neutral lead-ins and the one sentence around the quote, and keeps the letter within its length.

PURE except :func:`compose`, which calls the client it is given.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import llm, requirements
from .profile import Profile

LETTER_MAX_TOKENS = 400
WORDS_MAX = {"ru": 180, "en": 200}
QUOTE_MAX_WORDS, QUOTE_MIN_WORDS = 15, 2
_GREETING = {"ru": "Здравствуйте!", "en": "Hello,"}
_TASK_SENTENCE = {"ru": "Меня заинтересовала задача: «{quote}».", "en": 'What caught my attention: "{quote}".'}
# neutral lead-ins by position: they say nothing about how one achievement relates to another
_LEAD_INS = {"ru": ("Например,", "Также", "Кроме того,"), "en": ("For example,", "Also,", "In addition,")}
_CYRILLIC_SHARE_RU = 0.2          # a Russian posting is full of Latin tool names
# a company that makes models reads its own first in the list of models
_OWN_MODELS = (("openai", ("GPT", "OpenAI")), ("anthropic", ("Claude",)), ("google", ("Gemini",)))
_MODEL = r"(?:Claude|GPT|Gemini|OpenAI)"
_MODEL_LIST_RE = re.compile(_MODEL + r"(?:(?:\s*,\s*|\s+and\s+|\s+и\s+)" + _MODEL + r")+")

# the vacancy's title decides the variant when it says clearly enough; checked in this order
_ROLE_BY_TITLE = (
    ("backend", re.compile(r"back[\s-]?end|б[эе]к[\s-]?[эе]нд|(?<![a-z])api(?![a-z])", re.IGNORECASE)),
    ("client", re.compile(r"forward[\s-]?deployed|(?<![a-z])fde(?![a-z])|solutions?(?![a-z])|consult|консульт|"
                          r"customer|клиентск|заказчик", re.IGNORECASE)),
)


def usable(profile: Optional[Profile]) -> List[Any]:
    """The achievements a letter may take (the profile can keep one and mark it not for letters)."""
    return [a for a in getattr(profile, "achievements", None) or [] if a.in_letters]


def enabled(profile: Optional[Profile]) -> bool:
    """The letter needs two usable achievements, a variant with its «who I am», and the ending."""
    return (len(usable(profile)) >= 2 and bool(getattr(profile, "letter_ending", None))
            and bool(getattr(profile, "letter_work", None)))


def letter_lang(posting: str) -> str:
    """The letter's language is the vacancy's: 'ru' or 'en'. PURE."""
    cyrillic = sum(1 for c in posting if "Ѐ" <= c <= "ӿ")
    latin = sum(1 for c in posting if "a" <= c.lower() <= "z")
    return "ru" if cyrillic and cyrillic >= _CYRILLIC_SHARE_RU * (cyrillic + latin) else "en"


def posting_text(raw_text: Optional[str], fetched_text: Optional[str]) -> str:
    """The post and the page it links to: a link-only post says nothing about the job by itself. PURE."""
    return "\n\n".join(t.strip() for t in (raw_text, fetched_text) if (t or "").strip())


def variant_by_title(title: Optional[str], profile: Profile) -> Optional[Any]:
    """The variant the vacancy's title decides, or None (then the model picks). PURE."""
    for role, rx in _ROLE_BY_TITLE:
        if rx.search(title or ""):
            return next((w for w in profile.letter_work if w.role == role), None)
    return None


# --- numbers -----------------------------------------------------------------

# digits that stand for a quantity: not «L1», «B2B», «1С», «GPT-4»
_NUMBER_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё\d.,])(?<![A-Za-zА-Яа-яЁё]-)(?:\d{1,3}(?:[   ,]\d{3})+(?!\d)|\d+(?:[.,]\d+)?)"
    r"(?![A-Za-zА-Яа-яЁё\d])")
_NUMBER_WORDS = (
    (r"дв(?:а|е|ух|умя)|two", "2"), (r"тр(?:и|[её]х|емя)|three", "3"), (r"четыр(?:е|[её]х|ьмя)|four", "4"),
    (r"пят(?:ь|и|ью)|five", "5"), (r"шест(?:ь|и|ью)|six", "6"), (r"сем(?:ь|и|ью)|seven", "7"),
    (r"восем(?:ь)|восьм(?:и|ью)|eight", "8"), (r"девят(?:ь|и|ью)|nine", "9"), (r"десят(?:ь|и|ью)|ten", "10"),
)
_NUMBER_WORD_RES = tuple((re.compile(r"(?<![\w-])(?:" + words + r")(?![\w-])", re.IGNORECASE), value)
                         for words, value in _NUMBER_WORDS)


def numbers(text: str) -> List[str]:
    """Every quantity in ``text`` in one spelling: «0,59» = «0.59», «10 000» = «10,000» = «10000»,
    «четырёх» = «4». PURE."""
    found = []
    for m in _NUMBER_RE.finditer(text or ""):
        value = re.sub(r"[   ]", "", m.group(0))
        value = value.replace(",", "") if re.fullmatch(r"\d{1,3}(?:,\d{3})+", value) else value.replace(",", ".")
        found.append(value)
    for rx, value in _NUMBER_WORD_RES:
        found += [value] * len(rx.findall(text or ""))
    return found


def unknown_numbers(text: str, profile: Profile) -> List[str]:
    """Numbers of ``text`` that no achievement usable in letters contains. PURE."""
    known = set()
    for a in usable(profile):
        known.update(numbers(a.ru))
        known.update(numbers(a.en))
    return sorted(set(numbers(text)) - known)


# --- the vacancy's task, quoted ----------------------------------------------

def check_quote(quote: Any, posting: str, profile: Profile) -> Tuple[Optional[str], str]:
    """(the task as the VACANCY words it, status). None when the sentence has to be left out: nothing
    quoted, too long or too short, not in the vacancy word for word (case, spaces, quote marks and dashes
    aside), carrying a number the achievements do not have, or being a requirement rather than a task (it
    reads as one, or stands under a requirements heading). PURE."""
    # line breaks are left as they are: find_quote reads them and the bullets after them itself
    text = str(quote or "").strip(" \t\r\n.;:,«»\"'“”")
    if not text:
        return None, "empty"
    spans = requirements.find_quote(text, posting)
    if not spans:
        return None, "not found"
    start, end = spans[0]
    found = " ".join(posting[start:end].split()).strip(" .;:,")
    words = len(found.split())
    if words > QUOTE_MAX_WORDS:
        return None, "too long"
    if words < QUOTE_MIN_WORDS:
        return None, "too short"
    if requirements.reads_as_requirement(found):
        return None, "reads as a requirement"
    if requirements.in_requirements_section(posting, start):
        return None, "from a requirements section"
    if unknown_numbers(found, profile):
        return None, "has a number"
    return found, "used"


def task_sentence(quote: Optional[str], lang: str) -> str:
    """The one sentence about the vacancy; empty without a quote. PURE."""
    if not quote:
        return ""
    quote = quote.replace("«", "„").replace("»", "“") if lang == "ru" else quote.replace('"', "'")
    return _TASK_SENTENCE[lang].format(quote=quote)


# --- assembling --------------------------------------------------------------

def join_lead_in(lead_in: str, phrase: str) -> str:
    """A lead-in and the profile's phrase as one sentence. The phrase's words stay; only its first letter
    goes lower-case when the sentence continues into it («I» stays; «Also,» goes behind it). PURE."""
    if lead_in == "Also," and phrase.startswith("I "):
        return "I also " + phrase[2:]
    if len(phrase) > 1 and phrase[0].isupper() and phrase[1].islower():
        phrase = phrase[0].lower() + phrase[1:]
    return f"{lead_in} {phrase}"


def parse(data: Any, profile: Profile) -> Tuple[List[Any], Optional[Any], Any]:
    """(the chosen achievements: known ids, no repeats, three at most; the variant the model named, or
    None; the quote as given). PURE."""
    data = data if isinstance(data, dict) else {}
    by_id = {a.id: a for a in usable(profile)}
    chosen: List[Any] = []
    for aid in data.get("achievements") if isinstance(data.get("achievements"), list) else []:
        if isinstance(aid, str) and aid in by_id and by_id[aid] not in chosen and len(chosen) < 3:
            chosen.append(by_id[aid])
    work = next((w for w in profile.letter_work if w.id == data.get("variant")), None)
    return chosen, work, data.get("quote")


def own_model_first(paragraph: str, company: Optional[str]) -> str:
    """The paragraph's list of models with the company's own one first; the separators stay where they
    are. Unchanged for any other company. PURE."""
    own = next((names for key, names in _OWN_MODELS
                if re.search(r"(?<![a-z])" + key + r"(?![a-z])", company or "", re.IGNORECASE)), None)
    found = _MODEL_LIST_RE.search(paragraph) if own else None
    if not found:
        return paragraph
    parts = re.split("(" + _MODEL + ")", found.group(0))           # ["", name, sep, name, ..., ""]
    models = parts[1::2]
    first = next((m for m in models if m in own), None)
    if not first:
        return paragraph
    parts[1::2] = [first] + [m for m in models if m != first]
    return paragraph[:found.start()] + "".join(parts) + paragraph[found.end():]


def work_paragraph(work: Any, lang: str, company: Optional[str]) -> str:
    return own_model_first((work.ru if lang == "ru" else work.en).strip(), company)


# 1. what a variant must carry
def required(work: Any, profile: Profile) -> List[Any]:
    by_id = {a.id: a for a in usable(profile)}
    return [by_id[i] for i in getattr(work, "must_include", ()) if i in by_id]


def with_required(chosen: Sequence[Any], work: Any, profile: Profile) -> List[Any]:
    """Three at most: the model's choice, most relevant first, then what the variant must carry. PURE."""
    must = required(work, profile)
    others = [a for a in chosen if a not in must]
    return others[:max(0, 3 - len(must))] + must


def assemble(chosen: Sequence[Any], work: Any, quote: Optional[str], lang: str, profile: Profile,
             company: Optional[str] = None) -> str:
    """greeting; who I am and the vacancy's task; the achievements; what I do and why; the ending. PURE."""
    sentences = []
    for lead_in, achievement in zip(_LEAD_INS[lang], chosen):
        phrase = (achievement.ru if lang == "ru" else achievement.en).strip()
        sentence = join_lead_in(lead_in, phrase)
        sentences.append(sentence if sentence.endswith((".", "!", "?")) else sentence + ".")
    who = (work.who_ru if lang == "ru" else work.who_en).strip()
    opening = " ".join(p for p in (who, task_sentence(quote, lang)) if p)
    paragraphs = [_GREETING[lang], opening, " ".join(sentences), work_paragraph(work, lang, company),
                  profile.letter_ending[lang].strip()]
    return "\n\n".join(p for p in paragraphs if p)


def word_count(letter: str) -> int:
    """Words of the letter, links not counted. PURE."""
    return len(re.findall(r"[^\W_]+(?:[-’'][^\W_]+)*", re.sub(r"https?://\S+", "", letter or "")))


def fit(chosen: Sequence[Any], work: Any, quote: Optional[str], lang: str, profile: Profile,
        company: Optional[str] = None) -> Tuple[str, List[Any], Optional[str]]:
    """(the letter, the achievements it holds, the quote it holds). Over the word limit the sentence about
    the vacancy goes first, since three achievements matter more than a quote; only then the least
    relevant achievement, never one the variant must carry and never below two. PURE."""
    chosen = list(chosen)
    text = assemble(chosen, work, quote, lang, profile, company)
    if word_count(text) > WORDS_MAX[lang] and quote:
        quote = None
        text = assemble(chosen, work, quote, lang, profile, company)
    optional = [a for a in chosen if a not in required(work, profile)]
    if word_count(text) > WORDS_MAX[lang] and len(chosen) > 2 and optional:
        chosen.remove(optional[-1])
        text = assemble(chosen, work, quote, lang, profile, company)
    return text, chosen, quote


def violations(chosen: Sequence[Any], text: str, lang: str) -> List[str]:
    """What is wrong with the choice; empty when the letter may go out. PURE."""
    out = []
    if len(chosen) < 2:
        out.append("выбрано меньше двух достижений")
    if word_count(text) > WORDS_MAX[lang]:
        out.append(f"объём {word_count(text)} слов, нужно не больше {WORDS_MAX[lang]}")
    return out


# --- the call ----------------------------------------------------------------

def _choice(profile: Profile, work: Any) -> Tuple[List[Any], int, int]:
    """(what the model chooses from, at least, at most): code adds what a known variant must carry."""
    must = required(work, profile) if work else []
    if not must:
        return usable(profile), 2, 3
    pool = [a for a in usable(profile) if a not in must]
    most = min(3 - len(must), len(pool))
    return pool, most, most


def tool(profile: Profile, ask_variant: bool = True, work: Any = None) -> Dict[str, Any]:
    pool, least, most = _choice(profile, work)
    properties: Dict[str, Any] = {
        "achievements": {"type": "array", "minItems": least, "maxItems": most,
                         "items": {"type": "string", "enum": [a.id for a in pool]},
                         "description": "Ids, most relevant to this vacancy first."},
        "quote": {"type": "string", "description": "One short task of the vacancy, character for character."},
    }
    if ask_variant:
        properties["variant"] = {"type": "string", "enum": [w.id for w in profile.letter_work],
                                 "description": "Id of the role-type variant that suits this vacancy."}
    return {
        "name": "submit_letter",
        "description": "Submit the choice of ready texts and one task quoted from the vacancy.",
        "input_schema": {"type": "object", "properties": properties, "required": list(properties)},
    }


def system_prompt(profile: Profile, ask_variant: bool = True, work: Any = None) -> str:
    """PURE. Generic rules; the candidate's data comes from the profile."""
    pool, least, most = _choice(profile, work)
    how_many = str(most) if least == most else f"{least}-{most}"
    achievements = "\n".join(f"- id={a.id}: {a.ru}" for a in pool)
    variants = "\n".join(f"- id={w.id} (for: {w.fits or 'any role'})" for w in profile.letter_work)
    return (
        "You help assemble a cover letter from ready texts. You write NO text of your own. Answer only by "
        "calling `submit_letter`.\n"
        f"- achievements: the ids of the {how_many} that matter most for THIS vacancy's tasks, most relevant first.\n"
        f"- quote: ONE task the candidate would work on in this job, copied CHARACTER FOR CHARACTER from the "
        f"vacancy, {QUOTE_MIN_WORDS} to {QUOTE_MAX_WORDS} words, a piece of one line: from the tasks or "
        "responsibilities, not a requirement for the candidate, not a condition, not a title. Never translate "
        "or reword it. Empty string if the vacancy names no task.\n"
        + ("- variant: the id of the role type closest to this vacancy.\n\nVARIANTS:\n" + variants + "\n"
           if ask_variant else "")
        + f"\nACHIEVEMENTS:\n{achievements}"
    )


def user_prompt(extracted: Any, posting: str, research: Optional[Dict[str, Any]]) -> str:
    context = {"title": extracted.title, "company": extracted.company}
    if research:
        context["research"] = research
    return f"CONTEXT: {json.dumps(context, ensure_ascii=False)}\n\nVACANCY:\n{posting}"


def compose(client: Any, extracted: Any, raw_text: str, fetched_text: Optional[str],
            research: Optional[Dict[str, Any]], model: str, profile: Profile) -> Dict[str, Any]:
    """{text, lang, warnings, attempts, rejected, achievements, variant, chosen_by, quote, quote_status}.
    A choice that breaks a rule is asked for once more (``rejected`` keeps why, per attempt); if it still
    does, the letter is returned with ``warnings`` (shown beside the draft, never inside it)."""
    posting = posting_text(raw_text, fetched_text)
    lang = letter_lang(posting)
    by_title = variant_by_title(extracted.title, profile)
    ask = by_title is None
    spec = tool(profile, ask, by_title)
    system, user = system_prompt(profile, ask, by_title), user_prompt(extracted, posting, research)
    problems: List[str] = []
    rejected: List[List[str]] = []
    for attempt in (1, 2):
        note = ("\n\nYOUR PREVIOUS ANSWER WAS REJECTED: " + "; ".join(problems) + ". Fix exactly that.") if problems else ""
        with llm.usage_step("draft"):
            data = client.complete_tool(system, user + note, spec, max_tokens=LETTER_MAX_TOKENS, model=model,
                                        cache_system=llm.should_cache_system(system, model, [spec]))
        chosen, named, quoted = parse(data, profile)
        work = by_title or named or profile.letter_work[0]
        quote, quote_status = check_quote(quoted, posting, profile)
        picked = with_required(chosen, work, profile)
        text, picked, kept = fit(picked, work, quote, lang, profile, extracted.company)
        if quote and not kept:
            quote, quote_status = None, "left out for length"
        problems = violations(picked, text, lang)
        chosen = picked
        if not problems:
            break
        rejected.append(problems)
    return {"text": text, "lang": lang, "warnings": problems, "attempts": attempt, "rejected": rejected,
            "achievements": [a.id for a in chosen], "variant": work.id,
            "chosen_by": "title" if by_title else ("model" if named else "default"),
            "quote": quote, "quote_status": quote_status}
