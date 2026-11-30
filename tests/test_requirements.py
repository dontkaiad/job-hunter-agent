"""Requirements are quoted by the model; how mandatory they are is decided by code.

The postings are invented. Each keeps the SHAPE of a real one: headings on their own lines, with an
emoji, inside a flattened page, with «:» or «_», or no headings at all.
"""

from __future__ import annotations

import json

import pytest

from job_hunter import bot, llm, pipeline, requirements as R, store
from job_hunter.pipeline import Deps
from job_hunter.schema_extract import ExtractResult
from job_hunter.states import SURFACED

BOARD = """#middle #удаленка
Examplesoft
☑️ Чем предстоит заниматься
-Разработка AI-агентов и интеграция LLM API
☑️ Наши пожелания к кандидатам
-Опыт коммерческой backend-разработки
-Практический опыт работы с Docker и Kubernetes
-Высшее техническое образование (предпочтительно МГТУ или ВШЭ)
-Опыт классической разработки не является обязательным
-Опыт реализации аналогичных проектов обязателен
-Знание Grafana будет плюсом
☑️ Будет плюсом
-Опыт работы с LangGraph и LangChain
-Знание современного C++ и STL
Контакты: hr@example.test"""

FLAT_EN = ("About Examplecorp We build tools. Responsibilities In this role you will build agents Qualifications "
           "We welcome applicants. Required: Experience building backend services and APIs. Solid grounding in "
           "observability practices. Desired: Experience with event-streaming systems. Location Remote. Strong "
           "English communication is required.")
UNDERSCORE = ("The Role_ // We build AI. About You_ A track record of taking agents into production Hands-on "
              "experience with retrieval and tool use Nice To Have_ Experience building integrations such as MCP")
MUST = ("What you'll do Design agents with an AI review bot Must-haves 5+ years of building production software "
        "Nice to have Experience in a regulated industry")


def _sev(quote, *texts):
    r = R.classify(quote, texts)
    return r["severity"], r["source"], r["heading"]


@pytest.mark.parametrize("text, quote, expected", [
    (BOARD, "Практический опыт работы с Docker и Kubernetes", ("required", "section", "Наши пожелания к кандидатам")),
    (BOARD, "Опыт работы с LangGraph и LangChain", ("optional", "section", "Будет плюсом")),
    (BOARD, "Знание современного C++ и STL", ("optional", "section", "Будет плюсом")),
    (BOARD, "Разработка AI-агентов и интеграция LLM API", ("unknown", None, "Чем предстоит заниматься")),
    (FLAT_EN, "Experience building backend services and APIs", ("required", "section", "Required")),
    (FLAT_EN, "Experience with event-streaming systems", ("optional", "section", "Desired")),
    (UNDERSCORE, "A track record of taking agents into production", ("required", "section", "About You")),
    (UNDERSCORE, "Experience building integrations such as MCP", ("optional", "section", "Nice To Have")),
    (MUST, "5+ years of building production software", ("required", "section", "Must-haves")),
    (MUST, "Experience in a regulated industry", ("optional", "section", "Nice to have")),
    ("Кто нам подходит Вы фулстек по умолчанию", "Вы фулстек по умолчанию", ("required", "section", "Кто нам подходит")),
    ("What We Look For Hands-on engineering ability", "Hands-on engineering ability",
     ("required", "section", "What We Look For")),
])
def test_the_section_decides(text, quote, expected):
    assert _sev(quote, text) == expected


@pytest.mark.parametrize("heading, kind", [
    ("Что ожидаем от кандидатов:", "required"), ("Вам предстоит:", "other"), ("Какие задачи вас ждут:", "other"),
    ("To apply:", "other"), ("How we work", "other"), ("Мы ждём, что вы:", "required"), ("Мы ждем, что вы:", "required"),
    ("Что важно:", "other"),
])
def test_heading_variants(heading, kind):
    assert [h["kind"] for h in R.find_headings(heading + "\n- пункт")] == [kind]


def test_what_matters_closes_the_requirements_section():
    text = "Требования:\n- Опыт с очередями\nЧто важно:\n- Честность и открытость"
    assert _sev("Опыт с очередями", text)[0] == "required"
    assert _sev("Честность и открытость", text)[:2] == ("unknown", None)


