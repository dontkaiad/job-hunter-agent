"""The posting's requirements, quoted by a separate cheap call and shown by code.

The postings are invented. Each keeps the SHAPE of a real one: headings on their own lines, with an
emoji, inside a flattened page, with «:» or «_», or no headings at all. The profile is fictional.
"""

from __future__ import annotations

import json

import pytest

from job_hunter import bot, llm, obs, pipeline, requirements as R, store, verdict
from job_hunter.pipeline import Deps
from job_hunter.profile import parse_profile
from job_hunter.states import REJECTED, SURFACED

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


# --- is it stated in the profile? ------------------------------------------------

HANDS = ["Python and FastAPI services", "Docker, GitHub Actions, Linux", "LangGraph agents in production", "Git"]
DEV = ["Kubernetes (learning)"]


@pytest.mark.parametrize("quote, names", [
    ("Знакомство с инструментами LangSmith, MLflow, Airflow или Prometheus", ["LangSmith", "MLflow", "Airflow", "Prometheus"]),
    ("Практический опыт с MCP (Model Context Protocol)", ["MCP"]),
    ("Опыт работы с Django и FastAPI", ["Django", "FastAPI"]),
    ("Experience building LLM-backed products with Node.js", ["Node.js"]),
    ("Confidence working with cloud platforms (AWS preferred)", ["AWS"]),
    ("Опыт с C# и C++", ["C#", "C++"]),
    ("Strong English communication is required", []),
    ("Hands-on experience with retrieval and tool use", []),
])
def test_tools_named_in_a_requirement(quote, names):
    assert R.tool_names(quote) == names


@pytest.mark.parametrize("coverage, quote, evidence, expected", [
    ("yes", "Опыт с Docker и Git", "Docker, GitHub Actions, Linux", "stated"),
    ("yes", "Опыт с Docker и Git", "github actions", "stated"),                    # a verbatim piece of a line
    ("yes", "Опыт с Docker и Git", "Docker and Git every day", "not_stated"),      # not in the profile
    ("yes", "Опыт с Docker и Git", "", "not_stated"),
    ("yes", "Знание MLflow и Airflow", "Python and FastAPI services", "not_stated"),   # none of the tools is there
    ("yes", "Опыт с Docker и Kubernetes", "Docker, GitHub Actions, Linux", "partial"),  # one tool is not
    ("yes", "Опыт с Kubernetes", "Kubernetes (learning)", "not_stated"),           # only in development
    ("yes", "Понимание контейнеров", "Kubernetes (learning)", "partial"),
    ("partial", "Опыт с Docker", "Docker, GitHub Actions, Linux", "partial"),
    ("no", "Опыт с Docker", "Docker, GitHub Actions, Linux", "not_stated"),        # a «no» is never raised
    ("junk", "Опыт с Docker", "Docker, GitHub Actions, Linux", "not_stated"),
    ("yes", "Опыт с Java и JavaScript", "Python and FastAPI services", "not_stated"),
    ("yes", "Опыт разработки на Python от 3 лет", "Python and FastAPI services", "unchecked"),
    ("no", "5+ years of production experience", "", "unchecked"),
    ("yes", "Высшее техническое образование", "Git", "unchecked"),
    ("no", "A degree in computer science", "", "unchecked"),
])
def test_the_models_yes_is_checked_against_the_profile(coverage, quote, evidence, expected):
    assert R.check_coverage(coverage, quote, evidence, HANDS, DEV) == expected


def test_java_is_not_javascript():
    assert R.check_coverage("yes", "Опыт с Java", "JavaScript apps", ["JavaScript apps"]) == "not_stated"


# --- the block --------------------------------------------------------------------

ANSWER = [
    {"quote": "Опыт коммерческой backend-разработки", "coverage": "yes", "evidence": "Python and FastAPI services"},
    {"quote": "Практический опыт работы с Docker и Kubernetes", "coverage": "yes", "evidence": "Docker, GitHub Actions, Linux"},
    {"quote": "Опыт работы с LangGraph и LangChain", "coverage": "no", "evidence": ""},
    {"quote": "Разработка AI-агентов и интеграция LLM API", "coverage": "no", "evidence": ""},
    {"quote": "Знание современного C++ и STL", "coverage": "yes", "evidence": "C++ since 2010"},
    {"quote": "Опыт с Kubernetes в проде", "coverage": "no", "evidence": ""},
    {"quote": "Высшее техническое образование (предпочтительно МГТУ или ВШЭ)", "coverage": "no", "evidence": ""},
]


