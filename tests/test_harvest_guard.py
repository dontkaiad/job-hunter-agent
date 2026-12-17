"""The harvest safety limits: an age ceiling and a per-harvest card / dollar limit.

After an idle spell (an empty balance) the standing queue must not be cleared, and paid for, in one run:
cards older than the ceiling are parked, a harvest starts no new card once it has sent N cards to the model or
spent $X, freshest first, and the rest waits for the next harvest.
"""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from evals import common as evals_common
from job_hunter import clock, run, spend, store
from job_hunter.config import Config, load_config
from job_hunter.spend import HarvestLimit, call_usd


# --- the numbers are settings, not code --------------------------------------------------------------------

def test_defaults_and_overrides():
    cfg = load_config({})
    assert (cfg.harvest_max_age_days, cfg.harvest_max_cards, cfg.harvest_max_usd) == (7, 60, 1.50)
    cfg = load_config({"HARVEST_MAX_AGE_DAYS": "3", "HARVEST_MAX_CARDS": "25", "HARVEST_MAX_USD": "0.75"})
    assert (cfg.harvest_max_age_days, cfg.harvest_max_cards, cfg.harvest_max_usd) == (3, 25, 0.75)


@pytest.mark.parametrize("bad", ["", "0", "-5", "abc", "nan", "inf", " "])
def test_a_typo_or_a_zero_cannot_switch_a_limit_off(bad):
    cfg = load_config({"HARVEST_MAX_AGE_DAYS": bad, "HARVEST_MAX_CARDS": bad, "HARVEST_MAX_USD": bad})
    assert (cfg.harvest_max_age_days, cfg.harvest_max_cards, cfg.harvest_max_usd) == (7, 60, 1.50)


# --- money -------------------------------------------------------------------------------------------------

def test_call_usd_prices_every_token_kind():
    rec = {"model": "claude-haiku-4-5", "input_tokens": 1000, "cache_write_tokens": 2000,
           "cache_read_tokens": 10000, "output_tokens": 500}
    assert call_usd(rec) == pytest.approx((1000 * 1.00 + 2000 * 1.25 + 10000 * 0.10 + 500 * 5.00) / 1e6)


def test_an_unknown_model_is_counted_at_the_dearest_row_never_as_zero():
    rec = {"input_tokens": 1000, "output_tokens": 1000}
    dear = call_usd({**rec, "model": "claude-sonnet-4-6"})
    assert call_usd({**rec, "model": "claude-mystery-9"}) == dear > 0
    assert call_usd({**rec, "model": None}) == dear
    assert call_usd({**rec, "model": "claude-haiku-4-5-20251001"}) == call_usd({**rec, "model": "claude-haiku-4-5"})


def test_prices_equal_the_eval_price_table():
    for model, row in spend.PRICES.items():
        ev = evals_common.PRICES[model]
        assert (row["input"], row["cache_write"], row["cache_read"], row["output"]) == (
            ev["input"], ev["cache_write_5m"], ev["cache_read"], ev["output"])


# --- the stop rule -----------------------------------------------------------------------------------------

def test_a_card_counts_only_when_it_made_a_model_call():
    lim = HarvestLimit(max_cards=2, max_usd=10)
    lim.begin_card(); lim.end_card()                       # a free card: prefilter / duplicate / topic skip
    assert lim.cards == 0 and lim.reached() is None
    lim.begin_card(); lim.on_usage({"model": "claude-haiku-4-5", "input_tokens": 10}); lim.end_card()
    assert lim.cards == 1


def test_summary_line_wording():
    lim = HarvestLimit(max_cards=60, max_usd=1.5)
    lim.cards, lim.spent_usd, lim.left = 37, 0.4321, 5
    assert lim.summary_line() == "лимит: 37 карточек / $0.43, осталось 5"


# --- driving the harvest -----------------------------------------------------------------------------------

def _drive(monkeypatch, ids, limit, cost_of=lambda i: 0.0):
    """Run ``run._drive_items`` with a stub gate that 'spends' cost_of(id); return the ids it started."""
    started = []

    def fake_gate(conn, item_id, deps=None, **k):
        started.append(item_id)
        usd = cost_of(item_id)
        if usd:   # one call whose price is exactly usd: Sonnet 4-6 output $15 / MTok
            deps.harvest_limit.on_usage({"model": "claude-sonnet-4-6", "output_tokens": round(usd / 15 * 1e6)})
        return []

    monkeypatch.setattr(run.pipeline, "run_to_gate", fake_gate)
    deps = SimpleNamespace(harvest_limit=limit)
    run._drive_items(None, ids, deps)
    return started


