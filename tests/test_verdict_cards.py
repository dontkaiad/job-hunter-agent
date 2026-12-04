"""The apply verdict end to end: three invented postings through the real pipeline (fake model) and
the real API, the order of «Ожидают решения», repeats from the journal, «Обоснование» and the prompts.
No network, no paid call. All numbers are fictional.
"""

from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from job_hunter import bot, geo, llm, pipeline, store, vacancy_fetch, webapi
from job_hunter.clock import now_utc
from job_hunter.config import Config
from job_hunter.pipeline import Deps
from job_hunter.profile import example_profile, parse_profile
from job_hunter.states import (
    DECISION_APPROVE, DECISION_DECLINE, DECISION_SEND, DECISION_SKIP, REJECTED, SURFACED,
)
from tests.conftest import (
    TEST_SUPERUSER_ID, FakeFx, FakeLLM, apply_auth_overrides, make_session_cookie,
)

CARDS = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "verdict_cards.json"), encoding="utf-8"))

PROFILE = parse_profile({
    "role": "Applied LLM engineer (fictional)", "hands_on": ["RAG over a vector store"],
    "salary_floor_eur": 2000, "salary_floor_rub": 200000, "years_experience": {"it": 5, "ai": 2},
    "eligibility": {"home_markets": [{"names": ["freedonia"]}]},
})


@pytest.fixture(autouse=True)
def geo_facts(monkeypatch):
    """The geo guard as it runs in production, over invented facts that let every card through."""
    monkeypatch.setattr(geo, "llm_geo_facts", lambda *a, **kw: geo.GeoFacts(remote_scope="worldwide"))


def _llm(extract: dict, score: int) -> FakeLLM:
    fake = FakeLLM()
    fake.set_for("strict JSON", json.dumps(extract, ensure_ascii=False))
    fake.set_for("hiring-fit JUDGE", json.dumps({"relevance_score": score, "Обоснование": f"Фит — {score}/100"},
                                                ensure_ascii=False))
    fake.set_for("ONE short sentence in Russian", "«опыт с RAG»")
    return fake


class StubPageLLM(FakeLLM):
    """The path of a post that is only a title and a link: the first score says there is nothing to
    judge, the next harvest fetches the page. Extraction answers differently with and without it."""

    def __init__(self, card):
        super().__init__()
        self.card, self.scores = card, 0

    def complete(self, system, user, max_tokens=1024, model=None, cache_system=False, temperature=None):
        self.calls.append({"system": system, "user": user, "temperature": temperature})
        assert "strict JSON" in system, "only extraction uses the text path here"
        key = "page_extract" if self.card["page_text"][:40] in user else "extract"
        return json.dumps(self.card[key], ensure_ascii=False)

    def complete_tool(self, system, user, tool, **kw):
        self.calls.append({"system": system, "user": user, "temperature": kw.get("temperature")})
        self.scores += 1
        if self.scores == 1:
            return {"relevance_score": None, "insufficient_content": True, "reasoning": "only a link"}
        return {"relevance_score": self.card["score"], "insufficient_content": False,
                "reasoning": f"Фит — {self.card['score']}/100"}


def _harvest_stub(conn, *, fail_page_extract=False):
    """Two harvests of the stub card. Returns (item, fake, deps)."""
    card = CARDS["abroad_senior_experience"]
    fake = StubPageLLM(card)
    if fail_page_extract:
        plain = fake.complete

        def complete(system, user, **kw):
            if card["page_text"][:40] in user:
                raise RuntimeError("extract down")
            return plain(system, user, **kw)

        fake.complete = complete

    def fetch(raw, link, denylist=()):
        return vacancy_fetch.FetchResult(vacancy_fetch.OK, url="https://example.test/p/abc123",
                                         host="example.test", text=card["page_text"])

    deps = Deps(llm_client=fake, fx=FakeFx(), profile=PROFILE, score_prompt_version="v2",
                fetch_enabled=True, fetch_fn=fetch, geo_guard=True)
    item_id = store.insert_item(conn, raw_text=card["raw_text"], source_channel="@fixture", source_message_id="stub")
    pipeline.run_to_gate(conn, item_id, deps=deps)          # first harvest: insufficient, parked
    pipeline.run_to_gate(conn, item_id, deps=deps)          # next one: page fetched, extracted again, scored
    return store.get_item(conn, item_id), fake, deps


