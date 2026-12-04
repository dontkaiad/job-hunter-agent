"""READ-ONLY FastAPI dashboard for the job-hunter pipeline (issue #3).

This module exposes the pipeline state over HTTP for a dashboard. It is
STRICTLY READ-ONLY: it never advances state, never writes, never calls the LLM
or mutates FX. It reads from the SAME PostgreSQL the bot uses (config
``cfg.database_url``) via the SAME synchronous psycopg v3 driver — no async DB.

Structure (so issue #5 auth can wrap this WITHOUT a refactor):
  - ``create_app()`` — app factory returning the FastAPI app.
  - ``router`` — an ``APIRouter`` holding the endpoints.
  - ``get_conn`` — a FastAPI dependency yielding a psycopg connection. Tests
    override it via ``app.dependency_overrides``; auth (#5) composes with it.
  - ``get_fx`` — a FastAPI dependency yielding the cached FX rates object.

Field-mapping notes:
  - ``score`` is the authoritative ``work_items.relevance_score`` column (NOT
    the score embedded in extracted_json).
  - ``role`` maps to ``ExtractResult.title``.
  - ``salary.display`` is the bot-card ₽ string. We reuse the bot's salary
    helpers (``bot._salary_rub``-equivalent logic + ``fx.format_rub``) so the
    dashboard matches the Telegram card exactly. Currency logic is NOT
    reimplemented here.
  - ``published_at`` == ``work_items.posted_at``: when the original post was
    published (stored at ingest). It is ``None`` when unknown (rows ingested
    before 2026-11-09 have no value) and is NEVER replaced by ``created_at``:
    that is INGESTION time, and showing it as a publication date was the bug.

processed (разобрано / неразобрано) — JUDGMENT CALL (tweakable):
  processed=false (неразобрано) => state IN {discovered, extracted, scored,
    surfaced}: still in the review inbox / automated pipeline.
  processed=true  (разобрано)   => everything else {skipped, backlog, approved,
    researched, drafted, sent, closed, rejected} plus the post-send funnel
    {screening, interview, offer, declined}: a human acted or it is resolved.
    Implemented as a SQL ``state NOT IN (unprocessed)`` partition in
    ``store.list_pipeline`` (so new funnel states are processed automatically).
"""

from __future__ import annotations

import hmac
import json
import os
from dataclasses import dataclass
from typing import Iterator, List, Optional, Set
from urllib.parse import quote

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import add_by_url as add_by_url_mod
from . import fx as fx_mod
from . import pipeline as pipeline_mod
from . import golden as golden_mod
from . import skip_reasons as skip_reasons_mod
from . import store
from . import tg_auth
from . import vacancy_fetch
from . import verdict as verdict_mod
from .clock import now_utc
from .config import Config, load_config
from . import requirements
from .pipeline import HIGHLIGHT_KEY, REASONING_KEY, REQUIREMENT_ITEMS_KEY, REQUIREMENTS_KEY, Deps
from .profile import Profile, load_profile
from .schema_extract import ExtractResult, from_dict
from .states import (
    APPROVED,
    DECISION_APPROVE,
    DECISION_BACKLOG,
    DECISION_CLOSE,
    DECISION_DECLINE,
    DECISION_INTERVIEW,
    DECISION_OFFER,
    DECISION_SCREENING,
    DECISION_SEND,
    DECISION_SKIP,
    DRAFTED,
    RESEARCHED,
    transition_for_decision,
)

# Generous cap on the flat pipeline list (the dashboard is not paginated yet).
_PIPELINE_LIMIT = 1000


# --- Pydantic v2 response models --------------------------------------------


class Salary(BaseModel):
    min: Optional[float] = None
    max: Optional[float] = None
    currency: Optional[str] = None
    # The bot-card ₽-equivalent string (e.g. "~290k ₽"); null when FX is
    # unavailable or the amount/currency cannot be converted.
    display: Optional[str] = None


class Source(BaseModel):
    channel: Optional[str] = None
    link: Optional[str] = None


class PipelineItem(BaseModel):
    id: int
    score: Optional[float] = None
    company: Optional[str] = None
    role: Optional[str] = None  # = ExtractResult.title
    stack: List[str] = []
    remote: Optional[bool] = None
    work_format: Optional[str] = None  # office | hybrid | remote; None on old extractions
    salary: Salary
    status: str  # = work_items.state
    published_at: Optional[str] = None  # = posted_at (post date; None when unknown), never created_at
    source: Source
    decline_reason: Optional[str] = None  # reason from state_transitions for declined items
    geo_verdict: Optional[str] = None  # eligible | ineligible | unknown | None (guard did not run)
    geo_reason: Optional[str] = None
    # Apply verdict (verdict.py), computed at read time and only while the decision is open
    # (surfaced / backlog): yes | maybe | no, its main reason, and the marks shown in the row.
    verdict: Optional[str] = None
    verdict_reason: Optional[str] = None
    badges: List[str] = []


class Transition(BaseModel):
    from_state: Optional[str] = None
    to_state: Optional[str] = None
    kind: Optional[str] = None
    actor: Optional[str] = None
    reason: Optional[str] = None
    created_at: Optional[str] = None


class ItemDetail(BaseModel):
    id: int
    status: str  # = state
    score: Optional[float] = None
    # Full ExtractResult fields.
    title: Optional[str] = None
    company: Optional[str] = None
    stack: List[str] = []
    seniority: Optional[str] = None
    salary: Salary
    remote: Optional[bool] = None
    work_format: Optional[str] = None  # office | hybrid | remote; None on old extractions
    relocation: Optional[bool] = None
    location: Optional[str] = None
    contact_type: Optional[str] = None
    contact: Optional[str] = None
    reasons: List[str] = []
    benefits: List[str] = []
    # Reserved extracted_json keys (tolerated missing on old rows).
    reasoning: Optional[str] = None  # «Обоснование»
    requirements_covered: List[dict] = []   # [{quote, profile_line}] behind «Указано в профиле: N из M»
    draft: Optional[str] = None
    draft_warning: List[str] = []           # what to check before sending (kept out of the copied text)
    research: Optional[object] = None  # dict | str | None
    raw_text: Optional[str] = None
    source: Source
    published_at: Optional[str] = None  # = posted_at (post date; None when unknown), never created_at
    updated_at: Optional[str] = None
    history: List[Transition] = []
    geo_verdict: Optional[str] = None
    geo_reason: Optional[str] = None
    verdict: Optional[str] = None           # as in PipelineItem
    verdict_reason: Optional[str] = None
    badges: List[str] = []


class AddRequest(BaseModel):
    url: str


class AddResult(BaseModel):
    """Result of POST /api/items/add. ``duplicate`` true => the fields point at
    an already-existing card (no second item was created); the UI links to it."""

    item_id: int
    state: str
    score: Optional[float] = None
    duplicate: bool = False


class PipelineStatus(BaseModel):
    """GET/POST /api/pipeline-status. ``changed_at`` is None only pre-toggle
    (the switch has never been touched, i.e. still at its paused=false default)."""

    paused: bool
    changed_at: Optional[str] = None


class SetPipelineStatusBody(BaseModel):
    paused: bool


