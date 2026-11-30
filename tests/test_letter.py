"""The cover letter assembled from the profile's ready texts: the model only chooses and quotes.

The profile, the companies and the postings are fictional.
"""

from __future__ import annotations

import json

import pytest

from job_hunter import bot, letter, obs, pipeline, store
from job_hunter.config import Config
from job_hunter.pipeline import Deps
from job_hunter.profile import parse_profile
from job_hunter.schema_extract import ExtractResult
from job_hunter.states import DRAFTED, RESEARCHED

ENDING = {"ru": "Буду рада обсудить задачи.\nПортфолио и статьи: https://example.test/apply",
          "en": "I'd be glad to discuss the tasks.\nPortfolio and articles: https://example.test/apply"}


def _variant(vid, role="", word="помощников"):
    return {"id": vid, "role": role, "for": vid,
            "who": {"ru": f"Я инженер и делаю {word}.", "en": f"I am an engineer building {vid} things."},
            "ru": f"Сама собираю {word}. Мне важно, чтобы этим пользовались.",
            "en": f"I assemble {vid} things myself. I care that people use them."}


PROFILE = parse_profile({
    "achievements": [
        {"id": "bot", "ru": "Сделала помощника поддержки для парка из 12 000+ устройств: он решает около 41% обращений L1.",
         "en": "I built a support assistant for a fleet of 12,000+ devices: it resolves about 41% of L1 tickets."},
        {"id": "search", "ru": "Перевела поиск на новую модель: оценка выросла с 0,33 до 0,71.",
         "en": "I moved search to a new model: the score rose from 0.33 to 0.71."},
        {"id": "team", "ru": "Руководила разработкой в команде из трёх человек.", "en": "I led development in a team of three."},
        {"id": "hidden", "ru": "Ускорила на 77%.", "en": "I sped it up by 77%.", "in_letters": False},
    ],
    "letter": {"ending": ENDING, "about_work": [_variant("agents"), _variant("backend", "backend", "сервисы"),
                                                _variant("client", "client", "решения")]},
    "salary_floor_rub": 1, "years_experience": {"ai": 1},
})
POSTING = ("Examplesoft ищет инженера.\nЗадачи:\n- Разработка помощника поддержки для операторов склада\n"
           "- Настройка поиска по базе знаний\nУсловия:\n- 600 обращений в день разбирает команда")
TASK = "Разработка помощника поддержки для операторов склада"
EN_POSTING = ("Examplesoft hires an engineer.\nResponsibilities:\n- Build the assistant our support team works with every day\n"
              "- Keep the knowledge base search accurate")
ANSWER = {"achievements": ["bot", "search"], "variant": "agents", "quote": TASK}


class LetterLLM:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def complete_tool(self, system, user, tool, **kw):
        self.calls.append((system, user, tool, kw))
        return self.answers[min(len(self.calls), len(self.answers)) - 1]

    def complete(self, system, user, **kw):
        self.calls.append((system, user, None, kw))
        return "Делаю сервисы."


def _compose(*answers, posting=POSTING, page=None, title="AI Engineer", profile=PROFILE):
    client = LetterLLM(*answers)
    out = letter.compose(client, ExtractResult(title=title, company="Examplesoft", source_channel="@c"),
                         posting, page, None, "model-x", profile)
    return out, client


# --- the letter -------------------------------------------------------------------

def test_the_whole_letter_is_ready_texts():
    out, client = _compose(ANSWER)
    work = PROFILE.letter_work[0]
    assert out["text"] == "\n\n".join([
        "Здравствуйте!",
        f"{work.who_ru} Меня заинтересовала задача: «{TASK}».",
        "Например, сделала помощника поддержки для парка из 12 000+ устройств: он решает около 41% обращений L1. "
        "Также перевела поиск на новую модель: оценка выросла с 0,33 до 0,71.",
        work.ru,
        ENDING["ru"],
    ])
    assert (out["warnings"], out["attempts"], out["rejected"], out["quote_status"]) == ([], 1, [], "used")
    system, _, spec, kw = client.calls[0]
    assert set(spec["input_schema"]["properties"]) == {"achievements", "quote", "variant"} and kw["model"] == "model-x"
    assert "You write NO text of your own" in system and "Ускорила" not in system
    assert spec["input_schema"]["properties"]["achievements"]["items"]["enum"] == ["bot", "search", "team"]