def _harvest(conn, name, *, extract=None, score=None, raw=None, mid=None, **deps_kw):
    """One card through T1..T4 with a fake model. Returns (item, fake)."""
    card = CARDS[name]
    fake = _llm(extract or card["extract"], card["score"] if score is None else score)
    deps = Deps(llm_client=fake, fx=FakeFx(), profile=PROFILE, score_prompt_version="v2", geo_guard=True,
                **deps_kw)
    item_id = store.insert_item(conn, raw_text=raw or card["raw_text"], source_channel="@fixture",
                                source_message_id=mid or name)
    pipeline.run_to_gate(conn, item_id, deps=deps)
    return store.get_item(conn, item_id), fake


def _score_systems(fake):
    return [c["system"] for c in fake.calls if "hiring-fit JUDGE" in c["system"]]


def _decide(conn, item_id, decision, reason=None):
    result = pipeline.advance_by_id(conn, item_id, decision=decision, deps=Deps(profile=PROFILE), reason=reason)
    assert result.status == "moved", result


@pytest.fixture
def client(conn, auth_conn):
    app = webapi.create_app()
    app.dependency_overrides[webapi.get_conn] = lambda: conn
    app.dependency_overrides[webapi.get_fx] = lambda: FakeFx()
    app.dependency_overrides[webapi.get_profile] = lambda: PROFILE
    app.dependency_overrides[webapi.get_config] = lambda: Config(surface_threshold=50)
    apply_auth_overrides(app, auth_conn)
    with TestClient(app) as c:
        c.cookies.set("hl_session", make_session_cookie(TEST_SUPERUSER_ID))
        yield c
    app.dependency_overrides.clear()


def _rows(client):
    return {r["id"]: r for r in client.get("/api/pipeline").json()}


# --- the three cards -------------------------------------------------------------

def test_card_salary_far_below_the_floor_is_no(conn, client):
    # «от X» with no upper bound, X under 60 % of the floor
    item, _ = _harvest(conn, "low_salary")
    assert item.state == SURFACED                       # nothing is hidden or dropped
    row = _rows(client)[item.id]
    assert row["score"] == 78 and row["verdict"] == "no"
    assert row["verdict_reason"] == "Вилка от 110 000 ₽, это меньше 60% твоего порога 200 000 ₽"


def test_card_years_gap_and_unclear_visa_is_no(conn, client):
    item, fake, _ = _harvest_stub(conn)
    assert item.state == SURFACED
    detail = client.get(f"/api/items/{item.id}").json()
    # the page says hybrid with relocation: the stub's «excluded» guess must not become the reason
    assert detail["verdict"] == "no" and detail["badges"] == ["Командировки до 50%"]
    assert detail["reasoning"].split("\n") == [
        "Откликаться: нет — Просят 5+ лет, у тебя 2",       # the reason is not repeated below
        "⚠️ Про визу не сказано",
        "ℹ️ Командировки до 50%",
    ]                                                     # the stored «Фит — 72/100» is only the verdict line


def test_page_requirements_replace_the_stub_guesses_entirely(conn):
    item, fake, _ = _harvest_stub(conn)
    data = json.loads(item.extracted_json)
    assert (data["years_required_min"], data["work_format"], data["travel_pct"], data["manages_people"]) == (5, "hybrid", 50, False)
    assert data["ru_excluded_requirement"] == "based in Dublin"          # the stub's value is gone
    # only the requirement fields come from the page; the rest stays as first extracted
    assert data["stack"] == ["ai"] and data["remote"] is False and data["seniority"] is None
    extracts = [c for c in fake.calls if "strict JSON" in c["system"]]
    assert len(extracts) == 2 and extracts[1]["user"].count(CARDS["abroad_senior_experience"]["page_text"]) == 1
    assert all(c["temperature"] == 0.0 for c in extracts)


def test_a_failed_page_extraction_defers_the_card_instead_of_keeping_guesses(conn):
    item, _, deps = _harvest_stub(conn, fail_page_extract=True)
    assert item.state == "extracted" and item.relevance_score is None and item.score_attempts == 1
    assert deps.score_stats.deferred == 1


def test_no_second_extraction_without_a_page(conn):
    _, fake = _harvest(conn, "lead_title_reachable")
    assert len([c for c in fake.calls if "strict JSON" in c["system"]]) == 1


def test_card_lead_title_with_reachable_requirements_is_not_no(conn, client):
    item, fake = _harvest(conn, "lead_title_reachable")
    assert item.state == SURFACED
    row = _rows(client)[item.id]
    assert row["verdict"] == "yes" and row["badges"] == ["Part-time"]
    # no lead penalty: every score call (cheap and judge) got the swapped line
    systems = _score_systems(fake)
    assert len(systems) == 2
    for system in systems:
        assert "lead / management -> not a fit" not in system
        assert "do NOT lower the score for the senior / lead title" in system
    assert any("grade by requirements" in (t["reason"] or "") for t in store.list_transitions(conn, item.id))