# --- Salary display (reuse the bot's FX + format helper) --------------------


def _salary_display(ex: ExtractResult, fx: Optional[fx_mod.FxRates]) -> Optional[str]:
    """Return the bot-card ₽ string for ``ex``, or None.

    Mirrors ``bot.JobBot._salary_rub`` (convert the top = max-or-min amount) and
    renders it with ``fx.format_rub`` — the SAME helper the surfaced card uses,
    so the dashboard ₽ matches the bot. Returns None when FX is unavailable or
    the amount/currency is missing/unconvertible.
    """
    if fx is None:
        return None
    top = ex.salary_max if ex.salary_max is not None else ex.salary_min
    if top is None or ex.currency is None:
        return None
    try:
        rub = fx.convert(top, ex.currency)
    except Exception:
        return None
    if rub is None:
        return None
    return fx_mod.format_rub(rub)


def _parse_extracted(raw_json: Optional[str]) -> tuple:
    """Parse extracted_json into (ExtractResult, raw_dict). Tolerant of noise.

    Returns ``(ExtractResult, {})`` on missing/garbage JSON so old or empty rows
    never break the endpoint. The raw dict is used to read the reserved keys
    («Обоснование» / "draft" / "research") that are merged alongside the schema.
    """
    if not raw_json:
        return from_dict({}), {}
    try:
        data = json.loads(raw_json)
    except (ValueError, TypeError):
        return from_dict({}), {}
    if not isinstance(data, dict):
        return from_dict({}), {}
    return from_dict(data), data


# --- Dependencies (overridable; composable with auth in #5) -----------------


def get_config() -> Config:
    """Resolve the runtime Config (DATABASE_URL etc.). Overridable in tests."""
    return load_config()


def get_profile() -> Profile:
    """The candidate profile the apply verdict compares vacancies with. Overridable in tests."""
    return load_profile()


def _verdict_of(item, ex: ExtractResult, data: dict, profile, history, now,
                threshold) -> Optional[verdict_mod.Verdict]:
    """The apply verdict of one row, or None when the decision is no longer open."""
    if item.state not in verdict_mod.PENDING_STATES:
        return None
    return verdict_mod.evaluate(item.id, ex, item.extract_mode, item.relevance_score, profile,
                                history, now, threshold, stored=data, geo_verdict=item.geo_verdict)


def get_conn(config: Config = Depends(get_config)) -> Iterator[psycopg.Connection]:
    """Yield a psycopg connection from ``cfg.database_url`` (one per request).

    Used by BOTH the read routes (#3) and the action/write routes (#4). The
    GET endpoints never write; the action endpoints mutate state ONLY via
    ``pipeline.advance_by_id`` / ``pipeline.run_to_gate``, which commit
    internally (the store update runs with commit enabled). The teardown
    rollback is therefore a no-op after a committed write and simply drops any
    uncommitted read transaction otherwise. A new connection per request keeps
    the API concurrency-safe with the bot at the PG level. Tests override this
    dependency to inject the ephemeral test connection.
    """
    conn = store.connect(config.database_url)
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()


def get_fx(config: Config = Depends(get_config)) -> fx_mod.FxRates:
    """Yield the cached FX rates object. Overridden with a fake (no network) in
    tests. Reused — never mutated — by the endpoints."""
    return fx_mod.FxRates(provider=config.fx_provider, cache_ttl=config.fx_cache_ttl)


# --- Auth (issue #5): Telegram-Login-Widget + SSO cookie + grants ------------
#
# The reusable PRIMITIVES live in job_hunter.tg_auth (framework-agnostic). This
# section is the jobhunter-specific FastAPI GLUE: it threads the config secrets
# into those primitives via overridable dependencies and gates every /api route.

# The app key this dashboard authorizes against (grants.app). Per-app opt-in:
# only routers that Depends(require_auth(app=...)) are gated; another app reusing
# tg_auth would pass its own app name and stays independent.
APP_NAME = "jobhunter"

# Session cookie name. Defined once in tg_auth; re-exported here for local use.
SESSION_COOKIE = tg_auth.SESSION_COOKIE

@dataclass
class AuthSettings:
    """Resolved auth knobs, injected as ONE dependency so tests can override the
    secret / superuser set / login-bot token together. NEVER hardcoded — all
    values come from Config (env)."""

    session_secret: str
    superuser_ids: Set[int]
    login_bot_token: str
    login_bot_username: str
    cookie_domain: str
    auth_database_url: str
    # Public https origin of the dashboard, used to render the Telegram widget's
    # ABSOLUTE data-auth-url (required for mobile login). Empty => relative
    # "/auth/callback" fallback (today's behavior). Defaulted so test helpers
    # that build AuthSettings without it keep working.
    dashboard_public_url: str = ""


def get_auth_settings(config: Config = Depends(get_config)) -> AuthSettings:
    """Build AuthSettings from Config. Overridden in tests to inject a test
    secret, a test superuser set and a fake login-bot token."""
    return AuthSettings(
        session_secret=config.session_secret or "",
        superuser_ids=set(config.superuser_tg_ids),
        login_bot_token=config.tg_login_bot_token or "",
        login_bot_username=config.tg_login_bot_username or "",
        cookie_domain=config.cookie_domain,
        auth_database_url=config.auth_database_url,
        dashboard_public_url=config.dashboard_public_url,
    )


def get_auth_conn(
    settings: AuthSettings = Depends(get_auth_settings),
) -> Iterator[psycopg.Connection]:
    """Yield a connection to the SEPARATE auth Postgres (AUTH_DATABASE_URL),
    closed after the request. Overridden in tests to inject the ephemeral
    auth-DB connection with seeded grants. This is a DIFFERENT database from the
    pipeline DB (get_conn) — it never touches pipeline state."""
    conn = tg_auth.connect_auth(settings.auth_database_url)
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()


def require_auth(app: str):
    """Dependency FACTORY: returns a FastAPI dependency that authenticates the
    session cookie and authorizes the tg_id against ``app``'s grants.

    Behaviour:
      1. No/invalid session cookie -> 401 for /api/* (JSON). For a non-/api HTML
         route it 307-redirects to /login instead (so an HTML page could reuse
         this same gate). All currently-gated routes are /api, so they 401.
      2. Valid tg_id but not authorized (no approved grant, or pending/denied)
         -> 403.
      3. Authorized -> returns the tg_id (endpoints may consume it).
    """

    def dependency(
        request: Request,
        settings: AuthSettings = Depends(get_auth_settings),
        auth_conn: psycopg.Connection = Depends(get_auth_conn),
    ) -> int:
        token = request.cookies.get(SESSION_COOKIE)
        tg_id = (
            tg_auth.read_session(token, secret=settings.session_secret)
            if token
            else None
        )
        if tg_id is None:
            # API paths return JSON 401; HTML pages would redirect to /login.
            if request.url.path.startswith("/api"):
                raise HTTPException(status_code=401, detail="authentication required")
            raise HTTPException(
                status_code=307,
                detail="redirect to login",
                headers={"Location": "/login"},
            )
        if not tg_auth.authorize(
            auth_conn, tg_id, app, superuser_ids=settings.superuser_ids
        ):
            raise HTTPException(status_code=403, detail="not authorized for this app")
        return tg_id

    return dependency