def test_you_might_thrive_is_not_a_requirements_section():
    text = ("In this role you will own delivery You might thrive in this role if you Bring 5+ years of experience")
    assert _sev("Bring 5+ years of experience", text)[:2] == ("unknown", None)


def test_no_headings_and_a_word_in_a_sentence():
    assert _sev("Python, LLM и агенты", "Ищем разработчика. Python, LLM и агенты. Пишите @hr") == ("unknown", None, None)
    assert R.find_headings("Experience with queues is required here. Travel up to 50% is required.") == []


def test_the_items_own_marker_wins():
    assert _sev("Опыт классической разработки не является обязательным", BOARD)[:2] == ("optional", "item")
    assert _sev("Опыт реализации аналогичных проектов", BOARD)[:2] == ("required", "item")
    assert _sev("Знание Grafana будет плюсом", BOARD)[:2] == ("optional", "item")
    assert _sev("Strong English communication", FLAT_EN)[:2] == ("required", "item")


def test_words_in_parentheses_do_not_count():
    assert _sev("Высшее техническое образование", BOARD)[:2] == ("required", "section")


def test_sections_never_run_from_the_post_into_the_page():
    assert _sev("Experience with Rust services", "Requirements:\n- Python backend", "Experience with Rust services") \
        == ("unknown", None, None)


def test_a_quote_standing_twice_is_read_in_the_requirements_section():
    text = "Задачи:\n- Опыт с очередями\nТребования:\n- Опыт с очередями"
    assert _sev("Опыт с очередями", text)[0] == "required"


@pytest.mark.parametrize("quote", [
    "опыт КОММЕРЧЕСКОЙ backend‑разработки.", "- Опыт   коммерческой\nbackend-разработки", "• Опыт коммерческой backend–разработки",
])
def test_normalisation_makes_a_faithful_copy_match(quote):
    r = R.classify(quote, [BOARD])
    assert r["found"] and r["quote"] == "Опыт коммерческой backend-разработки"


def test_yo_and_quote_marks_are_normalised():
    assert R.find_quote('Знание "умных" счётчиков', "Требования: знание «умных» счетчиков")


@pytest.mark.parametrize("quote", [
    "Практический опыт с Docker и Kubernetes",          # a word is missing: a paraphrase must not pass
    "Опыт с Kubernetes", "Docker", "", "Опыт работы с LangGraph и LangChain и ещё чем-то",
])
def test_no_fuzzy_matching(quote):
    assert R.classify(quote, [BOARD])["found"] is False


def test_a_quote_cut_inside_a_word_does_not_match():
    assert R.find_quote("Experience with Java", "Requirements: Experience with JavaScript") == []


# --- the model's own severity talk ------------------------------------------

@pytest.mark.parametrize("sentence", [
    "Это не критично для роли.", "Требования не выглядят критичными для ядра.", "Это мягкое требование и не блокирует.",
    "Отсутствие не является блокером.", "Пробел есть, хотя и не блокирующий для middle.", "Это может быть освоено на месте.",
    "Кандидат быстро адаптируется к новым доменам.", "Роль не требует формального трудового стажа.",
    "Степень не требуется.", "Это будет плюсом, не более.", "Желательный опыт отсутствует.",
    "A gap, though not a blocker for written work.", "English is not a disqualifier.", "The role does not require a degree.",
    "No hard degree requirement is stated.", "Kafka is nice-to-have.", "ML is a desired qualification.",
    "Это прописано в HARD-секции.", "Раздел требований, т.е. HARD.", "Помечено как (SOFT).",
    "The posting names no years, so this is a soft expectation.", "No hard blockers, only mild headwinds.",
    "Middle-grade autonomy expected; no formal degree or seniority proof required; remote.",
    "Фит хороший, явных блокеров нет, без жёстких блокеров.", "No formal years are required.",
    "Это может быть интерпретировано как hard.", "Soft skills matter in this role.", "Раздел Hard-секция.",
])
def test_severity_talk_is_caught(sentence):
    assert R.severity_talk(sentence)


