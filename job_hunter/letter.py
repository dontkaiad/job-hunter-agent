"""A cover letter about results: the model writes the connective sentences, code does the rest.

The achievements are ready-made phrases in the private profile. The model only picks two or three of
them for the vacancy and writes a short lead-in to each; code inserts the phrase verbatim, so its
numbers and verbs cannot change. Code also writes the greeting and the ending, removes an ending the
model wrote anyway, and checks the model's own sentences: no number the profile's achievements do not
contain, no claim of leadership or seniority of its own, no tool the profile does not list.

PURE except :func:`compose`, which calls the client it is given.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import agents, llm
from .profile import Profile

LETTER_MAX_TOKENS = 1200
WORDS_MIN, WORDS_MAX = 120, 180
MAX_LEAD_IN = 100
_GREETING = {"ru": "Здравствуйте!", "en": "Hello,"}
_CYRILLIC_SHARE_RU = 0.2          # a Russian posting is full of Latin tool names


def usable(profile: Optional[Profile]) -> List[Any]:
    """The achievements a letter may take (the profile can keep one and mark it not for letters)."""
    return [a for a in getattr(profile, "achievements", None) or [] if a.in_letters]


def enabled(profile: Optional[Profile]) -> bool:
    """The results-first letter needs two usable achievements and the ending from the profile."""
    return len(usable(profile)) >= 2 and bool(getattr(profile, "letter_ending", None))


def letter_lang(posting: str) -> str:
    """The letter's language is the vacancy's: 'ru' or 'en'. PURE."""
    cyrillic = sum(1 for c in posting if "Ѐ" <= c <= "ӿ")
    latin = sum(1 for c in posting if "a" <= c.lower() <= "z")
    return "ru" if cyrillic and cyrillic >= _CYRILLIC_SHARE_RU * (cyrillic + latin) else "en"


def posting_text(raw_text: Optional[str], fetched_text: Optional[str]) -> str:
    """The post and the page it links to: a link-only post says nothing about the job by itself. PURE."""
    return "\n\n".join(t.strip() for t in (raw_text, fetched_text) if (t or "").strip())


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


# --- what the model may not say on its own -----------------------------------

_LEADERSHIP_RE = re.compile(
    r"руково[дж]|возглав|тим\s?-?лид|тех\.?\s?-?лид|\bteam\s?lead|\btech\s?lead|\bled\b|\bleading\b|\bmanag(?:ed|ing)\b|"
    r"управля[лю]", re.IGNORECASE)
_SENIORITY_RE = re.compile(r"\bsenior\b|\bprincipal\b|сеньор|синьор|ведущ(?:ий|ая|им|ей)\b", re.IGNORECASE)
_LOCAL_MODELS_RE = re.compile(r"локальн\w+\s+(?:\w+\s+)?модел|\blocal\s+(?:\w+\s+)?(?:models?|llms?)\b", re.IGNORECASE)
_EXPERIMENTING_RE = re.compile(r"экспериментир|experiment", re.IGNORECASE)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")
# an ending or a greeting the model wrote anyway
_ENDING_RE = re.compile(
    r"буду\s+рад|рад[аы]?\s+(?:буду\s+)?(?:обсудить|пообщаться|ответить)|готов[а]?\s+(?:обсудить|ответить|рассказать)|"
    r"с\s+удовольствием\s+(?:обсужу|расскажу|отвечу)|давайте\s+(?:обсудим|созвонимся)|свяжитесь|портфолио|"
    r"\b(?:i['’]?d|i\s+would|i['’]?ll)\s+(?:be\s+)?(?:glad|happy|love)|\bhappy\s+to\s+(?:discuss|chat|talk)|"
    r"\blook(?:ing)?\s+forward|\blet['’]?s\s+(?:talk|connect|discuss)|\bfeel\s+free|\bportfolio\b|https?://|\bwww\.|"
    r"с\s+уважением|best\s+regards|kind\s+regards", re.IGNORECASE)
_GREETING_RE = re.compile(r"^\s*(?:здравствуйте|добрый\s+день|привет\w*|hello|hi|dear\s+[\w ]+)\s*[!,.]\s*", re.IGNORECASE)
_TOOL_WORD_RE = re.compile(r"(?<![\w-])[A-Z][A-Za-z0-9]*(?:[+#]+|[.\-][A-Za-z0-9]+)*[+#]*")
_GENERIC_WORDS = frozenset("i ai llm llms api apis ml ci cd ui ux it saas b2b backend frontend production i'm l1 evals".split())


def strip_ending(text: str) -> str:
    """Drop a greeting and every closing-like sentence the model wrote: code writes both. PURE."""
    text = _GREETING_RE.sub("", (text or "").strip())
    return " ".join(s for s in _SENTENCE_RE.split(text) if s and not _ENDING_RE.search(s)).strip()


def unknown_tools(sentence: str, profile: Profile) -> List[str]:
    """Latin tool-like words of the «what I use» sentence that the profile's lists do not mention. PURE."""
    vocabulary = "\n".join(list(profile.hands_on) + list(profile.in_development) + list(profile.stack))
    out = []
    for word in _TOOL_WORD_RE.findall(sentence or ""):
        if word.lower() in _GENERIC_WORDS:
            continue
        if not re.search(r"(?<![\w+#])" + re.escape(word) + r"(?![+#]|[A-Za-z0-9])", vocabulary, re.IGNORECASE):
            out.append(word)
    return sorted(set(out))