# --- Router / endpoints -----------------------------------------------------

# ONE shared auth dependency object for both routers and for the actor lookup, so
# FastAPI runs the cookie/grant check once per request (it caches by callable).
_api_auth = require_auth(app=APP_NAME)

router = APIRouter(
    prefix="/api",
    tags=["pipeline"],
    dependencies=[Depends(_api_auth)],
)


@router.get("/pipeline", response_model=List[PipelineItem])
def get_pipeline(
    status: Optional[str] = Query(default=None, description="Exact state match"),
    min_score: Optional[float] = Query(
        default=None, description="relevance_score >= min_score (NULL scores excluded)"
    ),
    max_score: Optional[float] = Query(
        default=None,
        description="relevance_score < max_score (half-open upper bound; NULL scores excluded)",
    ),
    remote: Optional[bool] = Query(default=None, description="Filter on extracted remote flag"),
    processed: Optional[bool] = Query(
        default=None,
        description="true=разобрано (human acted/resolved); false=неразобрано (inbox/pipeline)",
    ),
    q: Optional[str] = Query(
        default=None, description="Case-insensitive substring over company + role + stack"
    ),
    geo: Optional[str] = Query(
        default=None, description="cut = cut by the geo guard (kept 30 days); unknown = flagged \"гео?\""
    ),
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    profile: Profile = Depends(get_profile),
    config: Config = Depends(get_config),
) -> List[PipelineItem]:
    """Flat pipeline list for the dashboard table/lanes. READ-ONLY.

    Column-backed filters (status / min_score / max_score / processed) are
    applied in SQL by ``store.list_pipeline``; min_score/max_score compose into
    the half-open band [min_score, max_score). blob-backed filters (remote / q)
    are applied here in Python after parsing extracted_json (it is TEXT, not
    jsonb).
    """
    items = store.list_pipeline(
        conn,
        status=status,
        min_score=min_score,
        max_score=max_score,
        processed=processed,
        geo=geo if geo in ("cut", "unknown") else None,
        limit=_PIPELINE_LIMIT,
    )

    # Strip first: a whitespace-only q (e.g. "%20") is treated as no filter,
    # not as a literal-space substring that would match every multi-word field.
    q_lower = q.strip().lower() if q and q.strip() else None
    # Bulk-fetch the most recent decline reason for any declined items in one query.
    declined_ids = [it.id for it in items if it.state == "declined"]
    decline_reasons: dict = {}
    if declined_ids:
        placeholders = ", ".join(["%s"] * len(declined_ids))
        rows = conn.execute(
            f"""
            SELECT DISTINCT ON (item_id) item_id, reason
            FROM state_transitions
            WHERE item_id IN ({placeholders}) AND to_state = 'declined'
            ORDER BY item_id, id DESC
            """,
            declined_ids,
        ).fetchall()
        decline_reasons = {r["item_id"]: r["reason"] for r in rows}

    out: List[PipelineItem] = []
    now = now_utc()
    history = (store.list_past_decisions(conn, now)
               if any(it.state in verdict_mod.PENDING_STATES for it in items) else [])
    for item in items:
        ex, data = _parse_extracted(item.extracted_json)

        # remote filter (parsed from the blob; tri-state None passes through).
        if remote is not None and ex.remote is not remote:
            continue

        # q substring over company + role(title) + stack entries (case-insensitive).
        if q_lower is not None:
            haystack = " ".join(
                [ex.company or "", ex.title or ""] + [s for s in ex.stack if s]
            ).lower()
            if q_lower not in haystack:
                continue

        v = _verdict_of(item, ex, data, profile, history, now, config.surface_threshold)
        out.append(
            PipelineItem(
                verdict=v.verdict if v else None,
                verdict_reason=v.reason if v else None,
                badges=v.badges if v else [],
                id=item.id,
                score=item.relevance_score,  # authoritative column
                company=ex.company,
                role=ex.title or None,
                stack=ex.stack,
                remote=ex.remote,
                work_format=ex.work_format,
                salary=Salary(
                    min=ex.salary_min,
                    max=ex.salary_max,
                    currency=ex.currency,
                    display=_salary_display(ex, fx),
                ),
                status=item.state,
                published_at=item.posted_at,  # post date, None when unknown (see module docstring)
                source=Source(channel=item.source_channel, link=item.source_link),
                decline_reason=decline_reasons.get(item.id),
                geo_verdict=item.geo_verdict,
                geo_reason=item.geo_reason,
            )
        )
    # Cards awaiting a decision: yes, maybe, no, by score inside a group. Nothing is hidden.
    return verdict_mod.sort_surfaced(out, state=lambda p: p.status, verdict_of=lambda p: p.verdict,
                                     score=lambda p: p.score)


def _build_item_detail(
    conn: psycopg.Connection,
    item: store.WorkItem,
    fx: Optional[fx_mod.FxRates],
    profile: Optional[Profile] = None,
    config: Optional[Config] = None,
) -> ItemDetail:
    """Serialize a WorkItem into the full ItemDetail (the #3 detail shape).

    Shared by the READ-ONLY ``GET /items/{id}`` and the WRITE/action endpoints so
    every "return the updated item" response uses the IDENTICAL serializer (with
    the new status + draft text + «Обоснование» + history). Callers that mutate
    state MUST re-read the item (``store.get_item``) AFTER the transition and pass
    the fresh row here.
    """
    ex, data = _parse_extracted(item.extracted_json)

    reasoning = data.get(REASONING_KEY)
    block = data.get(REQUIREMENTS_KEY)
    block = block if isinstance(block, str) else None
    v = None
    if item.state in verdict_mod.PENDING_STATES:
        now = now_utc()
        v = _verdict_of(item, ex, data, profile or get_profile(), store.list_past_decisions(conn, now), now,
                        (config or get_config()).surface_threshold)
        # «Обоснование»: the code's verdict line first, the stored model text, then the flags.
        reasoning = verdict_mod.compose_reasoning(
            v, reasoning if isinstance(reasoning, str) else None, data.get(HIGHLIGHT_KEY), block,
            score=item.relevance_score, threshold=(config or get_config()).surface_threshold)
    elif block:
        reasoning = requirements.with_opinion(block, reasoning if isinstance(reasoning, str) else None)
    draft = data.get("draft")
    draft_warning = data.get("draft_warning")
    research = data.get("research")

    history = [
        Transition(
            from_state=t.get("from_state"),
            to_state=t.get("to_state"),
            kind=t.get("kind"),
            actor=t.get("actor"),
            reason=t.get("reason"),
            created_at=t.get("created_at"),
        )
        for t in store.list_transitions(conn, item.id)
    ]

    return ItemDetail(
        verdict=v.verdict if v else None,
        verdict_reason=v.reason if v else None,
        badges=v.badges if v else [],
        id=item.id,
        status=item.state,
        score=item.relevance_score,
        title=ex.title or None,
        company=ex.company,
        stack=ex.stack,
        seniority=ex.seniority,
        salary=Salary(
            min=ex.salary_min,
            max=ex.salary_max,
            currency=ex.currency,
            display=_salary_display(ex, fx),
        ),
        remote=ex.remote,
        work_format=ex.work_format,
        relocation=ex.relocation,
        location=ex.location,
        contact_type=ex.contact_type,
        contact=ex.contact,
        reasons=ex.reasons,
        benefits=ex.benefits,
        reasoning=reasoning if isinstance(reasoning, str) else None,
        requirements_covered=requirements.covered_pairs(data.get(REQUIREMENT_ITEMS_KEY)),
        draft=draft if isinstance(draft, str) else None,
        draft_warning=draft_warning if isinstance(draft_warning, list) else [],
        research=research,
        raw_text=item.raw_text,
        source=Source(channel=item.source_channel, link=item.source_link),
        published_at=item.posted_at,  # post date, None when unknown (see module docstring)
        updated_at=item.updated_at,
        history=history,
        geo_verdict=item.geo_verdict,
        geo_reason=item.geo_reason,
    )