def test_the_card_limit_stops_the_harvest_and_leaves_the_rest(monkeypatch):
    lim = HarvestLimit(max_cards=3, max_usd=100)
    started = _drive(monkeypatch, [10, 9, 8, 7, 6], lim, cost_of=lambda i: 0.01)
    assert started == [10, 9, 8] and lim.cards == 3 and lim.left == 2
    assert lim.summary_line() == "лимит: 3 карточек / $0.03, осталось 2"


def test_the_dollar_limit_stops_the_harvest(monkeypatch):
    lim = HarvestLimit(max_cards=60, max_usd=1.50)
    started = _drive(monkeypatch, [5, 4, 3, 2, 1], lim, cost_of=lambda i: 0.60)
    # $0.60, $1.20 (< 1.50: a third may start), $1.80 (>= 1.50: stop). The limit passes by at most the card in flight.
    assert started == [5, 4, 3] and lim.left == 2 and lim.spent_usd == pytest.approx(1.80)


def test_free_cards_do_not_use_up_the_card_limit(monkeypatch):
    lim = HarvestLimit(max_cards=2, max_usd=1.50)
    started = _drive(monkeypatch, list(range(20, 0, -1)), lim, cost_of=lambda i: 0.0)
    assert len(started) == 20 and lim.cards == 0 and lim.left == 0


def test_without_a_limit_everything_runs(monkeypatch):
    started = _drive(monkeypatch, [3, 2, 1], None)
    assert started == [3, 2, 1]


def test_a_gate_that_raises_still_closes_the_card(monkeypatch):
    lim = HarvestLimit(max_cards=5, max_usd=5)

    def boom(conn, item_id, deps=None, **k):
        deps.harvest_limit.on_usage({"model": "claude-haiku-4-5", "output_tokens": 100})
        raise RuntimeError("x")

    monkeypatch.setattr(run.pipeline, "run_to_gate", boom)
    with pytest.raises(RuntimeError):
        run._drive_items(None, [1], SimpleNamespace(harvest_limit=lim))
    assert lim.cards == 1      # the money was spent on that card


# --- order: freshest first ---------------------------------------------------------------------------------

def _card(conn, mid, created, state="discovered"):
    item_id = store.insert_item(conn, raw_text=f"Python LLM {mid}", source_channel="@c", source_message_id=mid,
                                state=state)
    conn.execute("UPDATE work_items SET created_at = %s WHERE id = %s", (created, item_id))
    conn.commit()
    return item_id


def test_order_is_approved_work_first_then_freshest_first(conn):
    a = _card(conn, "a", "2026-12-10T08:00:00+00:00")
    b = _card(conn, "b", "2026-12-12T08:00:00+00:00")
    c = _card(conn, "c", "2026-12-11T08:00:00+00:00")
    d = _card(conn, "d", "2026-12-01T08:00:00+00:00", state="approved")
    assert store.order_fresh_first(conn, {a, b, c, d}) == [d, b, c, a]
    assert store.order_fresh_first(conn, []) == []


# --- the whole harvest: the age ceiling, the limit, the summary line ----------------------------------------

def _cfg(pg_dsn, **kw):
    return Config(bot_token="x", notify_chat_id=123, anthropic_api_key=None, allowed_user_ids={777},
                  database_url=pg_dsn, **kw)


def _harvest(monkeypatch, pg_dsn, conn, deps, **cfg_kw):
    texts, gate = [], []

    async def no_ingest(cfg, c):
        return []

    class Bot:
        async def notify_surfaced(self, item_id):
            pass

        async def notify_text(self, text):
            texts.append(text)

    def fake_gate(conn_, item_id, deps=None, **k):
        gate.append(item_id)
        if deps is not None and getattr(deps, "harvest_limit", None) is not None:
            deps.harvest_limit.on_usage({"model": "claude-haiku-4-5", "output_tokens": 1000})
        return []

    monkeypatch.setattr(run, "ingest", no_ingest)
    monkeypatch.setattr(run.pipeline, "run_to_gate", fake_gate)
    asyncio.run(run.harvest(_cfg(pg_dsn, **cfg_kw), conn, Bot(), deps))
    return texts, gate