def test_an_english_vacancy_gets_the_english_texts():
    answer = {**ANSWER, "quote": "Build the assistant our support team works with every day"}
    out, _ = _compose(answer, posting=EN_POSTING)
    work = PROFILE.letter_work[0]
    assert out["lang"] == "en" and out["text"].startswith("Hello,\n\n")
    assert f'{work.who_en} What caught my attention: "Build the assistant our support team works with every day".' in out["text"]
    assert "For example, I built" in out["text"] and "I also moved" in out["text"] and out["text"].endswith(ENDING["en"])
    assert "Also, I" not in out["text"]


def test_three_achievements_get_neutral_lead_ins():
    out, _ = _compose({**ANSWER, "achievements": ["bot", "search", "team"]})
    assert "Кроме того, руководила разработкой" in out["text"] and "проект" not in out["text"]


def test_unknown_ids_repeats_and_hidden_phrases_are_ignored():
    out, _ = _compose({**ANSWER, "achievements": ["nope", "hidden", "bot", "bot", "search", "team", {"id": "bot"}]})
    assert out["achievements"] == ["bot", "search", "team"] and "Ускорила" not in out["text"]


# --- the variant ------------------------------------------------------------------

@pytest.mark.parametrize("title, variant", [
    ("Python Backend / AI Engineer", "backend"), ("Back-end разработчик", "backend"), ("Бэкенд-инженер LLM", "backend"),
    ("LLM API Engineer", "backend"),
    ("Forward Deployed Engineer", "client"), ("FDE", "client"), ("Solutions Architect", "client"),
    ("AI-консультант", "client"), ("Customer Engineer, AI", "client"), ("Инженер по работе с заказчиками", "client"),
])
def test_the_title_decides_the_variant_and_the_model_is_not_asked(title, variant):
    out, client = _compose({**ANSWER, "variant": "agents"}, title=title)
    assert (out["variant"], out["chosen_by"]) == (variant, "title")
    assert "variant" not in client.calls[0][2]["input_schema"]["properties"] and "VARIANTS" not in client.calls[0][0]


@pytest.mark.parametrize("title", ["AI Engineer", "Applied AI Engineer", "Rapid Prototyping Engineer", "Capital Markets ML",
                                   "AI Integrator", "AI-интегратор", "Integration Engineer", "", None])
def test_otherwise_the_model_chooses(title):
    out, client = _compose({**ANSWER, "variant": "client"}, title=title)
    assert (out["variant"], out["chosen_by"]) == ("client", "model")
    assert "variant" in client.calls[0][2]["input_schema"]["properties"]


def test_an_unnamed_variant_falls_back_to_the_first():
    out, _ = _compose({**ANSWER, "variant": "nope"})
    assert (out["variant"], out["chosen_by"]) == ("agents", "default")


# --- what a variant must carry ----------------------------------------------------

def _with_must(**client_extra):
    variants = [_variant("agents"), {**_variant("client", "client", "решения"), "must_include": ["team"], **client_extra}]
    return parse_profile({"letter": {"ending": ENDING, "about_work": variants}, "achievements": [
        {"id": i, "ru": f"Сделала {i}.", "en": f"I did {i}."} for i in ("bot", "search", "evals", "team")]})


def test_a_variant_chosen_by_title_carries_its_achievement_and_the_model_picks_two_more():
    p = _with_must()
    out, client = _compose({"achievements": ["bot", "evals"], "quote": ""}, title="Forward Deployed Engineer", profile=p)
    assert out["achievements"] == ["bot", "evals", "team"] and "Кроме того, сделала team." in out["text"]
    spec = client.calls[0][2]["input_schema"]["properties"]["achievements"]
    assert (spec["minItems"], spec["maxItems"], spec["items"]["enum"]) == (2, 2, ["bot", "search", "evals"])
    assert "the ids of the 2 that matter" in client.calls[0][0] and "id=team" not in client.calls[0][0]