@pytest.mark.parametrize("name", ["low_salary", "abroad_senior_experience"])
def test_score_prompt_is_unchanged_for_every_other_card(conn, name):
    fake = _harvest(conn, name)[1] if name == "low_salary" else _harvest_stub(conn)[1]
    expected = llm.build_score_system(PROFILE, version="v2", tool=(name != "low_salary"))
    assert _score_systems(fake) and all(s == expected for s in _score_systems(fake))


def test_requirement_fields_never_reach_the_score_payload():
    from job_hunter.schema_extract import from_dict

    payload = llm.build_score_prompt(from_dict(CARDS["abroad_senior_experience"]["extract"]), "text")
    for name in ("years_required_min", "visa_sponsorship_explicit", "work_format", "job_country", "ru_excluded"):
        assert name not in payload


def test_extract_prompt_asks_for_every_new_field():
    prompt = llm.build_extract_prompt("post", "@c", None)
    for name in ("years_required_min", "employment", "travel_pct", "visa_sponsorship_explicit",
                 "manages_people", "ru_excluded", "ru_excluded_requirement", "work_format", "job_country"):
        assert f'"{name}"' in prompt and name in llm.EXTRACT_SYSTEM


# --- the order of «Ожидают решения» ----------------------------------------------

def _assert_no_never_above(rows):
    surfaced = [r for r in rows if r["status"] == SURFACED]
    rank = {"yes": 0, "maybe": 1, "no": 2}
    ranks = [rank[r["verdict"]] for r in surfaced]
    assert ranks == sorted(ranks), [(r["verdict"], r["score"]) for r in surfaced]
    for group in rank:
        scores = [r["score"] for r in surfaced if r["verdict"] == group]
        assert scores == sorted(scores, reverse=True)
    return surfaced


def test_no_card_with_verdict_no_stands_above_a_yes_or_maybe(conn, client):
    plain = {"title": "LLM Engineer", "stack": ["llm"], "remote": True}
    ids = {}
    ids["no_78"] = _harvest(conn, "low_salary")[0].id
    ids["no_72"] = _harvest_stub(conn)[0].id
    ids["yes_52"] = _harvest(conn, "lead_title_reachable")[0].id
    ids["yes_66"] = _harvest(conn, "low_salary", extract={**plain, "company": "Alpha"}, score=66,
                             raw="Alpha ищет LLM инженера, удалёнка, пишите @hr_alpha", mid="a")[0].id
    ids["maybe_90"] = _harvest(conn, "low_salary", extract={**plain, "company": "Beta", "years_required_min": 6},
                               score=90, raw="Beta ищет LLM инженера, 6+ лет, пишите @hr_beta", mid="b")[0].id
    rows = client.get("/api/pipeline").json()
    surfaced = _assert_no_never_above(rows)
    order = {v: k for k, v in ids.items()}
    assert [order[r["id"]] for r in surfaced] == ["yes_66", "yes_52", "maybe_90", "no_78", "no_72"]
    assert len(surfaced) == 5                                            # nothing removed
    # the filtered view of the lane keeps the same order
    _assert_no_never_above(client.get("/api/pipeline?status=surfaced").json())


def test_limit_never_cuts_a_card_awaiting_a_decision(conn):
    waiting = _harvest(conn, "lead_title_reachable")[0]                  # score 52
    other = _harvest(conn, "low_salary")[0]                              # score 78
    _decide(conn, other.id, DECISION_SKIP)
    assert [i.id for i in store.list_pipeline(conn, limit=1)] == [waiting.id]


# --- repeats from the journal ----------------------------------------------------

def _twin(conn, mid, **kw):
    """The same company and role again, under a new link / message."""
    return _harvest(conn, "lead_title_reachable", mid=mid, raw=CARDS["lead_title_reachable"]["raw_text"] + f" #{mid}", **kw)[0]


def test_repeat_after_an_application(conn, client):
    first = _twin(conn, "first")
    _decide(conn, first.id, DECISION_APPROVE)
    _decide(conn, first.id, DECISION_SEND)
    again = _twin(conn, "again")
    row = _rows(client)[again.id]
    badge = f"Откликалась {now_utc():%d.%m}"
    assert row["verdict"] == "no" and row["verdict_reason"] == badge and badge in row["badges"]
    assert _rows(client)[first.id]["verdict"] is None      # a decided card has no verdict


