"""End-to-end ingest -> score -> surface runner.

Reads new posts from Telegram, drives each through the deterministic pipeline
(extract -> score -> reject|surface, with Haiku extract, Sonnet rubric score,
and the deterministic FX salary-floor guard), and
pushes surfaced candidates to the operator via the aiogram bot.

Ingestion defaults to the public t.me/s/ web reader (NO auth required). Set
INGEST_MODE=telethon to use the optional Telethon userbot fallback instead
(requires TELEGRAM_API_ID / TELEGRAM_API_HASH / TELEGRAM_SESSION).

    python -m job_hunter.run            # one-shot ingest + score + notify

The ingest -> score -> notify body lives in the reusable ``harvest`` coroutine,
which is called both here (one-shot) and by the daily scheduled job in
``job_hunter.serve`` — so the manual run and the scheduled harvest share EXACTLY
one implementation.
"""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from typing import List, Optional

from dotenv import load_dotenv

from . import clock, ingest_telegram, obs, pipeline, sources, store, tg_logger
from .bot import JobHunterBot, build_deps, notify
from .config import Config, load_config
from .spend import HarvestLimit
from .states import SURFACED


async def ingest(cfg: Config, conn) -> List[int]:
    """Multi-source aggregator: fan out over every enabled Source, concat ids.

    Sources (see ``sources.py``):
      - Telegram: INGEST_MODE=web (default) uses the public t.me/s/ reader; set
        INGEST_MODE=telethon for the userbot fallback. The telethon path runs on
        the event loop (this thread) against the main-thread ``conn``; the web
        path is a synchronous Source offloaded to a worker thread.
      - Jobicy: the international-remote JSON API, active when JOBICY_GEOS is set.

    Each SYNCHRONOUS (httpx) Source is offloaded via ``asyncio.to_thread`` and
    owns its OWN psycopg connection end-to-end (``ingest_with_own_connection``);
    the main-thread ``conn`` is deliberately NOT crossed over the thread boundary.
    """
    mode = (cfg.ingest_mode or "web").lower()
    new_ids: List[int] = []
    if mode == "telethon":
        new_ids.extend(await ingest_telegram.ingest_async(cfg, conn))
    for source in sources.http_sources(cfg, mode=mode):
        new_ids.extend(
            await asyncio.to_thread(source.ingest_with_own_connection, cfg)
        )
    return new_ids


def _drive_items(conn, item_ids: List[int], deps) -> List[int]:
    """Blocking: run each item to its gate; return the ids that crossed into SURFACED. PURE sync."""
    newly: List[int] = []
    limit = getattr(deps, "harvest_limit", None)
    for pos, item_id in enumerate(item_ids):
        if limit is not None:
            reason = limit.reached()
            if reason:
                # Like a credits halt: the rest keeps its state, no attempt is spent, the next harvest takes it.
                limit.left = len(item_ids) - pos
                print(f"[harvest] limit reached ({reason}): {limit.summary_line()}", flush=True)
                break
            limit.begin_card()
        try:
            results = pipeline.run_to_gate(conn, item_id, deps=deps)
        finally:
            if limit is not None:
                limit.end_card()
        if any(r.to_state == SURFACED for r in results):
            newly.append(item_id)
    return newly


def _drive_items_own_connection(cfg, item_ids: List[int], deps) -> List[int]:
    conn = store.connect(cfg.database_url)
    try:
        return _drive_items(conn, item_ids, deps)
    finally:
        conn.close()


# How many EXTRACTED items one harvest looks at. EXTRACTED holds the parked vacancies (`insufficient` /
# `link_only`): they are not re-scored until their input changes, and a fetch of the real page is what
# changes it. The old limit of 100 (oldest `updated_at` first; parking does not touch `updated_at`) kept
# picking the same 100 and starved the rest, which never got their fetch. Parked items cost no model
# call, so a generous cap is cheap. The other states keep the default limit.
EXTRACTED_BACKLOG_LIMIT = 1000


def items_to_process(conn, new_ids) -> set:
    """Ids a harvest drives to its gate: this run's new items + the standing backlog in the working states.
    The SURFACED backlog is deliberately NOT here (no re-notification)."""
    ids = set(new_ids)
    for st in ("discovered", "extracted", "scored", "approved", "researched"):
        limit = EXTRACTED_BACKLOG_LIMIT if st == "extracted" else 100
        for item in store.list_by_state(conn, st, limit=limit, include_score_failed=False):
            ids.add(item.id)
    return ids


