"""Ops-channel Telegram logger (runbook pattern, mirrors Nexus/Arcana).

Posts short lifecycle/error lines to a SEPARATE "ops" Telegram bot + chat +
topic via a RAW Bot API HTTP call (httpx) — it deliberately does NOT spin up an
aiogram Bot (that one is for the operator-facing HITL surface; this is plumbing).

Design contract:
  * GRACEFUL DEGRADATION. If the bot token or chat id is missing/empty the whole
    thing is a NO-OP: it logs a single one-time warning and returns. It NEVER
    raises into the caller, and a Telegram/network failure is swallowed (logged
    as a warning) too — ops logging must never crash the bot it is reporting on.
  * Self-contained / zero side effects at import time. Config is read from
    os.environ on each call (cheap), so importing this module starts nothing.
  * thread id is OPTIONAL: when TG_LOG_THREAD_JOBHUNTER is unset the
    message_thread_id field is simply omitted (posts to the chat's General).
  * TEMPLATE. Alerts follow the ops-group template (same as ops/ops-notify.sh in
    heylark-infra): ``<emoji> <b>🎯 job-hunter</b> · <word>``, a title line and an
    optional italic line, parse_mode HTML. Build them with ``send_alert`` /
    ``alert_error`` / ``alert_warn``.
  * NO USER DATA IN ALERTS. Vacancy texts, resumes, prompts, API bodies and the repr of an
    exception (it carries the request text) never go into an alert: only the exception
    class, an HTTP status, the code location and counters. The full text of an error stays
    in ``docker logs`` (the handlers print it themselves).

Env vars (see .env.example):
  TG_LOG_BOT_TOKEN        — ops bot token (required to send)
  TG_LOG_CHAT_ID          — ops chat/supergroup id (required to send)
  TG_LOG_THREAD_JOBHUNTER — ops topic thread id (optional; e.g. 30)
"""

from __future__ import annotations

import html
import logging
import os
import time
import traceback
from typing import Optional

import httpx

from .redact import redact_secrets

logger = logging.getLogger(__name__)

# httpx на уровне INFO пишет в лог полный URL запроса, а в URL Bot API сидит токен бота.
# Если кто-то включит INFO для всего процесса, токен попал бы в лог: глушим эти логгеры сразу.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

_API = "https://api.telegram.org/bot{token}/sendMessage"

# Emoji + project key as in heylark-infra/ops/topics.env (job-hunter: topic 30).
LABEL = "\U0001f3af job-hunter"
MAX_TITLE = 1000
MAX_BODY = 2000

# One-time "ops logging not configured" warning guard, so a serve process that
# runs without the ops vars does not spam the log on every send_log call.
_warned_unconfigured = False

# --- Error-handler debounce -------------------------------------------------
#
# The aiogram global error handler can fire rapidly (e.g. a flapping update).
# Debounce so identical/rapid error lines do not flood the ops channel: at most
# one error send per _DEBOUNCE_WINDOW_S, deduped on the message text. State is a
# module-level pair keyed by message; uses time.monotonic() (allowed — this is
# liveness/rate state, not a stored business timestamp).
_DEBOUNCE_WINDOW_S = 30.0
_last_sent_text: Optional[str] = None
_last_sent_monotonic: float = 0.0

# The same alert (identical text) at most once per DEDUP_SECONDS through send_alert.
DEDUP_SECONDS = 60.0
_alert_last: dict = {}


def _reset_debounce() -> None:
    """Test hook: clear the debounce state."""
    global _last_sent_text, _last_sent_monotonic
    _last_sent_text = None
    _last_sent_monotonic = 0.0
    _alert_last.clear()


def _should_send(text: str, *, now: Optional[float] = None) -> bool:
    """Debounce gate. PURE-ish (reads/writes module state, clock injectable).

    Returns True (and records the send) when ``text`` is NEW or the debounce
    window has elapsed since the last identical send; False to suppress. The
    clock is injectable via ``now`` so tests need no real sleep.
    """
    global _last_sent_text, _last_sent_monotonic
    t = time.monotonic() if now is None else now
    if text == _last_sent_text and (t - _last_sent_monotonic) < _DEBOUNCE_WINDOW_S:
        return False
    _last_sent_text = text
    _last_sent_monotonic = t
    return True


def _config(env: Optional[dict] = None):
    """Read (token, chat_id, thread_id) from the environment. PURE given env."""
    e = os.environ if env is None else env
    token = (e.get("TG_LOG_BOT_TOKEN") or "").strip() or None
    chat_id = (e.get("TG_LOG_CHAT_ID") or "").strip() or None
    thread_id = (e.get("TG_LOG_THREAD_JOBHUNTER") or "").strip() or None
    return token, chat_id, thread_id


# --- Template ---------------------------------------------------------------


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_alert(emoji: str, word: str, title: str = "", body: str = "") -> str:
    """Header, title line, italic line: the same shape as error/warn/recovered in ops-notify.sh.
    PURE. Title and body are HTML-escaped (parse_mode is HTML)."""
    msg = f"{emoji} <b>{LABEL}</b> · {word}"
    if title:
        msg += "\n" + html.escape(_cut(title, MAX_TITLE), quote=False)
    if body:
        msg += "\n<i>" + html.escape(_cut(body, MAX_BODY), quote=False) + "</i>"
    return msg