def test_repeat_after_my_own_reject_with_a_reason(conn, client):
    first = _twin(conn, "first")
    _decide(conn, first.id, DECISION_SKIP, reason="не нравится домен")
    again = _twin(conn, "again")
    row = _rows(client)[again.id]
    assert row["verdict"] == "maybe"
    assert row["verdict_reason"] == f"Отклоняла {now_utc():%d.%m}: не нравится домен"


def test_repeat_declined_before_sending_counts_as_mine_but_an_employer_refusal_does_not(conn):
    mine = _twin(conn, "mine")
    _decide(conn, mine.id, DECISION_APPROVE)
    _decide(conn, mine.id, DECISION_DECLINE)
    theirs = _twin(conn, "theirs")
    _decide(conn, theirs.id, DECISION_APPROVE)
    _decide(conn, theirs.id, DECISION_SEND)
    _decide(conn, theirs.id, DECISION_DECLINE)
    history = store.list_past_decisions(conn, now_utc())
    assert sorted((p.item_id, p.kind) for p in history) == [(mine.id, "declined"), (theirs.id, "applied")]
    assert all(p.reason is None for p in history)          # «human:decline» is not a reason


def test_system_rejects_are_not_decisions(conn):
    item = _harvest(conn, "low_salary", score=30)[0]
    assert item.state == REJECTED
    assert store.list_past_decisions(conn, now_utc()) == []


# --- «Обоснование», the highlight, the Telegram card -------------------------------

def test_highlight_is_asked_only_for_a_yes_and_shown_last_but_flags(conn, client):
    item, fake = _harvest(conn, "lead_title_reachable", verdict_highlight=True)
    asked = [c for c in fake.calls if "ONE short sentence in Russian" in c["system"]]
    assert len(asked) == 1 and "RAG over a vector store" in asked[0]["user"]
    assert client.get(f"/api/items/{item.id}").json()["reasoning"].split("\n") == [
        "Откликаться: да — стоп-факторов нет", "ℹ️ Part-time", "", "✅ Что подчеркнуть: опыт с RAG"]


def test_a_card_whose_geo_call_failed_is_maybe_and_gets_no_highlight(conn, client, monkeypatch):
    def down(*a, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(geo, "llm_geo_facts", down)
    item, fake = _harvest(conn, "lead_title_reachable", verdict_highlight=True)
    assert item.state == SURFACED and item.geo_verdict is None
    assert not [c for c in fake.calls if "ONE short sentence in Russian" in c["system"]]
    assert _rows(client)[item.id]["verdict"] == "maybe"
    reasoning = client.get(f"/api/items/{item.id}").json()["reasoning"].split("\n")
    assert reasoning[0] == "Откликаться: под вопросом — Гео не проверено" and "⚠️ Гео не проверено" not in reasoning


def test_no_highlight_call_for_a_no_or_when_switched_off(conn):
    for name, kw in (("low_salary", {"verdict_highlight": True}), ("lead_title_reachable", {})):
        _, fake = _harvest(conn, name, **kw)
        assert not [c for c in fake.calls if "ONE short sentence in Russian" in c["system"]]


def test_a_failing_highlight_never_loses_the_card(conn, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(pipeline, "llm_highlight", boom)
    item, _ = _harvest(conn, "lead_title_reachable", verdict_highlight=True)
    assert item.state == SURFACED and "highlight" not in json.loads(item.extracted_json)


def test_stored_reasoning_is_not_rewritten(conn, client):
    item, _ = _harvest(conn, "low_salary")
    client.get(f"/api/items/{item.id}")
    assert json.loads(store.get_item(conn, item.id).extracted_json)["Обоснование"] == "Фит — 78/100"


def test_telegram_card_starts_the_rationale_with_the_verdict(conn):
    item, _ = _harvest(conn, "low_salary")
    jhb = bot.JobHunterBot(Config(surface_threshold=50), conn, Deps(profile=PROFILE))
    text = bot.render_surfaced(item, None, jhb._verdict_reasoning(item))
    lines = text.split("\n")
    first = lines.index("Откликаться: нет — Вилка от 110 000 ₽, это меньше 60% твоего порога 200 000 ₽")
    assert "Обоснование" in lines[first - 1]                  # the verdict opens the rationale; no repeat of the reason


def test_telegram_card_survives_a_verdict_failure(conn):
    item, _ = _harvest(conn, "low_salary")
    jhb = bot.JobHunterBot(Config(surface_threshold=50), conn, object())
    assert jhb._verdict_reasoning(item) is None
    assert "Фит — 78/100" in bot.render_surfaced(item, None, None)


def test_example_profile_carries_the_new_keys():
    p = example_profile()
    assert p.salary_floor_rub and p.ai_years