@router.get("/items/{item_id}", response_model=ItemDetail)
def get_item_detail(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    profile: Profile = Depends(get_profile),
    config: Config = Depends(get_config),
) -> ItemDetail:
    """Full detail for one item incl. reasoning, draft, research and the state
    transition history. READ-ONLY. 404 when the id does not exist."""
    item = store.get_item(conn, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail=f"work item {item_id} not found")
    return _build_item_detail(conn, item, fx, profile, config)


# --- WRITE / action endpoints (issue #4) ------------------------------------
#
# SOLE-WRITER DISCIPLINE: these endpoints NEVER write state directly. Every
# mutation goes through the EXACT pipeline functions the Telegram bot uses —
# ``pipeline.advance_by_id`` (HITL decisions) and ``pipeline.run_to_gate`` (the
# agent T10/T11 chain) — so ``advance()`` remains the SOLE writer of
# work_items.state. No ``store.update_state`` / no direct state SQL lives here.
#
# Action -> bot button -> decision -> transition map (mirrors bot.ACTION_TO_
# DECISION + states.TRANSITIONS):
#   approve  -> «✅» -> DECISION_APPROVE -> T7 surfaced->approved / T8 backlog->approved
#   skip     -> «⏭️» -> DECISION_SKIP    -> T5 surfaced->skipped  / T9 backlog->skipped
#   backlog  -> «📥» -> DECISION_BACKLOG -> T6 surfaced->backlog
#   sent     -> «✅ Отправила» -> DECISION_SEND -> T12 drafted->sent, OR
#               T27 approved->sent / T28 researched->sent when no отклик was
#               generated (not every vacancy needs a cover letter).
#   draft    -> (no single button) run_to_gate -> T10 approved->researched,
#               T11 researched->drafted (the SAME chain the bot fires after a
#               successful approve).
#
# APPROVE / DRAFT SPLIT: the bot FUSES approve + auto-draft in handle_callback
# (it runs run_to_gate right after a successful approve and then notifies the
# draft). For the dashboard we SPLIT these into two routes that call the
# IDENTICAL underlying functions: POST /approve performs ONLY the approve
# transition (item ends in 'approved'); POST /draft is the separate step that
# runs the SAME run_to_gate to drive approved->researched->drafted. This suits a
# dashboard where the operator approves first, then explicitly generates the
# отклик (and avoids an implicit LLM call on every approve).


def get_deps(config: Config = Depends(get_config)) -> Deps:
    """Build the SAME Deps bundle the bot uses (LLM client + FX + profile).

    Reuses ``bot.build_deps(cfg)`` so the API's research/draft steps run through
    the identical collaborators as the Telegram path. Overridden in tests to
    inject a FAKE llm_client/fx so NO network/auth call happens.
    """
    from .bot import build_deps

    return build_deps(config)


# Writer router: gated by the SAME require_auth as the read router (issue #5
# folds the #4 no-op require_writer into require_auth). Every /api route — the
# GETs and all 5 POST actions — is now behind auth+authz.
writer_router = APIRouter(
    prefix="/api",
    tags=["actions"],
    dependencies=[Depends(_api_auth)],
)


class Actor(BaseModel):
    """Who is behind a write request: provenance recorded on the transition."""

    channel: str          # dashboard | api
    actor_id: str         # Telegram id of the signed-in user


def get_actor(request: Request, tg_id: int = Depends(_api_auth)) -> Actor:
    """The signed-in user plus the channel the request came through.

    A browser SPA request carries an ``Origin`` (or ``Referer``) header; a bare
    HTTP client (curl, a script reusing the session cookie) normally does not, so
    that is recorded as ``api``. A heuristic, not a security boundary: a script can
    forge the header, a careless one will not.
    """
    browser = bool(request.headers.get("origin") or request.headers.get("referer"))
    return Actor(channel="dashboard" if browser else "api", actor_id=str(tg_id))


# Maps the action route -> the HITL decision the bot's button sends.
_DECISION_LABELS = {
    DECISION_APPROVE: "approve",
    DECISION_SKIP: "skip",
    DECISION_BACKLOG: "backlog",
    DECISION_SEND: "sent",
    DECISION_SCREENING: "screening",
    DECISION_INTERVIEW: "interview",
    DECISION_OFFER: "offer",
    DECISION_DECLINE: "decline",
    DECISION_CLOSE: "close",
}


class DeclineBody(BaseModel):
    reason: Optional[str] = None


class RejectBody(BaseModel):
    """Reject a card at the entry gate (surfaced / backlog). Everything optional."""

    reason: Optional[str] = None        # free text, stored on the transition row
    chips: List[str] = []               # skip_reasons codes (stale, geo, fit, ...)


def _apply_decision(
    conn: psycopg.Connection,
    item_id: int,
    decision: str,
    fx: Optional[fx_mod.FxRates],
    deps: Deps,
    reason: Optional[str] = None,
    actor: Optional["Actor"] = None,
) -> ItemDetail:
    """Run a single HITL decision through advance_by_id and serialize the result.

    advance() is the SOLE transition guard: we DO NOT pre-check legality, we
    inspect the AdvanceResult. ``status == 'moved'`` -> 200 with the re-read item.
    Any non-moved status ('needs_human' / 'terminal' / 'noop') is an invalid
    transition for the current state -> 409 Conflict naming the state + action.
    404 when the id is unknown.
    """
    item = store.get_item(conn, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail=f"work item {item_id} not found")

    current_state = item.state
    result = pipeline_mod.advance_by_id(
        conn, item_id, decision=decision, deps=deps, reason=reason,
        channel=actor.channel if actor else "api",
        actor_id=actor.actor_id if actor else None,
    )

    if result.status != "moved":
        label = _DECISION_LABELS.get(decision, decision)
        # transition_for_decision gives a nicer message, but advance() is the gate.
        legal = transition_for_decision(current_state, decision)
        hint = "" if legal else f" (no '{label}' transition from '{current_state}')"
        raise HTTPException(
            status_code=409,
            detail=(
                f"cannot '{label}' item {item_id} in state '{current_state}'"
                f"{hint}: advance returned '{result.status}'"
            ),
        )

    # Re-read AFTER the transition (advance committed internally) for the response.
    updated = store.get_item(conn, item_id)
    if updated is None:  # pragma: no cover - just-moved item cannot vanish
        raise HTTPException(status_code=404, detail=f"work item {item_id} not found")
    return _build_item_detail(conn, updated, fx)


