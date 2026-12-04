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
    (BOARD, "Практический опыт работы с Docker и Kubernetes", ("unknown", "section", "Наши пожелания к кандидатам")),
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
    ("Что ожидаем от кандидатов:", "required"), ("Вам предстоит:", "duties"), ("Какие задачи вас ждут:", "duties"),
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
    assert _sev("Высшее техническое образование", BOARD)[:2] == ("unknown", "section")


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
    ("yes", "Опыт с Docker и Git", "Docker and Git every day", "stated"),          # the profile names both tools
    ("yes", "Опыт с Docker и Git", "", "stated"),                                   # code reads the tools, not the evidence
    ("yes", "Знание MLflow и Airflow", "Python and FastAPI services", "not_stated"),   # none of the tools is there
    ("yes", "Опыт с Docker и Kubernetes", "Docker, GitHub Actions, Linux", "partial"),  # one tool is not
    ("yes", "Опыт с Kubernetes", "Kubernetes (learning)", "partial"),              # only in development
    ("yes", "Понимание контейнеров", "Kubernetes (learning)", "partial"),
    ("partial", "Опыт с Docker", "Docker, GitHub Actions, Linux", "stated"),       # the tool is named by the profile
    ("no", "Опыт с Docker", "Docker, GitHub Actions, Linux", "stated"),            # the profile names the tool: raised
    ("junk", "Опыт с Docker", "Docker, GitHub Actions, Linux", "stated"),
    ("no", "Опыт с Terraform", "", "not_stated"),                                  # no tool of the profile: a «no» stays
    ("yes", "Опыт с Terraform", "Docker, GitHub Actions, Linux", "not_stated"),    # the evidence names another tool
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
        "Требования: 2 из 6 указаны в профиле, 2 частично, 1 не указаны, 1 не проверяются кодом (годы, диплом).",
        "⚠️ Сказано «обязателен» (нашёл код): «Опыт реализации аналогичных проектов обязателен»",
        "➖ Не обязательное (раздел «Будет плюсом»): «Знание современного C++ и STL» — в профиле не указано.",
        "• Просят (раздел «Наши пожелания к кандидатам»): «Высшее техническое образование (предпочтительно МГТУ или ВШЭ)».",
    ]
    assert [i["quote"] for i in out["skipped"]] == ["Разработка AI-агентов и интеграция LLM API"]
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
        "Requirements: 1 of 2 stated in the profile, 0 partly, 1 not stated.",
        "➖ Not mandatory (section “Desired”): “Experience with event-streaming systems” — not stated in the profile.",
    ]


@pytest.mark.parametrize("junk", [None, 7, "text", [], [None, 1, {}, {"quote": "  "}]])
def test_nothing_to_show_gives_no_block(junk):
    assert R.build(junk, ["We build tools for warehouses."], HANDS) == {"block": None, "items": [], "skipped": [], "flagged": []}


def test_the_same_requirement_twice_is_one_line():
    answer = [{"quote": "Опыт работы с LangGraph и LangChain", "coverage": "no", "evidence": ""}] * 2
    assert len(R.build(answer, [BOARD], HANDS)["items"]) == 1


# --- tasks, duties, conditions, the company are not requirements -----------------

def _no(*quotes):
    return [{"quote": q, "coverage": "no", "evidence": ""} for q in quotes]


@pytest.mark.parametrize("heading", ["Задачи:", "Обязанности:", "Условия:", "О компании:", "Чем предстоит заниматься",
                                     "Responsibilities:", "What We Offer:", "About Us"])
def test_a_quote_from_these_sections_is_left_out(heading):
    text = f"Требования:\n- Знание очередей и брокеров\n{heading}\n- Развитие внутренней платформы"
    out = R.build(_no("Знание очередей и брокеров", "Развитие внутренней платформы"), [text], HANDS)
    assert [i["quote"] for i in out["items"]] == ["Знание очередей и брокеров"]
    assert [i["quote"] for i in out["skipped"]] == ["Развитие внутренней платформы"]
    assert "Развитие" not in out["block"] and out["block"].startswith("Требования: 0 из 1 указаны в профиле")


