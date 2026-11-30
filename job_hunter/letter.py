"""A cover letter about results: the model writes who the candidate is for this role, code does the rest.

Everything that states a fact about the candidate is a ready text of the private profile: the
achievements, the «what I build, with what, what matters to me» paragraph (a few variants by role
type) and the ending. The model writes one or two sentences «who I am», and picks two or three
achievements and one paragraph by id. Code writes the greeting and neutral lead-ins, inserts the
ready texts verbatim, so their numbers and verbs cannot change, and checks the model's own
sentences: no technology, tool or model names, no numbers, no claim of leadership or seniority, and
the length of the whole letter.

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
MAX_WHO_SENTENCES = 2
# neutral lead-ins by position: they say nothing about how one achievement relates to another
_LEAD_INS = {"ru": ("Например,", "Также", "Кроме того,"), "en": ("For example,", "Also,", "In addition,")}
_GREETING = {"ru": "Здравствуйте!", "en": "Hello,"}
_CYRILLIC_SHARE_RU = 0.2          # a Russian posting is full of Latin tool names


def usable(profile: Optional[Profile]) -> List[Any]:
    """The achievements a letter may take (the profile can keep one and mark it not for letters)."""
    return [a for a in getattr(profile, "achievements", None) or [] if a.in_letters]


def enabled(profile: Optional[Profile]) -> bool:
    """The results-first letter needs two usable achievements, a «what I do» paragraph and the ending."""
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
_LOCAL_MODELS_RE = re.compile(
    r"локальн\w+\s+(?:\w+\s+)?(?:модел|инференс|llm|запуск|разв[её]рт)|"
    r"\b(?:local|self-hosted|on-prem\w*)\s+(?:\w+\s+)?(?:models?|llms?|inference)\b", re.IGNORECASE)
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

# --- technology, tool and model names ----------------------------------------

_COMMON_TECH = (
    "python java javascript typescript golang kotlin c++ c# php ruby scala react vue angular next.js node.js django "
    "flask fastapi nestjs postgresql postgres mysql mongodb redis clickhouse elasticsearch qdrant pinecone weaviate "
    "milvus pgvector faiss kafka rabbitmq airflow mlflow docker kubernetes k8s terraform ansible jenkins github gitlab "
    "git linux aws gcp azure grafana prometheus datadog sentry langfuse langsmith langchain langgraph llamaindex crewai "
    "autogen openai anthropic claude gpt gemini llama qwen mistral deepseek ollama vllm llama.cpp whisper pytorch "
    "tensorflow keras huggingface rag mcp n8n dify copilot codex graphql grpc websocket sql nosql ocr vlm "
    "питон пайтон докер кубернетес реакт постгрес клод гпт гемини ланчейн").split()
# ordinary words too: only as a name, with the capital letter
_COMMON_TECH_CASED = ("Go", "Rust", "Swift", "Spring", "Express", "Cursor", "Chroma", "REST")
_NOT_NAMES = frozenset("ai llm llms ml api apis it ui ux b2b b2c saas backend frontend production local assisted "
                       "embeddings embedding proxy reverse sql-based and or the for with".split())
_NAME_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+#]*(?:[.\-][A-Za-z0-9+#]+)*[+#]*")


def tech_dictionary(profile: Profile) -> List[str]:
    """Names from the profile's lists: everything in ``stack`` (notes in parentheses aside) and the
    name-shaped words of the other lists, plus a common list. PURE."""
    names = set(_COMMON_TECH)
    for line in profile.stack:
        names.update(w.lower() for w in _NAME_TOKEN_RE.findall(re.sub(r"\([^)]*\)", " ", line)))
    for line in list(profile.hands_on) + list(profile.in_development) + list(profile.never_claim):
        for w in _NAME_TOKEN_RE.findall(line):
            if sum(c.isupper() for c in w) >= 2 or (any(c.isdigit() or c in ".+#" for c in w) and any(c.isalpha() for c in w)):
                names.add(w.lower().rstrip("."))
    return sorted(n for n in names if n not in _NOT_NAMES and len(n) > 1 and any(c.isalpha() for c in n))


def tech_names_in(text: str, profile: Profile, allowed: str = "") -> List[str]:
    """Technology, tool and model names standing in ``text``; the words of ``allowed`` (the company's
    name) do not count. PURE."""
    for word in re.findall(r"\S+", allowed or ""):
        text = re.sub(re.escape(word), " ", text or "", flags=re.IGNORECASE)
    found = []
    for name in tech_dictionary(profile):
        # «llama» is not found inside «llama.cpp»
        m = re.search(r"(?<![A-Za-zА-Яа-я0-9])" + re.escape(name) + r"(?![A-Za-z0-9+#]|\.[A-Za-z])", text or "", re.IGNORECASE)
        if m:
            found.append(m.group(0))
    for name in _COMMON_TECH_CASED:
        if re.search(r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])", text or ""):
            found.append(name)
    return sorted(set(found))


def strip_ending(text: str) -> str:
    """Drop a greeting and every closing-like sentence the model wrote: code writes both. PURE."""
    text = _GREETING_RE.sub("", (text or "").strip())
    return " ".join(s for s in _SENTENCE_RE.split(text) if s and not _ENDING_RE.search(s)).strip()


def violations(who: str, chosen: Sequence[Any], letter_text: str, lang: str, profile: Profile,
               company: str = "") -> List[str]:
    """What is wrong with the letter; empty when it may go out. Only ``who`` is the model's own text. PURE."""
    out = []
    names = tech_names_in(who, profile, company)
    if names:
        out.append("названия технологий в тексте модели: " + ", ".join(names))
    # numbers arrive only inside the profile's ready texts: one in the model's sentence is its own claim
    if numbers(who):
        out.append("числа в тексте модели: " + ", ".join(sorted(set(numbers(who)))))
    for rx, what in ((_LEADERSHIP_RE, "своё утверждение о руководстве"), (_SENIORITY_RE, "своё утверждение о грейде")):
        if rx.search(who):
            out.append(f"{what}: «{rx.search(who).group(0)}»")
    never = [t for t in profile.never_claim if re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", who, re.IGNORECASE)]
    if never:
        out.append("то, что нельзя заявлять: " + ", ".join(never))
    for sentence in _SENTENCE_RE.split(who):
        if _LOCAL_MODELS_RE.search(sentence) and not _EXPERIMENTING_RE.search(sentence):
            out.append("локальные модели без «экспериментирую»")
    if agents.has_foreign_script(who):
        out.append("посторонние символы")
    if not who:
        out.append("пустое «кто я»")
    elif len([s for s in _SENTENCE_RE.split(who) if s]) > MAX_WHO_SENTENCES:
        out.append("«кто я» длиннее двух предложений")
    elif letter_lang(who) != lang:
        out.append("язык не совпадает с языком вакансии")
    if len(chosen) < 2:
        out.append("выбрано меньше двух достижений")
    if word_count(letter_text) > WORDS_MAX:
        out.append(f"объём {word_count(letter_text)} слов, нужно не больше {WORDS_MAX}")
    return out


# --- assembling --------------------------------------------------------------

def join_lead_in(lead_in: str, phrase: str) -> str:
    """A lead-in and the profile's phrase as one sentence. The phrase's words stay; only its first letter
    goes lower-case when the sentence continues into it («I» stays). PURE."""
    if len(phrase) > 1 and phrase[0].isupper() and phrase[1].islower():
        phrase = phrase[0].lower() + phrase[1:]
    return f"{lead_in} {phrase}"


def parse(data: Any, profile: Profile) -> Tuple[str, List[Any], Any]:
    """(who, the chosen achievements: known ids, no repeats, three at most, the «what I do» paragraph:
    the chosen one or the first). PURE."""
    data = data if isinstance(data, dict) else {}
    by_id = {a.id: a for a in usable(profile)}
    chosen: List[Any] = []
    for aid in data.get("achievements") if isinstance(data.get("achievements"), list) else []:
        if isinstance(aid, str) and aid in by_id and by_id[aid] not in chosen and len(chosen) < 3:
            chosen.append(by_id[aid])
    work = next((w for w in profile.letter_work if w.id == data.get("work")), profile.letter_work[0])
    who = agents.strip_long_dashes(strip_ending(" ".join(str(data.get("who") or "").split())))
    return who, chosen, work


def assemble(who: str, chosen: Sequence[Any], work: Any, lang: str, profile: Profile) -> str:
    """greeting, who I am, the achievements, what I do and why, the ending. PURE."""
    sentences = []
    for lead_in, achievement in zip(_LEAD_INS[lang], chosen):
        phrase = (achievement.ru if lang == "ru" else achievement.en).strip()
        sentence = join_lead_in(lead_in, phrase)
        sentences.append(sentence if sentence.endswith((".", "!", "?")) else sentence + ".")
    paragraphs = [_GREETING[lang], who, " ".join(sentences), (work.ru if lang == "ru" else work.en).strip(),
                  profile.letter_ending[lang].strip()]
    return "\n\n".join(p for p in paragraphs if p)


def fit(who: str, chosen: Sequence[Any], work: Any, lang: str, profile: Profile) -> Tuple[str, List[Any]]:
    """The letter and the achievements it holds: over the word limit the third, least relevant one goes. PURE."""
    chosen = list(chosen)
    text = assemble(who, chosen, work, lang, profile)
    if word_count(text) > WORDS_MAX and len(chosen) > 2:
        chosen = chosen[:2]
        text = assemble(who, chosen, work, lang, profile)
    return text, chosen


def word_count(letter: str) -> int:
    """Words of the letter, links not counted. PURE."""
    return len(re.findall(r"[^\W_]+(?:[-’'][^\W_]+)*", re.sub(r"https?://\S+", "", letter or "")))


# --- the call ----------------------------------------------------------------

def tool(profile: Profile) -> Dict[str, Any]:
    return {
        "name": "submit_letter",
        "description": "Submit who the candidate is for this role and the choice of ready texts.",
        "input_schema": {
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "1-2 sentences: who I am, as this role needs to hear it."},
                "achievements": {"type": "array", "minItems": 2, "maxItems": 3,
                                 "items": {"type": "string", "enum": [a.id for a in usable(profile)]},
                                 "description": "Ids, most relevant to this vacancy first."},
                "work": {"type": "string", "enum": [w.id for w in profile.letter_work],
                         "description": "Id of the «what I do» paragraph that suits this role."},
            },
            "required": ["who", "achievements", "work"],
        },
    }