@pytest.mark.parametrize("sentence", [
    "Роль про AI-агентов и RAG, это есть в опыте.", "Роль названа Senior, а целевой грейд Middle.",
    "Стек совпадает: Python, FastAPI и PostgreSQL.", "Агенты освоены в production.",
    "The stack overlaps strongly with the profile.", "The title says Senior while the duties read as hands-on.",
    "Работа требует переезда на Кипр.", "The posting requires 5 years of experience.", "No hard-coded rules, plain software.",
    "No explicit presales or requirements-gathering experience is in the profile.",
    "She has no experience with the required stack.", "The team builds guardrails and evals.",
])
def test_ordinary_sentences_are_kept(sentence):
    assert R.severity_talk(sentence) is None


@pytest.mark.parametrize("sentence", [
    "Location is handled by a separate deterministic guard and does not affect role-fit scoring.",
    "The candidate's profile flags that a junior-titled role requires a higher figure.",
    "It is unclear whether this meets the candidate's floor.", "Гео проверяет отдельная проверка.",
    "Локация в скоре не учитывается.", "Зарплата выше минимального порога.", "Ниже порога зарплаты из профиля.",
])
def test_talk_about_the_system_is_dropped(sentence):
    assert R.internal_talk(sentence)
    out = R.compose(60, sentence, "", [], ["Требования:\n- Python"])
    assert sentence not in out["reasoning"] and out["dropped"][0]["kind"] == "internal"


@pytest.mark.parametrize("sentence", [
    "The team builds guardrails against hallucinations.", "Роль про детерминированные пайплайны и эвалы.",
    "Вакансия не называет зарплату.", "The posting states no salary.",
])
def test_ordinary_talk_is_not_internal(sentence):
    assert R.internal_talk(sentence) is None


def test_a_quote_too_short_to_place_is_not_called_missing():
    text = "Требуется Senior AI Engineer"
    short = R.classify("Senior", [text])
    assert (short["found"], short["short"]) == (False, True)
    assert R.classify("Junior", [text])["short"] is False
    out = R.compose(62, "", "", [{"quote": "Senior", "coverage": "none", "note": ""}], [text])
    assert "❔ Цитата слишком короткая, раздел не определяю: «Senior»." in out["reasoning"]
    assert "не нашёл" not in out["reasoning"]


@pytest.mark.parametrize("text, lang", [
    ("Требуется «Senior AI Engineer (Python / LLM / AI Agents)» Remote Компания ищет специалиста. "
     "Навыки: #Python #LLM #Langgraph #FastAPI #PostgreSQL #ApacheKafka", "ru"),
    ("Разработка AI-агентов на LangGraph", "ru"),
    ("Applied AI Engineer. Remote. Strong English communication is required.", "en"),
    ("AI Engineer, LLM. Contact: Иван", "en"), ("", "en"),
])
def test_the_language_of_the_answer(text, lang):
    assert llm.posting_lang(text) == lang


@pytest.mark.parametrize("text, language", [(BOARD, "in RUSSIAN."), (FLAT_EN, "in ENGLISH.")])
def test_code_tells_the_model_the_language(text, language):
    seen = []

    class Spy(PartsLLM):
        def complete_tool(self, system, user, tool, **kw):
            seen.append((system, user))
            return super().complete_tool(system, user, tool, **kw)

    llm.llm_score(Spy(ANSWER), ExtractResult(title="t", source_channel="@c"), text)
    system, user = seen[0]
    assert language in user and "LANGUAGE (MANDATORY)" in user
    assert "NEVER mention how this system works" in system and "There is no field for a verdict or for risks" in system
    assert set(llm.SCORE_TOOL["input_schema"]["properties"]) == {
        "relevance_score", "insufficient_content", "fit_stack", "fit_duties", "gaps", "missing"}


# --- the composed text ------------------------------------------------------

PARTS = {
    "fit_stack": "✅ Стек про агентов и LLM, это есть в опыте.",
    "fit_duties": "Роль не требует трудового стажа.",
    "gaps": [
        {"quote": "Опыт работы с LangGraph и LangChain", "coverage": "partial", "note": "LangGraph есть, LangChain нет."},
        {"quote": "Практический опыт работы с Docker и Kubernetes", "coverage": "partial",
         "note": "Docker есть, Kubernetes можно освоить быстро."},
        {"quote": "Опыт с Kubernetes в проде", "coverage": "none", "note": "Такого в профиле нет."},
        {"quote": "Разработка AI-агентов и интеграция LLM API", "coverage": "partial", "note": ""},
    ],
}


