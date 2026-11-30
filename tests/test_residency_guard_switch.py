"""The old residency guard is switched off by default (RESIDENCY_GUARD_ENABLED), and the geo guard
takes over its job with two code checks over the model's facts:

* relocation / visa support counts only when the posting has a word about it;
* a posting that excludes candidates from the home country (Russia) is ineligible.

The wordings below are the ones real postings used (company names removed).
"""

from __future__ import annotations

import json

import pytest

from job_hunter import geo, pipeline, store
from job_hunter.config import Config, load_config
from job_hunter.pipeline import Deps
from job_hunter.profile import parse_profile
from job_hunter.states import REJECTED, SURFACED

PROFILE = parse_profile({"eligibility": {"home_markets": [{
    "names": ["russia", "россия"], "excluded_as": ["РФ", "России", "Russia", "Russian Federation"]}]},
                         "salary_floor_rub": 100000, "years_experience": {"ai": 1}})
ELIG = PROFILE.eligibility
ELSEWHERE = geo.parse_eligibility({"home_markets": [{"names": ["freedonia"]}]})


# --- the switch ------------------------------------------------------------------

def test_residency_guard_is_off_by_default():
    assert Config().residency_guard is False and Deps().residency_guard is False
    for env in ({}, {"RESIDENCY_GUARD_ENABLED": ""}, {"RESIDENCY_GUARD_ENABLED": "0"},
                {"RESIDENCY_GUARD_ENABLED": "garbage"}):
        assert load_config(env).residency_guard is False


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_residency_guard_can_be_switched_on(value):
    assert load_config({"RESIDENCY_GUARD_ENABLED": value}).residency_guard is True


def _run(conn, fake_llm, fake_fx, mid, **kw):
    fake_llm.set_for("strict JSON", json.dumps({"title": "AI Engineer", "stack": ["llm"], "remote": True,
                                                "relocation": None, "remote_location_restricted": True}))
    fake_llm.set_for("hiring-fit JUDGE", '{"relevance_score": 80, "Обоснование": "fit"}')
    deps = Deps(llm_client=fake_llm, fx=fake_fx, **kw)
    item_id = store.insert_item(conn, raw_text="Remote AI Engineer, LLM agents, US residents only. @hr",
                                source_channel="@c", source_message_id=mid)
    pipeline.run_to_gate(conn, item_id, deps=deps)
    return store.get_item(conn, item_id)


def test_switched_off_the_old_guard_rejects_nothing(conn, fake_llm, fake_fx):
    assert _run(conn, fake_llm, fake_fx, "off").state == SURFACED


def test_switched_on_the_old_guard_works_as_before(conn, fake_llm, fake_fx):
    item = _run(conn, fake_llm, fake_fx, "on", residency_guard=True)
    assert item.state == REJECTED
    assert any("ограничена резидентством" in (t["reason"] or "") for t in store.list_transitions(conn, item.id))


def test_build_deps_passes_the_switch(monkeypatch):
    from job_hunter import bot

    cfg = Config(anthropic_api_key=None, residency_guard=True)
    assert bot.build_deps(cfg).residency_guard is True
    assert bot.build_deps(Config(anthropic_api_key=None)).residency_guard is False


# --- «outside Russia» ------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Удаленно по миру (кроме РФ, РБ) Полная занятость",
    "Senior Python Engineer, Remote (outside of Russia/Ukraine/Belarus)",
    "Sales Development Representative Удаленно (за пределами РФ и РБ)",
    "Remote (вне РФ, РБ) Мы ищем",
    "SENIOR AI ENGINEER | REMOTE GLOBAL (ВНЕ РФ) | #remote",
    "Требуется «Senior AI Engineer / удалённо, вне РФ» (от 3 000 $)",
    "Локация: Europe (not Russia, Belarus, Ukraine), MENA, LATAM",
    "Локация: любая страна, кроме России, Украины и Беларуси",
    "📍Локация: вне РФ Ищем разработчика",
    "🌍Удаленно (вне РФ/РБ)",
    "полностью удалённая работа из любой точки мира (кроме РФ), часовой пояс GMT+3",
    "из-за работы с впн нахождение вне РФ, РБ",
    "Требуется «AI Security Researcher (строго вне РФ и вне РБ)»",
    "Candidates must be physically located outside Russia and Belarus",
    "Русскоязычный кандидат, проживающий за пределами России и Беларуси",
    "Формат: полностью удалённо, вне РФ",
    "Fully remote, excluding Russia",
    "Open to candidates worldwide except Russia",
    "Удалённо\nвне РФ",
])
def test_an_exclusion_of_candidates_from_russia(text):
    assert geo.excludes_home_country(text, ELIG) is True


@pytest.mark.parametrize("text", [
    "Приём оплат от клиентов вне РФ",
    "Или откройте по ссылке (работает вне РФ). Спасибо",
    "Опыт работы с международными рынками: хотя бы один за пределами России.",
    "агрегатор вакансии отовсюду, аутстафф, вакансии для резидентов вне РФ и РБ, удаленка",
    "Удалённо. Продукт продаётся за пределами РФ",
    "Удаленка, работаем на рынки вне РФ",
    "Remote. Our customers are mostly outside Russia",
    "Удаленно из РФ",
    "Локация: РФ или не только Россия",
    "", None,
])
def test_the_same_words_meaning_something_else(text):
    assert geo.excludes_home_country(text, ELIG) is False