def test_harvest_parks_the_old_card_and_never_hands_it_to_the_model(monkeypatch, pg_dsn, conn):
    now = clock.now_utc()
    old = _card(conn, "old", (now - timedelta(days=8)).isoformat())
    old_e = _card(conn, "olde", (now - timedelta(days=9)).isoformat(), state="extracted")
    young = _card(conn, "young", (now - timedelta(days=2)).isoformat())
    texts, gate = _harvest(monkeypatch, pg_dsn, conn, SimpleNamespace(harvest_limit=None))
    assert gate == [young]
    tags = {r["id"]: r["parked_stale"] for r in conn.execute("SELECT id, parked_stale FROM work_items").fetchall()}
    assert tags == {old: "auto-age", old_e: "auto-age", young: None}
    assert "старше 7 дн.: припарковано 2" in texts[0]


def test_harvest_age_ceiling_comes_from_the_settings(monkeypatch, pg_dsn, conn):
    now = clock.now_utc()
    _card(conn, "three", (now - timedelta(days=3)).isoformat())
    _, gate = _harvest(monkeypatch, pg_dsn, conn, SimpleNamespace(harvest_limit=None), harvest_max_age_days=2)
    assert gate == []


def test_harvest_limit_by_cards_freshest_first_and_the_summary_line(monkeypatch, pg_dsn, conn):
    now = clock.now_utc()
    ids = [_card(conn, str(n), (now - timedelta(hours=n)).isoformat()) for n in range(1, 6)]   # 1 h old ... 5 h old
    texts, gate = _harvest(monkeypatch, pg_dsn, conn, SimpleNamespace(harvest_limit=None), harvest_max_cards=2)
    assert gate == [ids[0], ids[1]]                       # the two freshest
    assert texts[0].splitlines()[1] == "лимит: 2 карточек / $0.01, осталось 3"
    # The rest kept its state and is picked up by the next harvest, still freshest first.
    _, gate2 = _harvest(monkeypatch, pg_dsn, conn, SimpleNamespace(harvest_limit=None), harvest_max_cards=2)
    assert gate2 == [ids[0], ids[1]]
    assert {r["state"] for r in conn.execute("SELECT state FROM work_items").fetchall()} == {"discovered"}


def test_harvest_limit_by_dollars(monkeypatch, pg_dsn, conn):
    now = clock.now_utc()
    for n in range(1, 6):
        _card(conn, str(n), (now - timedelta(hours=n)).isoformat())
    # each stub call costs 1000 output tokens of Haiku = $0.005; a $0.01 limit allows two cards
    texts, gate = _harvest(monkeypatch, pg_dsn, conn, SimpleNamespace(harvest_limit=None), harvest_max_usd=0.01)
    assert len(gate) == 2
    assert texts[0].splitlines()[1] == "лимит: 2 карточек / $0.01, осталось 3"


def test_the_limit_is_cleared_after_the_harvest_so_add_by_url_is_never_limited(monkeypatch, pg_dsn, conn):
    deps = SimpleNamespace(harvest_limit=None)
    _harvest(monkeypatch, pg_dsn, conn, deps)
    assert deps.harvest_limit is None


# --- the client's usage sink feeds the limit ----------------------------------------------------------------

def test_the_client_usage_sink_feeds_the_limit_and_still_writes_the_usage_row():
    from job_hunter import bot

    cfg = Config(anthropic_api_key="k", database_url=None)
    deps = bot.build_deps(cfg)
    rec = {"model": "claude-haiku-4-5", "output_tokens": 1000}
    deps.llm_client.usage_sink(rec)                      # no harvest running: must not fail
    deps.harvest_limit = HarvestLimit(max_cards=5, max_usd=5)
    deps.llm_client.usage_sink(rec)
    assert deps.harvest_limit.spent_usd == pytest.approx(0.005)
    deps.harvest_limit = None
    deps.llm_client.usage_sink(rec)                      # cleared after the harvest: ignored again


def test_the_client_usage_sink_still_calls_the_database_sink(monkeypatch):
    from job_hunter import bot

    rows = []
    monkeypatch.setattr(store, "make_usage_sink", lambda dsn: rows.append)
    deps = bot.build_deps(Config(anthropic_api_key="k", database_url="postgresql://x"))
    deps.harvest_limit = HarvestLimit(max_cards=5, max_usd=5)
    rec = {"model": "claude-haiku-4-5", "output_tokens": 1000}
    deps.llm_client.usage_sink(rec)
    assert rows == [rec] and deps.harvest_limit.spent_usd == pytest.approx(0.005)
