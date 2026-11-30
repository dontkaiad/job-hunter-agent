"""The results-first cover letter: ready phrases from the profile, everything checked in code.

The profile, the company and the postings are fictional.
"""

from __future__ import annotations

import json

import pytest

from job_hunter import agents, bot, letter, llm, obs, pipeline, store
from job_hunter.config import Config
from job_hunter.pipeline import Deps
from job_hunter.profile import parse_profile
from job_hunter.schema_extract import ExtractResult
from job_hunter.states import DRAFTED, RESEARCHED

ENDING = {"ru": "Буду рада обсудить задачи.\nПортфолио и статьи: https://example.test/apply",
          "en": "I'd be glad to discuss the tasks.\nPortfolio and articles: https://example.test/apply"}
PROFILE = parse_profile({
    "gender": "female",
    "hands_on": ["LLM assistants: Claude and Gemini APIs", "RAG search: Qdrant", "React dashboards, backend services"],
    "in_development": ["local models (Ollama): experimenting"],
    "never_claim": ["fine-tuning"],
    "stack": ["Python", "Docker"],
    "achievements": [
        {"id": "bot", "ru": "Сделала помощника поддержки для парка из 12 000+ устройств: он решает около 41% обращений L1.",
         "en": "I built a support assistant for a fleet of 12,000+ devices: it resolves about 41% of L1 tickets."},
        {"id": "search", "ru": "Перевела поиск на новую модель: оценка выросла с 0,33 до 0,71.",
         "en": "I moved search to a new model: the score rose from 0.33 to 0.71."},
        {"id": "team", "ru": "Руководила разработкой в команде из трёх человек.",
         "en": "I led development in a team of three."},
    ],
    "letter": {"ending": ENDING},
    "salary_floor_rub": 1, "years_experience": {"ai": 1},
})
POSTING = "Ищем инженера: AI-ассистент поддержки и поиск по базе знаний. Examplesoft."
PARTS = {
    "who": "Я AI-инженер и делаю сервисы с LLM для поддержки клиентов.",
    "achievements": [{"id": "bot", "lead_in": "Например, я"}, {"id": "search", "lead_in": "В другом проекте"}],
    "tools": "Самостоятельно делаю ассистентов и поиск на Claude и Qdrant.",
    "value": "Мне важно, чтобы решением пользовались.",
}


class LetterLLM:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def complete_tool(self, system, user, tool, **kw):
        self.calls.append((system, user, tool, kw))
        return self.answers[min(len(self.calls), len(self.answers)) - 1]

    def complete(self, system, user, **kw):
        self.calls.append((system, user, None, kw))
        return "Делаю сервисы."


def _compose(*answers, posting=POSTING, page=None, profile=PROFILE):
    client = LetterLLM(*answers)
    out = letter.compose(client, ExtractResult(title="AI Engineer", company="Examplesoft", source_channel="@c"),
                         posting, page, None, "model-x", profile)
    return out, client


# --- the letter -------------------------------------------------------------------

def test_the_letter_is_assembled_by_code():
    out, client = _compose(PARTS)
    assert out["warnings"] == [] and out["attempts"] == 1 and out["achievements"] == ["bot", "search"]
    assert out["text"] == "\n\n".join([
        "Здравствуйте!",
        PARTS["who"],
        "Например, я сделала помощника поддержки для парка из 12 000+ устройств: он решает около 41% обращений L1. "
        "В другом проекте перевела поиск на новую модель: оценка выросла с 0,33 до 0,71.",
        f"{PARTS['tools']} {PARTS['value']}",
        ENDING["ru"],
    ])
    assert client.calls[0][3]["model"] == "model-x" and client.calls[0][2]["name"] == "submit_letter"
    assert client.calls[0][2]["input_schema"]["properties"]["achievements"]["items"]["properties"]["id"]["enum"] == \
        ["bot", "search", "team"]


def test_an_english_vacancy_gets_the_english_phrases_and_ending():
    answer = {"who": "I am an AI engineer building support services.",
              "achievements": [{"id": "bot", "lead_in": "For example,"}, {"id": "search", "lead_in": "Elsewhere,"}],
              "tools": "I build assistants with Claude and Qdrant.", "value": "I care that people use what I ship."}
    out, _ = _compose(answer, posting="AI engineer wanted: a support assistant. Remote.")
    assert out["lang"] == "en" and out["warnings"] == [] and out["text"].startswith("Hello,\n\n")
    assert "For example, I built a support assistant" in out["text"]          # «I» keeps its capital
    assert out["text"].endswith(ENDING["en"])


@pytest.mark.parametrize("ending", [
    "Буду рада обсудить, чем могу помочь.", "С удовольствием расскажу подробнее.", "Готова обсудить детали!",
    "Моё портфолио: https://evil.test", "Свяжитесь со мной.", "С уважением, Анна.",
])
def test_an_ending_the_model_wrote_anyway_is_removed(ending):
    out, _ = _compose({**PARTS, "value": f"{PARTS['value']} {ending}"})
    assert ending.rstrip(".!") not in out["text"] and out["text"].count("Буду рада") == 1
    assert out["text"].endswith(ENDING["ru"])


