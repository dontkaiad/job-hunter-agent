"""Score prompt v3: the rationale speaks TO the person, has no verdict line and no score number, 2-3 one-sentence
bullets about the role and the main risk. The judgment, the rubric and the anchors are the v2 text. Profile data
here is made up.
"""
from __future__ import annotations

import pytest

from job_hunter import llm
from job_hunter.profile import example_profile, localized, parse_profile, years_phrase
from job_hunter.schema_extract import ExtractResult

PROFILE = parse_profile({
    "role": "Applied engineer", "target_grade": "Middle", "experience_note": "Note.",
    "hands_on": ["Python services"], "stack": ["Python"], "languages": "English C1",
    "years_experience": {"it": 6, "ai": 3},
    "ru": {"role": "Прикладной инженер", "hands_on": ["Сервисы на Python"]},
    "score_example_good": {"ru": "✅ Роль про твой сервис Орион.", "en": "✅ The role is about your Orion service."},
})


def test_v3_is_v2_except_the_output_format_the_tails_and_the_good_example():
    p = example_profile()
    v2, v3 = llm.build_score_system(p, tool=True, version="v2"), llm.build_score_system(p, tool=True, version="v3")
    cut = "OUTPUT FORMAT for «Обоснование»"
    assert v2.split(cut)[0] == v3.split(cut)[0]                  # judgment, rubric, severity, anchors: untouched
    assert v2 != v3 and "verdict line WITH the score number" in v2 and "verdict line WITH" not in v3


def test_v1_and_v2_keep_their_format_and_default_stays_v2():
    p = example_profile()
    for version in ("v1", "v2"):
        assert "a VERDICT line that INCLUDES the score number" in llm.build_score_system(p, version=version)
    assert llm.SCORE_PROMPT_VERSIONS == ("v1", "v2", "v3")


def test_v3_rules_in_the_prompt():
    s = llm.build_score_system(example_profile(), tool=True, version="v3")
    for rule in ("speak TO the person", "«ты» in Russian", "Do NOT write a verdict line",
                 "Do NOT retell the posting's requirements", "2-3 BULLETS", "25 words or fewer"):
        assert rule in s, rule
    assert "no verdict line and no score number" in s            # the tool tail says so too


def test_the_good_example_is_generic_in_code_and_personal_from_the_profile():
    generic = llm.build_score_system(example_profile(), tool=True, version="v3", lang="ru")
    assert "ровно твой опыт.»" in generic and "Орион" not in generic
    own = llm.build_score_system(PROFILE, tool=True, version="v3", lang="ru")
    assert "Роль про твой сервис Орион" in own and "ровно твой опыт.»" not in own
    assert "The role is about your Orion service" in llm.build_score_system(PROFILE, tool=True, version="v3", lang="en")


def test_a_russian_posting_gets_the_russian_profile_and_a_missing_field_falls_back():
    ru = localized(PROFILE, "ru")
    assert ru.role == "Прикладной инженер" and ru.hands_on == ["Сервисы на Python"]
    assert ru.target_grade == "Middle" and ru.languages == "English C1"       # not in the Russian part: English stays
    assert localized(PROFILE, "en") is PROFILE
    s = llm.build_score_system(PROFILE, tool=True, version="v3", lang="ru")
    assert "Role: Прикладной инженер" in s and "Сервисы на Python" in s and "Python services" not in s
    assert "Python services" in llm.build_score_system(PROFILE, tool=True, version="v3", lang="en")


def test_only_v3_follows_the_posting_language():
    assert "Прикладной инженер" not in llm.build_score_system(PROFILE, tool=True, version="v2", lang="ru")


@pytest.mark.parametrize("years, lang, expected", [
    ({"it": 6, "ai": 3}, "en", "6 years in IT, 3+ years in AI"),
    ({"it": 6, "ai": 3}, "ru", "6 лет в IT, 3+ года в AI"),
    ({"it": 1, "ai": 2}, "ru", "1 год в IT, 2+ года в AI"),
    ({"it": 11, "ai": 5}, "ru", "11 лет в IT, 5+ лет в AI"),
    ({"it": 22, "ai": 4}, "ru", "22 года в IT, 4+ года в AI"),
    ({"ai": 3}, "en", "3+ years in AI"),
    ({}, "ru", ""),
])
def test_the_years_phrase(years, lang, expected):
    assert years_phrase(years, lang) == expected


def test_the_profile_block_states_the_years_in_every_version():
    for version in ("v1", "v2", "v3"):
        assert "- Experience: 6 years in IT, 3+ years in AI." in llm.build_score_system(PROFILE, version=version)


class _ToolClient:
    def __init__(self):
        self.seen = None

    def complete_tool(self, system, user, tool, **kw):
        self.seen = (system, tool)
        return {"relevance_score": 60, "insufficient_content": False, "reasoning": "✅ x"}


def test_llm_score_uses_the_v3_tool_and_the_postings_language():
    ex = ExtractResult(title="Инженер", source_channel="c")
    client = _ToolClient()
    llm.llm_score(client, ex, "Ищем инженера в команду, Python, LLM", profile=PROFILE, prompt_version="v3")
    system, tool = client.seen
    assert tool is llm.SCORE_TOOL_V3
    assert "verdict line with the score" not in tool["input_schema"]["properties"]["reasoning"]["description"]
    assert "verdict line with the score" in llm.SCORE_TOOL["input_schema"]["properties"]["reasoning"]["description"]
    assert "Role: Прикладной инженер" in system
    client = _ToolClient()
    llm.llm_score(client, ex, "We are hiring an engineer for LLM services", profile=PROFILE, prompt_version="v3")
    assert "Role: Applied engineer" in client.seen[0]
    client = _ToolClient()
    llm.llm_score(client, ex, "text", profile=PROFILE, prompt_version="v2")
    assert client.seen[1] is llm.SCORE_TOOL


def test_the_switch_accepts_v3(monkeypatch):
    from job_hunter import config
    monkeypatch.setenv("SCORE_PROMPT_VERSION", "v3")
    assert config.load_config().score_prompt_version == "v3"
    monkeypatch.delenv("SCORE_PROMPT_VERSION")
    assert config.load_config().score_prompt_version == "v2"