def test_nothing_is_left_out_when_no_requirements_section_is_recognised():
    text = "Задачи:\n- Развитие внутренней платформы\nНам нужен человек, который:\n- Знает очереди и брокеры"
    out = R.build(_no("Развитие внутренней платформы", "Знает очереди и брокеры"), [text], HANDS)
    assert len(out["items"]) == 2 and out["skipped"] == []


@pytest.mark.parametrize("line", ["Опыт с очередями обязателен", "Опыт с очередями будет плюсом"])
def test_an_item_that_says_how_mandatory_it_is_stays(line):
    text = f"Требования:\n- Python и SQL базы\nЗадачи:\n- {line}"
    assert len(R.build(_no(line), [text], HANDS)["items"]) == 1


def test_language_and_you_might_thrive_are_not_thrown_away():
    text = "Requirements:\n- Python services\nYou might thrive in this role if you\nBring five years of delivery\nLanguage: Fluent German speaker"
    out = R.build(_no("Bring five years of delivery", "Fluent German speaker"), [text], HANDS)
    assert len(out["items"]) == 2


# --- what goes under «…и ещё N» ---------------------------------------------------

def _posting(required, optional, unsure):
    q = lambda kind, n: [f"{kind} пункт номер {i} с довольно длинным описанием того, что именно нужно уметь" for i in range(n)]
    req, opt, other = q("Нужный", required), q("Желанный", optional), q("Прочий", unsure)
    text = ("Стек:\n" + "\n".join("- " + x for x in other) + "\nТребования:\n" + "\n".join("- " + x for x in req)
            + "\nБудет плюсом:\n" + "\n".join("- " + x for x in opt))
    return _no(*(other + opt + req)), text


def _counts(block):
    lines = block.split("\n")
    return tuple(sum(l.startswith(m) for l in lines) for m in ("⚠️", "➖", "❔"))


def test_the_unsure_lines_are_hidden_first_then_the_optional_ones():
    answer, text = _posting(4, 4, 6)
    block = R.build(answer, [text], HANDS)["block"]
    must, opt, unsure = _counts(block)
    assert (must, opt) == (4, 4) and unsure < 6 and f"…и ещё пунктов требований: {6 - unsure}." in block
    answer, text = _posting(7, 6, 5)
    block = R.build(answer, [text], HANDS)["block"]
    must, opt, unsure = _counts(block)
    assert must == 7 and unsure == 0 and opt < 6 and f"…и ещё пунктов требований: {5 + 6 - opt}." in block


@pytest.mark.parametrize("n", [12, 20, 30])
def test_a_warning_line_is_never_hidden(n):
    answer, text = _posting(n, 3, 3)
    block = R.build(answer, [text], HANDS)["block"]
    assert _counts(block) == (n, 0, 0) and "…и ещё пунктов требований: 6." in block


def test_too_many_warnings_get_shorter_quotes_not_fewer_lines():
    answer, text = _posting(20, 0, 0)
    block = R.build(answer, [text], HANDS)["block"]
    assert _counts(block)[0] == 20 and len(block) <= R.HARD_BLOCK_CHARS + 200 and "…»" in block


# --- the covered requirements are readable ---------------------------------------

def test_covered_requirements_keep_the_line_that_backs_them():
    out = R.build(ANSWER, [BOARD], HANDS, DEV)
    assert R.covered_pairs(out["items"]) == [
        {"quote": "Опыт коммерческой backend-разработки", "profile_line": "Python and FastAPI services"},
        {"quote": "Опыт работы с LangGraph и LangChain", "profile_line": "LangGraph agents in production"}]   # LangChain ~ LangGraph
    assert R.covered_pairs(None) == R.covered_pairs("x") == []


def test_the_folded_list_takes_what_room_there_is():
    items = [{"quote": f"Требование номер {i}", "coverage": "stated", "profile_line": "Python and FastAPI services"}
             for i in range(20)]
    full = R.covered_lines(items, "ru", 10_000)
    assert len(full) == 21 and full[1] == "• «Требование номер 0» → Python and FastAPI services"
    some = R.covered_lines(items, "ru", 300)
    assert len("\n".join(some)) <= 300 and some[-1] == f"…и ещё {20 - (len(some) - 2)} (все в дашборде)."
    assert R.covered_lines(items, "ru", 40) == [] and R.covered_lines([], "ru", 999) == []