@pytest.mark.parametrize("picked, expected", [
    (["bot", "search", "evals"], ["bot", "search", "team"]), (["team", "bot", "search"], ["bot", "search", "team"]),
    (["bot"], ["bot", "team"]),
])
def test_a_variant_chosen_by_the_model_gets_it_too(picked, expected):
    out, _ = _compose({"achievements": picked, "variant": "client", "quote": ""}, profile=_with_must())
    assert out["achievements"] == expected and out["warnings"] == []


def test_other_variants_are_left_to_the_model():
    out, client = _compose({"achievements": ["bot", "evals"], "variant": "agents", "quote": ""}, profile=_with_must())
    assert out["achievements"] == ["bot", "evals"] and "сделала team" not in out["text"]


def test_the_required_achievement_survives_the_length_cut():
    long = " ".join(["слово"] * 160)
    p = _with_must(ru=long, en=long)
    two = letter.assemble(letter.with_required(letter.usable(p)[:2], p.letter_work[1], p)[1:], p.letter_work[1], None, "ru", p)
    long = " ".join(["слово"] * (160 + letter.WORDS_MAX["ru"] - letter.word_count(two)))
    p = _with_must(ru=long, en=long)
    out, _ = _compose({"achievements": ["bot", "search"], "quote": ""}, title="FDE", profile=p)
    assert out["achievements"] == ["bot", "team"] and out["warnings"] == []


def test_an_unknown_required_id_is_ignored():
    p = _with_must(must_include=["nope"])
    out, _ = _compose({"achievements": ["bot", "search", "evals"], "quote": ""}, title="FDE", profile=p)
    assert out["achievements"] == ["bot", "search", "evals"]


# --- the company's own model first ------------------------------------------------

@pytest.mark.parametrize("text, company, expected", [
    ("I use Claude, Gemini and GPT, and more.", "OpenAI", "I use GPT, Claude and Gemini, and more."),
    ("I use Claude, GPT and Gemini.", "Google DeepMind", "I use Gemini, Claude and GPT."),
    ("Использую Claude, Gemini и OpenAI, экспериментирую.", "OpenAI", "Использую OpenAI, Claude и Gemini, экспериментирую."),
    ("подключаю модели Claude, GPT и Gemini по API", "openai", "подключаю модели GPT, Claude и Gemini по API"),
    ("I use Claude, GPT and Gemini.", "Anthropic", "I use Claude, GPT and Gemini."),
    ("I use Claude, GPT and Gemini.", "Examplesoft", "I use Claude, GPT and Gemini."),
    ("I use Claude, GPT and Gemini.", None, "I use Claude, GPT and Gemini."),
    ("I use Claude, GPT and Gemini.", "Googleplex Bakery", "I use Claude, GPT and Gemini."),
    ("I use Claude daily.", "OpenAI", "I use Claude daily."),
])
def test_the_companys_own_model_comes_first(text, company, expected):
    assert letter.own_model_first(text, company) == expected


def test_the_letter_to_a_model_maker_lists_its_model_first():
    variant = {**_variant("agents"), "ru": "Использую Claude, GPT и Gemini.", "en": "I use Claude, GPT and Gemini."}
    p = parse_profile({"letter": {"ending": ENDING, "about_work": [variant]},
                       "achievements": [{"id": i, "ru": f"Сделала {i}.", "en": f"I did {i}."} for i in ("a", "b")]})
    client = LetterLLM({"achievements": ["a", "b"], "quote": ""})
    out = letter.compose(client, ExtractResult(title="Engineer", company="OpenAI", source_channel="@c"),
                         "We hire engineers to build assistants.", None, None, "m", p)
    assert "I use GPT, Claude and Gemini." in out["text"]


# --- the quoted task --------------------------------------------------------------

@pytest.mark.parametrize("given", [
    TASK, "  разработка помощника поддержки   для операторов склада.", "- Разработка помощника поддержки для операторов склада",
    f"«{TASK}»",
])
def test_the_quote_is_written_as_the_vacancy_words_it(given):
    assert letter.check_quote(given, POSTING, PROFILE) == (TASK, "used")