async def process_items(cfg, conn, item_ids: List[int], deps) -> List[int]:
    """Score / gate the harvest's items WITHOUT blocking the event loop.

    The scoring client is synchronous (several seconds per call, ~10-15 minutes a harvest), so on
    the loop it froze the bot and the dashboard-facing handlers. The whole pass runs on ONE worker
    thread with its OWN connection (psycopg connections are not shared across threads; the loop's
    ``conn`` stays on the loop). One thread = items stay sequential, so the per-run counters and the
    credits-outage halt behave as before. A human acting on an item meanwhile is safe: state moves
    are optimistic (store.update_state raises StateConflict; advance() drops the later move).
    Without a database URL (unit tests with an injected connection) it runs inline.
    """
    if not getattr(cfg, "database_url", None):
        return _drive_items(conn, item_ids, deps)
    return await asyncio.to_thread(_drive_items_own_connection, cfg, item_ids, deps)


SCORE_FAIL_ALERT_RATIO = 0.20


def _set_harvest_limit(deps, limit: Optional[HarvestLimit]) -> None:
    """Attach (or clear) the per-harvest limit on ``deps`` (no-op for non-Deps stand-ins)."""
    try:
        deps.harvest_limit = limit
    except AttributeError:
        pass


def _set_score_stats(deps, stats: "pipeline.ScoreRunStats") -> None:
    """Attach per-run scoring counters to ``deps`` (no-op for non-Deps stand-ins)."""
    try:
        deps.score_stats = stats
    except AttributeError:
        pass


def parked_line(stats: "pipeline.ScoreRunStats") -> str:
    """The `deferred: link_only N, insufficient N` ops line. PURE."""
    return f"deferred: link_only {stats.link_only}, insufficient {stats.insufficient}"


def heuristic_line(stats: "pipeline.ScoreRunStats") -> str:
    """Heuristic-extract vacancies cut by the score: kept (not deleted) / expired. PURE."""
    return f"heuristic extract: kept {stats.heuristic_kept}, expired {stats.heuristic_purged}"


def topic_score_line(stats: "pipeline.ScoreRunStats") -> str:
    """Topic-gated vacancies: not scored (outside the sample) / scored as the sample. PURE.
    A skipped one is not a score: it is in none of the scoring counters."""
    return f"topic gate: score skipped {stats.topic_score_skipped}, scored as sample {stats.topic_score_sampled}"


def geo_line(stats: "pipeline.ScoreRunStats") -> str:
    """The geo guard ops line: `geo cut N, geo? M`. PURE."""
    return f"geo cut {stats.geo_cut}, geo? {stats.geo_unknown}" + (
        f" (check failed {stats.geo_failed}, surfaced unchecked)" if stats.geo_failed else "")


def insufficient_line(stats: "pipeline.ScoreRunStats") -> str:
    """Vacancies the model already called `insufficient` and that were NOT re-sent. PURE."""
    return f"insufficient parked {stats.insufficient_parked} (no re-score)"


def fetch_line(stats: "pipeline.ScoreRunStats") -> str:
    """The `fetch: ok N, failed N, denylisted N` ops line. PURE."""
    return (
        f"fetch: ok {stats.fetched}, failed {stats.fetch_failed}, "
        f"denylisted {stats.denylisted}"
    )


def parked_info_text(stats: "pipeline.ScoreRunStats") -> Optional[str]:
    """Quiet (non-red) ops lines when items were parked/fetched this run, else
    None. PURE."""
    if not (
        stats.link_only or stats.insufficient or stats.insufficient_parked or stats.fetched
        or stats.fetch_failed or stats.denylisted or stats.duplicates
        or stats.extract_deferred or stats.extract_failed_final
        or stats.heuristic_kept or stats.heuristic_purged
        or stats.topic_score_skipped or stats.topic_score_sampled
        or stats.geo_checked or stats.geo_purged
    ):
        return None
    return "\u2139\ufe0f jobhunter scoring: " + parked_line(stats) + "\n" + insufficient_line(stats) + "\n" + fetch_line(stats) + (
        ("\n" + extract_line(stats)) if (stats.extract_deferred or stats.extract_failed_final) else ""
    ) + (
        ("\n" + heuristic_line(stats)) if (stats.heuristic_kept or stats.heuristic_purged) else ""
    ) + (
        ("\n" + topic_score_line(stats)) if (stats.topic_score_skipped or stats.topic_score_sampled) else ""
    ) + (
        ("\n" + geo_line(stats) + (f", expired {stats.geo_purged}" if stats.geo_purged else ""))
        if (stats.geo_checked or stats.geo_purged) else ""
    ) + (
        f"\nduplicates dropped (same vacancy URL): {stats.duplicates}" if stats.duplicates else ""
    )