def test_the_opinion_goes_below_and_only_it_is_cut():
    block = "Требования: 0 из 1 указаны в профиле, 0 частично, 1 не указаны.\n⚠️ x"
    joined = R.with_opinion(block, "Хороший фит.\n✅ да.")
    assert joined == block + "\n\n— Мнение модели (требования может смягчать) —\nХороший фит.\n✅ да."
    long = R.with_opinion(block, "слово " * 2000, R.MAX_CARD_CHARS)
    assert long.startswith(block) and long.endswith("…") and len(long) <= R.MAX_CARD_CHARS + 100
    assert R.with_opinion(block, "слово " * 2000).endswith("слово ")       # no limit: nothing is cut
    assert R.with_opinion(None, "текст") == "текст" and R.with_opinion(block, None) == block


def test_the_composed_card_puts_the_opinion_above_the_block():
    v = verdict.Verdict("yes", "ок", [])
    block = "Требования: 1 из 1 указаны в профиле, 0 частично, 0 не указаны."
    assert verdict.compose_reasoning(v, "мнение", None, block, score=80, threshold=50) == (
        f"{v.headline}\n\nМнение модели — 80/100\nмнение\n\n{block}")
    assert verdict.compose_reasoning(v, "мнение", None) == v.headline + "\n\nМнение модели\nмнение"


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
    assert data["requirement_block"].startswith("Требования:") and len(data["requirement_items"]) == 6
    assert data["Обоснование"] == "Фит — мнение модели."                       # the scorer's text is untouched
    assert client.names() == ["submit_score", "submit_requirements"]
    card = bot.render_surfaced(item, None)
    assert card.index("Требования:") < card.index("Мнение модели") < card.index("Фит — мнение модели")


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




# --- the Telegram card ------------------------------------------------------------

def _card_item(conn, required, covered, opinion):
    answer, text = _posting(required, 2, 2)
    out = R.build(answer, [text], HANDS)
    items = out["items"] + [{"quote": f"Покрытое <требование> номер {i} & хвост", "coverage": "stated",
                             "profile_line": "Python and FastAPI services " * 3} for i in range(covered)]
    item_id = store.insert_item(conn, raw_text=text, source_channel="@c", source_message_id=f"t{required}-{covered}")
    blob = json.dumps({"title": "AI Engineer", "requirement_block": out["block"], "requirement_items": items,
                       "Обоснование": opinion, "source_link": "https://example.test/v/1"}, ensure_ascii=False)
    store.update_state(conn, item_id, SURFACED, from_state="discovered", kind="deterministic", actor="system",
                       reason="t", extracted_json=blob)
    return store.get_item(conn, item_id)


@pytest.mark.parametrize("required, covered", [(3, 4), (12, 30), (30, 30), (60, 10)])
def test_a_card_always_fits_one_message(conn, required, covered):
    card = bot.render_surfaced(_card_item(conn, required, covered, "мнение " * 600), None)
    assert bot._visible_len(card) <= 4096 and "https://example.test/v/1" in card
    assert card.count("<blockquote") == card.count("</blockquote>")
    if required <= 30:
        assert sum(l.startswith("⚠️") for l in card.split("\n")) == required


def test_the_covered_list_is_folded_and_escaped(conn):
    card = bot.render_surfaced(_card_item(conn, 2, 3, "мнение"), None)
    folded = card[card.index("<blockquote expandable>"):card.index("</blockquote>")]
    assert "Что чем подтверждено" in folded and "&lt;требование&gt;" in folded and "&amp; хвост" in folded
    assert "<blockquote" not in bot.render_surfaced(_card_item(conn, 2, 0, "мнение"), None)


# --- the dashboard ----------------------------------------------------------------

