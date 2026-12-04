"""«Wishes» are not «requirements»; a requirement is checked against the competencies too, under any spelling.

Postings and profile lines here are made up.
"""
from __future__ import annotations

import pytest

from job_hunter import competencies, pipeline, requirements as R

WISH_POST = """Наши пожелания к кандидатам
- Опыт разработки REST API
- Опыт работы с фреймворками Python: FastAPI/Django/Flask
- Опыт использования LangChain, LangGraph
- Опыт работы с Terraform
- Опыт интеграций обязателен
Будет плюсом
- Опыт с Rust
"""
REQ_POST = "Требования:\n- Опыт разработки REST API\n- Опыт с Terraform\n"
HANDS = ["Python services", "Docker, Linux"]
CORE = ["PostgreSQL", "REST API", "FastAPI", "LangGraph"]
GROWING = ["Kubernetes"]


def _sev(quote, text):
    r = R.classify(quote, [text])
    return r["severity"], r["source"], r["heading"]


# --- wishes -----------------------------------------------------------------------------------------


def test_a_wish_section_is_not_a_requirements_section():
    assert not any("пожелания" in p for p in R._HEADINGS[R.REQUIRED])
    assert _sev("Опыт работы с Terraform", WISH_POST) == ("unknown", "section", "Наши пожелания к кандидатам")


def test_an_item_in_a_wish_section_that_says_it_is_mandatory_is_required():
    assert _sev("Опыт интеграций обязателен", WISH_POST)[:2] == ("required", "item")


def test_the_requirements_heading_still_means_required():
    assert _sev("Опыт с Terraform", REQ_POST) == ("required", "section", "Требования")


def test_a_wish_is_shown_as_asked_for_not_as_required():
    plain = WISH_POST.replace("- Опыт интеграций обязателен\n", "")
    out = R.build([{"quote": "Опыт работы с Terraform", "coverage": "no", "evidence": ""}], [plain], HANDS)
    lines = out["block"].split("\n")
    assert lines[1] == "• Просят (раздел «Наши пожелания к кандидатам»): «Опыт работы с Terraform» — в профиле не указано."
    assert "⚠️" not in out["block"]


def test_a_required_item_keeps_its_warning_and_a_mandatory_word_in_a_wish_section_is_still_flagged():
    out = R.build([{"quote": "Опыт с Terraform", "coverage": "no", "evidence": ""}], [REQ_POST], HANDS)
    assert out["block"].split("\n")[1].startswith("⚠️ Требуют (раздел «Требования»)")
    wish = R.build([{"quote": "Опыт работы с Terraform", "coverage": "no", "evidence": ""}], [WISH_POST], HANDS)
    assert any(line.startswith("⚠️ Сказано «обязателен»") for line in wish["block"].split("\n"))


def test_the_english_template_for_asked_for_exists():
    assert R._WORDS["en"][("unknown", "section")] == "• Asked for (section “{heading}”): “{quote}”"


# --- the competencies, spellings, alternatives --------------------------------------------------------


@pytest.mark.parametrize("quote", [
    "Опыт работы с Postgres",
    "Опыт работы с PostgreSQL",
    "Опыт разработки REST API",
    "Experience with RESTful services",
    "Опыт использования LangChain",            # LangChain ~ LangGraph
    "Опыт работы с фреймворками Python: Django/Flask/FastAPI",   # one of the alternatives is enough
    "FastAPI or Django experience",
])
def test_a_tool_named_by_the_competencies_is_stated_whatever_the_model_said(quote):
    assert R.check_coverage("no", quote, "", HANDS, (), CORE, GROWING) == R.STATED


@pytest.mark.parametrize("quote", [
    "Опыт работы с Terraform",
    "Опыт работы с Django и Flask",          # not alternatives: «и» asks for both and neither is named
    "Опыт с Rust or Go",
])
def test_a_tool_nobody_names_is_not_stated(quote):
    assert R.check_coverage("yes", quote, "Python services", HANDS, (), CORE, GROWING) != R.STATED


def test_all_tools_of_a_list_are_needed_unless_they_are_alternatives():
    assert R.check_coverage("no", "Опыт с FastAPI и Terraform", "", HANDS, (), CORE, GROWING) != R.STATED
    assert R.check_coverage("no", "Опыт с FastAPI и PostgreSQL", "", HANDS, (), CORE, GROWING) == R.STATED


def test_backend_is_not_a_tool_name():
    assert R.tool_names("Интерес к исследованиям в области AI/LLM и их стыка с BackEnd") == []


def test_the_word_rest_is_not_the_tool():
    assert R._names_it("REST", ["the rest of the stack"]) is False
    assert R._names_it("REST", ["REST API design"]) is True
    assert R._names_it("REST", ["RESTful services"]) is True


