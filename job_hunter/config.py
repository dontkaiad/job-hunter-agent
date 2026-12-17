"""Configuration loaded from environment variables (.env via python-dotenv).

No secret is hardcoded. ``load_config()`` reads the process environment; call
``load_dotenv()`` first in entrypoints to populate it from a .env file.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List, Optional, Set

from .scoring import TOPIC_SCORE_SAMPLE_SHARE


def _split_csv(value: str) -> List[str]:
    return [p.strip() for p in value.split(",") if p.strip()]


def _split_int_set(value: str) -> Set[int]:
    """Parse a comma-separated list of ints into a set, ignoring blanks and
    non-integer tokens. PURE."""
    out: Set[int] = set()
    for tok in value.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            out.add(int(tok))
        except ValueError:
            continue
    return out


@dataclass
class Config:
    # Anthropic / LLM
    anthropic_api_key: Optional[str] = None
    # Model routing:
    #   - cheap_model: bulk/cheap steps (extraction). Default Haiku.
    #   - judge_model: judgment/scoring step (relevance). Sonnet.
    # ``anthropic_model`` is kept as a back-compat alias = cheap_model so any
    # existing caller (AnthropicClient default) keeps working.
    cheap_model: str = "claude-haiku-4-5"
    judge_model: str = "claude-sonnet-4-6"
    # Model for the application DRAFT (T11). Empty = the cheap model (the default, unchanged). Set DRAFT_MODEL to
    # a model that accepts the plain messages call (e.g. claude-sonnet-4-6) to write drafts with it.
    draft_model: str = ""
    anthropic_model: str = "claude-haiku-4-5"
    # Confidence corridor: Haiku scores in [score_corridor_lo, score_corridor_hi]
    # trigger a full judge re-score. Defaults match scoring.SCORE_CORRIDOR_LO/HI.
    score_corridor_lo: int = 40
    score_corridor_hi: int = 60
    # Surface threshold T: relevance_score >= T is surfaced. Moved 60 -> 50 after the golden
    # report (docs/CASES/0006): the 50-59 band is as relevant as 70-79. Corridor follows T.
    surface_threshold: int = 50
    # Score prompt: v2 = location / relocation / visa / timezone and a missing salary are NOT scored
    # (docs/CASES/0006). Roll back by setting SCORE_PROMPT_VERSION=v1: one variable, no deploy of code.
    score_prompt_version: str = "v2"
    # Geo guard (geo.py): on when the private profile has `eligibility` constraints.
    geo_guard: bool = True
    # Hard salary-floor guard (pipeline.py, scoring.salary_guard_reject). OFF by default: only an explicit
    # SALARY_GUARD_ENABLED=1 (or true/yes/on) turns it on, so a lost .env line cannot switch it on silently.
    # Off skips ONLY the reject: salary_floor_eur and the prompts that quote it are untouched.
    salary_guard: bool = False
    # Old residency hard reject (scoring.remote_restriction_reject). OFF by default: only an explicit
    # RESIDENCY_GUARD_ENABLED=1 turns it on.
    residency_guard: bool = False
    # Токен для своего MCP-сервера (Claude): только GET /api/mcp/*. Пусто или короче 32 → выключено.
    mcp_read_token: str = ""

    # Ingestion mode: "web" (default, public t.me/s/ over HTTP, NO auth) or
    # "telethon" (optional userbot fallback, requires api_id/hash/session).
    ingest_mode: str = "web"

    # Telegram (Telethon userbot) -- OPTIONAL, only for the "telethon" fallback.
    telegram_api_id: Optional[int] = None
    telegram_api_hash: Optional[str] = None
    telegram_session: Optional[str] = None
    telegram_session_name: str = "job_hunter"
    telegram_channels: List[str] = field(default_factory=list)
    telegram_fetch_limit: int = 50

    # aiogram bot
    bot_token: Optional[str] = None
    notify_chat_id: Optional[int] = None
    # Access control allowlist: Telegram user ids permitted to interact with the
    # bot. When unset, falls back to {notify_chat_id}. When that is also unset,
    # the set is empty and the bot FAILS CLOSED (ignores everyone).
    allowed_user_ids: Set[int] = field(default_factory=set)

    # Storage: PostgreSQL connection DSN (DATABASE_URL), e.g.
    #   postgresql://USER:PASSWORD@HOST:5432/jobhunter
    # Required at runtime (store.connect opens a psycopg3 connection from it).
    database_url: str = ""

    # Ops logging (OPTIONAL): a separate "ops" Telegram bot/chat/thread that
    # receives lifecycle pings (startup) and error notifications. These are
    # first-class config fields, but tg_logger reads os.environ directly so the
    # logger stays self-contained/importable with no Config dependency. When the
    # token or chat id is empty the logger no-ops (graceful degradation).
    tg_log_bot_token: Optional[str] = None
    tg_log_chat_id: Optional[int] = None
    tg_log_thread_jobhunter: Optional[int] = None

    # --- Dashboard auth (issue #5): Telegram-Login-Widget + shared SSO ---
    # Token of the LOGIN bot (the log-bot, e.g. l4rk_sys_bot) that SIGNS the
    # widget; verify_login_widget uses it. Read from env, NEVER hardcoded.
    tg_login_bot_token: Optional[str] = None
    # USERNAME of that same login bot (no @) for the widget's data-telegram-login
    # attribute on the /login page.
    tg_login_bot_username: Optional[str] = None
    # The SAME signing secret across ALL heylark apps — this shared value is what
    # makes the cookie a cross-subdomain SSO token. Required for auth to work.
    session_secret: Optional[str] = None
    # Cookie Domain so the session is shared across *.heylark.dev subdomains.
    cookie_domain: str = ".heylark.dev"
    # Telegram user ids that are ALWAYS authorized for every app (no grant row).
    superuser_tg_ids: Set[int] = field(default_factory=set)
    # DSN of the SHARED auth Postgres holding the grants table. SEPARATE from
    # database_url (the pipeline DB). Required for authorization.
    auth_database_url: str = ""
    # Public https origin of the dashboard (e.g. https://jobs.heylark.dev), used
    # to render the Telegram Login Widget's ABSOLUTE data-auth-url. Required for
    # mobile login (oauth.telegram.org needs an absolute callback). Behind a
    # reverse proxy the request host is unreliable, so this is explicit. Empty =>
    # the /login page falls back to the relative "/auth/callback" (today's
    # behavior; works on desktop / local dev).
    dashboard_public_url: str = ""
    # Public https origin of the standalone login service (login.heylark.dev).
    # Used by login_service to build the absolute widget callback URL. Empty =>
    # relative "/auth/callback" fallback.
    login_public_url: str = ""

    # --- Jobicy international-remote source (OPTIONAL) ---
    # Jobicy (jobicy.com/api/v2/remote-jobs) is a no-auth JSON job board used as
    # the first international-remote auto-source (EU relocation goal).
    # ``jobicy_geos`` is a SMALL list of geo slugs swept each harvest (e.g.
    # europe,poland,serbia,czechia,germany). EMPTY => the source is DISABLED
    # (no Jobicy fetch happens), so it is purely opt-in. Each geo watermarks
    # independently (channel_state key "jobicy:<geo>") while all geos share
    # source_channel="jobicy" so the same job dedups across overlapping sweeps.
    jobicy_geos: List[str] = field(default_factory=list)
    # Industry filter (Jobicy taxonomy). "dev" is the densest AI/ML feed per the
    # recon; tag-filtering is intentionally NOT used (its tag taxonomy is broken).
    jobicy_industry: str = "dev"
    # Results per geo per fetch (Jobicy caps at 50).
    jobicy_count: int = 50

    # --- Habr Career RSS source (OPTIONAL) ---
    # HABR_ENABLED=true enables the source; default off. HABR_RSS_URL overrides
    # the default feed URL (pre-filtered for LLM/AI remote vacancies).
    habr_enabled: bool = False
    habr_rss_url: str = (
        "https://career.habr.com/vacancies/rss?q=LLM+AI+engineer&remote=true&type=1"
    )

    # --- We Work Remotely RSS source (OPTIONAL) ---
    # WWR_ENABLED=true enables the source; default off.
    # Two feeds (programming + full-stack) swept per ingest run.
    wwr_enabled: bool = False
    wwr_rss_urls: List[str] = field(
        default_factory=lambda: [
            "https://weworkremotely.com/categories/remote-programming-jobs.rss",
            "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
        ]
    )

    # --- Hacker News "Who is Hiring?" source (OPTIONAL) ---
    # HN_HIRING_ENABLED=true enables the source; default off.
    # Auto-discovers the current monthly thread via Algolia, then fetches
    # top-level comments (one IngestMessage per comment) via Firebase API.
    hn_hiring_enabled: bool = False

    # --- Competencies market sync (dashboard "Компетенции" page) ---
    # Window (days) for the "frequency in vacancies" column: how many days of
    # harvested postings feed the market_stack frequency each competency term
    # is matched against. Overridable via COMPETENCIES_MARKET_DAYS.
    competencies_market_days: int = 30

    # --- T1 AI/ML/LLM topic gate (scoring.topic_prefilter) ---
    # TOPIC_GATE_ENFORCE=true switches the gate from dry-run (log only, see
    # pipeline._do_extract) to actually skipping the LLM extract call on a
    # keyword miss. Default off: run in dry-run for a few days first to check
    # the false-positive rate on real traffic before it can drop anything.
    topic_gate_enforce: bool = False

    # Share of topic-gated vacancies that still get the Haiku score (scoring.topic_score_in_sample;
    # the rest are skipped, "score skipped: topic gate, outside the sample"). TOPIC_SCORE_SAMPLE_SHARE=1
    # scores every one of them again (the rollback), 0 none. Out-of-range / unparsable -> the default.
    topic_score_sample_share: float = TOPIC_SCORE_SAMPLE_SHARE

    # --- Harvest quality: minimum score to persist a vacancy in work_items ---
    # Vacancies with relevance_score < min_persist_score are deleted after
    # scoring and never reach work_items in a permanent state. Set to 0 to
    # disable (keep everything). Default: 25.
    min_persist_score: int = 25

    # --- Scoring resilience: failed LLM scoring defers a vacancy, never drops it ---
    # After this many failed scoring attempts an item is marked score_failed and
    # kept in the DB (excluded from harvest) for manual review.
    score_max_attempts: int = 3

    # --- Link-only stubs: a post whose text, after stripping URLs/emoji/
    # punctuation, is shorter than this carries no vacancy content (just a link
    # to a teletype page / job card). It is NOT sent to the LLM and keeps
    # defer_reason='link_only' without spending a score attempt. Measured on the
    # live DB: stubs are 0-19 chars; real short posts with a title are >=66.
    link_only_min_chars: int = 40

    # --- Shadow sample of below-the-cut deletions (eval_shadow) ---
    # A deterministic (hash of the id) share of vacancies deleted for score <
    # min_persist_score is copied to eval_shadow for later labelling. 0 disables it.
    shadow_rate_percent: int = 10
    shadow_max_rows: int = 200
    shadow_ttl_days: int = 90

    # --- Heuristic-extract vacancies cut by the score are KEPT this many days (rejected),
    # not deleted: the score came from fields the model never saw. 0 would purge at once.
    heuristic_keep_days: int = 30

    # --- Fetch the real text behind link-only stubs (vacancy_fetch.py) ---
    # Hosts NEVER fetched automatically (subdomains included): their ToS forbid
    # storing the content (fetched_text stores it) -> manual add-by-URL only; or
    # (linkedin) unreachable from RU and only burns attempts. Such stubs stay
    # link_only with fetch_status='denylisted' and no request is made.
    fetch_enabled: bool = True
    fetch_denylist: List[str] = field(
        default_factory=lambda: ["career.habr.com", "habr.com", "getmatch.ru", "linkedin.com"]
    )
    fetch_max_attempts: int = 3

    # --- Market Worth: pipeline-derived salary benchmark (zero API) ---
    # Aggregates salary data from work_items with score 25–100. No LLM call.
    # Minimum number of vacancies with salary data per market to show a range.
    # Below this threshold, the result is honest-degraded ("ещё копится").
    market_min_sample: int = 5

    # FX
    fx_provider: str = "frankfurter"
    fx_cache_ttl: int = 86400

    # Ingestion date window: for a NEW channel with no watermark, ingest posts
    # from the last ``new_channel_lookback_days`` days. After that, only posts
    # newer than the persisted per-channel watermark are ingested.
    new_channel_lookback_days: int = 14
    # Harvest safety limits (spend.py): after any idle spell the pipeline must not eat the balance at once.
    # A card older than ``harvest_max_age_days`` (created_at) is parked (parked_stale='auto-age') and never reaches
    # the model; one harvest sends at most ``harvest_max_cards`` cards to the model and spends at most
    # ``harvest_max_usd`` (by the tokens the API reports). The rest waits for the next harvest.
    harvest_max_age_days: int = 7
    harvest_max_cards: int = 60
    harvest_max_usd: float = 1.50

    def require(self, *names: str) -> None:
        """Raise if any named config attribute is missing/empty."""
        missing = [n for n in names if not getattr(self, n)]
        if missing:
            raise RuntimeError(
                "Missing required config (set in .env): " + ", ".join(missing)
            )


def _int_or_none(value: str) -> Optional[int]:
    value = value.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _positive_int_or(value: str, default: int) -> int:
    """A positive integer from an env string; anything else (empty, text, zero, negative) -> default.
    A safety limit cannot be switched off by a typo or a 0."""
    n = _int_or_none(value or "")
    return n if n is not None and n > 0 else default


def _positive_float_or(value: str, default: float) -> float:
    """A positive finite number from an env string; anything else -> default."""
    try:
        x = float((value or "").strip())
    except ValueError:
        return default
    return x if 0.0 < x < float("inf") else default


def _share_or_default(value: str, default: float) -> float:
    """A share in [0, 1] from an env string; anything else (empty, text, out of range) -> default."""
    try:
        share = float((value or "").strip())
    except ValueError:
        return default
    return share if 0.0 <= share <= 1.0 else default


def load_config(env: Optional[dict] = None) -> Config:
    """Build a Config from the given mapping (defaults to os.environ)."""
    e = os.environ if env is None else env

    def get(key: str, default: str = "") -> str:
        return (e.get(key) or default).strip()

    notify_chat_id = _int_or_none(get("NOTIFY_CHAT_ID"))

    # Access allowlist: explicit ALLOWED_USER_IDS wins; otherwise fall back to
    # {notify_chat_id} if set; otherwise an empty set => fail closed.
    allowed_user_ids = _split_int_set(get("ALLOWED_USER_IDS"))
    if not allowed_user_ids and notify_chat_id is not None:
        allowed_user_ids = {notify_chat_id}

    cheap_model = get("ANTHROPIC_CHEAP_MODEL") or get("ANTHROPIC_MODEL") or "claude-haiku-4-5"
    judge_model = get("ANTHROPIC_JUDGE_MODEL") or "claude-sonnet-4-6"
    score_corridor_lo = int(get("SCORE_CORRIDOR_LO") or 40)
    score_corridor_hi = int(get("SCORE_CORRIDOR_HI") or 60)
    surface_threshold = int(get("SURFACE_THRESHOLD") or 50)
    score_prompt_version = (get("SCORE_PROMPT_VERSION") or "v2").lower()
    from .llm import SCORE_PROMPT_VERSIONS  # local: llm imports config-free modules only
    if score_prompt_version not in SCORE_PROMPT_VERSIONS:
        raise ValueError(f"SCORE_PROMPT_VERSION must be one of {SCORE_PROMPT_VERSIONS}, got {score_prompt_version!r}")

    return Config(
        anthropic_api_key=get("ANTHROPIC_API_KEY") or None,
        cheap_model=cheap_model,
        judge_model=judge_model,
        draft_model=(get("DRAFT_MODEL") or "").strip(),
        anthropic_model=cheap_model,
        score_corridor_lo=score_corridor_lo,
        score_corridor_hi=score_corridor_hi,
        surface_threshold=surface_threshold,
        score_prompt_version=score_prompt_version,
        geo_guard=(get("GEO_GUARD") or "1").lower() not in ("0", "false", "no", "off"),
        salary_guard=(get("SALARY_GUARD_ENABLED") or "0").lower() in ("1", "true", "yes", "on"),
        residency_guard=(get("RESIDENCY_GUARD_ENABLED") or "0").lower() in ("1", "true", "yes", "on"),
        mcp_read_token=(get("MCP_READ_TOKEN") or "").strip(),
        ingest_mode=(get("INGEST_MODE") or "web").lower(),
        telegram_api_id=_int_or_none(get("TELEGRAM_API_ID")),
        telegram_api_hash=get("TELEGRAM_API_HASH") or None,
        telegram_session=get("TELEGRAM_SESSION") or None,
        telegram_session_name=get("TELEGRAM_SESSION_NAME") or "job_hunter",
        telegram_channels=_split_csv(get("TELEGRAM_CHANNELS")),
        telegram_fetch_limit=_int_or_none(get("TELEGRAM_FETCH_LIMIT")) or 50,
        bot_token=get("BOT_TOKEN") or None,
        notify_chat_id=notify_chat_id,
        allowed_user_ids=allowed_user_ids,
        database_url=get("DATABASE_URL"),
        tg_log_bot_token=get("TG_LOG_BOT_TOKEN") or None,
        tg_log_chat_id=_int_or_none(get("TG_LOG_CHAT_ID")),
        tg_log_thread_jobhunter=_int_or_none(get("TG_LOG_THREAD_JOBHUNTER")),
        tg_login_bot_token=get("TG_LOGIN_BOT_TOKEN") or None,
        tg_login_bot_username=get("TG_LOGIN_BOT_USERNAME") or None,
        session_secret=get("SESSION_SECRET") or None,
        cookie_domain=get("COOKIE_DOMAIN") or ".heylark.dev",
        superuser_tg_ids=_split_int_set(get("SUPERUSER_TG_IDS")),
        auth_database_url=get("AUTH_DATABASE_URL"),
        dashboard_public_url=get("DASHBOARD_PUBLIC_URL"),
        login_public_url=get("LOGIN_PUBLIC_URL"),
        min_persist_score=_int_or_none(get("MIN_PERSIST_SCORE")) or 25,
        score_max_attempts=_int_or_none(get("SCORE_MAX_ATTEMPTS")) or 3,
        link_only_min_chars=_int_or_none(get("LINK_ONLY_MIN_CHARS")) or 40,
        shadow_rate_percent=(
            int(get("SHADOW_RATE_PERCENT")) if get("SHADOW_RATE_PERCENT").strip().isdigit() else 10
        ),
        shadow_max_rows=_int_or_none(get("SHADOW_MAX_ROWS")) or 200,
        shadow_ttl_days=_int_or_none(get("SHADOW_TTL_DAYS")) or 90,
        heuristic_keep_days=_int_or_none(get("HEURISTIC_KEEP_DAYS")) or 30,
        fetch_enabled=(get("FETCH_ENABLED") or "true").lower() in ("1", "true", "yes"),
        fetch_denylist=(
            _split_csv(get("FETCH_DENYLIST"))
            if get("FETCH_DENYLIST")
            else ["career.habr.com", "habr.com", "getmatch.ru", "linkedin.com"]
        ),
        fetch_max_attempts=_int_or_none(get("FETCH_MAX_ATTEMPTS")) or 3,
        market_min_sample=_int_or_none(get("MARKET_MIN_SAMPLE")) or 5,
        fx_provider=get("FX_PROVIDER") or "frankfurter",
        fx_cache_ttl=_int_or_none(get("FX_CACHE_TTL")) or 86400,
        new_channel_lookback_days=_int_or_none(get("NEW_CHANNEL_LOOKBACK_DAYS")) or 14,
        harvest_max_age_days=_positive_int_or(get("HARVEST_MAX_AGE_DAYS"), 7),
        harvest_max_cards=_positive_int_or(get("HARVEST_MAX_CARDS"), 60),
        harvest_max_usd=_positive_float_or(get("HARVEST_MAX_USD"), 1.50),
        jobicy_geos=_split_csv(get("JOBICY_GEOS")),
        jobicy_industry=get("JOBICY_INDUSTRY") or "dev",
        jobicy_count=_int_or_none(get("JOBICY_COUNT")) or 50,
        habr_enabled=(get("HABR_ENABLED") or "false").lower() in ("1", "true", "yes"),
        habr_rss_url=(
            get("HABR_RSS_URL")
            or "https://career.habr.com/vacancies/rss?q=LLM+AI+engineer&remote=true&type=1"
        ),
        wwr_enabled=(get("WWR_ENABLED") or "false").lower() in ("1", "true", "yes"),
        wwr_rss_urls=(
            [u.strip() for u in get("WWR_RSS_URLS").split(",") if u.strip()]
            or [
                "https://weworkremotely.com/categories/remote-programming-jobs.rss",
                "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
            ]
        ),
        hn_hiring_enabled=(get("HN_HIRING_ENABLED") or "false").lower() in ("1", "true", "yes"),
        topic_gate_enforce=(get("TOPIC_GATE_ENFORCE") or "false").lower() in ("1", "true", "yes"),
        topic_score_sample_share=_share_or_default(get("TOPIC_SCORE_SAMPLE_SHARE") or "", TOPIC_SCORE_SAMPLE_SHARE),
        competencies_market_days=_int_or_none(get("COMPETENCIES_MARKET_DAYS")) or 30,
    )