def _capture_label(conn, before, decision: str, chips: List[str], actor: "Actor", deps: Deps) -> None:
    """The operator's decision becomes a golden-set label (store.record_decision_label). Never raises."""
    if before is None:
        return
    store.record_decision_label(
        conn, before, decision=decision, chips=chips, channel=actor.channel, actor_id=actor.actor_id,
        state_before=before.state, score_prompt_version=getattr(deps, "score_prompt_version", None),
        surface_threshold=getattr(deps, "surface_threshold", None))


@writer_router.post("/items/{item_id}/approve", response_model=ItemDetail)
def approve_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_APPROVE: T7 surfaced->approved or T8 backlog->approved.

    ONLY the approve transition (split from auto-draft; see module note). The
    item ends in 'approved'; call POST /draft next to generate the отклик."""
    before = store.get_item(conn, item_id)
    detail = _apply_decision(conn, item_id, DECISION_APPROVE, fx, deps, actor=actor)
    _capture_label(conn, before, "approve", [], actor, deps)
    return detail


@writer_router.post("/items/{item_id}/skip", response_model=ItemDetail)
def skip_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_SKIP: T5 surfaced->skipped or T9 backlog->skipped."""
    return _apply_decision(conn, item_id, DECISION_SKIP, fx, deps, actor=actor)


@writer_router.post("/items/{item_id}/reject", response_model=ItemDetail)
def reject_item(
    item_id: int,
    body: RejectBody = RejectBody(),
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """«Отклонить» on a card awaiting a decision: T5 surfaced->skipped or T9
    backlog->skipped, with an OPTIONAL free-text reason (kept verbatim on the
    transition) and optional reason chips (skip_reasons). ``skipped`` therefore
    means exactly "rejected at the entry gate". ``/skip`` stays as a bare alias."""
    reason = (body.reason or "").strip() or None
    before = store.get_item(conn, item_id)
    detail = _apply_decision(conn, item_id, DECISION_SKIP, fx, deps, reason=reason, actor=actor)
    chips = skip_reasons_mod.normalize(body.chips or [])
    if chips:
        store.set_skip_reasons(conn, item_id, chips, "dashboard")
    _capture_label(conn, before, "reject", chips, actor, deps)
    return detail


@writer_router.post("/items/{item_id}/backlog", response_model=ItemDetail)
def backlog_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_BACKLOG: T6 surfaced->backlog."""
    return _apply_decision(conn, item_id, DECISION_BACKLOG, fx, deps, actor=actor)


@writer_router.post("/items/{item_id}/sent", response_model=ItemDetail)
def sent_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_SEND: T12 drafted->sent, or T27/T28 approved/researched->sent
    when no отклик was generated (the bot's «✅ Отправила» manual-confirm)."""
    return _apply_decision(conn, item_id, DECISION_SEND, fx, deps, actor=actor)


# Post-send response funnel (all manual, KIND_HITL). Each route mirrors the bot
# button 1:1 via _apply_decision -> advance_by_id, so advance() stays the SOLE
# writer. allowed_transitions gates legality; an out-of-state call -> 409.
#   screening -> T13 sent->screening
#   interview -> T16 screening->interview
#   offer     -> T19 interview->offer       (terminal)
#   decline   -> T14/T17/T20 *->declined    (terminal; employer rejection)
#   close     -> T15/T18/T21 *->closed      (terminal; withdrawn / stale)


@writer_router.post("/items/{item_id}/screening", response_model=ItemDetail)
def screening_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_SCREENING: T13 sent->screening (employer replied)."""
    return _apply_decision(conn, item_id, DECISION_SCREENING, fx, deps, actor=actor)


@writer_router.post("/items/{item_id}/interview", response_model=ItemDetail)
def interview_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_INTERVIEW: T16 screening->interview."""
    return _apply_decision(conn, item_id, DECISION_INTERVIEW, fx, deps, actor=actor)


@writer_router.post("/items/{item_id}/offer", response_model=ItemDetail)
def offer_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_OFFER: T19 interview->offer (terminal)."""
    return _apply_decision(conn, item_id, DECISION_OFFER, fx, deps, actor=actor)


@writer_router.post("/items/{item_id}/decline", response_model=ItemDetail)
def decline_item(
    item_id: int,
    body: DeclineBody = DeclineBody(),
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_DECLINE: T14/T17/T20/T22/T23/T24 *->declined. Optional reason body."""
    return _apply_decision(conn, item_id, DECISION_DECLINE, fx, deps, reason=body.reason, actor=actor)


@writer_router.post("/items/{item_id}/close", response_model=ItemDetail)
def close_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
    actor: Actor = Depends(get_actor),
) -> ItemDetail:
    """DECISION_CLOSE: T15/T18/T21 *->closed (withdrawn / no longer relevant)."""
    return _apply_decision(conn, item_id, DECISION_CLOSE, fx, deps, actor=actor)


@writer_router.post("/items/{item_id}/draft", response_model=ItemDetail)
def draft_item(
    item_id: int,
    conn: psycopg.Connection = Depends(get_conn),
    fx: fx_mod.FxRates = Depends(get_fx),
    deps: Deps = Depends(get_deps),
) -> ItemDetail:
    """Drive an approved/researched item to DRAFTED via the SAME run_to_gate the
    bot uses (T10 research + T11 draft, both through advance()). Returns the
    updated item incl. the отклик (draft text from extracted_json "draft").

    - approved / researched -> run_to_gate -> expect DRAFTED -> 200.
    - already 'drafted'      -> idempotent: return the existing draft, NO LLM rerun.
    - any other state        -> 409 (cannot draft from there).
    """
    item = store.get_item(conn, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail=f"work item {item_id} not found")

    if item.state == DRAFTED:
        # Idempotent: do NOT re-run the LLM; return the already-generated draft.
        return _build_item_detail(conn, item, fx)

    if item.state not in (APPROVED, RESEARCHED):
        raise HTTPException(
            status_code=409,
            detail=(
                f"cannot draft item {item_id} in state '{item.state}': "
                f"draft requires 'approved' or 'researched'"
            ),
        )

    # SAME agent chain the bot runs after an approve. advance() stays sole writer.
    pipeline_mod.run_to_gate(conn, item_id, deps=deps)

    updated = store.get_item(conn, item_id)
    if updated is None:  # pragma: no cover
        raise HTTPException(status_code=404, detail=f"work item {item_id} not found")
    if updated.state != DRAFTED:
        # run_to_gate could not reach DRAFTED (e.g. no LLM client wired). Surface
        # a clear conflict rather than a misleading 200 with no draft.
        raise HTTPException(
            status_code=409,
            detail=(
                f"draft for item {item_id} did not reach 'drafted' "
                f"(stopped at '{updated.state}')"
            ),
        )
    return _build_item_detail(conn, updated, fx)