def test_the_block_is_written_by_code():
    out = R.build(ANSWER, [BOARD], HANDS, DEV)
    assert out["block"].split("\n") == [
        "Требования из вакансии:",
        "⚠️ Требуют (раздел «Наши пожелания к кандидатам»): «Практический опыт работы с Docker и Kubernetes» — в профиле указано частично.",
        "⚠️ Требуют (раздел «Наши пожелания к кандидатам»): «Высшее техническое образование (предпочтительно МГТУ или ВШЭ)».",
        "➖ Не обязательное (раздел «Будет плюсом»): «Опыт работы с LangGraph и LangChain» — в профиле не указано.",
        "➖ Не обязательное (раздел «Будет плюсом»): «Знание современного C++ и STL» — в профиле не указано.",
        "❔ Насколько обязательно, в тексте не сказано: «Разработка AI-агентов и интеграция LLM API» — в профиле не указано.",
        "❔ В тексте не нашёл такой цитаты: «Опыт с Kubernetes в проде» — в профиле не указано.",
        "✅ Указано в профиле: 1 из 7.",
    ]
    cpp = next(i for i in out["items"] if "C++" in i["quote"])
    assert cpp["model_coverage"] == "yes" and cpp["evidence_found"] is False and cpp["coverage"] == "not_stated"


@pytest.mark.parametrize("posting", [BOARD, FLAT_EN])
def test_the_block_never_judges_the_candidate(posting):
    answer = [{"quote": q, "coverage": "no", "evidence": ""} for q in
              ("Experience building backend services and APIs", "Опыт коммерческой backend-разработки")]
    block = R.build(answer, [posting], HANDS)["block"].lower()
    for word in ("нет у", "отсутств", "не владе", "не имеет", "lack", "does not have", "missing from you"):
        assert word not in block


def test_english_posting_english_templates():
    answer = [{"quote": "Experience with event-streaming systems", "coverage": "no", "evidence": ""},
              {"quote": "Solid grounding in observability practices", "coverage": "yes", "evidence": "Git"}]
    assert R.build(answer, [FLAT_EN], HANDS)["block"].split("\n") == [
        "Requirements in the posting:",
        "➖ Not mandatory (section “Desired”): “Experience with event-streaming systems” — not stated in the profile.",
        "✅ Stated in the profile: 1 of 2.",
    ]


@pytest.mark.parametrize("junk", [None, 7, "text", [], [None, 1, {}, {"quote": "  "}]])
def test_nothing_to_show_gives_no_block(junk):
    assert R.build(junk, [BOARD], HANDS) == {"block": None, "items": []}


def test_the_same_requirement_twice_is_one_line():
    answer = [{"quote": "Опыт работы с LangGraph и LangChain", "coverage": "no", "evidence": ""}] * 2
    assert len(R.build(answer, [BOARD], HANDS)["items"]) == 1


@pytest.mark.parametrize("n", [3, 12, 40])
def test_a_hidden_requirement_line_is_always_counted(n):
    quotes = [f"Опыт работы с системой номер {i} и с очень длинным хвостом описания задачи" for i in range(n)]
    text = "Требования:\n" + "\n".join("- " + q for q in quotes)
    block = R.build([{"quote": q, "coverage": "no", "evidence": ""} for q in quotes], [text], HANDS)["block"]
    shown = sum(l.startswith("⚠️") for l in block.split("\n"))
    assert len(block) <= R.MAX_BLOCK_CHARS and block.endswith(f"✅ Указано в профиле: 0 из {n}.")
    assert (shown == n and "…и ещё" not in block) or f"…и ещё пунктов требований: {n - shown}." in block


def test_the_opinion_goes_below_and_only_it_is_cut():
    block = "Требования из вакансии:\n⚠️ x\n✅ Указано в профиле: 0 из 1."
    joined = R.with_opinion(block, "Хороший фит.\n✅ да.")
    assert joined == block + "\n\n— Мнение модели (требования может смягчать) —\nХороший фит.\n✅ да."
    long = R.with_opinion(block, "слово " * 2000)
    assert long.startswith(block) and long.endswith("…") and len(long) <= R.MAX_CARD_CHARS + 100
    assert R.with_opinion(None, "текст") == "текст" and R.with_opinion(block, None) == block


def test_the_composed_card_puts_the_block_above_the_opinion():
    v = verdict.Verdict("yes", "ок", [])
    block = "Требования из вакансии:\n✅ Указано в профиле: 1 из 1."
    assert verdict.compose_reasoning(v, "мнение", None, block) == (
        f"{v.headline}\n{block}\n\n— Мнение модели (требования может смягчать) —\nмнение")
    assert verdict.compose_reasoning(v, "мнение", None) == v.headline + "\nмнение"


# --- the call and the pipeline ----------------------------------------------------