@pytest.mark.parametrize("given, status", [
    ("", "empty"), (None, "empty"), ("Разработка помощника для операторов склада", "not found"),
    ("Ускорить продажи в два раза", "not found"),
    ("Разработка помощника поддержки для операторов склада\n- Настройка поиска по базе знаний\nУсловия:\n- 600 обращений в",
     "too long"),
    ("операторов", "too short"), ("600 обращений в день разбирает команда", "has a number"),
])
def test_a_quote_that_does_not_hold_leaves_the_sentence_out(given, status):
    assert letter.check_quote(given, POSTING, PROFILE) == (None, status)
    out, client = _compose({**ANSWER, "quote": given})
    assert "Меня заинтересовала" not in out["text"] and out["quote_status"] == status
    assert out["warnings"] == [] and len(client.calls) == 1          # no second call over a quote


@pytest.mark.parametrize("line", [
    "Опыт разработки помощников поддержки", "Работа с очередями от 2 лет", "Знание принципов поиска по документам",
    "Умение настраивать поиск", "Понимание метрик качества ответов", "Помощники поддержки будут плюсом",
    "Обязательно писать тесты", "Experience building support assistants", "5+ years with retrieval systems",
    "Strong English communication is required", "You must own the pipeline", "Familiarity with agent frameworks",
    "Knowledge of vector search", "A degree in computer science", "Nice to have: evaluation pipelines",
])
def test_a_line_that_reads_as_a_requirement_is_not_quoted_as_a_task(line):
    posting = f"Examplesoft.\nЗадачи:\n- {line}\n"
    assert letter.check_quote(line, posting, PROFILE) == (None, "reads as a requirement")
    out, client = _compose({**ANSWER, "quote": line}, posting=posting + TASK)
    assert "Меня заинтересовала" not in out["text"] and "caught my attention" not in out["text"]
    assert out["quote_status"] == "reads as a requirement" and len(client.calls) == 1


@pytest.mark.parametrize("line", [
    "Настройка поиска по базе знаний", "Наполнение базы знаний для ассистента", "Improve the user experience of our assistant",
    "Keep the knowledge base search accurate", "Build the knowledge graph for support", "Запуск пилотов для клиентов",
    "Own the retrieval path end to end", "Разработка полетных сценариев для дронов",
])
def test_a_task_with_those_words_inside_a_thing_is_quoted(line):
    assert letter.check_quote(line, f"Examplesoft.\nЗадачи:\n- {line}", PROFILE) == (line, "used")


@pytest.mark.parametrize("heading", ["Требования:", "Будет плюсом:", "Requirements:", "Must-haves:"])
def test_a_line_under_a_requirements_heading_is_not_a_task(heading):
    posting = f"Задачи:\n- {TASK}\n{heading}\n- Практическая работа с очередями сообщений"
    assert letter.check_quote("Практическая работа с очередями сообщений", posting, PROFILE) == \
        (None, "from a requirements section")
    assert letter.check_quote(TASK, posting, PROFILE) == (TASK, "used")


@pytest.mark.parametrize("words, status", [(15, "used"), (16, "too long")])
def test_a_quote_may_be_fifteen_words(words, status):
    line = " ".join(f"задача{chr(1072 + i)}" for i in range(words))
    assert letter.check_quote(line, f"Задачи:\n- {line}", PROFILE)[1] == status


def test_quote_marks_inside_the_quote_do_not_clash():
    assert letter.task_sentence("Сервис «Помощник» для склада", "ru") == \
        "Меня заинтересовала задача: «Сервис „Помощник“ для склада»."
    assert letter.task_sentence('Keep the "base" accurate', "en") == "What caught my attention: \"Keep the 'base' accurate\"."
    assert letter.task_sentence(None, "ru") == ""


def test_the_quote_may_come_from_the_fetched_page_which_also_decides_the_language():
    raw = "AI INTEGRATOR | REMOTE GLOBAL https://example.test/p"
    out, client = _compose(ANSWER, posting=raw, page=POSTING)
    assert out["lang"] == "ru" and out["quote_status"] == "used" and TASK in client.calls[0][1] and raw in client.calls[0][1]