def extract_line(stats: "pipeline.ScoreRunStats") -> str:
    """`extract: deferred N (credits X / transient Y / parse Z), failed(3x) W` -- PURE.

    An API/infra failure in extract DEFERS the vacancy (it is never extracted by
    heuristics); this is the only place those deferrals are visible."""
    d = stats.extract_deferred
    total = sum(d.values())
    line = (
        f"extract: deferred {total} (credits {d.get(pipeline.FAIL_FATAL, 0)} / "
        f"transient {d.get(pipeline.FAIL_TRANSIENT, 0)} / parse {d.get(pipeline.FAIL_PARSE, 0)}), "
        f"failed(3x) {stats.extract_failed_final}"
    )
    if stats.extract_skipped_halted:
        line += f", not tried (credits/auth halt) {stats.extract_skipped_halted}"
    return line


def _extract_red(stats: "pipeline.ScoreRunStats") -> bool:
    total = sum(stats.extract_deferred.values())
    if stats.extract_deferred.get(pipeline.FAIL_FATAL, 0) > 0:
        return True
    return bool(stats.extract_attempted and total / stats.extract_attempted > SCORE_FAIL_ALERT_RATIO)


_OLD_PREFIX_RE = re.compile(r"^\S+\s+jobhunter\s+")


def ops_alert_parts(text: str) -> "tuple[str, str]":
    """Split the multi-line scoring/parked text into (title, body) for the ops template: the first
    line without the old "<emoji> jobhunter " prefix is the title, the rest is the italic line. PURE."""
    first, _, rest = text.partition("\n")
    return _OLD_PREFIX_RE.sub("", first), rest


def scoring_alert_text(stats: "pipeline.ScoreRunStats") -> Optional[str]:
    """Ops alert body when scoring OR extraction failed badly this run, else None. PURE.

    Fires on a credits/auth error or when more than 20% of scoring (or extract)
    attempts failed. Counts and error buckets only -- never keys or exception bodies.
    """
    extract_red = _extract_red(stats)
    score_red = False
    ratio = 0.0
    if stats.attempted > 0 or stats.failed:
        # link_only / insufficient are parked, not failures: they never count toward
        # `failed`, so only real API / parse failures can turn this alert red.
        fatal = stats.kinds.get(pipeline.FAIL_FATAL, 0) > 0
        ratio = stats.failed / stats.attempted if stats.attempted else 1.0
        score_red = fatal or ratio > SCORE_FAIL_ALERT_RATIO
    if not (score_red or extract_red):
        return None
    kinds = ", ".join(f"{k} x{n}" for k, n in sorted(stats.kinds.items())) or "-"
    if score_red:
        lines = [
            f"\U0001f534 jobhunter scoring: {stats.failed}/{stats.attempted} LLM calls failed "
            f"({ratio:.0%})",
            f"error type: {kinds}",
            f"deferred (kept for retry): {stats.deferred}, marked score_failed: {stats.marked_failed}",
        ]
    else:
        lines = [
            f"\U0001f534 jobhunter extract: {sum(stats.extract_deferred.values())}/"
            f"{stats.extract_attempted} LLM calls failed"
        ]
    lines += [
        extract_line(stats),
        parked_line(stats),
        insufficient_line(stats),
        fetch_line(stats),
    ]
    if stats.halted:
        lines.append(
            f"scoring HALTED for this run; {stats.skipped_halted} more vacancies left unscored "
            "(check Anthropic credits / API key)"
        )
    return "\n".join(lines)