def test_a_greeting_the_model_wrote_is_not_doubled():
    out, _ = _compose({**PARTS, "who": "Здравствуйте! " + PARTS["who"]})
    assert out["text"].count("Здравствуйте") == 1


def test_unknown_ids_and_repeats_are_ignored_and_three_is_the_most():
    picks = [{"id": "nope", "lead_in": ""}, {"id": "bot", "lead_in": ""}, {"id": "bot", "lead_in": ""},
             {"id": "search", "lead_in": ""}, {"id": "team", "lead_in": ""}]
    out, _ = _compose({**PARTS, "achievements": picks})
    assert out["achievements"] == ["bot", "search", "team"]


def test_a_long_lead_in_is_dropped():
    out, _ = _compose({**PARTS, "achievements": [{"id": "bot", "lead_in": "слово " * 40}, PARTS["achievements"][1]]})
    assert "слово" not in out["text"] and "Сделала помощника" in out["text"]


# --- numbers ----------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("с 0,59 до 0.82", ["0.59", "0.82"]), ("10 000+ устройств и 10,000+ devices", ["10000", "10000"]),
    ("команда из четырёх разработчиков", ["4"]), ("a team of four", ["4"]), ("около 73% L1, B2B, 1С, GPT-4", ["73"]),
    ("600–800 обращений", ["600", "800"]), ("", []),
])
def test_numbers_in_one_spelling(text, expected):
    assert letter.numbers(text) == expected


@pytest.mark.parametrize("sentence", [
    "Работаю с LLM 5 лет.", "Ускорила поиск на 90%.", "У меня три проекта.", "Опыт восемь лет.",
])
def test_a_number_in_the_models_own_sentence_rejects_the_letter(sentence):
    out, client = _compose({**PARTS, "who": sentence}, PARTS)
    assert out["attempts"] == 2 and out["warnings"] == [] and len(client.calls) == 2
    assert "REJECTED" in client.calls[1][1] and "числа в тексте модели" in client.calls[1][1]


def test_twice_wrong_gives_a_draft_with_a_mark_outside_the_text():
    out, client = _compose({**PARTS, "who": "Работаю с LLM 5 лет."})
    assert len(client.calls) == 2 and out["warnings"] == [
        "числа в тексте модели (числа бывают только в готовых фразах профиля): 5"]
    assert "⚠" not in out["text"] and "Работаю с LLM 5 лет." in out["text"]


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_every_number_of_an_assembled_letter_is_in_the_achievements(lang):
    out, _ = _compose(PARTS)
    phrases = [getattr(a, lang) for a in PROFILE.achievements]
    letter_without_ending = letter.assemble(*letter.parse(PARTS, PROFILE), lang, PROFILE).replace(ENDING[lang], "")
    assert phrases and letter.unknown_numbers(letter_without_ending, PROFILE) == [] and out["warnings"] == []


def test_a_number_of_an_achievement_is_recognised_in_any_spelling():
    assert letter.unknown_numbers("12000 устройств, 0.33, трёх человек", PROFILE) == []


# --- what the model may not say on its own ----------------------------------------

@pytest.mark.parametrize("field, sentence, problem", [
    ("who", "Я руковожу командой инженеров.", "руководстве"), ("who", "Я тимлид AI-направления.", "руководстве"),
    ("value", "I led the whole product.", "руководстве"), ("who", "Я Senior AI-инженер.", "грейде"),
    ("value", "Занимаюсь fine-tuning моделей.", "нельзя заявлять"),
    ("tools", "Делаю агентов на Claude и локальных моделях.", "локальные модели"),
    ("tools", "Использую Claude, MLflow и Airflow.", "инструменты, которых нет в профиле: Airflow, MLflow"),
])
def test_claims_the_model_may_not_make(field, sentence, problem):
    out, _ = _compose({**PARTS, field: sentence})
    assert any(problem in w for w in out["warnings"])


def test_leadership_inside_a_profile_phrase_is_fine():
    out, _ = _compose({**PARTS, "achievements": [{"id": "team", "lead_in": ""}, PARTS["achievements"][0]]})
    assert out["warnings"] == [] and "Руководила разработкой" in out["text"]


def test_experimenting_with_local_models_is_allowed():
    out, _ = _compose({**PARTS, "tools": "Делаю ассистентов на Claude и экспериментирую с локальными моделями."})
    assert out["warnings"] == []


def test_one_achievement_is_not_enough():
    out, _ = _compose({**PARTS, "achievements": PARTS["achievements"][:1]})
    assert "выбрано меньше двух достижений" in out["warnings"]


def test_the_wrong_language_is_caught():
    english = {**PARTS, "who": "I am an engineer.", "tools": "I build assistants.", "value": "I ship.",
               "achievements": [{"id": "bot", "lead_in": ""}, {"id": "search", "lead_in": ""}]}
    out, _ = _compose(english)
    assert "язык не совпадает с языком вакансии" in out["warnings"]


# --- the page behind the link -----------------------------------------------------