# --- the length and the second attempt --------------------------------------------

def _long_profile(words):
    long = " ".join(["слово"] * words)
    return parse_profile({"letter": {"ending": ENDING, "about_work": [
        {"id": "a", "who": {"ru": "Я инженер.", "en": "I am one."}, "ru": long, "en": long}]},
        "achievements": [{"id": i, "ru": f"Сделала {i}.", "en": f"I did {i}."} for i in ("x", "y", "z")]})


def _filler(lang):
    two = _long_profile(1)
    chosen = letter.usable(two)[:2]
    return letter.WORDS_MAX[lang] - letter.word_count(letter.assemble(chosen, two.letter_work[0], None, lang, two)) + 1


def test_the_limits_differ_by_language():
    assert letter.WORDS_MAX == {"ru": 180, "en": 200}


def test_over_the_limit_the_third_achievement_goes():
    out, client = _compose({"achievements": ["x", "y", "z"], "quote": ""}, profile=_long_profile(_filler("ru")))
    assert out["achievements"] == ["x", "y"] and out["warnings"] == [] and len(client.calls) == 1
    assert letter.word_count(out["text"]) == 180


def _quoting(extra):
    """A profile whose letter with three achievements and no quote is ``extra`` words over the limit."""
    two = _long_profile(1)
    base = letter.word_count(letter.assemble(letter.usable(two), two.letter_work[0], None, "ru", two))
    return _long_profile(letter.WORDS_MAX["ru"] - base + 1 + extra)


QUOTE = "Разработка помощника поддержки для операторов склада"


@pytest.mark.parametrize("extra, achievements, quoted", [
    (-20, 3, True),          # everything fits
    (-3, 3, False),          # over only with the quote: the quote goes, three achievements stay
    (0, 3, False),           # exactly at the limit without the quote
    (1, 2, False),           # still over without it: now the third achievement goes
])
def test_over_the_limit_the_quote_goes_before_an_achievement(extra, achievements, quoted):
    profile = _quoting(extra)
    out, client = _compose({"achievements": ["x", "y", "z"], "quote": QUOTE}, profile=profile)
    assert (len(out["achievements"]), "Меня заинтересовала" in out["text"]) == (achievements, quoted)
    assert out["quote_status"] == ("used" if quoted else "left out for length")
    assert out["quote"] == (QUOTE if quoted else None)
    assert letter.word_count(out["text"]) <= letter.WORDS_MAX["ru"] and out["warnings"] == [] and len(client.calls) == 1


def test_every_reason_for_asking_again_is_kept():
    out, client = _compose({"achievements": ["x"], "quote": ""}, {"achievements": ["x", "y"], "quote": ""},
                           profile=_long_profile(10))
    assert out["attempts"] == 2 and out["warnings"] == [] and out["rejected"] == [["выбрано меньше двух достижений"]]
    assert "REJECTED: выбрано меньше двух достижений" in client.calls[1][1]


def test_twice_wrong_gives_a_marked_letter_with_both_reasons():
    out, _ = _compose({"achievements": ["x", "y"], "quote": ""}, profile=_long_profile(250))
    assert len(out["rejected"]) == 2 and any("объём" in w for w in out["warnings"]) and "⚠" not in out["text"]


# --- numbers ----------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("с 0,59 до 0.82", ["0.59", "0.82"]), ("10 000+ устройств и 10,000+ devices", ["10000", "10000"]),
    ("команда из четырёх разработчиков", ["4"]), ("a team of four", ["4"]), ("около 73% L1, B2B, 1С, GPT-4", ["73"]),
    ("600–800 обращений", ["600", "800"]), ("", []),
])
def test_numbers_in_one_spelling(text, expected):
    assert letter.numbers(text) == expected


def test_every_number_of_a_letter_is_in_the_usable_achievements():
    out, _ = _compose({**ANSWER, "achievements": ["bot", "search", "team"]})
    assert letter.unknown_numbers(out["text"], PROFILE) == [] and letter.unknown_numbers("77%", PROFILE) == ["77"]


# --- the pipeline -----------------------------------------------------------------