def violations(parts: Dict[str, Any], chosen: Sequence[Any], lang: str, profile: Profile) -> List[str]:
    """What is wrong with the model's own sentences; empty when the letter may go out. PURE."""
    own = " ".join([parts["who"], parts["tools"], parts["value"]] + [c["lead_in"] for c in parts["achievements"]])
    out = []
    # stricter than «the number exists somewhere in the profile»: numbers arrive only inside the inserted phrases,
    # so one in the model's own sentence is its own claim, whatever its value
    if numbers(own):
        out.append("числа в тексте модели (числа бывают только в готовых фразах профиля): " + ", ".join(sorted(set(numbers(own)))))
    for rx, what in ((_LEADERSHIP_RE, "своё утверждение о руководстве"), (_SENIORITY_RE, "своё утверждение о грейде")):
        if rx.search(own):
            out.append(f"{what}: «{rx.search(own).group(0)}»")
    never = [t for t in profile.never_claim if re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", own, re.IGNORECASE)]
    if never:
        out.append("то, что нельзя заявлять: " + ", ".join(never))
    for sentence in _SENTENCE_RE.split(own):
        if _LOCAL_MODELS_RE.search(sentence) and not _EXPERIMENTING_RE.search(sentence):
            out.append("локальные модели без «экспериментирую»")
    unknown = unknown_tools(parts["tools"], profile)
    if unknown:
        out.append("инструменты, которых нет в профиле: " + ", ".join(unknown))
    if len(chosen) < 2:
        out.append("выбрано меньше двух достижений")
    if agents.has_foreign_script(own):
        out.append("посторонние символы")
    if letter_lang(own) != lang:
        out.append("язык не совпадает с языком вакансии")
    return out


# --- assembling --------------------------------------------------------------

def join_lead_in(lead_in: str, phrase: str) -> str:
    """The model's lead-in and the profile's phrase as one sentence. The phrase's words stay; only its first
    letter goes lower-case when the sentence continues into it. PURE."""
    lead_in = (lead_in or "").strip()
    if not lead_in:
        return phrase
    continues = lead_in[-1] not in ".!?:"
    if continues and len(phrase) > 1 and phrase[0].isupper() and phrase[1].islower():
        phrase = phrase[0].lower() + phrase[1:]
    return f"{lead_in} {phrase}"


def _clean(text: Any) -> str:
    return agents.strip_long_dashes(strip_ending(" ".join(str(text or "").split())))


def parse(data: Any, profile: Profile) -> Tuple[Dict[str, Any], List[Any]]:
    """The tool answer cleaned, and the chosen achievements (known ids, no repeats, three at most). PURE."""
    data = data if isinstance(data, dict) else {}
    by_id = {a.id: a for a in usable(profile)}
    picks, chosen, seen = [], [], set()
    for entry in data.get("achievements") if isinstance(data.get("achievements"), list) else []:
        aid = entry.get("id") if isinstance(entry, dict) else None
        if aid not in by_id or aid in seen or len(chosen) == 3:
            continue
        seen.add(aid)
        lead_in = _clean(entry.get("lead_in"))
        picks.append({"id": aid, "lead_in": lead_in if len(lead_in) <= MAX_LEAD_IN else ""})
        chosen.append(by_id[aid])
    parts = {k: _clean(data.get(k)) for k in ("who", "tools", "value")}
    parts["achievements"] = picks
    return parts, chosen


def assemble(parts: Dict[str, Any], chosen: Sequence[Any], lang: str, profile: Profile) -> str:
    """greeting, who I am, the achievements, what I do and why, the ending. PURE."""
    sentences = []
    for pick, achievement in zip(parts["achievements"], chosen):
        phrase = achievement.ru if lang == "ru" else achievement.en
        sentence = join_lead_in(pick["lead_in"], phrase.strip())
        sentences.append(sentence if sentence.endswith((".", "!", "?")) else sentence + ".")
    paragraphs = [_GREETING[lang], parts["who"], " ".join(sentences),
                  " ".join(p for p in (parts["tools"], parts["value"]) if p), profile.letter_ending[lang].strip()]
    return "\n\n".join(p for p in paragraphs if p)


def word_count(letter: str) -> int:
    """Words of the letter, links not counted. PURE."""
    return len(re.findall(r"[^\W_]+(?:[-’'][^\W_]+)*", re.sub(r"https?://\S+", "", letter or "")))


# --- the call ----------------------------------------------------------------

def tool(profile: Profile) -> Dict[str, Any]:
    return {
        "name": "submit_letter",
        "description": "Submit the parts of the cover letter.",
        "input_schema": {
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "1-2 sentences: who I am, as this role needs to hear it."},
                "achievements": {
                    "type": "array", "minItems": 2, "maxItems": 3,
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "enum": [a.id for a in usable(profile)]},
                            "lead_in": {"type": "string", "description": "A few words before the phrase, or empty."},
                        },
                        "required": ["id", "lead_in"],
                    },
                },
                "tools": {"type": "string", "description": "ONE sentence: what I build myself and with what."},
                "value": {"type": "string", "description": "ONE sentence: what matters to me in the work."},
            },
            "required": ["who", "achievements", "tools", "value"],
        },
    }