def test_the_page_is_part_of_the_vacancy_and_decides_the_language():
    raw = "AI INTEGRATOR | REMOTE GLOBAL https://example.test/p"
    page = "Ищем AI-интегратора: автоматизация контроля качества и поиск по базе знаний для отдела продаж и поддержки."
    out, client = _compose(PARTS, posting=raw, page=page)
    assert out["lang"] == "ru" and page in client.calls[0][1] and raw in client.calls[0][1]


def _draft(conn, deps, mid, raw, page):
    item_id = store.insert_item(conn, raw_text=raw, source_channel="@c", source_message_id=mid)
    blob = json.dumps({"title": "AI Engineer", "company": "Examplesoft"}, ensure_ascii=False)
    store.update_state(conn, item_id, RESEARCHED, from_state="discovered", kind="agent", actor="agent", reason="t",
                       extracted_json=blob)
    conn.execute("UPDATE work_items SET fetched_text = %s WHERE id = %s", (page, item_id))
    pipeline._do_draft(conn, store.get_item(conn, item_id), deps)
    return store.get_item(conn, item_id)


def test_the_pipeline_writes_the_new_letter(conn, fake_fx):
    client = LetterLLM(PARTS)
    item = _draft(conn, Deps(llm_client=client, fx=fake_fx, profile=PROFILE, letter_style=True, draft_model="m"), "l1",
                  "Вакансия: https://example.test/v", POSTING)
    data = json.loads(item.extracted_json)
    assert item.state == DRAFTED and data["draft"].endswith(ENDING["ru"]) and data["draft_warning"] == []
    assert POSTING in client.calls[0][1] and "github" not in data["draft"].lower()      # the ending replaces the signature
    assert bot.render_draft_warning(item) == ""


def test_a_marked_draft_warns_beside_the_text(conn, fake_fx):
    deps = Deps(llm_client=LetterLLM({**PARTS, "who": "Работаю 5 лет."}), fx=fake_fx, profile=PROFILE, letter_style=True)
    item = _draft(conn, deps, "l2", POSTING, None)
    warning = bot.render_draft_warning(item)
    assert "проверь черновик" in warning and "5" in warning and "проверь" not in bot.render_draft(item)


def test_without_achievements_the_old_draft_is_written_from_the_page_too(conn, fake_fx):
    client = LetterLLM(PARTS)
    plain = parse_profile({"hands_on": ["x"]})
    item = _draft(conn, Deps(llm_client=client, fx=fake_fx, profile=plain, letter_style=True), "l3",
                  "Vacancy: https://example.test/v", POSTING)
    assert client.calls[0][2] is None and POSTING in client.calls[0][1]
    assert "ENGLISH" not in client.calls[0][1] and item.state == DRAFTED


def test_the_switch_and_the_startup_check():
    assert Deps().letter_style is False and bot.build_deps(Config(anthropic_api_key=None)).letter_style is True
    plain = Deps(profile=parse_profile({"salary_floor_rub": 1, "years_experience": {"ai": 1}}), letter_style=True)
    assert obs.missing_profile_keys(plain) == {"letter": ["achievements", "letter.ending"]}
    assert obs.missing_profile_keys(Deps(profile=PROFILE, letter_style=True)) == {}


@pytest.mark.parametrize("raw", [None, "x", [{"id": "a", "ru": "р"}], [1, {}]])
def test_broken_achievements_do_not_enable_the_letter(raw):
    p = parse_profile({"achievements": raw, "letter": {"ending": ENDING}})
    assert p.achievements == [] and not letter.enabled(p)


def test_an_ending_in_one_language_only_does_not_count():
    p = parse_profile({"achievements": [{"id": "a", "ru": "р", "en": "e"}], "letter": {"ending": {"ru": "x"}}})
    assert p.letter_ending == {} and not letter.enabled(p)


def test_a_phrase_marked_not_for_letters_never_gets_in():
    data = {"hands_on": ["LLM assistants: Claude"], "letter": {"ending": ENDING}, "achievements": [
        {"id": "a", "ru": "Сделала раз.", "en": "I did one."}, {"id": "b", "ru": "Сделала два.", "en": "I did two."},
        {"id": "hidden", "ru": "Ускорила на 77%.", "en": "I sped it up by 77%.", "in_letters": False}]}
    p = parse_profile(data)
    assert [x.id for x in p.achievements] == ["a", "b", "hidden"] and [x.id for x in letter.usable(p)] == ["a", "b"]
    assert "77" not in letter.system_prompt(p) and "hidden" not in json.dumps(letter.tool(p))
    parts, chosen = letter.parse({"achievements": [{"id": "hidden", "lead_in": ""}, {"id": "a", "lead_in": ""}]}, p)
    assert [x.id for x in chosen] == ["a"] and letter.unknown_numbers("77%", p) == ["77"]
    assert letter.enabled(p)
    data["achievements"][1]["in_letters"] = "yes please"          # not a clear yes: kept out
    assert not letter.enabled(parse_profile(data))


def test_word_count_ignores_the_link():
    assert letter.word_count("Раз два, три-четыре https://example.test/a/b") == 3