PROFILE = parse_profile({"hands_on": HANDS, "in_development": DEV, "never_claim": ["Rust"],
                         "salary_floor_rub": 100000, "years_experience": {"ai": 1}})


class ReqLLM:
    """The scorer answers as on prod; the requirement tool answers with ANSWER (or fails)."""

    def __init__(self, score=80, answer=ANSWER, fail=False):
        self.score, self.answer, self.fail, self.calls = score, answer, fail, []

    def complete(self, system, user, **kw):
        return json.dumps({"title": "AI Engineer", "stack": ["llm"], "remote": True})

    def complete_tool(self, system, user, tool, **kw):
        self.calls.append((tool["name"], system, user, kw))
        if tool["name"] == "submit_requirements":
            if self.fail:
                raise ValueError("tool call truncated by max_tokens")
            return {"requirements": self.answer}
        return {"relevance_score": self.score, "insufficient_content": False, "reasoning": "Фит — мнение модели."}

    def names(self):
        return [c[0] for c in self.calls]


def test_the_call_cannot_score_or_park():
    schema = llm.REQUIREMENTS_TOOL["input_schema"]
    assert set(schema["properties"]) == {"requirements"}
    assert set(schema["properties"]["requirements"]["items"]["properties"]) == {"quote", "coverage", "evidence"}
    system = llm.build_requirements_system(PROFILE)
    assert "LangGraph agents in production" in system and "Kubernetes (learning)" in system and "Rust" in system
    assert "score" not in system.lower() and "insufficient" not in system.lower()


def _harvest(conn, fake_fx, client, mid, **kw):
    deps = Deps(llm_client=client, fx=fake_fx, profile=PROFILE, requirement_lines=True, **kw)
    item_id = store.insert_item(conn, raw_text=BOARD, source_channel="@c", source_message_id=mid)
    pipeline.run_to_gate(conn, item_id, deps=deps)
    item = store.get_item(conn, item_id)
    return item, json.loads(item.extracted_json)


def test_a_surfaced_card_gets_the_block_and_keeps_its_score(conn, fake_fx):
    client = ReqLLM()
    item, data = _harvest(conn, fake_fx, client, "r1")
    assert (item.state, item.relevance_score) == (SURFACED, 80.0)
    assert data["requirement_block"].startswith("Требования из вакансии:") and len(data["requirement_items"]) == 7
    assert data["Обоснование"] == "Фит — мнение модели."                       # the scorer's text is untouched
    assert client.names() == ["submit_score", "submit_requirements"]
    card = bot.render_surfaced(item, None)
    assert card.index("Требования из вакансии") < card.index("Мнение модели") < card.index("Фит — мнение модели")


def test_a_rejected_card_costs_no_call(conn, fake_fx):
    client = ReqLLM(score=20)
    item, data = _harvest(conn, fake_fx, client, "r2")
    assert item.state == REJECTED and "submit_requirements" not in client.names() and "requirement_block" not in data


def test_a_failed_call_never_blocks_surfacing(conn, fake_fx, capsys):
    item, data = _harvest(conn, fake_fx, ReqLLM(fail=True), "r3")
    assert (item.state, item.relevance_score) == (SURFACED, 80.0) and "requirement_block" not in data
    assert "failed (surfaced without the block): ValueError" in capsys.readouterr().out


def test_the_switch_is_off_without_build_deps_and_on_with_it(conn, fake_fx):
    from job_hunter.config import Config
    assert Deps().requirement_lines is False
    assert bot.build_deps(Config(anthropic_api_key=None)).requirement_lines is True


def test_a_profile_without_hands_on_is_reported_at_startup():
    deps = Deps(profile=parse_profile({"salary_floor_rub": 1, "years_experience": {"ai": 1}}), requirement_lines=True)
    assert obs.missing_profile_keys(deps) == {"requirements": ["hands_on"]}
    assert obs.missing_profile_keys(Deps(profile=PROFILE, requirement_lines=True)) == {}


# --- cutting a long sentence ------------------------------------------------------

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




# --- the dashboard ----------------------------------------------------------------

def test_the_dashboard_shows_the_block_on_pending_and_decided_cards(conn, fake_fx):
    from job_hunter import webapi

    item, _ = _harvest(conn, fake_fx, ReqLLM(), "w1")
    pending = webapi._build_item_detail(conn, item, None, profile=PROFILE).reasoning
    assert pending.index("Откликаться") < pending.index("Требования из вакансии") < pending.index("Мнение модели")
    store.update_state(conn, item.id, "approved", from_state=item.state, kind="deterministic", actor="user", reason="t")
    decided = webapi._build_item_detail(conn, store.get_item(conn, item.id), None, profile=PROFILE).reasoning
    assert decided.startswith("Требования из вакансии:") and "Мнение модели" in decided
