"""Fail-loud: ONE startup check of the private profile. Every enabled feature declares the keys it
needs; anything missing means one ERROR log record and one ops alert listing all of them.

Without a key the feature is not switched off, it just does less, silently: a profile that lost
``eligibility`` surfaced every card without the geo check. All values and places here are fictional.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from job_hunter import bot, obs, run, serve, tg_logger
from job_hunter.config import Config
from job_hunter.pipeline import Deps
from job_hunter.profile import example_profile, parse_profile

FULL = {
    "eligibility": {"home_markets": [{"names": ["freedonia"], "office_cities": ["fredville"],
                                      "excluded_as": ["freedonia"]}]},
    "salary_floor_rub": 100000,
    "years_experience": {"it": 3, "ai": 1},
}
ALL_MISSING = {"geo": ["eligibility.home_markets"], "verdict": ["salary_floor_rub", "years_experience.ai"]}


def _deps(data=None, geo_guard=True):
    return Deps(geo_guard=geo_guard, profile=parse_profile(FULL if data is None else data))


def _without(key, geo_guard=True):
    return _deps({k: v for k, v in FULL.items() if k != key}, geo_guard)


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def fake_send_alert(emoji, word, title="", body="", *, silent=False):
        sent.append((emoji, word, title, body, silent))
        return 1

    monkeypatch.setattr(tg_logger, "send_alert", fake_send_alert)
    return sent


def _errors(caplog):
    return [r for r in caplog.records if r.levelno == logging.ERROR and "PROFILE INCOMPLETE" in r.getMessage()]


def _check(caplog, deps):
    with caplog.at_level(logging.ERROR):
        return asyncio.run(obs.alert_if_profile_incomplete(deps))


def test_everything_missing_is_one_log_record_and_one_alert(caplog, alerts):
    assert _check(caplog, _deps({})) == ALL_MISSING
    assert len(_errors(caplog)) == 1 and len(alerts) == 1
    emoji, word, title, body, silent = alerts[0]
    assert word == "error" and silent is False
    for key in ("eligibility.home_markets", "salary_floor_rub", "years_experience.ai"):
        assert key in title and key in _errors(caplog)[0].getMessage()


@pytest.mark.parametrize("key,expected", [
    ("eligibility", {"geo": ["eligibility.home_markets"]}),
    ("salary_floor_rub", {"verdict": ["salary_floor_rub"]}),
    ("years_experience", {"verdict": ["years_experience.ai"]}),
])
def test_each_key_is_reported_alone(caplog, alerts, key, expected):
    assert _check(caplog, _without(key)) == expected
    assert len(alerts) == 1


@pytest.mark.parametrize("data,expected", [
    ({**FULL, "eligibility": {"home_markets": []}}, {"geo": ["eligibility.home_markets"]}),
    ({**FULL, "eligibility": {"home_markets": [{"office_cities": ["fredville"]}]}},    # no `names`: dropped
     {"geo": ["eligibility.home_markets"]}),
    ({**FULL, "salary_floor_rub": "a lot"}, {"verdict": ["salary_floor_rub"]}),
    ({**FULL, "salary_floor_rub": 0}, {"verdict": ["salary_floor_rub"]}),             # 0 flags nothing
    ({**FULL, "years_experience": {"it": 3}}, {"verdict": ["years_experience.ai"]}),
    ({**FULL, "years_experience": {"ai": "some"}}, {"verdict": ["years_experience.ai"]}),
])
def test_unusable_values_count_as_missing(caplog, alerts, data, expected):
    assert _check(caplog, _deps(data)) == expected


def test_home_markets_without_exclusion_spellings_are_reported(caplog, alerts):
    data = {**FULL, "eligibility": {"home_markets": [{"names": ["freedonia"]}]}}
    assert _check(caplog, _deps(data)) == {"geo": ["eligibility.home_markets.excluded_as"]}
    assert "excluded_as" in alerts[0][2]


def test_zero_years_of_ai_experience_is_a_value(caplog, alerts):
    assert _check(caplog, _deps({**FULL, "years_experience": {"ai": 0}})) == {}


def test_a_switched_off_feature_needs_nothing(caplog, alerts):
    assert _check(caplog, _without("eligibility", geo_guard=False)) == {}
    assert not _errors(caplog) and not alerts


def test_complete_profile_is_quiet(caplog, alerts):
    assert _check(caplog, _deps()) == {}
    assert not _errors(caplog) and not alerts


def test_no_profile_at_all_reports_every_key(caplog, alerts):
    assert _check(caplog, Deps(geo_guard=True, profile=None)) == ALL_MISSING


def test_the_check_switches_nothing_off(caplog, alerts):
    deps = _deps({})
    _check(caplog, deps)
    assert deps.geo_guard is True


def test_example_profile_misses_only_the_commented_out_geo_block():
    assert obs.missing_profile_keys(Deps(geo_guard=True, profile=example_profile())) == {
        "geo": ["eligibility.home_markets"]}


def test_serve_startup_checks_the_profile(pg_dsn, monkeypatch, alerts):
    """The check is wired into the long-running service, before polling starts."""
    order = []

    async def fake_run(self):
        order.append(("run", len(alerts)))

    async def fake_aclose(self):
        pass

    monkeypatch.setattr(bot.JobHunterBot, "run", fake_run)
    monkeypatch.setattr(bot.JobHunterBot, "aclose", fake_aclose)
    monkeypatch.setattr(serve, "build_deps", lambda cfg: _deps({}))

    cfg = Config(bot_token="x", notify_chat_id=123, anthropic_api_key=None,
                 allowed_user_ids={1}, database_url=pg_dsn)
    asyncio.run(serve._amain(cfg))

    assert order == [("run", 1)]


def test_one_shot_run_checks_the_profile(pg_dsn, monkeypatch, alerts):
    """`python -m job_hunter.run` surfaces cards too, so it shouts as well."""
    async def fake_harvest(cfg, conn, bot_, deps):
        return []

    async def fake_aclose(self):
        pass

    monkeypatch.setattr(run, "load_dotenv", lambda: None)
    monkeypatch.setattr(run, "load_config", lambda: Config(
        bot_token="x", notify_chat_id=123, anthropic_api_key=None, database_url=pg_dsn))
    monkeypatch.setattr(run, "build_deps", lambda cfg: _deps({}))
    monkeypatch.setattr(run, "harvest", fake_harvest)
    monkeypatch.setattr(bot.JobHunterBot, "aclose", fake_aclose)
    monkeypatch.setattr(obs, "install_all", lambda loop: None)

    asyncio.run(run._amain())

    assert len(alerts) == 1
