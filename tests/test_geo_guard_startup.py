"""Fail-loud: GEO_GUARD on + no home markets must shout at startup (ERROR log + ops alert).

Without ``eligibility.home_markets`` the guard cannot decide anything and ``pipeline._geo_check``
returns early, so every card is surfaced unchecked. That used to be completely silent: a profile
overwritten without the block looked exactly like a working system. The guard is NOT switched off by
the check, it only stops being quiet. All places here are fictional.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from job_hunter import bot, obs, run, serve, tg_logger
from job_hunter.config import Config
from job_hunter.pipeline import Deps
from job_hunter.profile import parse_profile

MARKETS = {"home_markets": [{"names": ["freedonia"], "office_cities": ["fredville"]}]}


def _deps(eligibility=None, geo_guard=True):
    data = {} if eligibility is None else {"eligibility": eligibility}
    return Deps(geo_guard=geo_guard, profile=parse_profile(data))


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def fake_send_alert(emoji, word, title="", body="", *, silent=False):
        sent.append((emoji, word, title, body, silent))
        return 1

    monkeypatch.setattr(tg_logger, "send_alert", fake_send_alert)
    return sent


def _errors(caplog):
    return [r for r in caplog.records if r.levelno == logging.ERROR and "GEO GUARD" in r.getMessage()]


@pytest.mark.parametrize("eligibility", [
    None,                                              # no `eligibility:` block at all
    {},                                                # block without the key
    {"home_markets": []},                              # empty list
    {"home_markets": [{"office_cities": ["fredville"]}]},  # entry without names is dropped
])
def test_guard_on_without_home_markets_shouts(caplog, alerts, eligibility):
    deps = _deps(eligibility)
    with caplog.at_level(logging.ERROR):
        assert asyncio.run(obs.alert_if_geo_guard_blind(deps)) is True
    assert len(_errors(caplog)) == 1
    assert len(alerts) == 1
    emoji, word, title, body, silent = alerts[0]
    assert word == "error" and silent is False
    assert "eligibility.home_markets" in title
    assert deps.geo_guard is True                      # not switched off behind the operator's back


def test_guard_on_without_profile_shouts(caplog, alerts):
    with caplog.at_level(logging.ERROR):
        assert asyncio.run(obs.alert_if_geo_guard_blind(Deps(geo_guard=True, profile=None))) is True
    assert len(_errors(caplog)) == 1 and len(alerts) == 1


@pytest.mark.parametrize("deps", [
    _deps(MARKETS),                                    # configured
    _deps(None, geo_guard=False),                      # switched off on purpose
    _deps(MARKETS, geo_guard=False),
])
def test_quiet_when_configured_or_switched_off(caplog, alerts, deps):
    with caplog.at_level(logging.ERROR):
        assert asyncio.run(obs.alert_if_geo_guard_blind(deps)) is False
    assert not _errors(caplog) and not alerts


def test_serve_startup_checks_the_guard(pg_dsn, monkeypatch, alerts):
    """The check is wired into the long-running service, before polling starts."""
    order = []

    async def fake_run(self):
        order.append(("run", len(alerts)))

    async def fake_aclose(self):
        pass

    monkeypatch.setattr(bot.JobHunterBot, "run", fake_run)
    monkeypatch.setattr(bot.JobHunterBot, "aclose", fake_aclose)
    monkeypatch.setattr(serve, "build_deps", lambda cfg: _deps(None))

    cfg = Config(bot_token="x", notify_chat_id=123, anthropic_api_key=None,
                 allowed_user_ids={1}, database_url=pg_dsn)
    asyncio.run(serve._amain(cfg))

    assert order == [("run", 1)]


def test_one_shot_run_checks_the_guard(pg_dsn, monkeypatch, alerts):
    """`python -m job_hunter.run` surfaces cards too, so it shouts as well."""
    async def fake_harvest(cfg, conn, bot_, deps):
        return []

    async def fake_aclose(self):
        pass

    monkeypatch.setattr(run, "load_dotenv", lambda: None)
    monkeypatch.setattr(run, "load_config", lambda: Config(
        bot_token="x", notify_chat_id=123, anthropic_api_key=None, database_url=pg_dsn))
    monkeypatch.setattr(run, "build_deps", lambda cfg: _deps(None))
    monkeypatch.setattr(run, "harvest", fake_harvest)
    monkeypatch.setattr(bot.JobHunterBot, "aclose", fake_aclose)
    monkeypatch.setattr(obs, "install_all", lambda loop: None)

    asyncio.run(run._amain())

    assert len(alerts) == 1