async def harvest(cfg: Config, conn, bot: JobHunterBot, deps) -> List[int]:
    """The SHARED ingest -> score -> notify pipeline body (no teardown).

    This is the single source of truth for the harvest path. It is called BOTH
    by ``run._amain`` (the one-shot ``python -m job_hunter.run``) AND by the
    daily scheduled job inside ``job_hunter.serve`` — so the manual one-shot and
    the scheduled harvest run EXACTLY the same logic, with no fork/duplication.

    It deliberately does NOT own the lifecycle of ``conn`` or ``bot``: the
    caller opens and closes them. ``run._amain`` builds short-lived resources
    and closes them in a ``finally``; ``serve`` passes its already-open
    connection + bot (same process/loop, so sqlite thread affinity is honoured)
    and keeps them alive for continued polling.

    Steps:
      1) Ingest new posts (web by default; telethon when INGEST_MODE=telethon).
      2) Drive every discovered/extracted/scored item to its gate via
         ``pipeline.run_to_gate`` (the deterministic state machine; advance() is
         still the sole writer).
      3) Notify the operator about ONLY the items freshly surfaced THIS run
         (derived from the run_to_gate AdvanceResults — the standing surfaced
         backlog is NOT re-pushed), then ALWAYS send one summary line.
         ``notify`` awaits EVERY send to completion (asyncio.gather) before
         returning — no fire-and-forget, nothing left in flight when control
         returns.

    Returns the list of item ids that were successfully delivered.
    """
    # 0) Pause switch (dashboard-toggled, store.pipeline_control). Paused means
    # NO ingest, NO processing, NO notify -- a full no-op for this run. This is
    # checked BEFORE ingest so a paused harvest makes zero outbound network
    # calls (no Telegram/Jobicy/etc. fetch), not just zero DB writes.
    paused, changed_at = store.get_pipeline_pause_state(conn)
    if paused:
        since = changed_at.isoformat() if changed_at else "unknown"
        print(f"[harvest] paused since {since} -- skipping ingest/process/notify")
        return []

    # 1) Ingest new posts (web by default; telethon when INGEST_MODE=telethon).
    new_ids: List[int] = await ingest(cfg, conn)
    print(f"[harvest] ingested {len(new_ids)} new items (mode={cfg.ingest_mode})")

    # Age ceiling: a card accepted more than harvest_max_age_days ago is parked (never reaches the model).
    # Housekeeping: a failure here must not stop the harvest (the per-harvest limit below still guards money).
    aged: List[int] = []
    max_age_days = getattr(cfg, "harvest_max_age_days", None)
    if max_age_days:
        try:
            cutoff = (clock.now_utc() - timedelta(days=max_age_days)).isoformat()
            aged = store.park_stale_before(conn, cutoff, "auto-age")
            if aged:
                print(f"[harvest] parked {len(aged)} cards older than {max_age_days} days (auto-age)", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[harvest] age parking failed (ignored): {exc!r}", flush=True)

    # 2) Drive every discovered/extracted/scored item to its gate AND record
    # which items were freshly surfaced THIS run. ``run_to_gate`` already
    # returns the List[AdvanceResult] for every step it took; an item that
    # crossed the scored->surfaced gate (T4) yields a result with
    # ``to_state == SURFACED``. We collect exactly those ids.
    #
    # The to_process set is built from discovered/extracted/scored/approved/
    # researched ONLY -- NEVER from the standing SURFACED backlog. So items that
    # were already surfaced before this run are not iterated here, are not in
    # ``newly_surfaced``, and are therefore not re-notified (the re-delivery
    # bug). They remain in SURFACED in the DB (visible to the bot/dashboard);
    # advance() remains the sole state writer. "Newly surfaced this run" is
    # derived from these results, NOT persisted.
    to_process = items_to_process(conn, new_ids)
    # Fresh per-run scoring counters; halt_on_fatal stops scoring on the first
    # credits/auth error (every further call would fail too).
    run_stats = pipeline.ScoreRunStats(halt_on_fatal=True)
    _set_score_stats(deps, run_stats)
    try:   # expire kept heuristic-extract rejects (topic gate) after heuristic_keep_days
        run_stats.heuristic_purged = store.purge_expired_heuristic(
            conn, getattr(deps, "heuristic_keep_days", 30))
        if run_stats.heuristic_purged:
            print(f"[harvest] expired {run_stats.heuristic_purged} kept heuristic-extract rejects", flush=True)
    except Exception as exc:  # noqa: BLE001 - housekeeping must never stop a harvest
        print(f"[harvest] heuristic purge failed (ignored): {exc!r}", flush=True)
    try:   # geo-cut vacancies are kept 30 days (dashboard section), then expire
        run_stats.geo_purged = store.purge_expired_geo_cut(conn)
    except Exception as exc:  # noqa: BLE001
        print(f"[harvest] geo purge failed (ignored): {exc!r}", flush=True)
    newly_surfaced: List[int] = []
    # Per-harvest limit (cards / dollars), freshest first; the rest waits for the next harvest.
    limit: Optional[HarvestLimit] = None
    if getattr(cfg, "harvest_max_cards", None) and getattr(cfg, "harvest_max_usd", None):
        limit = HarvestLimit(max_cards=cfg.harvest_max_cards, max_usd=cfg.harvest_max_usd)
    _set_harvest_limit(deps, limit)
    try:
        newly_surfaced = await process_items(cfg, conn, store.order_fresh_first(conn, to_process), deps)
    finally:
        _set_harvest_limit(deps, None)                   # add-by-URL is never limited
        _set_score_stats(deps, pipeline.ScoreRunStats())  # non-halting again for add-by-URL
    alert = scoring_alert_text(run_stats)
    if alert:
        print(f"[harvest] scoring alert: {run_stats.failed}/{run_stats.attempted} failed", flush=True)
        title, body = ops_alert_parts(alert)
        await tg_logger.send_alert("\U0001f534", "error", title, body)  # never raises; at most one per run
    else:
        info = parked_info_text(run_stats)
        if info:
            title, body = ops_alert_parts(info)
            await tg_logger.send_alert("\u2139\ufe0f", "info", title, body, silent=True)

    # 3) Notify the operator about ONLY the items freshly surfaced THIS run.
    # ``notify`` awaits EVERY send to completion (asyncio.gather) before
    # returning -- no fire-and-forget, nothing left in flight at teardown.
    print(f"[harvest] {len(newly_surfaced)} newly surfaced; notifying operator")
    sent = await notify(bot, newly_surfaced)
    print(f"[harvest] {len(sent)}/{len(newly_surfaced)} delivered")

    # ALWAYS send ONE concise summary line (scheduled AND manual), so a
    # completed run is always visible -- even one that surfaced/delivered ZERO
    # cards (silence would otherwise be ambiguous: did the harvest even run?).
    # This replaces the old conditional "0 new vacancies" line; the cards
    # themselves are still the per-item notification, this is the run summary.
    # It adds only a notification; advance() remains the sole state writer.
    # BEST-EFFORT: the summary is cosmetic — a failed send (Telegram hiccup) must
    # NOT crash the harvest NOR skip the heartbeat below (otherwise the staleness
    # watchdog would fire a spurious "harvest hasn't run" alert for a run that
    # actually completed). Swallow + log; the harvest body already succeeded.
    try:
        summary = f"🟢 Harvest: ingested {len(new_ids)} · surfaced {len(newly_surfaced)} · delivered {len(sent)}"
        if limit is not None:
            summary += "\n" + limit.summary_line()
        if aged:
            summary += f"\nстарше {max_age_days} дн.: припарковано {len(aged)}"
        await bot.notify_text(summary)
    except Exception as exc:  # noqa: BLE001 - summary is non-critical
        print(f"[harvest] summary send failed (non-fatal): {exc!r}")

    # Observability heartbeat: record that a harvest COMPLETED, at the very end
    # (after ingest->score->notify). The staleness watchdog in serve reads this
    # once a day and alerts if it goes stale. This is an ADDITIVE write to the
    # SEPARATE ops_heartbeat table — NOT work_items — so advance() remains the
    # sole writer of pipeline state. It does not alter the harvest flow above.
    store.set_last_harvest_at(conn, clock.now_utc())
    return sent


async def _amain() -> None:
    """The WHOLE one-shot pipeline under a single event loop: build resources,
    run the SHARED ``harvest`` body, tear down.

    Lifecycle contract (see the bug fixed here): the aiogram Bot opens an
    aiohttp ClientSession/connector on its first request. ``harvest`` AWAITS
    every card send to completion (``notify`` gathers and awaits them all) and
    only THEN do we close the bot's HTTP session -- inside a ``finally`` so it
    always runs, exactly once, after all sends are done. The DB connection is
    closed last. Everything happens inside one ``asyncio.run`` (in ``main``):
    the loop is never torn down while HTTP requests are still in flight.
    """
    load_dotenv()
    cfg = load_config()
    cfg.require("database_url")
    conn = store.connect(cfg.database_url)
    store.init_db(conn)
    deps = build_deps(cfg)

    bot = JobHunterBot(cfg, conn, deps)
    # Observability: surface silent warnings ("coroutine never awaited") and
    # unhandled loop exceptions to the ops channel during manual one-shot runs
    # too. Installed inside the running coroutine so the running loop is valid.
    obs.install_all(asyncio.get_running_loop())
    try:
        await obs.alert_if_profile_incomplete(deps)
        # The one-shot harvest is the SAME callable the scheduler fires.
        await harvest(cfg, conn, bot, deps)
    finally:
        # Teardown runs ONLY after all sends finished. Close the aiogram HTTP
        # session first (no "Unclosed client session"/"Unclosed connector"),
        # then the DB connection. FX/ingest use short-lived httpx.get() calls
        # (no persistent session held open across the run), so there is no
        # additional client session to close there.
        await bot.aclose()
        conn.close()


def main() -> None:
    # ONE asyncio.run wrapping the entire pipeline including notify+teardown.
    # Never create/close nested loops; never call asyncio.run twice.
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