def system_prompt(profile: Profile) -> str:
    """PURE. Generic rules; the candidate's data comes from the profile."""
    achievements = "\n".join(f"- id={a.id}\n  RU: {a.ru}\n  EN: {a.en}" for a in usable(profile))
    work = "\n".join(f"- id={w.id} (for: {w.fits or 'any role'})\n  RU: {w.ru}\n  EN: {w.en}" for w in profile.letter_work)
    return (
        "You prepare a SHORT cover letter to a recruiter or hiring manager. Business-like and human, about "
        "RESULTS. Answer only by calling `submit_letter`.\n"
        "Code writes the greeting, the lead-ins and the ending and inserts the chosen texts VERBATIM. You "
        "write ONLY `who`.\n"
        "- who: 1-2 short sentences (about 25 words) on who the candidate is and what kind of work they do, "
        "angled to this role and company. NO names of technologies, tools, programming languages or models; "
        "no numbers, no years, no seniority level, no claim of leading anyone; nothing the candidate's "
        "lists do not support; do not repeat a requirement of the vacancy as the candidate's experience. "
        "Plain words, no long dashes, no greeting, no closing.\n"
        "- achievements: the ids of the 2-3 that matter most for THIS vacancy's tasks, most relevant first.\n"
        "- work: the id of the paragraph whose role type is closest to this vacancy.\n\n"
        f"{llm._gender_rule(profile.gender)}\n\n"
        f"HANDS-ON:\n{llm._render_bullets(profile.hands_on)}\n\n"
        f"NEVER CLAIM:\n{llm._render_bullets(profile.never_claim)}\n\n"
        f"ACHIEVEMENTS:\n{achievements}\n\n"
        f"WHAT-I-DO PARAGRAPHS:\n{work}"
    )