# --- Add a vacancy by URL ---------------------------------------------------
#
# Paste a vacancy link -> fetch (SSRF-guarded) -> insert as a "manual" item ->
# run the SAME extract->score->advance pipeline -> it appears as a scored card.
# The whole flow lives in add_by_url.py and is SHARED with the bot's URL handler.
# advance() stays the sole writer; this endpoint adds NO scoring/pipeline logic.


def get_fetcher():
    """Yield the page fetcher used by add-by-URL. Overridden in tests with a
    fake (no network). The default is the real SSRF-guarded research_fetch path
    (``add_by_url.default_fetch``)."""
    return add_by_url_mod.default_fetch


# --- Golden set: blind labelling (private; labels live only in the DB) -------
#
# The operator labels a stratified sample of vacancies WITHOUT seeing the score, the
# rationale, the state or the source. Cards are served by sample id; the payload is the
# fixed whitelist golden.CARD_FIELDS (a test pins it). Gated by the same auth as every
# other /api route.

golden_router = APIRouter(prefix="/api/golden", tags=["golden"], dependencies=[Depends(_api_auth)])


class LabelBody(BaseModel):
    label: str
    chips: List[str] = []


def _golden_progress(conn: psycopg.Connection) -> dict:
    rows = conn.execute(
        "SELECT s.wave, count(*) AS total, count(l.sample_id) AS done FROM eval_sample s "
        "LEFT JOIN eval_labels l ON l.sample_id = s.id GROUP BY s.wave ORDER BY s.wave"
    ).fetchall()
    waves = [{"wave": r["wave"], "total": int(r["total"]), "done": int(r["done"])} for r in rows]
    cur = next((w["wave"] for w in waves if w["done"] < w["total"]), None)
    return {"waves": waves, "current_wave": cur, "finished": bool(waves) and cur is None}


