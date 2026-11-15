"""Живая проверка алертов: аналог OPS_TEST из heylark-infra/ops/ops-notify.sh, для Python.

Шлёт настоящие алерты в настоящий топик БЕЗ ЗВУКА (scoring error, ℹ️ parked, 🟠 слот харвеста потерян,
🟠/🟢 всплеск транзиентных), ждёт TTL секунд и удаляет каждое сообщение через deleteMessage. Токен,
chat_id и топик берутся из окружения (TG_LOG_BOT_TOKEN, TG_LOG_CHAT_ID, TG_LOG_THREAD_JOBHUNTER), как в
сервисе. message_id живёт только в памяти, токен не печатается. Код выхода 3, если хоть одно сообщение не
отправилось или не удалилось.

    TG_LOG_BOT_TOKEN=... TG_LOG_CHAT_ID=... TG_LOG_THREAD_JOBHUNTER=30 python scripts/ops_test.py [TTL]
"""
from __future__ import annotations

import asyncio
import os
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from job_hunter import ops_transient, pipeline, run, tg_logger  # noqa: E402


def _cases():
    """Те же формы, что у настоящих мест отправки (текст scoring идёт через настоящий run.ops_alert_parts)."""
    stats = pipeline.ScoreRunStats(halt_on_fatal=True)
    stats.attempted, stats.failed = 10, 6
    scoring = run.ops_alert_parts(run.scoring_alert_text(stats) or "")
    burst = ("\U0001f7e0", "warning", "Telegram API нестабилен: 5 сетевых ошибок за 10 мин",
             "TelegramNetworkError ×4, TelegramRetryAfter ×1")
    recovered = ("\U0001f7e2", "recovered",
                 f"Telegram/сеть снова в норме (тихо {int(ops_transient.QUIET_SECONDS // 60)} мин)",
                 "за время сбоя 5 ошибок: TelegramNetworkError ×4, TelegramRetryAfter ×1")
    return [
        ("\U0001f534", "error", "ops-test " + scoring[0], scoring[1]),
        ("ℹ️", "info", "ops-test: scoring: parked 3 (link-only 2, insufficient 1)", ""),
        ("\U0001f7e0", "warning", "ops-test: перезапуск abc1234: слот харвеста потерян",
         "плановый харвест 2026-11-15 10:00 не выполнен; догоняющий запуск, если слот не старше 12 ч"),
        burst,
        recovered,
    ]


async def main(ttl: float) -> int:
    token, chat, thread = tg_logger._config()
    if not token or not chat:
        print("OPS_TEST: TG_LOG_BOT_TOKEN / TG_LOG_CHAT_ID are not set", file=sys.stderr)
        return 3
    cases = _cases()
    ids = []
    for emoji, word, title, body in cases:
        mid = await tg_logger.send_alert(emoji, word, title, body, silent=True)
        if mid:
            ids.append(mid)
    failures = len(cases) - len(ids)
    print(f"OPS_TEST: sent {len(ids)}/{len(cases)} silent messages to thread={thread or 'general'}")
    await asyncio.sleep(ttl)
    deleted = 0
    async with httpx.AsyncClient(timeout=15.0) as client:
        for mid in ids:
            ok = False
            try:
                r = await client.post(f"https://api.telegram.org/bot{token}/deleteMessage",
                                      json={"chat_id": chat, "message_id": mid})
                ok = r.status_code == 200 and r.json().get("ok") is True
            except Exception as exc:  # noqa: BLE001 — текст исключения httpx содержит URL с токеном
                print(f"OPS_TEST: delete error ({type(exc).__name__})", file=sys.stderr)
            if ok:
                deleted += 1
            else:
                failures += 1
                print("OPS_TEST: DELETE FAILED: a message is still in the topic", file=sys.stderr)
    print(f"OPS_TEST: deleted {deleted}/{len(ids)} after {ttl:g}s, failures={failures}")
    return 3 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 8.0)))