def user_prompt(extracted: Any, posting: str, research: Optional[Dict[str, Any]], lang: str) -> str:
    context = {"title": extracted.title, "company": extracted.company}
    if research:
        context["research"] = research
    language = "RUSSIAN" if lang == "ru" else "ENGLISH"
    return (
        f"LANGUAGE (MANDATORY): write `who` in {language}.\n"
        f"CONTEXT: {json.dumps(context, ensure_ascii=False)}\n\nVACANCY:\n{posting}"
    )


def compose(client: Any, extracted: Any, raw_text: str, fetched_text: Optional[str],
            research: Optional[Dict[str, Any]], model: str, profile: Profile) -> Dict[str, Any]:
    """{text, lang, warnings, attempts, achievements, work, who}. A letter that breaks a rule is generated
    once more; if it still does, it is returned with ``warnings`` (shown beside the draft, never inside it)."""
    posting = posting_text(raw_text, fetched_text)
    lang = letter_lang(posting)
    system, user = system_prompt(profile), user_prompt(extracted, posting, research, lang)
    problems: List[str] = []
    for attempt in (1, 2):
        note = ("\n\nYOUR PREVIOUS ANSWER WAS REJECTED: " + "; ".join(problems) + ". Fix exactly that.") if problems else ""
        with llm.usage_step("draft"):
            data = client.complete_tool(system, user + note, tool(profile), max_tokens=LETTER_MAX_TOKENS, model=model,
                                        cache_system=llm.should_cache_system(system, model, [tool(profile)]))
        who, chosen, work = parse(data, profile)
        who = agents.normalize_company(who, extracted.company)
        text, chosen = fit(who, chosen, work, lang, profile)
        problems = violations(who, chosen, text, lang, profile, extracted.company or "")
        if not problems:
            break
    return {"text": text, "lang": lang, "warnings": problems, "attempts": attempt,
            "achievements": [a.id for a in chosen], "work": work.id, "who": who}