def test_the_dashboard_shows_the_block_on_pending_and_decided_cards(conn, fake_fx):
    from job_hunter import webapi

    item, _ = _harvest(conn, fake_fx, ReqLLM(), "w1")
    pending = webapi._build_item_detail(conn, item, None, profile=PROFILE).reasoning
    assert pending.index("Откликаться") < pending.index("Мнение модели") < pending.index("Требования:")
    store.update_state(conn, item.id, "approved", from_state=item.state, kind="deterministic", actor="user", reason="t")
    decided = webapi._build_item_detail(conn, store.get_item(conn, item.id), None, profile=PROFILE).reasoning
    assert decided.startswith("Требования:") and "Мнение модели" in decided
    assert webapi._build_item_detail(conn, store.get_item(conn, item.id), None, profile=PROFILE).requirements_covered == [
        {"quote": "Опыт коммерческой backend-разработки", "profile_line": "Python and FastAPI services"},
        {"quote": "Опыт работы с LangGraph и LangChain", "profile_line": "LangGraph agents in production"}]


# --- sections close at conditions, hiring steps, the form and the company --------

@pytest.mark.parametrize("closer", [
    "Условия $9 000 в месяц", "Compensation €5 000 monthly", "Этапы найма: два созвона", "Этапы отбора\nдва созвона",
    "Our Hiring Process We keep it short", "Recruitment process: two calls", "Как откликнуться Имя и фамилия",
    "Форма отклика\nИмя", "Частые вопросы Сколько платите?", "О нас: небольшая команда", "About the company: tools",
    "Who we are: a small team",
])
def test_a_requirements_section_ends_at(closer):
    text = f"Требования:\n- Опыт разработки сервисов на Python\n\n{closer}\n- Работа в дружной команде".replace("\\\n", "\n")
    assert R.in_requirements_section(text, text.index("Опыт разработки"))
    assert not R.in_requirements_section(text, text.index("Работа в дружной"))


@pytest.mark.parametrize("flat", [
    "Кто нам подходит Вы запускали живые системы. Вы любите темп. Условия $9 000 в месяц плюс опционы",
    "Требования: опыт разработки сервисов Условия $9 000 в месяц плюс опционы",
    "Требования: опыт разработки сервисов Условия от 200 000 ₽ на руки",
])
def test_a_heading_before_money_in_flat_text(flat):
    assert not R.in_requirements_section(flat, flat.index("в месяц") if "в месяц" in flat else flat.index("на руки"))


@pytest.mark.parametrize("sentence", [
    "Условия труда обсуждаются на встрече", "Our hiring process is described by the team", "We tell candidates who we are",
])
def test_a_word_inside_a_sentence_is_still_not_a_heading(sentence):
    assert R.find_headings(f"Мы пишем: {sentence}.") == []


# --- the safety net ----------------------------------------------------------

def _flagged(text, quotes=()):
    return [f["word"].lower() for f in R.insisting_sentences([text], list(quotes))]


@pytest.mark.parametrize("sentence, word", [
    ("Night shifts are a non-negotiable condition.", "non-negotiable"),
    ("Occasional weekend work may be required.", "required"),
    ("You must overlap with our hours.", "must"),
    ("Обязательно приложите ссылку на репозиторий.", "обязательно"),
    ("Опыт дежурств обязателен для этой роли.", "обязателен"),
    ("Обязательное условие: гражданство страны проекта.", "обязательное"),
])
def test_an_insisting_sentence_nobody_quoted_is_flagged(sentence, word):
    assert _flagged(f"We build tools. {sentence} We are friendly.") == [word]


@pytest.mark.parametrize("sentence", [
    "No degree is required for this role.", "A degree is not required here.", "This is not a must for us.",
    "Профильное образование не обязательно для кандидата.", "Опыт управления необязателен для кандидата.",
    "Fields marked with a star are required.", "JavaScript is required to view this page.", "Please see required fields below.",
    "Долговые обязательства компании описаны отдельно.", "Must-haves for the role", "Required.",
])
def test_what_is_not_flagged(sentence):
    assert _flagged(f"We build tools. {sentence} We are friendly.") == []


