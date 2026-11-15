"""Ops alerts of job-hunter: the ops-group template, no user data in an alert, transient errors counted.

No network: the sender is replaced. Python 3.9 compatible (the image runs 3.9).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from job_hunter import ops_transient, pipeline, run, serve, store, tg_logger

SECRET = "ЛИЧНОЕ: текст вакансии с зарплатой 9999 и sk-ant-SECRETKEY"


@pytest.fixture(autouse=True)
def _ops_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TG_LOG_BOT_TOKEN", "123:TESTTOKEN")
    monkeypatch.setenv("TG_LOG_CHAT_ID", "-1001")
    monkeypatch.setenv("TG_LOG_THREAD_JOBHUNTER", "30")
    tg_logger._reset_debounce()
    # never touch the real counters file
    monkeypatch.setattr(ops_transient, "_tracker", ops_transient.TransientTracker(path=str(tmp_path / "t.json")))


def _capture_post(monkeypatch):
    sent = []

    async def fake_post(payload):
        sent.append(payload)
        return 4242

    monkeypatch.setattr(tg_logger, "_post", fake_post)
    return sent


# --- the template -----------------------------------------------------------


def test_template_shape_matches_ops_notify():
    text = tg_logger.format_alert("\U0001f534", "error", "scoring: 5/10 failed", "error type: x")
    assert text == "\U0001f534 <b>\U0001f3af job-hunter</b> · error\nscoring: 5/10 failed\n<i>error type: x</i>"
    assert tg_logger.format_alert("\U0001f7e2", "recovered") == "\U0001f7e2 <b>\U0001f3af job-hunter</b> · recovered"


def test_template_escapes_html():
    text = tg_logger.format_alert("\U0001f7e0", "warning", "a <b> & c", "x < y")
    assert "a &lt;b&gt; &amp; c" in text and "<i>x &lt; y</i>" in text


def test_send_alert_payload_html_thread_and_silent(monkeypatch):
    sent = _capture_post(monkeypatch)
    assert asyncio.run(tg_logger.send_alert("\U0001f534", "error", "t", "b", silent=True)) == 4242
    p = sent[0]
    assert p["parse_mode"] == "HTML" and p["message_thread_id"] == "30" and p["chat_id"] == "-1001"
    assert p["disable_notification"] is True
    asyncio.run(tg_logger.send_alert("\U0001f534", "error", "other"))
    assert "disable_notification" not in sent[1]            # a real alert makes a sound


def test_send_alert_dedupes_identical_text_for_a_minute(monkeypatch):
    sent = _capture_post(monkeypatch)
    clock = {"t": 100.0}
    monkeypatch.setattr(tg_logger.time, "monotonic", lambda: clock["t"])
    asyncio.run(tg_logger.send_alert("\U0001f534", "error", "same"))
    asyncio.run(tg_logger.send_alert("\U0001f534", "error", "same"))
    assert len(sent) == 1
    clock["t"] += tg_logger.DEDUP_SECONDS + 1
    asyncio.run(tg_logger.send_alert("\U0001f534", "error", "same"))
    assert len(sent) == 2


def test_send_alert_unconfigured_is_a_noop(monkeypatch):
    monkeypatch.delenv("TG_LOG_BOT_TOKEN")
    sent = _capture_post(monkeypatch)
    assert asyncio.run(tg_logger.send_alert("\U0001f534", "error", "x")) is None
    assert sent == []


# --- no user data -----------------------------------------------------------


def test_alert_error_carries_the_class_not_the_text(monkeypatch):
    sent = _capture_post(monkeypatch)
    asyncio.run(tg_logger.alert_error("scoring failed", ValueError(SECRET), "где-то"))
    text = sent[0]["text"]
    assert "ValueError" in text and "где-то" in text
    assert "ЛИЧНОЕ" not in text and "SECRETKEY" not in text and "9999" not in text


def test_error_handler_alert_has_class_and_location_only(monkeypatch):
    sent = _capture_post(monkeypatch)
    try:
        raise RuntimeError(SECRET)
    except RuntimeError as exc:
        asyncio.run(tg_logger.send_error_log(exc))
    text = sent[0]["text"]
    assert "необработанная ошибка" in text and "RuntimeError" in text
    assert "test_ops_alerts.py:" in text and "in test_error_handler_alert_has_class_and_location_only" in text
    assert "ЛИЧНОЕ" not in text and "SECRETKEY" not in text


def test_error_event_that_is_not_an_exception_is_reported_by_type_only(monkeypatch):
    sent = _capture_post(monkeypatch)

    class Event:
        def __repr__(self):
            return SECRET

    asyncio.run(tg_logger.send_error_log(Event()))
    assert "Event" in sent[0]["text"] and "ЛИЧНОЕ" not in sent[0]["text"]


def test_proactive_reconnect_failure_alerts_the_class_only(monkeypatch):
    sent = _capture_post(monkeypatch)

    def boom():
        raise RuntimeError("could not connect to postgresql://user:SECRETPASS@db/jobhunter")

    conn = SimpleNamespace(closed=True, _sync_reconnect=boom)
    with pytest.raises(RuntimeError):
        asyncio.run(store.ensure_reconnected(conn, "postgresql://x"))
    text = sent[0]["text"]
    assert "error" in text and "RuntimeError" in text
    assert "SECRETPASS" not in text and "postgresql://" not in text


def test_obs_loop_exception_text_has_no_exception_text(monkeypatch):
    from job_hunter import obs

    seen = []

    async def fake_send_error_log(msg):
        seen.append(msg)

    monkeypatch.setattr(tg_logger, "send_error_log", fake_send_error_log)

    async def driver():
        loop = asyncio.get_running_loop()
        obs.install_loop_exception_handler(loop)
        loop.call_exception_handler({"message": "Task exception was never retrieved",
                                     "exception": KeyError(SECRET)})
        await asyncio.sleep(0.05)

    asyncio.run(driver())
    assert seen and "KeyError" in seen[0] and "ЛИЧНОЕ" not in seen[0] and "SECRETKEY" not in seen[0]


# --- scoring text -> template ----------------------------------------------


def test_ops_alert_parts_drops_the_old_prefix():
    title, body = run.ops_alert_parts("\U0001f534 jobhunter scoring: 5/10 LLM calls failed (50%)\nerror type: x\nline 3")
    assert title == "scoring: 5/10 LLM calls failed (50%)"
    assert body == "error type: x\nline 3"
    title, body = run.ops_alert_parts("ℹ️ jobhunter scoring: parked 3\nsecond")
    assert title == "scoring: parked 3" and body == "second"


def test_scoring_alert_goes_out_in_the_template(monkeypatch):
    stats = pipeline.ScoreRunStats(halt_on_fatal=True)
    stats.attempted, stats.failed = 10, 6
    text = run.scoring_alert_text(stats)
    assert text and text.startswith("\U0001f534 jobhunter scoring:")
    sent = _capture_post(monkeypatch)
    title, body = run.ops_alert_parts(text)
    asyncio.run(tg_logger.send_alert("\U0001f534", "error", title, body))
    out = sent[0]["text"]
    assert out.startswith("\U0001f534 <b>\U0001f3af job-hunter</b> · error\nscoring: 6/10 LLM calls failed")
    assert "jobhunter scoring" not in out                       # the old prefix is gone
    assert "<i>" in out                                         # the remaining lines are the italic body


# --- transient errors -------------------------------------------------------


def _aiogram_errors():
    from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
    from aiogram.methods import GetMe

    m = GetMe()
    return (TelegramNetworkError(method=m, message="Request timeout error"),
            TelegramRetryAfter(method=m, message="flood", retry_after=3),
            TelegramBadRequest(method=m, message="message is too long"))


def test_real_aiogram_classes_are_classified():
    net, retry, bad = _aiogram_errors()
    assert ops_transient.is_transient(net) and ops_transient.is_transient(retry)
    assert not ops_transient.is_transient(bad)                  # our bug: always alerted
    assert not ops_transient.is_transient(ValueError("x"))


def test_a_bad_request_is_never_transient_even_under_a_network_class():
    class TelegramNetworkError(Exception):      # the PTB shape: a bad request derives from a network class
        pass

    class TelegramBadRequest(TelegramNetworkError):
        pass

    assert ops_transient.is_transient(TelegramNetworkError("x")) is True
    assert ops_transient.is_transient(TelegramBadRequest("x")) is False


def test_marker_text_counts_as_transient():
    assert ops_transient.is_transient(RuntimeError("502 Bad Gateway"))


def _tracker(tmp_path, clock):
    return ops_transient.TransientTracker(path=str(tmp_path / "t.json"), clock=lambda: clock["t"])


def test_burst_alerts_once_then_recovers_after_quiet(tmp_path):
    clock = {"t": 1_000_000.0}
    tr = _tracker(tmp_path, clock)
    net = _aiogram_errors()[0]
    results = []
    for _ in range(7):
        results.append(tr.record(net))
        clock["t"] += 10
    alerts = [r for r in results if r]
    assert len(alerts) == 1 and results[4] == alerts[0]         # exactly at the 5th error
    emoji, word, title, body = alerts[0]
    assert (word, "5" in title, "TelegramNetworkError" in body) == ("warning", True, True)
    assert tr.tick() is None                                     # not yet quiet
    clock["t"] += ops_transient.QUIET_SECONDS
    rec = tr.tick()
    assert rec and rec[1] == "recovered" and "7" in rec[3]
    assert tr.tick() is None                                     # only once


def test_fewer_than_five_in_the_window_do_not_alert(tmp_path):
    clock = {"t": 1_000_000.0}
    tr = _tracker(tmp_path, clock)
    net = _aiogram_errors()[0]
    for _ in range(4):
        assert tr.record(net) is None
        clock["t"] += 200
    clock["t"] += 700                                            # the window moves on
    assert tr.record(net) is None


def test_counters_file_is_read_by_the_pulse_and_rolls_over(tmp_path):
    clock = {"t": 1_000_000.0}
    tr = _tracker(tmp_path, clock)
    net = _aiogram_errors()[0]
    tr.record(net)
    tr.record(net)
    data = json.loads((tmp_path / "t.json").read_text())
    assert data["counts"] == {"TelegramNetworkError": 2} and data["day"]
    clock["t"] += 86400
    tr.record(net)
    data = json.loads((tmp_path / "t.json").read_text())
    assert data["prev_counts"] == {"TelegramNetworkError": 2} and data["counts"] == {"TelegramNetworkError": 1}
    tr2 = _tracker(tmp_path, clock)                              # a restart keeps the day's numbers
    assert tr2.counts == {"TelegramNetworkError": 1}


def test_on_error_counts_a_transient_and_alerts_once_per_burst(monkeypatch, tmp_path):
    from job_hunter import bot as bot_mod
    from job_hunter.config import Config

    clock = {"t": 2_000_000.0}
    monkeypatch.setattr(ops_transient, "_tracker", _tracker(tmp_path, clock))
    sent = []

    async def fake_send_alert(emoji, word, title="", body="", **kw):
        sent.append((emoji, word, title, body))

    monkeypatch.setattr(tg_logger, "send_alert", fake_send_alert)
    errors = []

    async def fake_send_error_log(err):
        errors.append(err)

    monkeypatch.setattr(tg_logger, "send_error_log", fake_send_error_log)
    b = bot_mod.JobHunterBot.__new__(bot_mod.JobHunterBot)       # on_error uses no state
    net, _retry, bad = _aiogram_errors()

    async def go():
        for _ in range(5):
            assert await b.on_error(SimpleNamespace(exception=net)) is True
            clock["t"] += 5
        await b.on_error(SimpleNamespace(exception=bad))

    asyncio.run(go())
    assert [s[1] for s in sent] == ["warning"]                   # one burst alert, none per error
    assert errors == [bad]                                       # a non-transient goes the error path


def test_heartbeat_loop_sends_the_recovered_alert(monkeypatch, tmp_path):
    sent = []

    class Stub:
        def tick(self):
            return ("\U0001f7e2", "recovered", "ok", "")

    async def fake_send_alert(*a, **k):
        sent.append(a)

    monkeypatch.setattr(ops_transient, "_tracker", Stub())
    monkeypatch.setattr(tg_logger, "send_alert", fake_send_alert)

    async def go():
        task = asyncio.ensure_future(serve.heartbeat_loop(str(tmp_path / "hb"), interval=0.01))
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert sent and sent[0][1] == "recovered"


def test_startup_ping_text_is_gone():
    import inspect

    from job_hunter import bot as bot_mod

    assert "поднялся" not in inspect.getsource(bot_mod)