def test_growing_terms_make_a_requirement_partial_and_skipped_ones_never_count():
    assert R.check_coverage("no", "Опыт с Kubernetes", "", HANDS, (), CORE, GROWING) == R.PARTIAL
    entries = competencies.parse_competencies({
        "core": [{"term_en": "Postgres", "term_ru": "Постгрес", "aliases": ["PostgreSQL", " "]}],
        "growing": [{"term_en": "Kubernetes"}],
        "skip": [{"term_en": "Java"}],
        "glossary": [{"term_en": "Kafka"}],
    })
    core, growing = competencies.coverage_terms(entries)
    assert core == ["Postgres", "Постгрес", "PostgreSQL"] and growing == ["Kubernetes"]
    assert R.check_coverage("no", "Опыт с Java", "", HANDS, (), core, growing) == R.NOT_STATED
    assert R.check_coverage("no", "Опыт с Kafka", "", HANDS, (), core, growing) == R.NOT_STATED


def test_years_and_a_diploma_are_still_never_checked():
    assert R.check_coverage("yes", "Опыт с FastAPI от 3 лет", "FastAPI", HANDS, (), CORE, GROWING) == R.UNCHECKED
    assert R.check_coverage("yes", "Высшее образование, Python", "", HANDS, (), CORE, GROWING) == R.UNCHECKED


def test_the_line_that_backs_a_requirement_names_the_tool():
    out = R.build([{"quote": "Опыт разработки REST API", "coverage": "no", "evidence": ""}], [REQ_POST], HANDS,
                  (), CORE, GROWING)
    assert out["items"][0]["coverage"] == R.STATED and out["items"][0]["profile_line"] == "REST API"


# --- the folded block ------------------------------------------------------------------------------------


def _answer(*quotes):
    return [{"quote": q, "coverage": "no", "evidence": ""} for q in quotes]


def test_the_first_line_counts_and_only_the_missing_are_listed():
    out = R.build(_answer("Опыт разработки REST API", "Опыт с Kubernetes", "Опыт с Terraform"),
                  [REQ_POST + "- Опыт с Kubernetes\n"], HANDS, (), CORE, GROWING)
    lines = out["block"].split("\n")
    assert lines[0] == "Требования: 1 из 3 указаны в профиле, 1 частично, 1 не указаны."
    assert len(lines) == 2 and "Terraform" in lines[1]                    # the stated and the partial are not listed


def test_everything_stated_is_one_line():
    out = R.build(_answer("Опыт разработки REST API"), [REQ_POST], HANDS, (), CORE, GROWING)
    assert out["block"] == "Требования: 1 из 1 указаны в профиле, 0 частично, 0 не указаны."


def test_the_summary_says_not_stated_in_the_profile_never_that_the_person_lacks_it():
    out = R.build(_answer("Опыт с Terraform"), [REQ_POST], HANDS)["block"].lower()
    for word in ("нет у", "отсутств", "не владе", "lack"):
        assert word not in out


def test_an_old_english_block_still_gets_the_english_opinion_heading():
    old = "Requirements in the posting:\n⚠️ x"
    assert "The model's opinion" in R.with_opinion(old, "ok")


# --- the pipeline reads the inventory best effort --------------------------------------------------------


def test_a_broken_inventory_only_means_no_extra_terms(monkeypatch, capsys):
    def boom():
        raise OSError("no file")
    monkeypatch.setattr(competencies, "load_competencies", boom)
    assert pipeline._competency_terms() == ([], [])
    assert "competencies not read: OSError" in capsys.readouterr().out


# --- lowercase tools and examples ---------------------------------------------------------------------


@pytest.mark.parametrize("quote, names", [
    ("опыт с pytest и aiogram", ["pytest", "aiogram"]),
    ("Writing tests with pytest", ["pytest"]),
    ("Опыт работы с redis, kafka", ["redis", "kafka"]),
    ("Experience with the rest of the stack", []),          # ordinary words stay words
])
def test_lowercase_tools_are_names(quote, names):
    assert R.tool_names(quote) == names


def test_lowercase_tools_are_covered_by_the_competencies():
    assert R.check_coverage("no", "Опыт с pytest", "", HANDS, (), ["pytest"], []) == R.STATED
    assert R.check_coverage("no", "Опыт с pytest", "", HANDS, (), [], []) == R.NOT_STATED


def test_a_tool_after_an_example_marker_is_not_required():
    quote = "Опыт работы с реляционными БД PostgreSQL, нереляционными БД - к примеру, mongodb"
    assert R.check_coverage("no", quote, "", HANDS, (), ["PostgreSQL"], []) == R.STATED
    assert R.check_coverage("no", "Опыт с LangChain, LangGraph, etc", "", HANDS, (), ["LangGraph"], []) == R.STATED
    assert R.check_coverage("no", "Experience with Docker such as Compose", "", ["Docker"], (), [], []) == R.STATED


def test_without_an_example_marker_every_tool_is_still_required():
    assert R.check_coverage("no", "Опыт с PostgreSQL и mongodb", "", HANDS, (), ["PostgreSQL"], []) != R.STATED