def test_the_text_is_written_by_code():
    out = R.compose(72, texts=[BOARD], lang="ru", **PARTS)
    assert out["reasoning"].split("\n") == [
        "Хороший фит по роли — 72/100",
        "✅ Стек про агентов и LLM, это есть в опыте.",
        "⚠️ Требуют (раздел «Наши пожелания к кандидатам»): «Практический опыт работы с Docker и Kubernetes».",
        "➖ Не обязательное (раздел «Будет плюсом»): «Опыт работы с LangGraph и LangChain». LangGraph есть, LangChain нет.",
        "❔ Насколько обязательно, в тексте не сказано: «Разработка AI-агентов и интеграция LLM API».",
        "❔ В тексте не нашёл такой цитаты: «Опыт с Kubernetes в проде». Такого в профиле нет.",
    ]
    assert [(d["field"], d["matched"]) for d in out["dropped"]] == [("fit_duties", "не требует"), ("note", "можно осво")]
    assert [g["severity"] for g in out["gaps"]] == ["optional", "required", "unknown", "unknown"]


@pytest.mark.parametrize("score, words", [(100, "Сильный"), (75, "Сильный"), (74, "Хороший"), (60, "Хороший"),
                                          (59, "Умеренный"), (50, "Умеренный"), (49, "Слабый"), (0, "Слабый")])
def test_the_verdict_line_comes_from_the_score(score, words):
    assert R.verdict_line(score) == f"{words} фит по роли — {score}/100"


def test_english_and_no_internal_labels():
    out = R.compose(80, "Agents are the core of the stack.", "A soft spot: hard to say.",
                    [{"quote": "Experience with event-streaming systems", "coverage": "none", "note": "SOFT gap."}],
                    [FLAT_EN], lang="en")
    assert out["reasoning"].split("\n") == [
        "Strong role fit — 80/100", "✅ Agents are the core of the stack.",
        "➖ Not mandatory (section “Desired”): “Experience with event-streaming systems”."]
    assert len(out["dropped"]) == 2


def _long(n, note="Такого в профиле нет, подробности ниже. "):
    gaps = [{"quote": f"Опыт работы с системой номер {i} " + "и очень длинным хвостом " * 5, "coverage": "none",
             "note": note * 5} for i in range(n)]
    return gaps, "Требования:\n" + "\n".join("- " + g["quote"] for g in gaps)


def test_notes_go_before_any_requirement_line():
    gaps, text = _long(10)
    out = R.compose(60, "Стек совпадает.", "Задачи совпадают.", gaps, [text])
    lines = out["reasoning"].split("\n")
    assert len(out["reasoning"]) <= R.MAX_REASONING_CHARS
    assert sum(l.startswith("⚠️ Требуют") for l in lines) == 10 and "…и ещё" not in out["reasoning"]
    assert "подробности" in lines[3] and "подробности" not in lines[-1]      # the last notes are cut first


@pytest.mark.parametrize("n", [16, 30, 80])
def test_a_hidden_requirement_line_is_always_counted(n):
    gaps, text = _long(n)
    out = R.compose(60, "Стек совпадает.", "Задачи совпадают.", gaps, [text])
    lines = out["reasoning"].split("\n")
    shown = sum(l.startswith("⚠️ Требуют") for l in lines)
    assert len(out["reasoning"]) <= R.MAX_REASONING_CHARS and len(out["gaps"]) == n
    assert shown < n and lines[-1] == f"…и ещё пунктов требований: {n - shown}."


@pytest.mark.parametrize("junk", [None, 7, ["a"], [None, 1, {}, {"quote": "  "}]])
def test_junk_parts_do_not_crash(junk):
    out = R.compose(50, junk, junk, junk, [None])
    assert out["reasoning"] == "Умеренный фит по роли — 50/100" and out["gaps"] == []


# --- cutting a long sentence ---------------------------------------------------

def _words_are_whole(source: str, clipped: str) -> bool:
    body = clipped.rstrip("…")
    rest = source[len(body):]
    return source.startswith(body) and (not rest or not rest[0].isalnum())


def test_a_short_text_is_left_alone():
    assert R.clip("  Стек совпадает.  ", 300) == "Стек совпадает."