def _golden_card(conn: psycopg.Connection, sample_id: int) -> Optional[dict]:
    row = conn.execute(
        "SELECT s.id, s.wave, s.order_no, w.extracted_json, w.raw_text, w.fetched_text, "
        "l.label, l.chips, (SELECT count(*) FROM eval_sample x WHERE x.wave = s.wave) AS total "
        "FROM eval_sample s LEFT JOIN work_items w ON w.id = s.item_id "
        "LEFT JOIN eval_labels l ON l.sample_id = s.id WHERE s.id = %s",
        (sample_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        extracted = json.loads(row["extracted_json"] or "{}")
    except Exception:
        extracted = {}
    raw = row["raw_text"] or ""
    return golden_mod.card_payload(
        sample_id=row["id"], position=row["order_no"], total=int(row["total"]), wave=row["wave"],
        extracted=extracted if row["raw_text"] is not None else {"title": "(вакансия удалена)"},
        text=row["fetched_text"] or raw,
        link=vacancy_fetch.pick_url(raw, None),
        label=row["label"], chips=skip_reasons_mod.decode(row["chips"] or ""),
    )


@golden_router.get("/progress")
def golden_progress(conn: psycopg.Connection = Depends(get_conn)) -> dict:
    return _golden_progress(conn)


@golden_router.get("/next")
def golden_next(wave: Optional[int] = None, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """The next unlabelled card (lowest unfinished wave unless ``wave`` is given)."""
    row = conn.execute(
        "SELECT s.id FROM eval_sample s LEFT JOIN eval_labels l ON l.sample_id = s.id "
        "WHERE l.sample_id IS NULL AND (%s::int IS NULL OR s.wave = %s::int) "
        "ORDER BY s.wave, s.order_no LIMIT 1", (wave, wave),
    ).fetchone()
    progress = _golden_progress(conn)
    if row is None:
        return {"card": None, "progress": progress}
    return {"card": _golden_card(conn, row["id"]), "progress": progress}


@golden_router.get("/card/{sample_id}")
def golden_card(sample_id: int, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """One card by sample id (for «назад»), with the label already given, if any."""
    card = _golden_card(conn, sample_id)
    if card is None:
        raise HTTPException(status_code=404, detail="card not found")
    return {"card": card, "progress": _golden_progress(conn)}


@golden_router.put("/{sample_id}/label")
def golden_label(
    sample_id: int,
    body: LabelBody,
    conn: psycopg.Connection = Depends(get_conn),
    tg_id: int = Depends(_api_auth),
) -> dict:
    """Save (or change) a label. Reason chips are kept only for «нет»."""
    if body.label not in golden_mod.LABELS:
        raise HTTPException(status_code=422, detail="label must be yes | no | unsure")
    if conn.execute("SELECT 1 FROM eval_sample WHERE id = %s", (sample_id,)).fetchone() is None:
        raise HTTPException(status_code=404, detail="card not found")
    chips = skip_reasons_mod.encode(body.chips) if body.label == "no" else ""
    ts = store.now_iso()
    conn.execute(
        "INSERT INTO eval_labels (sample_id, label, chips, labeled_by, labeled_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (sample_id) DO UPDATE "
        "SET label = EXCLUDED.label, chips = EXCLUDED.chips, labeled_by = EXCLUDED.labeled_by, "
        "updated_at = EXCLUDED.updated_at",
        (sample_id, body.label, chips, str(tg_id), ts, ts),
    )
    conn.commit()
    return {"ok": True, "progress": _golden_progress(conn)}


@writer_router.post("/items/add", response_model=AddResult)
def add_item(
    payload: AddRequest,
    conn: psycopg.Connection = Depends(get_conn),
    deps: Deps = Depends(get_deps),
    fetcher=Depends(get_fetcher),
) -> AddResult:
    """Add a vacancy by URL: fetch -> insert (source_channel='manual') -> run the
    pipeline, then return the new item's id + final state + score.

    Maps the shared ``AddOutcome`` to HTTP:
      - added      -> 200 AddResult(duplicate=False)
      - duplicate  -> 200 AddResult(duplicate=True) pointing at the existing card
      - invalid_url-> 422 ("invalid URL")
      - unreadable -> 422 ("couldn't read that page") and NO card is inserted

    "unreadable" fires when the SSRF-guarded fetch yields fewer than
    research_fetch._MIN_USABLE_CHARS (=200) stripped chars — a JS-only page,
    a blocked/non-HTML response, or an SSRF-blocked host — so a garbage card is
    never created.
    """
    outcome = add_by_url_mod.add_by_url(conn, payload.url, deps, fetch=fetcher)

    if outcome.status == "invalid_url":
        raise HTTPException(status_code=422, detail=outcome.reason or "invalid URL")
    if outcome.status == "unreadable":
        raise HTTPException(
            status_code=422, detail=outcome.reason or "couldn't read that page"
        )
    # added | duplicate both carry a real item; serialize to AddResult.
    return AddResult(
        item_id=outcome.item_id,
        state=outcome.state,
        score=outcome.score,
        duplicate=(outcome.status == "duplicate"),
    )


# --- Market Worth endpoints --------------------------------------------------
#
# GET  /api/market-worth   — compute salary benchmark from pipeline DB and return.
# POST /api/market-worth/refresh — same (recomputes from DB, instant, zero API).


@router.get("/market-worth")
def get_market_worth(
    config: Config = Depends(get_config),
    conn: psycopg.Connection = Depends(get_conn),
) -> dict:
    """Compute and return a salary benchmark + stack analytics from the pipeline.

    Aggregates salary data from work_items with score 25–100 and tech stack
    frequencies from score 25–100. No LLM call.
    """
    from dataclasses import asdict

    from .market_worth import get_or_refresh
    from .stack_analytics import compute_from_pipeline as compute_stack
    from .benefits_analytics import compute_from_pipeline as compute_benefits
    from .requirements_analytics import compute_from_pipeline as compute_requirements

    result = get_or_refresh(conn, config)
    stack = compute_stack(conn, config)
    benefits = compute_benefits(conn, config)
    requirements = compute_requirements(conn, config)
    return {
        **asdict(result),
        "stack_analytics": asdict(stack),
        "benefits_analytics": asdict(benefits),
        "requirements_analytics": asdict(requirements),
    }


@writer_router.post("/market-worth/refresh")
def refresh_market_worth(
    config: Config = Depends(get_config),
    conn: psycopg.Connection = Depends(get_conn),
) -> dict:
    """Recompute all market analytics from the pipeline DB (instant, zero API).

    Explicit user action — logs summary to Telegram ops channel.
    The GET endpoint is silent; only this POST endpoint sends ops notifications.
    """
    from dataclasses import asdict

    from .market_worth import get_or_refresh, _log
    from .stack_analytics import compute_from_pipeline as compute_stack
    from .benefits_analytics import compute_from_pipeline as compute_benefits
    from .requirements_analytics import compute_from_pipeline as compute_requirements

    result = get_or_refresh(conn, config)
    stack = compute_stack(conn, config)
    benefits = compute_benefits(conn, config)
    requirements = compute_requirements(conn, config)
    _log(
        f"📊 market_worth (refresh): RU {result.ru_min}–{result.ru_max} ₽ "
        f"(n={result.ru_sample_size}) | "
        f"intl {result.intl_min}–{result.intl_max} {result.intl_currency} "
        f"(n={result.intl_sample_size}) | degraded={result.degraded} | "
        f"stack pool={stack.total_pool} tech={len(stack.tech_freq)} | "
        f"benefits pool={benefits.total_pool} types={len(benefits.benefits_freq)} | "
        f"req pool={requirements.total_pool} reloc={requirements.relocation_count}"
    )
    return {
        **asdict(result),
        "stack_analytics": asdict(stack),
        "benefits_analytics": asdict(benefits),
        "requirements_analytics": asdict(requirements),
    }


# --- Competencies endpoint ---------------------------------------------------
#
# GET /api/competencies — Kai's hand-curated skill inventory (config/
# competencies.local.yaml, see job_hunter/competencies.py) crossed against
# real market demand (job_hunter.stack_analytics, windowed to the last
# config.competencies_market_days days). Read-only, zero LLM/API cost — same
# "pure aggregation over the pipeline DB" shape as /market-worth.


@router.get("/competencies")
def get_competencies(
    config: Config = Depends(get_config),
    conn: psycopg.Connection = Depends(get_conn),
) -> dict:
    from dataclasses import asdict

    from .competencies import load_competencies, sync_with_market
    from .stack_analytics import compute_from_pipeline as compute_stack

    entries = load_competencies()
    days = config.competencies_market_days
    stack = compute_stack(conn, config, days=days)
    sync = sync_with_market(entries, stack.tech_freq, stack.vacancies_with_stack)

    return {
        "market": asdict(stack),
        "entries": sync["matched"],
        "gap_candidates": sync["gap_candidates"][:20],
    }


@router.get("/profile-card")
def get_profile_card() -> dict:
    """Private data from the profile for the sidebar chips and the market page's benchmark block.
    Everything is empty when the profile configures none (the public example does not)."""
    from .profile import load_profile

    prof = load_profile()
    return {"benchmarks": prof.market_benchmarks, "subtitle": prof.market_benchmark_subtitle,
            "sources": prof.market_benchmark_sources}


# --- Pipeline pause switch ---------------------------------------------------
#
# GET/POST /api/pipeline-status — dashboard toggle for pausing the daily
# harvest (run.harvest short-circuits before ingest when paused; see
# store.pipeline_control / store.get_pipeline_pause_state). Read on `router`,
# write on `writer_router`, same auth as every other route in each.


@router.get("/pipeline-status", response_model=PipelineStatus)
def get_pipeline_status(
    conn: psycopg.Connection = Depends(get_conn),
) -> PipelineStatus:
    paused, changed_at = store.get_pipeline_pause_state(conn)
    return PipelineStatus(
        paused=paused,
        changed_at=changed_at.isoformat() if changed_at else None,
    )


@writer_router.post("/pipeline-status", response_model=PipelineStatus)
def set_pipeline_status(
    body: SetPipelineStatusBody,
    conn: psycopg.Connection = Depends(get_conn),
    config: Config = Depends(get_config),
) -> PipelineStatus:
    was_paused, _ = store.get_pipeline_pause_state(conn)
    store.set_pipeline_paused(conn, body.paused)
    paused, changed_at = store.get_pipeline_pause_state(conn)

    # Only ping the bot chat on an ACTUAL flip, not a redundant same-value POST
    # (e.g. a double-click racing two requests to the same target state).
    if paused != was_paused:
        from .bot import notify_pause_toggle_sync

        notify_pause_toggle_sync(config, paused, changed_at)

    return PipelineStatus(
        paused=paused,
        changed_at=changed_at.isoformat() if changed_at else None,
    )


# --- MCP read-only gate (kai-mcp) --------------------------------------------
#
# A SEPARATE router with a Bearer check (MCP_READ_TOKEN) and exactly two GETs that reuse the
# dashboard handlers above. The cookie-gated /api/* routes are unchanged; a Bearer token opens
# nothing there, and writes are not exposed under /api/mcp at all.

MCP_MIN_TOKEN_LEN = 32


def require_mcp_read(request: Request, config: Config = Depends(get_config)) -> None:
    """Bearer-шлюз для kai-mcp. Только этот роутер, только GET."""
    expected = config.mcp_read_token or ""
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    ok = (
        len(expected) >= MCP_MIN_TOKEN_LEN
        and scheme.lower() == "bearer"
        and hmac.compare_digest(token.strip().encode(), expected.encode())
    )
    if not ok:
        raise HTTPException(status_code=401, detail="invalid token", headers={"WWW-Authenticate": "Bearer"})


mcp_router = APIRouter(prefix="/api/mcp", tags=["mcp"], dependencies=[Depends(require_mcp_read)])
mcp_router.add_api_route("/pipeline", get_pipeline, methods=["GET"], response_model=List[PipelineItem])
mcp_router.add_api_route("/pipeline-status", get_pipeline_status, methods=["GET"], response_model=PipelineStatus)


# --- Public auth routes (issue #5): NOT gated -------------------------------
#
# These three routes are the login flow and MUST be reachable without a session.
# They live on a separate router with NO require_auth dependency.

auth_router = APIRouter(tags=["auth"])

# Where to send the user after a successful login. Configurable later; "/" today.
POST_LOGIN_PATH = "/"



# Centralized SSO login (heylark-infra). Telegram's classic Login Widget only
# allows ONE registered domain per bot (BotFather /setdomain); since the
# dashboard's login bot is the SAME bot used by login.heylark.dev, rendering
# our own widget here would fight over that single registration ("Bot domain
# invalid" on whichever host isn't currently registered). Redirecting here and
# relying on the shared Domain=.heylark.dev session cookie that login.heylark.dev
# sets avoids the conflict entirely — see tg_auth.py's cross-subdomain SSO note.
SSO_LOGIN_URL = "https://login.heylark.dev"


@auth_router.get("/login")
def login_page(
    settings: AuthSettings = Depends(get_auth_settings),
) -> RedirectResponse:
    """Redirect to the centralized heylark-infra login (login.heylark.dev),
    which sets the shared cross-subdomain session cookie and bounces back."""
    base = settings.dashboard_public_url.rstrip("/") or "https://jobs.heylark.dev"
    return RedirectResponse(
        url=f"{SSO_LOGIN_URL}/?next={quote(base + '/', safe='')}",
        status_code=307,
    )


@auth_router.get("/auth/callback")
def auth_callback(
    request: Request,
    settings: AuthSettings = Depends(get_auth_settings),
    auth_conn: psycopg.Connection = Depends(get_auth_conn),
) -> RedirectResponse:
    """Telegram Login Widget redirect target. Verifies the signed payload,
    authorizes the grant, then mints + sets the SSO cookie and redirects.

    Invalid signature / stale auth_date -> 401. Authenticated but not authorized
    -> 403. Success -> 303 redirect to POST_LOGIN_PATH with the cookie set."""
    params = dict(request.query_params)
    remember = params.pop("remember", "0") in ("1", "true", "True", "on")

    user = tg_auth.verify_login_widget(params, settings.login_bot_token)
    if user is None:
        raise HTTPException(status_code=401, detail="invalid Telegram login")

    tg_id = user["id"]
    if not tg_auth.authorize(
        auth_conn, tg_id, APP_NAME, superuser_ids=settings.superuser_ids
    ):
        raise HTTPException(status_code=403, detail="not authorized for this app")

    token, max_age = tg_auth.issue_session(
        tg_id, secret=settings.session_secret, remember=remember
    )
    # 303 so the browser issues a GET to the post-login path after the redirect.
    response = RedirectResponse(url=POST_LOGIN_PATH, status_code=303)
    tg_auth.set_session_cookie(response, token, max_age, settings.cookie_domain)
    return response


@auth_router.post("/logout")
def logout(settings: AuthSettings = Depends(get_auth_settings)):
    """Clear the SSO cookie. Uses the SAME key + Domain so it actually clears the
    cross-subdomain cookie. Returns ok."""
    response = JSONResponse({"ok": True})
    response.delete_cookie(
        key=SESSION_COOKIE,
        domain=settings.cookie_domain,
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
    )
    return response


# --- SPA static serving (issue #6 part 2): the React dashboard bundle ---------
#
# ADDITIVE and GUARDED. When the built frontend exists on disk (env
# DASHBOARD_STATIC_DIR, default /app/static — produced by the Dockerfile's
# node build stage), serve it:
#   - /assets/*  -> the hashed JS/CSS (StaticFiles mount).
#   - everything else that is NOT /api/* and was not matched by an earlier
#     (auth) route -> index.html, so the client-side router (React Router) owns
#     deep links like /borderline or /item/123 on a hard refresh.
#
# It is a NO-OP when the dir is absent (the dev/pytest case where create_app is
# called with no /app/static): no mount, no catch-all, so the existing API +
# auth behaviour is byte-for-byte unchanged. The /api routers are registered
# BEFORE the catch-all, so real /api paths (and the auth /login, /auth/callback,
# /logout) win; only unmatched SPA paths fall through to index.html. The
# catch-all additionally raises 404 for any leftover api/* so the API — not the
# SPA — owns the /api namespace even for unknown /api paths.

DEFAULT_STATIC_DIR = "/app/static"


def _resolve_static_dir() -> Optional[str]:
    """Return the SPA static dir if it exists with an index.html, else None.

    Read from env DASHBOARD_STATIC_DIR (default /app/static). Returns None when
    the dir or its index.html is missing, which makes the SPA mount a pure no-op
    (existing tests call create_app with no build present)."""
    static_dir = os.environ.get("DASHBOARD_STATIC_DIR", DEFAULT_STATIC_DIR)
    index_path = os.path.join(static_dir, "index.html")
    if os.path.isdir(static_dir) and os.path.isfile(index_path):
        return static_dir
    return None


def _mount_spa(app: FastAPI, static_dir: str) -> None:
    """Mount the built React bundle onto ``app`` (registered LAST).

    Mounts /assets for the hashed bundle and adds a catch-all that returns
    index.html for client-side routes. MUST be called after the API + auth
    routers are included so those win the path match first."""
    index_path = os.path.join(static_dir, "index.html")
    assets_dir = os.path.join(static_dir, "assets")
    # The hashed JS/CSS Vite emits under dist/assets. Guard existence so a build
    # with no assets dir (unlikely) does not crash the mount.
    if os.path.isdir(assets_dir):
        app.mount(
            "/assets", StaticFiles(directory=assets_dir), name="assets"
        )

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_catch_all(  # noqa: ANN202 - FastAPI route
        full_path: str,
        _tg_id: int = Depends(require_auth(app=APP_NAME)),
    ):
        """Serve index.html for SPA client-side routes (owner-only).

        The /api routers and the auth routes are registered earlier, so they
        match first. Anything reaching here is an unmatched path: if it is an
        /api path (no API route matched it) we 404 in JSON so the API owns the
        /api namespace; everything else is a client-side route -> index.html.
        Unauthenticated requests are redirected to /login by require_auth."""
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(index_path)


# --- App factory ------------------------------------------------------------


def create_app() -> FastAPI:
    """Build the dashboard FastAPI app.

    Issue #5: every /api route (the read ``router`` and the action
    ``writer_router``) is gated by ``require_auth(app="jobhunter")``. The public
    login flow (``auth_router``: /login, /auth/callback, /logout) is NOT gated.

    Issue #6: when a built SPA bundle is present (DASHBOARD_STATIC_DIR), it is
    served via StaticFiles + a catch-all index.html route registered LAST. This
    is guarded by dir existence so create_app is a byte-for-byte no-op for the
    API/auth tests that run without a build.
    """
    app = FastAPI(title="Job Hunter Dashboard API", version="1.0.0")
    app.include_router(auth_router)  # public login flow (NOT gated)
    app.include_router(router)  # read routes (issue #3), now gated
    app.include_router(writer_router)  # write/action routes (issue #4), now gated
    app.include_router(golden_router)  # blind labelling for the scoring eval, gated
    app.include_router(mcp_router)  # kai-mcp: только чтение по MCP_READ_TOKEN

    # SPA static serving — registered LAST so /api + auth routes win the match.
    static_dir = _resolve_static_dir()
    if static_dir is not None:
        _mount_spa(app, static_dir)

    return app


app = create_app()