def exc_label(exc: BaseException) -> str:
    """Exception class (and HTTP status when it has one). No message text: it can carry user data."""
    name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    return f"{name} (HTTP {status})" if isinstance(status, int) else name


def exc_where(exc: BaseException) -> str:
    """``file:line in function`` of the last traceback frame. A path, not data."""
    try:
        frames = traceback.extract_tb(exc.__traceback__)
        if not frames:
            return ""
        f = frames[-1]
        return f"{os.path.basename(f.filename)}:{f.lineno} in {f.name}"
    except Exception:  # noqa: BLE001 — the location is not worth a failed alert
        return ""


# --- Transport --------------------------------------------------------------


async def _post(payload: dict) -> Optional[int]:
    """One sendMessage. Returns the message_id when Telegram accepted it, else None. NEVER raises."""
    token, _chat, _thread = _config()
    url = _API.format(token=token)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            try:
                return int(resp.json().get("result", {}).get("message_id", 0)) or -1
            except Exception:  # noqa: BLE001 — accepted, only the id could not be read
                return -1
    except Exception as exc:  # noqa: BLE001 — ops logging must never crash caller
        logger.warning("tg_logger: failed to send ops log: %s", redact_secrets(repr(exc)))
        return None


def _payload(text: str, *, html_mode: bool, silent: bool = False) -> Optional[dict]:
    """Build the sendMessage payload, or None when ops logging is not configured (one-time warning)."""
    global _warned_unconfigured
    token, chat_id, thread_id = _config()
    if not token or not chat_id:
        if not _warned_unconfigured:
            _warned_unconfigured = True
            logger.warning(
                "tg_logger: ops logging not configured "
                "(TG_LOG_BOT_TOKEN / TG_LOG_CHAT_ID unset); skipping ops logs"
            )
        return None
    payload: dict = {
        "chat_id": chat_id,
        "text": redact_secrets(text),
        "disable_web_page_preview": True,
    }
    if html_mode:
        payload["parse_mode"] = "HTML"
    if thread_id:
        payload["message_thread_id"] = thread_id
    if silent:
        payload["disable_notification"] = True
    return payload


async def send_log(text: str) -> None:
    """Post plain ``text`` to the ops chat/thread via the raw Bot API. NEVER raises.

    No-ops (with a single one-time warning) when the token or chat id is unset.
    Any network / Telegram error is caught and logged as a warning. Returns None
    always so callers can `await send_log(...)` fire-and-(safely)-forget.
    Prefer ``send_alert`` / ``alert_error`` / ``alert_warn``: they use the ops template.
    """
    payload = _payload(text, html_mode=False)
    if payload is None:
        return
    await _post(payload)


async def send_alert(emoji: str, word: str, title: str = "", body: str = "", *,
                     silent: bool = False) -> Optional[int]:
    """Post one alert in the ops template. NEVER raises. ``silent=True`` sends without a sound
    (the live test scripts/ops_test.py uses it). The identical text is sent at most once per
    DEDUP_SECONDS. Returns the message_id, or None (not configured / deduplicated / failed)."""
    text = format_alert(emoji, word, title, body)
    now = time.monotonic()
    prev = _alert_last.get(text)
    if prev is not None and now - prev < DEDUP_SECONDS:
        return None
    payload = _payload(text, html_mode=True, silent=silent)
    if payload is None:
        return None
    _alert_last[text] = now
    if len(_alert_last) > 200:          # do not grow without bound on distinct texts
        for k in [k for k, t in _alert_last.items() if now - t >= DEDUP_SECONDS]:
            _alert_last.pop(k, None)
    return await _post(payload)


async def alert_error(title: str, exc: Optional[BaseException] = None, body: str = "") -> None:
    """🔴 error: a title plus the exception class (and ``body``, e.g. the code location)."""
    parts = [p for p in (exc_label(exc) if exc is not None else "", body) if p]
    await send_alert("\U0001f534", "error", title, " · ".join(parts))


async def alert_warn(title: str, exc: Optional[BaseException] = None, body: str = "") -> None:
    """🟠 warning: degraded, the service keeps working."""
    parts = [p for p in (exc_label(exc) if exc is not None else "", body) if p]
    await send_alert("\U0001f7e0", "warning", title, " · ".join(parts))


async def send_error_log(err: object) -> None:
    """Send a debounced error alert to the ops channel. NEVER raises.

    ``err`` is an exception (reported as class + HTTP status + code location, never its
    message), or an already-clean text from obs.py (reported as a warning). Identical/rapid
    alerts within the debounce window are suppressed so a flapping update cannot flood the topic.
    """
    if isinstance(err, BaseException):
        key = f"error:{exc_label(err)}:{exc_where(err)}"
        if not _should_send(key):
            return
        await alert_error("необработанная ошибка", err, exc_where(err))
        return
    # a text from obs.py is already clean; anything else is reported by its type only (its str/repr
    # could be a whole aiogram event with a user's message in it)
    text = err if isinstance(err, str) else f"необработанная ошибка: {type(err).__name__}"
    if not _should_send(f"warning:{text}"):
        return
    await send_alert("\U0001f7e0", "warning", text)