@pytest.mark.parametrize("limit", range(20, 140, 7))
@pytest.mark.parametrize("text", [
    "Стек совпадает: Python, FastAPI, PostgreSQL, Redis, Docker, LangGraph и локальные модели; всё это есть в проектах "
    "кандидата. Дополнительно есть мониторинг и структурированное логирование для клиентских систем.",
    "The role demands end-to-end ownership of AI features from model integration through production deployment, "
    "frontend, evaluation and monitoring (the full-stack requirement is explicit) and knowledge sharing.",
])
def test_a_cut_never_falls_inside_a_word(text, limit):
    out = R.clip(text, limit)
    assert len(out) <= limit
    if len(text) > limit:
        assert out.endswith("…") and _words_are_whole(text, out) and not out.endswith((" …", ",…", ";…", ".…"))


def test_a_sentence_end_is_preferred_to_a_word_end():
    text = "Стек совпадает по всем пунктам. Дополнительно есть очень длинное продолжение про всё остальное."
    assert R.clip(text, 50) == "Стек совпадает по всем пунктам…"


def test_a_long_fit_sentence_is_shown_cut_at_a_boundary():
    sentence = "Стек совпадает: " + "Python, FastAPI, PostgreSQL, " * 20 + "всё есть."
    out = R.compose(60, sentence, "", [], ["Требования:\n- Python"])
    line = out["reasoning"].split("\n")[1]
    assert line.endswith("…") and len(line) <= R.MAX_FIT_SHOWN + 2 and _words_are_whole("✅ " + sentence, line)


# --- scoring ------------------------------------------------------------------

class PartsLLM:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def complete(self, system, user, **kw):
        return json.dumps({"title": "AI Engineer", "stack": ["llm"], "remote": True})

    def complete_tool(self, system, user, tool, **kw):
        self.calls.append(kw)
        return dict(self.answer)


ANSWER = {"relevance_score": 80, "insufficient_content": False, **PARTS}


def test_llm_score_composes_from_parts():
    client = PartsLLM(ANSWER)
    out = llm.llm_score(client, ExtractResult(title="t", source_channel="@c"), BOARD)
    assert out["score"] == 80 and out["reasoning"].startswith("Сильный фит по роли — 80/100")
    assert len(out["gaps"]) == 4 and len(out["dropped"]) == 2
    assert client.calls[0]["max_tokens"] == llm.SCORE_TOOL_MAX_TOKENS


def test_an_answer_with_ready_text_is_left_alone():
    client = PartsLLM({"relevance_score": 55, "insufficient_content": False, "reasoning": "fit"})
    assert llm.llm_score(client, ExtractResult(title="t", source_channel="@c"), BOARD) == {"score": 55, "reasoning": "fit"}


def test_insufficient_content_says_what_is_missing():
    with pytest.raises(llm.InsufficientContent, match="только ссылка"):
        llm.parse_score_tool_input({"relevance_score": None, "insufficient_content": True, "fit_stack": "",
                                    "fit_duties": "", "gaps": [], "missing": "только ссылка"})


def test_the_pipeline_keeps_the_gaps_and_logs_every_drop(conn, fake_fx, capsys):
    deps = Deps(llm_client=PartsLLM(ANSWER), fx=fake_fx)
    item_id = store.insert_item(conn, raw_text=BOARD, source_channel="@c", source_message_id="q1")
    pipeline.run_to_gate(conn, item_id, deps=deps)
    item = store.get_item(conn, item_id)
    data = json.loads(item.extracted_json)
    assert item.state == SURFACED and data["Обоснование"].startswith("Сильный фит по роли — 80/100")
    assert len(data["requirement_gaps"]) == 4 and len(data["dropped_bullets"]) == 2
    log = capsys.readouterr().out
    assert log.count(" dropped ") == 2 and "Роль не требует трудового стажа." in log
    assert "quotes not found in the posting: 1" in log


def test_the_short_borderline_line_keeps_the_requirement():
    class Item:
        extracted_json = json.dumps({pipeline.REASONING_KEY: "Фит — 45/100\n✅ да.\n"
                                     "⚠️ Требуют (раздел «Наши пожелания к кандидатам»): «Kubernetes».\n"
                                     "➖ Не обязательное (раздел «Будет плюсом»): «LangChain»."}, ensure_ascii=False)
    assert bot._borderline_reason(Item()) == "Требуют: «Kubernetes»"