def test_the_spellings_come_from_the_profile_and_without_them_nothing_matches():
    text = "REMOTE GLOBAL (ВНЕ РФ)"
    no_spellings = geo.parse_eligibility({"home_markets": [{"names": ["russia"]}]})
    for elig in (ELSEWHERE, no_spellings, geo.Eligibility(), None):
        assert geo.excludes_home_country(text, elig) is False
    other = geo.parse_eligibility({"home_markets": [{"names": ["freedonia"], "excluded_as": ["Freedonia"]}]})
    assert geo.excludes_home_country("Remote (outside of Freedonia)", other) is True
    assert geo.excludes_home_country("Remote (outside Russia)", other) is False


# --- relocation / visa must be in the text ----------------------------------------

@pytest.mark.parametrize("text", [
    "We offer relocation assistance.", "Ready to relocate you", "Visa sponsorship is available", "We sponsor H-1B",
    "work permit provided", "помощь с релокацией", "поможем релоцироваться", "оплачиваем переезд", "оформляем визу",
    "визовая поддержка", "Blue Card", "помогаем с релокейтом", "возможен релок", "если готовы переезжать", "relo package",
])
def test_words_that_back_a_relocation_claim(text):
    assert geo.mentions_relocation(text) is True


@pytest.mark.parametrize("text", [
    "Ability to work for up to 3 months per year from any country in the world",
    "If you prefer, you can work from our offices in London and Warsaw.",
    "визуализация данных, ревизия кода", "advisory role, supervisor", "", None,
])
def test_words_that_do_not(text):
    assert geo.mentions_relocation(text) is False


def test_an_unbacked_claim_is_dropped_and_a_backed_one_kept():
    claimed = geo.parse_facts({"relocation_offered": True, "visa_sponsorship": "offered", "remote_scope": "country",
                               "remote_locations": ["UK"]})
    dropped = geo.confirm_relocation(claimed, "Remote within the UK")
    assert (dropped.relocation_offered, dropped.visa_sponsorship) == (None, None)
    assert geo.decide(dropped, ELIG)[0] == geo.INELIGIBLE
    assert claimed.relocation_offered is True                      # the model's answer itself is not edited
    kept = geo.confirm_relocation(claimed, "Remote within the UK, visa sponsorship available")
    assert kept.relocation_offered is True and geo.decide(kept, ELIG)[0] == geo.ELIGIBLE


def test_a_denial_is_never_dropped():
    facts = geo.parse_facts({"relocation_offered": False, "visa_sponsorship": "not_offered"})
    out = geo.confirm_relocation(facts, "no word about it")
    assert (out.relocation_offered, out.visa_sponsorship) == (False, "not_offered")


# --- in the pipeline --------------------------------------------------------------

class GeoLLM:
    """Scores 80 and answers the geo-facts tool with the given facts."""

    def __init__(self, facts):
        self.facts, self.geo_calls = facts, 0

    def complete(self, system, user, **kw):
        return json.dumps({"title": "AI Engineer", "stack": ["llm"], "remote": True})

    def complete_tool(self, system, user, tool, **kw):
        if tool["name"] == "submit_geo_facts":
            self.geo_calls += 1
            return self.facts
        return {"relevance_score": 80, "insufficient_content": False, "reasoning": "fit"}


def _harvest(conn, fake_fx, text, facts, mid):
    client = GeoLLM(facts)
    deps = Deps(llm_client=client, fx=fake_fx, profile=PROFILE, geo_guard=True)
    item_id = store.insert_item(conn, raw_text=text, source_channel="@c", source_message_id=mid)
    pipeline.run_to_gate(conn, item_id, deps=deps)
    return store.get_item(conn, item_id), client, deps


WORLDWIDE = {"relocation_offered": None, "visa_sponsorship": None, "remote_scope": "worldwide",
             "remote_locations": [], "onsite": "none"}


def test_an_excluding_post_is_cut_without_asking_the_model(conn, fake_fx):
    item, client, deps = _harvest(conn, fake_fx, "AI Engineer, LLM agents. REMOTE GLOBAL (ВНЕ РФ). @hr", WORLDWIDE, "x")
    assert item.state == REJECTED and item.geo_verdict == "ineligible"
    assert item.geo_reason == geo.EXCLUDED_REASON and client.geo_calls == 0
    assert deps.score_stats.geo_cut == 1


def test_an_invented_relocation_no_longer_saves_a_single_country_role(conn, fake_fx):
    facts = {"relocation_offered": True, "visa_sponsorship": None, "remote_scope": "country",
             "remote_locations": ["UK"], "onsite": "hybrid"}
    item, client, _ = _harvest(conn, fake_fx, "AI Engineer, LLM. Anywhere in the UK, hybrid in London. @hr", facts, "y")
    assert item.state == REJECTED and item.geo_verdict == "ineligible" and client.geo_calls == 1
    assert json.loads(item.geo_facts)["relocation_offered"] is True      # what the model said is kept on record


def test_an_ordinary_worldwide_post_is_surfaced(conn, fake_fx):
    item, _, _ = _harvest(conn, fake_fx, "AI Engineer, LLM agents, remote worldwide. @hr", WORLDWIDE, "z")
    assert item.state == SURFACED and item.geo_verdict == "eligible"