@pytest.mark.parametrize("quote, flagged", [
    ("You must overlap with our hours", []),                       # the whole sentence
    ("must overlap", []),                                          # the word itself
    ("overlap with our hours every single working day", []),        # most of the sentence
    ("our hours", ["must"]),                                       # a corner of it
])
def test_a_quote_covers_a_sentence_by_its_word_or_its_bulk(quote, flagged):
    assert _flagged("You must overlap with our hours every single working day.", [quote]) == flagged


def test_the_flagged_line_is_written_by_code_and_says_nothing_about_the_profile():
    text = "Требования:\n- Опыт разработки сервисов\n- Ночные дежурства обязательны для всех."
    out = R.build([{"quote": "Опыт разработки сервисов", "coverage": "no", "evidence": ""}], [text], HANDS)
    line = next(l for l in out["block"].split("\n") if "нашёл код" in l)
    assert line == "⚠️ Сказано «обязательны» (нашёл код): «Ночные дежурства обязательны для всех»"
    assert [f["word"] for f in out["flagged"]] == ["обязательны"]


def test_an_empty_answer_still_shows_what_the_posting_insists_on():
    out = R.build([], ["We build tools. You must overlap with our hours."], HANDS)
    assert out["block"].split("\n")[1:] == ["⚠️ Says “must” (found by code): “You must overlap with our hours”"]


SCOPED = ("Мы строим сервисы, ночные смены обязательны.\n\n"
          "О компании\nКаждый обязан расти, отчёты обязательны.\n\n"
          "Требования\n- Опыт разработки сервисов\n- You must overlap with our hours.\n\n"
          "Будет плюсом\n- You must love graphs and charts.\n\n"
          "Этапы найма\nCandidates who meet the required criteria move on.\n\n"
          "Условия\nA background check is conducted as required by law.")


def test_only_the_requirements_section_is_read():
    assert _flagged(SCOPED) == ["must"]
    assert R.insisting_sentences([SCOPED], [])[0]["text"] == "You must overlap with our hours."


def test_a_section_in_the_page_closes_the_headingless_post():
    post = "We build tools. Night duty is required from everyone."
    page = "Requirements:\n- You must overlap with our hours."
    assert [f["word"] for f in R.insisting_sentences([post, page], [])] == ["must"]


def test_without_a_requirements_section_only_text_under_no_heading_is_read():
    text = ("We build tools. Travel is required twice a year.\n\n"
            "About us\nEveryone must be kind here.\n\n"
            "Benefits\nChecks are made as required by law.\n\n"
            "Location\nYou must live nearby.")
    assert [f["text"] for f in R.insisting_sentences([text], [])] == ["Travel is required twice a year."]


def test_a_long_sentence_is_cut_in_front_of_the_word():
    sentence = "Our team " + "keeps shipping useful things " * 12 + "and night duty is required from everyone here"
    out = R.build([], [sentence + "."], HANDS)
    line = out["block"].split("\n")[1]
    assert "night duty is required" in line and line.count("…") >= 1 and len(line) < 230


def test_flagged_lines_take_no_room_from_the_other_lines():
    optional = [f"Experience with the warehouse subsystem number {i} and its many integrations" for i in range(11)]
    insisting = [f"You must handle duty number {i} of the on-call rota every single week." for i in range(6)]
    answer = [{"quote": q, "coverage": "no", "evidence": ""} for q in optional]
    plain = "Requirements:\n- Python services\n\nNice to have:\n- " + "\n- ".join(optional)
    loud = plain.replace("- Python services", "- Python services\n- " + "\n- ".join(insisting))
    without, with_net = (R.build(answer, [t], HANDS)["block"].split("\n") for t in (plain, loud))
    assert [l for l in with_net if "found by code" not in l] == without
    assert sum("found by code" in l for l in with_net) == 6 and sum(l.startswith("➖") for l in with_net) >= 8
    assert len("\n".join(with_net)) > R.MAX_BLOCK_CHARS


def test_flagged_lines_are_never_hidden():
    text = " ".join(f"You must handle duty number {i} every week." for i in range(25))
    out = R.build([], [text], HANDS)
    assert sum(l.startswith("⚠️") for l in out["block"].split("\n")) == 25 and len(out["block"]) <= R.HARD_BLOCK_CHARS