def system_prompt(profile: Profile) -> str:
    """PURE. Generic rules; the candidate's data comes from the profile."""
    gender = llm._gender_rule(profile.gender)
    achievements = "\n".join(f"- id={a.id}\n  RU: {a.ru}\n  EN: {a.en}" for a in usable(profile))
    return (
        "You prepare the parts of a SHORT cover letter to a recruiter or hiring manager. Business-like and "
        "human, about RESULTS, not about the stack. Answer only by calling `submit_letter`.\n"
        "Code writes the greeting, inserts the chosen achievement phrases VERBATIM and appends the ending. "
        "You never write a greeting, a closing, a link, or an achievement in your own words.\n"
        "- who: 1-2 sentences about who the candidate is and what they do, angled to this role. No years, no "
        "numbers, no seniority level, no claim of leading anyone.\n"
        "- achievements: pick the 2-3 that matter most for THIS vacancy's tasks and company, most relevant "
        "first. lead_in is a few words that connect the phrase to the vacancy («Например,», «В другом "
        "проекте», «For example, I»); it states no fact and no number. In English the lead_in carries the "
        "subject when the phrase needs one.\n"
        "- tools: ONE sentence: what the candidate builds on their own and the main tools, only from HANDS-ON. "
        "Local models may only be mentioned as something the candidate is experimenting with.\n"
        "- value: ONE sentence about what matters to the candidate in the work, plain and concrete.\n"
        "Plain words, short sentences. No jargon or abbreviations beyond AI, LLM, RAG, CI. No long dashes, no "
        "flattery of the company, no «перфект фит» clichés, no digits or number words anywhere in your text.\n"
        "The whole letter, with the phrases code inserts, is about 120-180 words: keep your parts short.\n\n"
        f"{gender}\n\n"
        f"HANDS-ON:\n{llm._render_bullets(profile.hands_on)}\n\n"
        f"IN DEVELOPMENT (only as «экспериментирую» / «experimenting»):\n{llm._render_bullets(profile.in_development)}\n\n"
        f"NEVER CLAIM:\n{llm._render_bullets(profile.never_claim)}\n\n"
        f"ACHIEVEMENTS (choose by id):\n{achievements}"
    )


def user_prompt(extracted: Any, posting: str, research: Optional[Dict[str, Any]], lang: str) -> str:
    context = {"title": extracted.title, "company": extracted.company}
    if research:
        context["research"] = research
    language = "RUSSIAN" if lang == "ru" else "ENGLISH"
    return (
        f"LANGUAGE (MANDATORY): write every part in {language}.\n"
        f"CONTEXT: {json.dumps(context, ensure_ascii=False)}\n\nVACANCY:\n{posting}"
    )


def compose(client: Any, extracted: Any, raw_text: str, fetched_text: Optional[str],
            research: Optional[Dict[str, Any]], model: str, profile: Profile) -> Dict[str, Any]:
    """{text, lang, warnings, attempts, achievements}. A letter that breaks a rule is generated once more;
    if it still does, it is returned with ``warnings`` (shown beside the draft, never inside it)."""
    posting = posting_text(raw_text, fetched_text)
    lang = letter_lang(posting)
    system, user = system_prompt(profile), user_prompt(extracted, posting, research, lang)
    problems: List[str] = []
    for attempt in (1, 2):
        note = ("\n\nYOUR PREVIOUS ANSWER WAS REJECTED: " + "; ".join(problems) + ". Fix exactly that.") if problems else ""
        with llm.usage_step("draft"):
            data = client.complete_tool(system, user + note, tool(profile), max_tokens=LETTER_MAX_TOKENS, model=model,
                                        cache_system=llm.should_cache_system(system, model, [tool(profile)]))
        parts, chosen = parse(data, profile)
        for key in ("who", "tools", "value"):
            parts[key] = agents.normalize_company(parts[key], extracted.company)
        text = assemble(parts, chosen, lang, profile)
        problems = violations(parts, chosen, lang, profile)
        if not problems:
            break
    return {"text": text, "lang": lang, "warnings": problems, "attempts": attempt,
            "achievements": [a.id for a in chosen]}