def _draft(conn, deps, mid, raw, page, title="AI Engineer"):
    item_id = store.insert_item(conn, raw_text=raw, source_channel="@c", source_message_id=mid)
    blob = json.dumps({"title": title, "company": "Examplesoft"}, ensure_ascii=False)
    store.update_state(conn, item_id, RESEARCHED, from_state="discovered", kind="agent", actor="agent", reason="t",
                       extracted_json=blob)
    conn.execute("UPDATE work_items SET fetched_text = %s WHERE id = %s", (page, item_id))
    pipeline._do_draft(conn, store.get_item(conn, item_id), deps)
    return store.get_item(conn, item_id)


def test_the_pipeline_keeps_who_chose_and_why(conn, fake_fx, capsys):
    client = LetterLLM(ANSWER)
    item = _draft(conn, Deps(llm_client=client, fx=fake_fx, profile=PROFILE, letter_style=True, draft_model="m"), "l1",
                  "Вакансия: https://example.test/v", POSTING, title="Backend engineer")
    data = json.loads(item.extracted_json)
    assert item.state == DRAFTED and data["draft"].endswith(ENDING["ru"]) and data["draft_warning"] == []
    assert data["draft_meta"] == {"variant": "backend", "chosen_by": "title", "quote": TASK, "quote_status": "used",
                                  "attempts": 1, "rejected": [], "achievements": ["bot", "search"]}
    assert "variant=backend chosen_by=title quote=used attempts=1" in capsys.readouterr().out
    assert "github" not in data["draft"].lower() and bot.render_draft_warning(item) == ""


def test_a_marked_draft_warns_beside_the_text(conn, fake_fx):
    deps = Deps(llm_client=LetterLLM({**ANSWER, "achievements": ["bot"]}), fx=fake_fx, profile=PROFILE, letter_style=True)
    item = _draft(conn, deps, "l2", POSTING, None)
    warning = bot.render_draft_warning(item)
    assert "проверь черновик" in warning and "меньше двух" in warning and "проверь" not in bot.render_draft(item)


def test_without_the_ready_texts_the_old_draft_is_written_from_the_page_too(conn, fake_fx):
    client = LetterLLM(ANSWER)
    plain = parse_profile({"hands_on": ["x"]})
    item = _draft(conn, Deps(llm_client=client, fx=fake_fx, profile=plain, letter_style=True), "l3",
                  "Vacancy: https://example.test/v", POSTING)
    assert client.calls[0][2] is None and TASK in client.calls[0][1] and item.state == DRAFTED
    assert "draft_meta" not in json.loads(item.extracted_json)


def test_the_switch_and_the_startup_check():
    assert Deps().letter_style is False and bot.build_deps(Config(anthropic_api_key=None)).letter_style is True
    plain = Deps(profile=parse_profile({"salary_floor_rub": 1, "years_experience": {"ai": 1}}), letter_style=True)
    assert obs.missing_profile_keys(plain) == {"letter": ["achievements", "letter.ending", "letter.about_work"]}
    assert obs.missing_profile_keys(Deps(profile=PROFILE, letter_style=True)) == {}


# --- what enables it --------------------------------------------------------------

@pytest.mark.parametrize("raw", [None, "x", [{"id": "a", "ru": "р"}], [1, {}]])
def test_broken_achievements_do_not_enable_the_letter(raw):
    p = parse_profile({"achievements": raw, "letter": {"ending": ENDING, "about_work": [_variant("a")]}})
    assert p.achievements == [] and not letter.enabled(p)


def test_a_variant_without_who_i_am_does_not_count():
    entry = _variant("a")
    del entry["who"]
    p = parse_profile({"achievements": [{"id": i, "ru": "р", "en": "e"} for i in "ab"],
                       "letter": {"ending": ENDING, "about_work": [entry]}})
    assert p.letter_work == [] and not letter.enabled(p)


def test_an_ending_in_one_language_only_does_not_count():
    p = parse_profile({"letter": {"ending": {"ru": "x"}}})
    assert p.letter_ending == {} and not letter.enabled(p)


def test_word_count_ignores_the_link():
    assert letter.word_count("Раз два, три-четыре https://example.test/a/b") == 3
