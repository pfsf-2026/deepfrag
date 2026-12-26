#!/usr/bin/env python3
"""DeepFrag API — FastAPI app reading from Postgres.

Endpoints:
  GET /api/health
  GET /api/rankings?mode=1on1&min_matches=20&active=true&limit=500
  GET /api/players/{canonical_id}
  GET /api/players/{canonical_id}/maps
  GET /api/search?q=cron&limit=20

Profile + maps reuse the existing build logic from export.py — we just point
its db handle at Postgres. SQLite-isms in export.py SQL (e.g. strftime) are
patched in db_pg.py via a thin row_factory shim.

Run local:
  uvicorn api:app --reload --port 8000
"""

import base64
import json
import os
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import psycopg2
import time
import psycopg2.extras
from fastapi import Body, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from tiers import tier_for, compute_cutoffs
from export_rankings import (
    decayed_sigma, effective_sigma, diversity_factor,
    DIVERSITY_THRESHOLD_OVERALL, DIVERSITY_THRESHOLD_PER_MAP,
)

# A player is only gradable with enough games AND enough opponent variety — a
# handful of duels, or many duels vs the same 1-2 people, can't make a real rating.
MIN_RATED_GAMES = 10
MIN_RATED_OPPONENTS = 4


def _is_rated(matches_rated, unique_opponents):
    return (matches_rated or 0) >= MIN_RATED_GAMES and (unique_opponents or 0) >= MIN_RATED_OPPONENTS


PROVISIONAL_SIGMA_MAX = 150.0  # sigma_effective above this = unranked ("provisional")


def _get_tier_cutoffs(cur, mode: str, map_name: str = "") -> dict:
    """Fetch all conservative ratings for this (mode, map) bucket and compute
    percentile-based tier cutoffs. Cheap (one indexed SELECT + sort) — called
    once per ranking response, once per profile mode/map. See tiers.py for
    the Div 0/1/2/3 percentile breaks."""
    # Tiers key off mu (the displayed rating since 2026-08-17), computed over
    # the ESTABLISHED population (sigma settled) so ghost accounts with wide
    # sigma and inflated mu don't drag the percentile boundaries around.
    cur.execute(
        "SELECT mu FROM ratings WHERE mode=%s AND map=%s AND matches_rated >= 10"
        " AND sigma <= %s",
        (mode, map_name, PROVISIONAL_SIGMA_MAX),
    )
    return compute_cutoffs(r["mu"] for r in cur.fetchall())
import profile_pg
import stats_pg

PG_URL = os.environ.get("DEEPFRAG_PG_URL", "postgresql:///deepfrag")

app = FastAPI(title="DeepFrag API", version="0.2")

# NOTE: do NOT run DB migrations in a startup event. An ALTER TABLE on boot makes
# every cold-starting instance contend for an ACCESS EXCLUSIVE lock; under any
# parallelism they serialize past the startup probe deadline → no instance
# becomes ready → full outage (2026-06-06). Columns are ensured lazily by the
# endpoints that need them (_ensure_canon_review_schema) and already exist in
# prod. Schema changes go through a one-shot admin endpoint, never on startup.

# Compress rankings (240KB → ~30KB) and any future large payloads.
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Wide-open CORS for now — the Cloudflare Pages frontend is the only consumer.
# Admin write endpoints (scheduler pause/resume, rerate) need POST, so we allow
# all standard methods. Auth still gates writes via Bearer SYNC_SECRET.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# Bounded Postgres connection pool. WHY: a fresh psycopg2.connect per request,
# combined with Cloud Run concurrency=80 × maxScale and the per-minute sync-live
# job + slow coaching calls, exhausted Cloud SQL's connection slots ("remaining
# connection slots are reserved" → every request fails to connect → site down,
# 2026-05-29). A ThreadedConnectionPool caps total connections per instance so we
# can never blow past the server limit; requests briefly wait for a free slot
# instead of failing. maxconn × maxScale must stay under the Cloud SQL limit:
# 10 × 5 instances = 50, safely under Postgres default 100 (minus reserved).
from psycopg2.pool import ThreadedConnectionPool

_POOL_MAX = int(os.environ.get("PG_POOL_MAX", "10"))
_pool = None


def _get_pool():
    global _pool
    if _pool is None:
        _pool = ThreadedConnectionPool(
            1, _POOL_MAX, PG_URL, cursor_factory=psycopg2.extras.RealDictCursor
        )
    return _pool


import threading
import time as _time

_pool_lock = threading.Condition()


@contextmanager
def pg():
    """Per-request Postgres connection drawn from a bounded pool. Returned to the
    pool (not closed) on exit. IMPORTANT: callers that do slow work (demo parse,
    LLM calls) must finish the DB work and let the `with pg()` block CLOSE before
    that slow work, so the connection isn't held idle for tens of seconds.

    ThreadedConnectionPool.getconn() RAISES when exhausted rather than waiting, so
    we wrap it in a short wait-and-retry (FastAPI runs sync endpoints in a ~40-
    thread pool, which can momentarily exceed the connection cap). Cloud Run
    concurrency is also capped low so this rarely triggers."""
    pool = _get_pool()
    conn = None
    deadline = _time.monotonic() + 10.0
    while conn is None:
        try:
            with _pool_lock:
                conn = pool.getconn()
        except psycopg2.pool.PoolError:
            if _time.monotonic() > deadline:
                raise HTTPException(503, "database busy, retry shortly")
            _time.sleep(0.05)
    try:
        yield conn
        conn.rollback()  # clean any open/aborted txn so the pooled conn is reusable
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        with _pool_lock:
            pool.putconn(conn)


# ── Auth (Discord OAuth → JWT) ───────────────────────────────────────────────
# Token-based: callback mints a JWT, frontend stores it + sends Bearer. The /api
# proxy forwards Authorization verbatim and never caches authed requests.

def _current_user(authorization: str | None, required: bool = True):
    import auth as A
    tok = (authorization or "")
    tok = tok[7:].strip() if tok.lower().startswith("bearer ") else tok.strip()
    payload = A.jwt_decode(tok) if tok else None
    if not payload:
        if required:
            raise HTTPException(401, "not authenticated")
        return None
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("""SELECT discord_id, username, global_name, avatar, canonical_id, is_admin, verified,
                              region, country, city, state, favorite_server, timezone, availability
                       FROM users WHERE discord_id=%s""", (payload.get("sub"),))
        u = cur.fetchone()
    if not u and required:
        raise HTTPException(401, "unknown user")
    return u


@app.get("/api/auth/discord/login")
def auth_login():
    """Kick off Discord OAuth. State is a short-lived signed token (CSRF)."""
    import auth as A
    if not os.environ.get("DISCORD_CLIENT_ID"):
        raise HTTPException(503, "Discord OAuth not configured")
    return RedirectResponse(A.login_url(A.jwt_encode({"k": "state"}, ttl=600)))


@app.get("/api/auth/discord/callback")
def auth_callback(code: str = Query(...), state: str = Query(default="")):
    """Discord redirects here with a code; exchange it, upsert the user, mint a
    session JWT, and bounce to the frontend with the token."""
    import auth as A
    if not A.jwt_decode(state):
        raise HTTPException(400, "invalid or expired state")
    try:
        du = A.exchange_code(code)
    except Exception as e:
        raise HTTPException(400, f"Discord auth failed: {e}")
    if not du or not du.get("id"):
        raise HTTPException(400, "Discord authentication failed (no user id)")
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        u = A.upsert_user(cur, du)
        conn.commit()
    token = A.jwt_encode({"sub": u["discord_id"], "name": u.get("global_name") or u.get("username")})
    print(f"[auth.callback] user={u['discord_id']} token_len={len(token)} -> HTML token handoff", flush=True)
    return _token_handoff_html(token)


def _token_handoff_html(token: str) -> HTMLResponse:
    """Deliver the session token to the SPA via an HTML BODY, not a redirect.

    Every redirect-based attempt (?token= query, #token= fragment) lost the token
    because the CF Pages /api proxy's fetch() normalizes the Location header and
    drops the query/fragment on the same-zone hop back to /auth. An HTML body
    can't be normalized — the proxy passes 200 bodies through verbatim — so we
    embed the token in a tiny page that stores it (same-origin localStorage) and
    navigates to the ladder. Bulletproof against the proxy + path canonicalizer.
    """
    payload = json.dumps(token)  # safe JS string literal (token is JWT-charset anyway)
    html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Signing in… · DeepFrag</title>"
        "<meta name='robots' content='noindex'>"
        "<style>body{background:#0a0d12;color:#94a3b8;font-family:system-ui,sans-serif;"
        "display:flex;align-items:center;justify-content:center;height:100vh;margin:0}"
        ".s{width:28px;height:28px;border:3px solid #2b3445;border-top-color:#14e6c0;"
        "border-radius:50%;animation:spin .8s linear infinite;margin-right:12px}"
        "@keyframes spin{to{transform:rotate(360deg)}}</style></head>"
        "<body><div class='s'></div><span>Signing you in…</span>"
        "<script>try{localStorage.setItem('df_token'," + payload + ");}catch(e){}"
        "var r='/ladder';try{var x=localStorage.getItem('df_return')||'';localStorage.removeItem('df_return');"
        "if(x.charAt(0)==='/'&&x.charAt(1)!=='/')r=x;}catch(e){}"
        "location.replace(r);</script></body></html>"
    )
    resp = HTMLResponse(content=html)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/auth/me")
def auth_me(authorization: str | None = Header(default=None), response: Response = None):
    """Current logged-in user (from the Bearer JWT), plus linked-profile display
    and any pending claim — the frontend uses these to decide whether to show
    the 'claim your profile' flow."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    u = dict(_current_user(authorization, required=True))
    with pg() as conn:
        cur = conn.cursor()
        if u.get("canonical_id"):
            cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id=%s", (u["canonical_id"],))
            row = cur.fetchone()
            u["profile_display"] = row["display_name"] if row else None
        cur.execute("""SELECT canonical_id, status, created_at FROM user_claims
                       WHERE discord_id=%s AND status='pending' ORDER BY created_at DESC LIMIT 1""",
                    (u["discord_id"],))
        c = cur.fetchone()
        if c:
            cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id=%s", (c["canonical_id"],))
            pr = cur.fetchone()
            u["pending_claim"] = {"canonical_id": c["canonical_id"],
                                  "display": pr["display_name"] if pr else c["canonical_id"]}
        # The user's ladder team (membership via linked canonical_id, or created
        # by them) — lets the topbar/board show "Team Settings" for captains.
        u["team"] = None
        try:
            import ladder as _ladder
            _ladder.ensure_schema(cur)
            params, where = [], []
            if u.get("canonical_id"):
                where.append("members @> %s::jsonb"); params.append(json.dumps([u["canonical_id"]]))
            where.append("created_by=%s"); params.append(u["discord_id"])
            # `team` = a real team (2v2+): the topbar's "Team settings" edits name/tag/
            # roster/logo, and a 1v1 entry has none of those (it IS the linked profile).
            cur.execute(f"""SELECT t.id, t.ladder_id, t.name, t.tag, t.status, t.rung
                            FROM ladder_teams t JOIN ladders l ON l.id = t.ladder_id
                            WHERE COALESCE(l.team_size, 2) > 1
                              AND t.status IN ('pending','active') AND ({' OR '.join(where)})
                            ORDER BY (t.status='active') DESC, t.id LIMIT 1""", params)
            tm = cur.fetchone()
            if tm:
                u["team"] = dict(tm)
            # 2026-09-17: a player can sit on more than one ladder (2v2 team + 1v1
            # entry). `teams` lists all of them; `team` stays the first for the topbar.
            cur.execute(f"""SELECT id, ladder_id, name, tag, status, rung
                            FROM ladder_teams
                            WHERE status IN ('pending','active') AND ({' OR '.join(where)})
                            ORDER BY ladder_id, (status='active') DESC, id""", params)
            u["teams"] = [dict(r) for r in cur.fetchall()]
        except Exception:
            pass
    return u


# ── Sign-in links (2026-09-27): log in without Discord ──────────────────────
# An admin issues a private link for a player (from /ladder/admin); opening it signs the
# player in as their linked profile with the SAME session the Discord flow mints, so
# challenges, availability, picks and reports all work. The link is long-lived (default
# 180 days), reusable across devices, revocable per player. Only the SHA-256 of the token
# is stored. The session user row is synthetic: users.discord_id = "link:<canonical_id>".
LOGIN_LINK_DAYS = 180


def _ensure_login_links(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS login_links (
                     token_hash   TEXT PRIMARY KEY,
                     canonical_id TEXT NOT NULL,
                     created_by   TEXT,
                     created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
                     expires_at   TIMESTAMPTZ NOT NULL,
                     revoked_at   TIMESTAMPTZ,
                     last_used_at TIMESTAMPTZ,
                     uses         INT NOT NULL DEFAULT 0)""")
    cur.execute("CREATE INDEX IF NOT EXISTS login_links_cid ON login_links (canonical_id)")


def _app_url() -> str:
    return (os.environ.get("FRONTEND_URL") or "https://app.deepfrag.gg").rstrip("/")


@app.post("/api/admin/players/{canonical_id}/login-link")
def admin_login_link_create(canonical_id: str, authorization: str | None = Header(default=None),
                            days: int = Body(default=LOGIN_LINK_DAYS, embed=True)):
    """Issue a sign-in link for a player (ladder-admin). Returns the URL once; DM it to
    the player. Previous links for the player stay valid until revoked."""
    import hashlib, secrets
    admin = _check_ladder_admin(authorization)
    days = max(1, min(int(days or LOGIN_LINK_DAYS), 365))
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT canonical_id, display_name FROM players_canonical
                       WHERE canonical_id=%s OR LOWER(canonical_id)=LOWER(%s) LIMIT 1""", (canonical_id, canonical_id))
        pl = cur.fetchone()
        if not pl:
            raise HTTPException(404, "player not found")
        _ensure_login_links(cur)
        token = secrets.token_urlsafe(32)
        cur.execute("""INSERT INTO login_links (token_hash, canonical_id, created_by, expires_at)
                       VALUES (%s, %s, %s, now() + make_interval(days => %s))""",
                    (hashlib.sha256(token.encode()).hexdigest(), pl["canonical_id"],
                     str(admin.get("discord_id") or "sync_secret"), days))
        conn.commit()
    # token rides in the URL FRAGMENT: it never reaches the server or the CF path normaliser
    return {"canonical_id": pl["canonical_id"], "display": pl["display_name"],
            "url": f"{_app_url()}/login/link#t={token}", "expires_in_days": days}


@app.post("/api/admin/players/{canonical_id}/login-link/revoke")
def admin_login_link_revoke(canonical_id: str, authorization: str | None = Header(default=None)):
    """Revoke every sign-in link issued for a player (ladder-admin). Existing sessions
    minted from them expire on their own (30 days)."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ensure_login_links(cur)
        cur.execute("""UPDATE login_links SET revoked_at=now()
                       WHERE LOWER(canonical_id)=LOWER(%s) AND revoked_at IS NULL""", (canonical_id,))
        n = cur.rowcount
        conn.commit()
    return {"canonical_id": canonical_id, "revoked": n}


@app.get("/api/admin/login-links")
def admin_login_links_list(authorization: str | None = Header(default=None)):
    """Issued sign-in links (no tokens), newest first (ladder-admin)."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ensure_login_links(cur)
        cur.execute("""SELECT l.canonical_id, p.display_name AS display, l.created_at, l.expires_at,
                              l.revoked_at, l.last_used_at, l.uses,
                              (l.revoked_at IS NULL AND l.expires_at > now()) AS active
                       FROM login_links l LEFT JOIN players_canonical p ON p.canonical_id = l.canonical_id
                       ORDER BY l.created_at DESC LIMIT 200""")
        rows = [dict(r) for r in cur.fetchall()]
    return {"links": rows}


@app.post("/api/auth/link")
def auth_link(token: str = Body(..., embed=True), response: Response = None):
    """Exchange a sign-in link token for a session JWT. Same session shape as the
    Discord callback; the user row is the synthetic link:<canonical_id> account,
    already linked and verified (an admin issued the link)."""
    import hashlib
    import auth as A
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    tok = (token or "").strip()
    if not tok or len(tok) > 200:
        raise HTTPException(400, "bad link")
    h = hashlib.sha256(tok.encode()).hexdigest()
    with pg() as conn:
        cur = conn.cursor()
        _ensure_login_links(cur)
        cur.execute("""SELECT canonical_id, revoked_at, expires_at < now() AS expired
                       FROM login_links WHERE token_hash=%s""", (h,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(401, "this sign-in link isn't valid")
        if row["revoked_at"]:
            raise HTTPException(401, "this sign-in link was revoked — ask an admin for a new one")
        if row["expired"]:
            raise HTTPException(401, "this sign-in link has expired — ask an admin for a new one")
        cid = row["canonical_id"]
        cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id=%s", (cid,))
        pr = cur.fetchone()
        display = (pr and pr["display_name"]) or cid
        A.ensure_users(cur)
        uid = f"link:{cid}"
        cur.execute("""INSERT INTO users (discord_id, username, global_name, avatar, canonical_id, verified, last_login)
                       VALUES (%s, %s, %s, NULL, %s, TRUE, now())
                       ON CONFLICT (discord_id) DO UPDATE SET
                           username=EXCLUDED.username, global_name=EXCLUDED.global_name,
                           canonical_id=EXCLUDED.canonical_id, last_login=now()""",
                    (uid, display, display, cid))
        cur.execute("UPDATE login_links SET last_used_at=now(), uses=uses+1 WHERE token_hash=%s", (h,))
        conn.commit()
    jwt = A.jwt_encode({"sub": uid, "name": display})
    return {"token": jwt, "canonical_id": cid, "display": display}


@app.post("/api/auth/location")
def auth_set_location(authorization: str | None = Header(default=None),
                      state: str | None = Body(default=None, embed=True),
                      city: str | None = Body(default=None, embed=True),
                      country: str | None = Body(default=None, embed=True),
                      favorite_server: str | None = Body(default=None, embed=True),
                      timezone: str | None = Body(default=None, embed=True)):
    """Save the user's location/timezone (all optional). state = US state / CA
    province / 'INTL'; timezone = IANA name (overrides location-derived tz).
    region derived (NA for US/CA states, else null)."""
    import auth as A
    u = _current_user(authorization, required=True)
    st = (state or "").strip().upper() or None
    region = ("NA" if st != "INTL" else None) if st else None
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("""UPDATE users SET state=%s, city=%s, country=%s, favorite_server=%s,
                              region=%s, timezone=%s WHERE discord_id=%s""",
                    (st, (city or "").strip()[:60] or None,
                     (country or "").strip().upper()[:2] or None,
                     (favorite_server or "").strip()[:120] or None, region,
                     (timezone or "").strip()[:64] or None, u["discord_id"]))
        conn.commit()
    return {"state": st, "city": city, "country": country, "favorite_server": favorite_server,
            "region": region, "timezone": timezone}


_DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _clean_availability(payload):
    """Validate/normalize an availability blob -> {"tz": str|None, "slots": {day:[hours]}}.
    Hours kept in 0..26 (26 = 2am next day). Empty days dropped. Returns None if
    nothing is set (so we can store SQL NULL)."""
    if not isinstance(payload, dict):
        return None
    tz = payload.get("tz")
    tz = (tz or "").strip()[:64] or None
    raw = payload.get("slots") or {}
    slots = {}
    if isinstance(raw, dict):
        for d in _DAY_KEYS:
            hrs = raw.get(d)
            if not isinstance(hrs, list):
                continue
            clean = sorted({int(h) for h in hrs if isinstance(h, (int, float)) and 0 <= int(h) <= 26})
            if clean:
                slots[d] = clean
    if not slots:
        return None
    return {"tz": tz, "slots": slots, "auto_schedule": bool(payload.get("auto_schedule"))}


@app.post("/api/auth/availability")
def auth_set_availability(authorization: str | None = Header(default=None),
                          tz: str | None = Body(default=None, embed=True),
                          slots: dict | None = Body(default=None, embed=True),
                          auto_schedule: bool = Body(default=False, embed=True)):
    """Save the current user's general weekly availability for the ladder
    scheduler. Stored in the player's own tz; days mon..sun, hours 0..26.
    auto_schedule: when true, the scheduler may auto-pick this player's match
    times from this availability (no manual pick needed)."""
    import auth as A
    u = _current_user(authorization, required=True)
    blob = _clean_availability({"tz": tz, "slots": slots, "auto_schedule": auto_schedule})
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("UPDATE users SET availability=%s WHERE discord_id=%s",
                    (json.dumps(blob) if blob else None, u["discord_id"]))
        conn.commit()
    return {"availability": blob}


_DAY_IDX = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]  # Python weekday(): Mon=0


def _slot_in_availability(iso_slot, tz, slots):
    """Is an ISO instant within a player's weekly availability grid? The grid rows
    are days mon..sun, hours 12..26 where 24/25/26 = 12a/1a/2a of the NIGHT that
    belongs to that day's row — so early-morning hours roll back onto the previous
    day's row (mirrors AvailabilityEditor.vue)."""
    from zoneinfo import ZoneInfo
    try:
        dt = datetime.fromisoformat(str(iso_slot).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(ZoneInfo(tz or "America/New_York"))
    except Exception:
        return False
    wd, h = local.weekday(), local.hour
    if h <= 2:                      # 12a/1a/2a = previous day's night block
        wd = (wd - 1) % 7; h += 24
    return h in set((slots or {}).get(_DAY_IDX[wd]) or [])


def _is_future_slot(s):
    """True if an ISO slot is still in the future — never schedule a match in the past."""
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d > datetime.now(timezone.utc)
    except Exception:
        return False


def _distinct_evenings(slots):
    """Count distinct EVENINGS among ISO slots. ET-anchored with a 6h rollback so
    the post-midnight prime-time slots (12–2am ET) count with the prior evening
    instead of inflating the day count. Used by the 2-day challenge rule
    (2026-07-15): a challenge whose offer covers <2 evenings gets a 3-day window
    and expires with no ladder movement."""
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    evenings = set()
    for s in slots or []:
        try:
            d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            evenings.add((d.astimezone(et) - timedelta(hours=6)).date())
        except Exception:
            continue
    return len(evenings)


def _auto_schedule_challenge(cur, ch):
    """For an OPEN challenge with proposed slots, auto-derive picks for any CHALLENGED
    member who opted into auto_schedule (their availability ∩ proposed), then finalize
    if every member now has picks + there's a common slot (earliest FUTURE wins).
    Mirrors the manual my-picks finalize. `ch` needs: id, challenged_id, proposed,
    picks, members. Returns the agreed ISO slot if it scheduled, else None."""
    import auth as A
    proposed = [s for s in (ch["proposed"] or []) if _is_future_slot(s)]  # never the past
    members = list(ch["members"] or [])
    if not proposed or not members:
        return None
    picks = dict(ch["picks"] or {})
    need = [m for m in members if not picks.get(m)]
    added = False
    if need:
        A.ensure_users(cur)
        cur.execute("""SELECT canonical_id, availability, timezone FROM users
                       WHERE canonical_id = ANY(%s) AND availability IS NOT NULL""", (need,))
        av = {r["canonical_id"]: r for r in cur.fetchall()}
        for m in need:
            row = av.get(m)
            blob = row["availability"] if row else None
            if not blob or not blob.get("auto_schedule"):
                continue
            tz = blob.get("tz") or (row["timezone"] if row else None)
            auto = [s for s in proposed if _slot_in_availability(s, tz, blob.get("slots") or {})]
            if auto:
                picks[m] = auto; added = True
    both = bool(members) and all(picks.get(m) for m in members)
    agreed = None
    if both:
        common = set(picks[members[0]])
        for m in members[1:]:
            common &= set(picks.get(m) or [])
        agreed = (sorted(s for s in common if _is_future_slot(s)) or [None])[0]
    if agreed:
        cur.execute("UPDATE ladder_challenges SET picks=%s, agreed_at=%s, status='scheduled' WHERE id=%s",
                    (json.dumps(picks), agreed, ch["id"]))
    elif added:
        cur.execute("UPDATE ladder_challenges SET picks=%s WHERE id=%s", (json.dumps(picks), ch["id"]))
    return agreed


@app.get("/api/auth/claim/suggestions")
def auth_claim_suggestions(authorization: str | None = Header(default=None)):
    """Fuzzy-match the user's Discord name(s) against player nicks → candidate
    profiles to pick from (option C). Falls back to the Player Search box if none
    look right (option B)."""
    u = _current_user(authorization, required=True)
    names = [n for n in {u.get("global_name"), u.get("username")} if n]
    seen, out = set(), []
    with pg() as conn:
        cur = conn.cursor()
        for n in names:
            cur.execute("""
                SELECT pc.canonical_id, pc.display_name AS display,
                       (SELECT COUNT(*) FROM players p WHERE p.canonical_id = pc.canonical_id) AS matches
                FROM players_canonical pc
                WHERE LOWER(pc.display_name) LIKE %s
                ORDER BY matches DESC LIMIT 8
            """, (f"%{n.lower()}%",))
            for r in cur.fetchall():
                if r["canonical_id"] not in seen:
                    seen.add(r["canonical_id"])
                    out.append(r)
    return {"names_tried": names, "suggestions": out[:8]}


@app.post("/api/auth/claim")
def auth_claim(authorization: str | None = Header(default=None),
               canonical_id: str = Body(..., embed=True)):
    """User picks their profile → linked IMMEDIATELY (no approval gate) so they
    can register a team in the same session. Marked verified=false for an admin's
    later background check. Records the pick in user_claims (status='self') for
    the audit trail."""
    import auth as A
    u = _current_user(authorization, required=True)
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("SELECT 1 FROM players_canonical WHERE canonical_id=%s", (canonical_id,))
        if not cur.fetchone():
            raise HTTPException(404, "no such player")
        cur.execute("UPDATE users SET canonical_id=%s, verified=FALSE WHERE discord_id=%s",
                    (canonical_id, u["discord_id"]))
        cur.execute("DELETE FROM user_claims WHERE discord_id=%s AND status IN ('pending','self')",
                    (u["discord_id"],))
        cur.execute("""INSERT INTO user_claims (discord_id, canonical_id, status, resolved_at, resolved_by)
                       VALUES (%s,%s,'self', now(), 'self') RETURNING id""",
                    (u["discord_id"], canonical_id))
        cid = cur.fetchone()["id"]
        cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id=%s", (canonical_id,))
        pr = cur.fetchone()
        conn.commit()
    try:
        import notify
        notify.ladder_signup(pr["display_name"] if pr and pr["display_name"] else canonical_id)
    except Exception:
        pass
    return {"claim_id": cid, "canonical_id": canonical_id, "status": "linked", "verified": False}


@app.get("/api/admin/claims")
def admin_claims(authorization: str | None = Header(default=None),
                 status: str = Query("pending")):
    """List account→profile claims for admin review (admin token)."""
    import auth as A
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("""
            SELECT c.id, c.discord_id, c.canonical_id, c.status, c.created_at,
                   u.username, u.global_name, u.avatar,
                   pc.display_name AS profile_display,
                   (SELECT COUNT(*) FROM players p WHERE p.canonical_id = c.canonical_id) AS profile_matches
            FROM user_claims c
            JOIN users u ON u.discord_id = c.discord_id
            LEFT JOIN players_canonical pc ON pc.canonical_id = c.canonical_id
            WHERE c.status = %s
            ORDER BY c.created_at DESC
        """, (status,))
        return {"claims": [dict(r, created_at=r["created_at"].isoformat() if r["created_at"] else None)
                           for r in cur.fetchall()]}


@app.post("/api/admin/claims/{claim_id}/resolve")
def admin_resolve_claim(claim_id: int, authorization: str | None = Header(default=None),
                        approve: bool = Body(..., embed=True)):
    """Approve (link the Discord account to the player) or reject a claim."""
    import auth as A
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("SELECT * FROM user_claims WHERE id=%s", (claim_id,))
        c = cur.fetchone()
        if not c:
            raise HTTPException(404, "claim not found")
        if c["status"] != "pending":
            raise HTTPException(409, "claim already resolved")
        new_status = "approved" if approve else "rejected"
        if approve:
            cur.execute("UPDATE users SET canonical_id=%s WHERE discord_id=%s",
                        (c["canonical_id"], c["discord_id"]))
        cur.execute("""UPDATE user_claims SET status=%s, resolved_at=now(), resolved_by='token'
                       WHERE id=%s""", (new_status, claim_id))
        conn.commit()
    return {"claim_id": claim_id, "status": new_status,
            "linked": c["canonical_id"] if approve else None}


@app.get("/api/health")
def health():
    with pg() as conn:
        v = conn.cursor()
        v.execute("SELECT count(*) AS n FROM matches")
        matches = v.fetchone()["n"]
    return {"ok": True, "matches": matches, "now": datetime.now(timezone.utc).isoformat()}


@app.get("/api/debug/ingest")
def debug_ingest(response: Response):
    """Read-only ingest health: is the sync pulling matches, and is canonicalize
    linking them? Disambiguates 'stuck profiles' (ingestion vs canonicalization).
    Aggregate counts only — safe to expose."""
    response.headers["Cache-Control"] = "no-store"
    # match_date is stored as ISO-8601 TEXT, so compare lexically against a string
    # cutoff (works for same-format ISO timestamps; avoids a text→ts cast that
    # would blow up on any odd row).
    cutoff = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT max(match_date) AS max_date, count(*) AS total FROM matches")
        a = cur.fetchone()
        cur.execute("SELECT count(*) AS n FROM matches WHERE match_date > %s", (cutoff,))
        recent = cur.fetchone()["n"]
        cur.execute("""SELECT count(*) AS n FROM players p JOIN matches m ON m.match_id=p.match_id
                       WHERE p.canonical_id IS NULL AND m.match_date > %s""", (cutoff,))
        recent_unassigned = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM players WHERE canonical_id IS NULL")
        unassigned = cur.fetchone()["n"]
    return {
        "max_match_date": a["max_date"],
        "total_matches": a["total"],
        "matches_last_4d": recent,                 # >0 → ingestion is working
        "recent_player_rows_unassigned": recent_unassigned,  # >0 → canonicalize is behind
        "total_player_rows_unassigned": unassigned,
        "now": datetime.now(timezone.utc).isoformat(),
    }


# ── Support tickets ──────────────────────────────────────────────────────────
def _ensure_support_schema(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS support_tickets (
        id           BIGSERIAL PRIMARY KEY,
        title        TEXT NOT NULL,
        area         TEXT,
        description  TEXT NOT NULL,
        email        TEXT,
        discord_id   TEXT,
        username     TEXT,
        canonical_id TEXT,
        page_url     TEXT,
        status       TEXT NOT NULL DEFAULT 'open',   -- open | in_progress | resolved
        resolution   TEXT,
        created_at   TIMESTAMPTZ DEFAULT now(),
        resolved_at  TIMESTAMPTZ
    )""")
    # Two-tier resolution: plain-English summary (shown to user + emailed) and a
    # detailed technical writeup (admin only). Plus email-delivery tracking.
    cur.execute("ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS resolution_summary TEXT")
    cur.execute("ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS resolution_detail TEXT")
    cur.execute("ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS email_status TEXT")  # null|pending|sent|failed
    # Optional screenshots attached to a ticket (client-side resized to ≤2000px).
    cur.execute("""CREATE TABLE IF NOT EXISTS support_attachments (
        id          BIGSERIAL PRIMARY KEY,
        ticket_id   BIGINT NOT NULL REFERENCES support_tickets(id) ON DELETE CASCADE,
        data        BYTEA NOT NULL,
        mime        TEXT,
        created_at  TIMESTAMPTZ DEFAULT now()
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_support_att_ticket ON support_attachments(ticket_id)")


def _parse_image_data_uri(s: str, cap: int = 2_600_000):
    """Decode a 'data:image/...;base64,...' string to (bytes, mime), size-capped.
    Returns (None, None) for empty. Raises 400/413 on bad input."""
    if not s:
        return None, None
    if not s.startswith("data:") or "," not in s:
        raise HTTPException(400, "image must be a data URI")
    head, b64 = s.split(",", 1)
    mime = head[5:].split(";")[0] or "image/png"
    if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        raise HTTPException(400, "image must be PNG/JPEG/WebP/GIF")
    try:
        raw = base64.b64decode(b64)
    except Exception:
        raise HTTPException(400, "invalid image encoding")
    if len(raw) > cap:
        raise HTTPException(413, "image too large — resize first")
    return raw, mime


def _send_resolution_email(to: str, num: int, summary: str) -> str:
    """Email the user their plain-English resolution. Uses Resend if configured
    (RESEND_API_KEY + EMAIL_FROM). Returns 'sent' | 'pending' (no provider) |
    'failed'. Never raises."""
    if not to:
        return None
    key = os.environ.get("RESEND_API_KEY")
    sender = os.environ.get("EMAIL_FROM")
    if not key or not sender:
        return "pending"   # provider not configured yet — queued for later
    body = (f"Hi,\n\nYour DeepFrag support ticket #{num} has been resolved.\n\n"
            f"{summary}\n\nThanks for the report — it helped.\n\n— DeepFrag")
    try:
        import urllib.request
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=json.dumps({"from": sender, "to": [to],
                             "subject": f"Your DeepFrag ticket #{num} is resolved", "text": body}).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return "sent" if 200 <= r.status < 300 else "failed"
    except Exception:
        return "failed"


@app.post("/api/support/ticket")
def support_create(authorization: str | None = Header(default=None),
                   title: str = Body(..., embed=True),
                   area: str | None = Body(default=None, embed=True),
                   description: str = Body(..., embed=True),
                   email: str | None = Body(default=None, embed=True),
                   page_url: str | None = Body(default=None, embed=True),
                   images: list | None = Body(default=None, embed=True)):
    """Submit a support ticket. No sign-in required; if signed in, the user's
    Discord/profile is attached. Optional `images` = up to 3 data-URI screenshots
    (resized client-side). Returns the sequential ticket number."""
    if not title.strip() or not description.strip():
        raise HTTPException(400, "title and description are required")
    u = _current_user(authorization, required=False)  # optional
    shots = [s for s in (images or []) if s][:3]      # cap at 3
    with pg() as conn:
        cur = conn.cursor()
        _ensure_support_schema(cur)
        cur.execute("""INSERT INTO support_tickets
                       (title, area, description, email, discord_id, username, canonical_id, page_url)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (title.strip()[:200], (area or "").strip()[:60] or None, description.strip()[:5000],
                     (email or "").strip()[:120] or None,
                     u.get("discord_id") if u else None,
                     (u.get("global_name") or u.get("username")) if u else None,
                     u.get("canonical_id") if u else None,
                     (page_url or "").strip()[:300] or None))
        num = cur.fetchone()["id"]
        for s in shots:
            raw, mime = _parse_image_data_uri(s)
            if raw:
                cur.execute("INSERT INTO support_attachments (ticket_id, data, mime) VALUES (%s,%s,%s)",
                            (num, psycopg2.Binary(raw), mime))
        conn.commit()
    try:
        import notify
        # NEVER send the submitter's email (PII) to Discord. Use the Discord
        # display name when logged in; otherwise a non-PII placeholder that just
        # signals an email is on file (admins read the actual address in the panel).
        if u:
            who = u.get("global_name") or u.get("username")
        else:
            who = "anonymous (email on file)" if email else "anonymous"
        notify.support_ticket(num, area, title.strip(), who)
    except Exception:
        pass
    return {"ticket": num, "status": "open"}


def _attach_map(cur, ticket_ids):
    """{ticket_id: [attachment_id, ...]} for the given tickets (ordered)."""
    out = {}
    if not ticket_ids:
        return out
    cur.execute("""SELECT id, ticket_id FROM support_attachments
                   WHERE ticket_id = ANY(%s) ORDER BY id""", (list(ticket_ids),))
    for r in cur.fetchall():
        out.setdefault(r["ticket_id"], []).append(r["id"])
    return out


@app.get("/api/admin/support/attachment/{att_id}")
def support_attachment(att_id: int, authorization: str | None = Header(default=None)):
    """Serve a ticket screenshot. Visible to god admins (SYNC_SECRET) and ladder
    admins (is_admin) — same gate as the read-only ladder support view."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ensure_support_schema(cur)
        cur.execute("SELECT data, mime FROM support_attachments WHERE id=%s", (att_id,))
        row = cur.fetchone()
    if not row or not row["data"]:
        raise HTTPException(404, "not found")
    return Response(content=bytes(row["data"]), media_type=row["mime"] or "image/png",
                    headers={"Cache-Control": "private, max-age=600"})


@app.get("/api/admin/support/tickets")
def admin_support_list(authorization: str | None = Header(default=None),
                       status: str = Query("all")):
    """All support tickets (admin)."""
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ensure_support_schema(cur)
        if status and status != "all":
            cur.execute("SELECT * FROM support_tickets WHERE status=%s ORDER BY created_at DESC", (status,))
        else:
            cur.execute("SELECT * FROM support_tickets ORDER BY (status='resolved'), created_at DESC")
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            for k in ("created_at", "resolved_at"):
                if d.get(k) and hasattr(d[k], "isoformat"):
                    d[k] = d[k].isoformat()
            rows.append(d)
        att = _attach_map(cur, [r["id"] for r in rows])
        for d in rows:
            d["attachments"] = att.get(d["id"], [])
    return {"tickets": rows}


@app.get("/api/admin/ladder/support")
def ladder_admin_support(authorization: str | None = Header(default=None)):
    """Ladder-area support tickets, read-only, for ladder admins (Nin/Bance/Cronus)
    to monitor. They can't resolve here — that's the god panel — but they get the
    history."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ensure_support_schema(cur)
        cur.execute("""SELECT id, title, area, description, username, email, status,
                              resolution_summary, created_at, resolved_at
                       FROM support_tickets WHERE area ILIKE '%ladder%'
                       ORDER BY (status='resolved'), created_at DESC""")
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            for k in ("created_at", "resolved_at"):
                if d.get(k) and hasattr(d[k], "isoformat"):
                    d[k] = d[k].isoformat()
            rows.append(d)
        att = _attach_map(cur, [r["id"] for r in rows])
        for d in rows:
            d["attachments"] = att.get(d["id"], [])
    return {"tickets": rows}


@app.post("/api/admin/support/tickets/{ticket_id}/status")
def admin_support_status(ticket_id: int, authorization: str | None = Header(default=None),
                         status: str = Body(..., embed=True),
                         resolution_summary: str | None = Body(default=None, embed=True),
                         resolution_detail: str | None = Body(default=None, embed=True)):
    """Update a ticket (admin). On 'resolved', store the plain-English summary
    (user-facing/email) + the detailed technical writeup (admin), and — if the
    reporter left an email — send/queue the summary to them."""
    _check_admin_auth(authorization)
    if status not in ("open", "in_progress", "resolved"):
        raise HTTPException(400, "bad status")
    with pg() as conn:
        cur = conn.cursor()
        _ensure_support_schema(cur)
        cur.execute("""UPDATE support_tickets
                       SET status=%s,
                           resolution_summary=COALESCE(%s, resolution_summary),
                           resolution_detail=COALESCE(%s, resolution_detail),
                           resolved_at = CASE WHEN %s='resolved' THEN now() ELSE resolved_at END
                       WHERE id=%s RETURNING id, status, email, resolution_summary""",
                    (status, resolution_summary, resolution_detail, status, ticket_id))
        row = cur.fetchone()
        if not row:
            conn.commit()
            raise HTTPException(404, "ticket not found")
        email_status = None
        if status == "resolved" and row["email"] and row["resolution_summary"]:
            email_status = _send_resolution_email(row["email"], row["id"], row["resolution_summary"])
            cur.execute("UPDATE support_tickets SET email_status=%s WHERE id=%s", (email_status, ticket_id))
        conn.commit()
    return {"id": row["id"], "status": row["status"], "email_status": email_status}


# ── Ladder cron tick: reminders + forfeit clock ──────────────────────────────
_LADDER_MODE_CACHE: dict = {}


def _duel() -> bool:
    """True when this request is acting on the 1v1 ladder (per _notify_route) — error
    text then says 'player' / 'you' instead of 'team'."""
    import notify
    return notify.current_route() == "1on1"


def _unit(plural: bool = False) -> str:
    import notify
    return notify.unit(plural)


def _notify_route(cur, ladder_id=None, challenge_id=None, team_id=None):
    """Point this request's Discord posts at the right channel: the 1v1 ladder has its
    own (notify.ROUTES). Resolve the ladder from a challenge or team id when that's all
    the handler has. Never raises — a routing miss just means the default channel."""
    import notify
    try:
        if ladder_id is None and challenge_id is not None:
            cur.execute("SELECT ladder_id FROM ladder_challenges WHERE id=%s", (challenge_id,))
            r = cur.fetchone(); ladder_id = r and r["ladder_id"]
        if ladder_id is None and team_id is not None:
            cur.execute("SELECT ladder_id FROM ladder_teams WHERE id=%s", (team_id,))
            r = cur.fetchone(); ladder_id = r and r["ladder_id"]
        if ladder_id is None:
            notify.set_route(None); return
        mode = _LADDER_MODE_CACHE.get(ladder_id)
        if mode is None:
            cur.execute("SELECT mode, team_size FROM ladders WHERE id=%s", (ladder_id,))
            r = cur.fetchone()
            mode = (r and (r["mode"] or ("1on1" if int(r["team_size"] or 2) == 1 else "2on2"))) or "2on2"
            _LADDER_MODE_CACHE[ladder_id] = mode
        notify.set_route(mode)
    except Exception:
        pass


def _ladder_tick(cur):
    """Runs the tick with per-row channel routing, and clears the route afterwards so a
    scheduler thread never carries a ladder's channel into unrelated posts."""
    import notify
    try:
        return _ladder_tick_inner(cur)
    finally:
        notify.set_route(None)


def _ladder_tick_inner(cur):
    """Fire upcoming-match reminders (24h out, starting soon) and flag overdue
    challenges. Idempotent via per-challenge fired-once flags. Returns counts."""
    import ladder as _ladder
    import notify
    _ladder.ensure_schema(cur)
    now = datetime.now(timezone.utc)
    counts = {"reminded_1h": 0, "reminded_10m": 0, "overdue": 0, "bo3_normalized": 0,
              "auto_resolved": 0, "nudged_3d": 0, "auto_forfeited": 0}



    # Self-heal: enforce Bo3-only. A match's maps = the DECISIVE set up to the
    # clinching 2nd win; games after that are "for fun" and don't count. Trim
    # them, recompute score/winner/hub_game_ids, and set played_at to the last
    # DECISIVE game's end (drives the loss cooldown). Idempotent.
    cur.execute("SELECT id, maps, team_a_id, team_b_id, score_a, score_b, winner_id, hub_game_ids FROM ladder_matches")
    for r in cur.fetchall():
        maps = list(r["maps"] or [])
        if not maps:
            continue
        aw = bw = 0
        cut = len(maps)
        for i, mp in enumerate(maps):
            a, b = mp.get("a_frags"), mp.get("b_frags")
            if a is None or b is None:
                continue
            if a > b:
                aw += 1
            elif b > a:
                bw += 1
            if aw == 2 or bw == 2:
                cut = i + 1
                break
        decisive = maps[:cut]
        na = sum(1 for mp in decisive if (mp.get("a_frags") or 0) > (mp.get("b_frags") or 0))
        nb = sum(1 for mp in decisive if (mp.get("b_frags") or 0) > (mp.get("a_frags") or 0))
        winner = r["team_a_id"] if na > nb else r["team_b_id"] if nb > na else r["winner_id"]
        hub_ids = [mp.get("hub_game_id") for mp in decisive if mp.get("hub_game_id")]
        pa = None
        if hub_ids:
            cur.execute("SELECT max(match_date) AS m FROM matches WHERE hub_game_id = ANY(%s)",
                        ([int(x) for x in hub_ids],))
            mm = cur.fetchone()
            pa = mm["m"] if mm and mm["m"] else None
        # Only write if something actually changed (trim or score or played_at).
        cur.execute("""UPDATE ladder_matches
                       SET maps=%s, score_a=%s, score_b=%s, winner_id=%s, hub_game_ids=%s,
                           played_at=COALESCE(%s::timestamptz, played_at)
                       WHERE id=%s AND (
                         jsonb_array_length(maps) <> %s OR score_a IS DISTINCT FROM %s
                         OR score_b IS DISTINCT FROM %s
                         OR (%s::timestamptz IS NOT NULL AND played_at IS DISTINCT FROM %s::timestamptz))""",
                    (json.dumps(decisive), na, nb, winner, json.dumps(hub_ids), pa,
                     r["id"], len(decisive), na, nb, pa, pa))
        counts["bo3_normalized"] += cur.rowcount

    # ── AUTO-RESOLVE: scheduled challenges whose decisive Bo3 is complete ──────
    # Same detection the admin has been accepting (proven over the first matches),
    # now run unattended. Gated per-ladder by rules.auto_resolve (default ON). A
    # Discord result post fires for every auto-resolution so it stays auditable.
    # status='open' included since 2026-08-02: teams that agree off-platform and
    # just play (never picking a slot) still get their bo3 detected + resolved —
    # window for those is creation -> deadline, guarded by the exact-roster gate.
    cur.execute("""SELECT c.id, c.ladder_id, c.challenger_id, c.challenged_id, c.agreed_at,
                          c.deadline, c.created_at, c.flagged_review,
                          ca.members AS a_members, cd.members AS b_members, l.rules AS rules
                   FROM ladder_challenges c
                   JOIN ladder_teams ca ON ca.id=c.challenger_id
                   JOIN ladder_teams cd ON cd.id=c.challenged_id
                   JOIN ladders l ON l.id=c.ladder_id
                   WHERE c.status IN ('scheduled','open')""")
    for ch in cur.fetchall():
        _notify_route(cur, ladder_id=ch.get("ladder_id"))
        if not (ch["rules"] or {}).get("auto_resolve", True):
            continue
        det = _detect_bo3(cur, list(ch["a_members"] or []), list(ch["b_members"] or []), ch.get("agreed_at"), ch.get("deadline"), ch.get("created_at"),
                          challenge_id=ch["id"], ladder_id=ch.get("ladder_id"))
        if not det["complete"]:
            continue
        # SAFETY GATE: only auto-resolve when EVERY decisive game had all four
        # rostered players matched. If a player's in-game name didn't canonicalize
        # to their roster id, their frags are silently undercounted → wrong winner
        # (the WoD/SD bug). In that case DON'T auto-resolve — flag once for an
        # admin to fix the roster + report manually.
        if not det.get("full_match"):
            if not ch.get("flagged_review"):   # post the warning once, not every tick
                try:
                    bad = [f"{d['map']} (matched {d['a_n']}v{d['b_n']})" for d in det["decisive"] if not d["full"]]
                    notify.send(content=(f"⚠️ **Needs manual review** — {_team_label(cur, ch['challenger_id'])} vs "
                                         f"{_team_label(cur, ch['challenged_id'])}: the series looks complete but not all {2*det.get('team_size', 2)} "
                                         f"players matched in: {', '.join(bad)}. A roster id is likely wrong "
                                         f"(an in-game name didn't link to a profile) — fix the roster, then re-resolve. "
                                         f"Auto-resolve skipped."))
                except Exception:
                    pass
                cur.execute("UPDATE ladder_challenges SET flagged_review=TRUE WHERE id=%s", (ch["id"],))
                counts["flagged_review"] = counts.get("flagged_review", 0) + 1
            continue
        # Settle guard: clinching game must have ended >10 min ago, so every
        # decisive game is ingested (don't resolve a series still uploading).
        try:
            lastp = datetime.fromisoformat(str(det["last_played"]).replace("Z", "+00:00"))
            if lastp.tzinfo is None:
                lastp = lastp.replace(tzinfo=timezone.utc)
            if (now - lastp).total_seconds() < 600:
                continue
        except Exception:
            pass
        maps = [{"map": d["map"], "a_frags": d["a_frags"], "b_frags": d["b_frags"],
                 "hub_game_id": d["hub_game_id"]} for d in det["decisive"]]
        aw, bw = det["aw"], det["bw"]
        winner_id = ch["challenger_id"] if aw > bw else ch["challenged_id"]
        loser_id = ch["challenged_id"] if winner_id == ch["challenger_id"] else ch["challenger_id"]
        hub_ids = [m["hub_game_id"] for m in maps if m.get("hub_game_id")]
        pa = None
        if hub_ids:
            cur.execute("SELECT max(match_date) AS m FROM matches WHERE hub_game_id = ANY(%s)",
                        ([int(x) for x in hub_ids],))
            mm = cur.fetchone()
            pa = mm["m"] if mm and mm["m"] else None
        cur.execute("""INSERT INTO ladder_matches
                       (ladder_id, challenge_id, team_a_id, team_b_id, maps, score_a, score_b, winner_id, hub_game_ids, played_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, COALESCE(%s::timestamptz, now())) RETURNING id""",
                    (ch["ladder_id"], ch["id"], ch["challenger_id"], ch["challenged_id"],
                     json.dumps(maps), aw, bw, winner_id, json.dumps(hub_ids), pa))
        match_id = cur.fetchone()["id"]
        moves = {}
        if winner_id == ch["challenger_id"]:
            moves = _ladder.apply_win(cur, ch["ladder_id"], ch["challenger_id"], ch["challenged_id"], match_id)
        cur.execute("UPDATE ladder_challenges SET status='played', resolved_at=now() WHERE id=%s", (ch["id"],))
        counts["auto_resolved"] += 1
        _notify_result(cur, ch["challenger_id"], ch["challenged_id"], winner_id, maps, aw, bw, moves, match_id=match_id)

    # ── AUTO-SCHEDULE: finalize OPEN challenges where a challenged player opted into
    # auto_schedule and is free at a mutually-common proposed slot (no manual pick) ──
    counts.setdefault("auto_scheduled_avail", 0)
    cur.execute("""SELECT c.id, c.ladder_id, c.challenger_id, c.challenged_id, c.proposed, c.picks,
                          cd.members AS members
                   FROM ladder_challenges c
                   JOIN ladder_teams cd ON cd.id=c.challenged_id
                   WHERE c.status='open'
                     AND jsonb_array_length(COALESCE(c.proposed,'[]'::jsonb)) > 0""")
    for r in cur.fetchall():
        _notify_route(cur, ladder_id=r.get("ladder_id"))
        try:
            agreed = _auto_schedule_challenge(cur, r)
        except Exception:
            agreed = None
        if agreed:
            cn, cp = _team_np(cur, r["challenger_id"]); dn, dp = _team_np(cur, r["challenged_id"])
            try:
                notify.game_scheduled(cn, cp, dn, dp, agreed, None, challenge_id=r["id"])
            except Exception:
                pass
            counts["auto_scheduled_avail"] += 1

    # Scheduled matches → reminders. Two tiers: ~1 hour out and ~10 minutes out.
    # Windows are sized so the */5 cron always lands at least one tick inside them
    # before kickoff; per-challenge fired-once flags prevent repeats.
    cur.execute("""SELECT c.id, c.ladder_id, c.challenger_id, c.challenged_id, c.agreed_at, c.server,
                          c.reminded_soon, c.reminded_10m, ca.name AS a, cd.name AS b
                   FROM ladder_challenges c
                   JOIN ladder_teams ca ON ca.id=c.challenger_id
                   JOIN ladder_teams cd ON cd.id=c.challenged_id
                   WHERE c.status='scheduled' AND c.agreed_at IS NOT NULL
                     AND c.agreed_at > now() - interval '1 hour'""")
    for r in cur.fetchall():
        _notify_route(cur, ladder_id=r.get("ladder_id"))
        d = r["agreed_at"] - now
        cn, cp = _team_np(cur, r["challenger_id"]); dn, dp = _team_np(cur, r["challenged_id"])
        if not r["reminded_soon"] and timedelta(minutes=12) < d <= timedelta(minutes=70):
            notify.match_reminder(cn, cp, dn, dp, r["agreed_at"].isoformat(), r["server"], kind="1h", challenge_id=r["id"])
            cur.execute("UPDATE ladder_challenges SET reminded_soon=TRUE WHERE id=%s", (r["id"],))
            counts["reminded_1h"] += 1
        if not r["reminded_10m"] and timedelta(0) < d <= timedelta(minutes=12):
            notify.match_reminder(cn, cp, dn, dp, r["agreed_at"].isoformat(), r["server"], kind="10m", challenge_id=r["id"])
            cur.execute("UPDATE ladder_challenges SET reminded_10m=TRUE WHERE id=%s", (r["id"],))
            counts["reminded_10m"] += 1

    # ── 3-day nudge: still-unscheduled challenges. Turn-aware (mirrors
    # Scheduler.vue): no proposed slots yet → the CHALLENGER owes availability;
    # slots posted → the CHALLENGED players owe picks. Blaming the challenged
    # team unconditionally was wrong (2026-07-15 cucked/SD confusion). Forfeit
    # is admin-decided since 2026-06-24, so say "risk", not "auto-forfeit".
    cur.execute("""SELECT c.id, c.ladder_id, c.challenger_id, c.challenged_id, c.deadline, c.proposed,
                          c.proposed_by, ca.name AS a, cd.name AS b
                   FROM ladder_challenges c
                   JOIN ladder_teams ca ON ca.id=c.challenger_id
                   JOIN ladder_teams cd ON cd.id=c.challenged_id
                   WHERE c.status='open' AND NOT c.reminded_unsched_3d
                     AND c.created_at < now() - interval '3 days' AND c.deadline > now()""")
    for r in cur.fetchall():
        _notify_route(cur, ladder_id=r.get("ladder_id"))
        try:
            dl = r["deadline"].astimezone(timezone.utc) if r["deadline"] else None
            left = f"<t:{int(dl.timestamp())}:R>" if dl else "soon"
            cl, cd = _team_label(cur, r["challenger_id"]), _team_label(cur, r["challenged_id"])
            offered = r["proposed"] or []
            # The side that did NOT post the offer on the table is the one to pick
            # (2026-11-11: this always named the challenged side, even for its own offer).
            by_cl = r.get("proposed_by") != r["challenged_id"]
            poster, picker = (cl, cd) if by_cl else (cd, cl)
            if not offered:
                msg = f"⏳ {cl} vs {cd}: no times posted yet — either {notify.unit()} can post them. Deadline {left}."
            elif not any(_is_future_slot(s) for s in offered):
                msg = (f"⏳ {cl} vs {cd}: every time {notify._name(poster)} offered has passed — "
                       f"{notify._name(picker)}, post new times. Deadline {left}.")
            else:
                msg = (f"⏳ {picker}: pick one of {notify._name(poster)}'s offered times — deadline {left}, "
                       f"or risk a forfeit.")
            notify.send(content=msg)
        except Exception:
            pass
        cur.execute("UPDATE ladder_challenges SET reminded_unsched_3d=TRUE WHERE id=%s", (r["id"],))
        counts["nudged_3d"] += 1

    # ── 7-day deadline on UNSCHEDULED challenges → NOTIFY ADMINS for a manual
    # determination (no automatic ladder movement). Default is notify-only
    # (rules.auto_forfeit defaults FALSE as of 2026-06-24) — auto-forfeit was
    # causing wrong swaps (e.g. forfeiting a team that actually played but whose
    # demos hadn't fully canonicalized yet). Admins decide on /ladder/admin via the
    # Forfeit / Report / Reschedule / Cancel buttons. A ladder can still opt INTO
    # automatic forfeits by explicitly setting rules.auto_forfeit = true.
    cur.execute("""SELECT c.id, c.ladder_id, c.challenger_id, c.challenged_id, c.deadline,
                          c.agreed_at, c.created_at,
                          c.overdue_flagged, c.proposed, c.proposed_by, c.proposed_at,
                          l.rules, ca.name AS a, cd.name AS b,
                          ca.members AS a_members, cd.members AS b_members
                   FROM ladder_challenges c
                   JOIN ladder_teams ca ON ca.id=c.challenger_id
                   JOIN ladder_teams cd ON cd.id=c.challenged_id
                   JOIN ladders l ON l.id=c.ladder_id
                   WHERE c.status='open' AND c.deadline < now()""")
    for r in cur.fetchall():
        _notify_route(cur, ladder_id=r.get("ladder_id"))
        # Race guard (2026-08-02): if a complete bo3 between the exact rosters
        # already exists in the window, the match WAS played — let the resolver
        # record it (this tick or the next, once settled) instead of
        # cancelling/forfeiting a played challenge at the deadline.
        try:
            pend = _detect_bo3(cur, list(r["a_members"] or []), list(r["b_members"] or []),
                               r.get("agreed_at"), r.get("deadline"), r.get("created_at"), challenge_id=r["id"], ladder_id=r.get("ladder_id"))
            if pend["complete"] and pend["full_match"]:
                continue
        except Exception:
            pass
        # 2-day rule (2026-07-15): if the offer on the table covers <2 distinct
        # evenings, the expired challenge is auto-CANCELLED with no ladder
        # movement — a single take-it-or-leave-it time can't earn a forfeit.
        if _distinct_evenings(r["proposed"] or []) < 2:
            cur.execute("UPDATE ladder_challenges SET status='cancelled', resolved_at=now() WHERE id=%s",
                        (r["id"],))
            counts["expired_short"] = counts.get("expired_short", 0) + 1
            try:
                notify.send(content=(f"⌛ {_team_label(cur, r['challenger_id'])} vs "
                                     f"{_team_label(cur, r['challenged_id'])} expired — times were offered on "
                                     f"one day only. Cancelled, no ladder movement."))
            except Exception:
                pass
            continue
        if not (r["rules"] or {}).get("auto_forfeit", False):
            if not r["overdue_flagged"]:
                notify.challenge_overdue(_team_label(cur, r["challenger_id"]), _team_label(cur, r["challenged_id"]),
                                         r["deadline"].isoformat() if r["deadline"] else None, challenge_id=r["id"])
                cur.execute("UPDATE ladder_challenges SET overdue_flagged=TRUE WHERE id=%s", (r["id"],))
                counts["overdue"] += 1
            continue
        # Auto-forfeit only punishes the CHALLENGED team for sitting on a valid
        # offer. If the current offer was posted BY the challenged team (either-
        # team proposals, 2026-07-15), the CHALLENGER is the one stalling — that
        # cancels with no movement instead of forfeiting the active party.
        if r.get("proposed_by") == r["challenged_id"]:
            cur.execute("UPDATE ladder_challenges SET status='cancelled', resolved_at=now() WHERE id=%s",
                        (r["id"],))
            counts["expired_challenger_stall"] = counts.get("expired_challenger_stall", 0) + 1
            try:
                cl_x, cd_x = _team_label(cur, r['challenger_id']), _team_label(cur, r['challenged_id'])
                notify.send(content=(f"⌛ {cl_x} vs {cd_x} expired — {notify._name(cl_x)} never picked one of "
                                     f"{notify._name(cd_x)}'s times. Cancelled, no ladder movement."))
            except Exception:
                pass
            continue
        # Minimum-offer window (2026-09-06, ch71 post-mortem): a forfeit needs the
        # challenger's offer to have been on the table for at least
        # rules.min_offer_hours (default 48) before the deadline. Otherwise a
        # challenger can sit on the challenged team's counter-offer for days,
        # re-post hours before the deadline, and flip the blame. Legacy rows
        # (no proposed_at) fall back to created_at — the original opening offer.
        offered_at = r.get("proposed_at") or r.get("created_at")
        min_hours = (r["rules"] or {}).get("min_offer_hours", 48)
        if r.get("deadline") and offered_at and (r["deadline"] - offered_at) < timedelta(hours=min_hours):
            cur.execute("UPDATE ladder_challenges SET status='cancelled', resolved_at=now() WHERE id=%s",
                        (r["id"],))
            counts["expired_late_offer"] = counts.get("expired_late_offer", 0) + 1
            try:
                notify.send(content=(f"⌛ {_team_label(cur, r['challenger_id'])} vs "
                                     f"{_team_label(cur, r['challenged_id'])} expired — times were offered less "
                                     f"than {min_hours}h before the deadline. Cancelled, no ladder movement."))
            except Exception:
                pass
            continue
        moves = _ladder.apply_win(cur, r["ladder_id"], r["challenger_id"], r["challenged_id"])
        cur.execute("UPDATE ladder_challenges SET status='forfeited', resolved_at=now() WHERE id=%s", (r["id"],))
        counts["auto_forfeited"] += 1
        try:
            all_ids = list({r["challenger_id"], r["challenged_id"], *moves.keys()})
            cur.execute("SELECT id, name FROM ladder_teams WHERE id = ANY(%s)", (all_ids,))
            names = {x["id"]: x["name"] for x in cur.fetchall()}
            new_koth = next((tid for tid, rk in moves.items() if rk == 1), None)
            movement = None
            if moves:
                parts = []
                wr = moves.get(r["challenger_id"])
                if wr is not None:
                    parts.append(f"📈 **{names.get(r['challenger_id'])}** moved up to #{wr} on the KOTH ladder")
                for tid, rk in moves.items():
                    if tid == r["challenger_id"]:
                        continue
                    parts.append(f"{'⬇️' if tid == r['challenged_id'] else '↘️'} **{names.get(tid, tid)}** → #{rk}")
                movement = "\n".join(parts)
            notify.send(content=(f"🏳️ {_team_label(cur, r['challenged_id'])} didn't schedule in time — **forfeit**. "
                                 f"{_team_label(cur, r['challenger_id'])} takes the spot."
                                 + (f"\n{movement}" if movement else "")))
            if new_koth:
                notify.koth_changed(_team_label(cur, new_koth))
        except Exception:
            pass

    # ── PENDING MATCH REPORTS: submitted before the games were ingested (the
    # 2h sync). Retry each; cancel reports whose challenge got resolved some
    # other way or that have sat pending past any plausible ingest delay. ──
    counts.setdefault("reports_recorded", 0)
    counts.setdefault("reports_flagged", 0)
    cur.execute("""SELECT r.id AS report_id, r.game_ids, r.reporter, r.created_at AS reported_at,
                          c.id, c.ladder_id, c.challenger_id, c.challenged_id, c.status,
                          c.agreed_at, c.deadline, c.created_at, c.flagged_review,
                          ca.members AS a_members, cd.members AS b_members
                   FROM ladder_match_reports r
                   JOIN ladder_challenges c ON c.id = r.challenge_id
                   JOIN ladder_teams ca ON ca.id=c.challenger_id
                   JOIN ladder_teams cd ON cd.id=c.challenged_id
                   WHERE r.status='pending'""")
    for rp in cur.fetchall():
        _notify_route(cur, ladder_id=rp.get("ladder_id"))
        if rp["status"] not in ("open", "scheduled"):
            cur.execute("UPDATE ladder_match_reports SET status='cancelled', resolved_at=now() WHERE id=%s",
                        (rp["report_id"],))
            continue
        try:
            _ingest_hub_games(game_ids=[int(g) for g in (rp["game_ids"] or [])])
            outcome, _payload = _try_report_games(cur, rp, [int(g) for g in (rp["game_ids"] or [])],
                                                  rp.get("reporter"))
        except HTTPException:
            # Input became invalid on retry (e.g. games landed outside the
            # window) — cancel rather than retry forever.
            cur.execute("UPDATE ladder_match_reports SET status='cancelled', resolved_at=now() WHERE id=%s",
                        (rp["report_id"],))
            continue
        except Exception:
            continue
        if outcome == "pending":
            # Still not ingested. Give up after 3 days — the sync cycle is 2h,
            # so by then the IDs are simply wrong.
            try:
                if rp["reported_at"] < datetime.now(timezone.utc) - timedelta(days=3):
                    cur.execute("UPDATE ladder_match_reports SET status='cancelled', resolved_at=now() WHERE id=%s",
                                (rp["report_id"],))
            except Exception:
                pass
            continue
        cur.execute("UPDATE ladder_match_reports SET status=%s, resolved_at=now() WHERE id=%s",
                    (outcome, rp["report_id"]))
        counts["reports_recorded" if outcome == "recorded" else "reports_flagged"] += 1
    return counts


@app.post("/api/cron/ladder-tick")
def cron_ladder_tick(authorization: str | None = Header(default=None)):
    """Cloud Scheduler hits this every 5 minutes. Auth: SYNC_SECRET or CRON_SECRET."""
    expected = {os.environ.get("SYNC_SECRET"), os.environ.get("CRON_SECRET")} - {None, ""}
    if not expected or (authorization or "").removeprefix("Bearer ") not in expected:
        raise HTTPException(401, "bad cron token")
    with pg() as conn:
        cur = conn.cursor()
        counts = _ladder_tick(cur)
        conn.commit()
    # after the ladder work, with no connection held: score a few new duels for the Stats tab
    from training import kovaaks_tick
    return {"ok": True, **counts, "stats": _stats_catchup(), "kovaaks": kovaaks_tick()}


def _team_np(cur, team_id):
    """(name, ping) for a team — name + its players @-mentioned, for the 2-line
    'name vs name / pings vs pings' announce style."""
    cur.execute("SELECT name FROM ladder_teams WHERE id=%s", (team_id,))
    r = cur.fetchone()
    return ((r and r["name"]) or f"#{team_id}", _team_mentions(cur, team_id))


def _digest_content(cur, ladder_id=None):
    """Daily digest as an aligned monospace table (clean to scan; no @pings — code
    blocks don't notify, which is fine for an overview; the day-of reminders ping)."""
    from zoneinfo import ZoneInfo
    cur.execute("""SELECT challenger_id, challenged_id, agreed_at, server
                   FROM ladder_challenges
                   WHERE status='scheduled' AND agreed_at IS NOT NULL AND agreed_at > now()
                     AND (%s::bigint IS NULL OR ladder_id = %s)
                   ORDER BY agreed_at""", (ladder_id, ladder_id))
    rows = cur.fetchall()
    if not rows:
        return "📅 No matches currently scheduled."

    def nm(tid):
        cur.execute("SELECT name FROM ladder_teams WHERE id=%s", (tid,))
        r = cur.fetchone()
        n = (r and r["name"]) or f"#{tid}"
        return n if len(n) <= 16 else n[:15] + "…"

    items = []
    for r in rows:
        try:
            et = r["agreed_at"].astimezone(ZoneInfo("America/New_York"))
            when = et.strftime("%a %b %-d  %-I:%M%p").replace("AM", "am").replace("PM", "pm")
        except Exception:
            when = str(r["agreed_at"])[:16]
        items.append((when, nm(r["challenger_id"]), nm(r["challenged_id"]), r["server"] or ""))
    cw = max(len(i[1]) for i in items)
    dw = max(len(i[2]) for i in items)
    lines = [f"{w}   {c:<{cw}} vs {d:<{dw}}   {s}".rstrip() for (w, c, d, s) in items]
    return "📅 **Upcoming scheduled matches**\n```\n" + "\n".join(lines) + "\n```"


@app.post("/api/cron/ladder-digest")
def cron_ladder_digest(authorization: str | None = Header(default=None)):
    """Daily upcoming-matches digest (Cloud Scheduler, 10am ET). Auth: SYNC/CRON secret."""
    expected = {os.environ.get("SYNC_SECRET"), os.environ.get("CRON_SECRET")} - {None, ""}
    if not expected or (authorization or "").removeprefix("Bearer ") not in expected:
        raise HTTPException(401, "bad cron token")
    import notify
    posted = 0
    with pg() as conn:
        cur = conn.cursor()
        # one digest per active ladder, each routed to that ladder's channel
        cur.execute("SELECT id FROM ladders WHERE status='active' ORDER BY id")
        for lid in [r["id"] for r in cur.fetchall()]:
            content = _digest_content(cur, lid)
            _notify_route(cur, ladder_id=lid)
            notify.send(content=content)
            posted += 1 if "```" in content else 0
    notify.set_route(None)
    return {"posted": posted}


@app.post("/api/admin/ladder/challenge/{challenge_id}/notify-scheduled")
def admin_ladder_notify_scheduled(challenge_id: int, authorization: str | None = Header(default=None)):
    """(Re)post the 'game scheduled' notice for one challenge in the new format."""
    _check_ladder_admin(authorization)
    import notify
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT challenger_id, challenged_id, agreed_at, server FROM ladder_challenges WHERE id=%s",
                    (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        cn, cp = _team_np(cur, ch["challenger_id"]); dn, dp = _team_np(cur, ch["challenged_id"])
        notify.game_scheduled(cn, cp, dn, dp,
                              ch["agreed_at"].isoformat() if ch["agreed_at"] else None, ch["server"],
                              challenge_id=challenge_id)
    return {"notified": challenge_id}


def _evaluate_freshness(conn):
    """Data-freshness watchdog core: flag stale ingestion / behind canonicalize,
    alert to Discord (throttled 3h via monitor_state). Staleness alerts only
    after 24h (quiet/dmm4-only nights are normal). Returns a verdict dict.
    Called by the cron endpoint AND at the end of every 2h sync."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=4)).isoformat()
    cur = conn.cursor()
    cur.execute("CREATE TABLE IF NOT EXISTS monitor_state (key TEXT PRIMARY KEY, value TEXT)")
    cur.execute("SELECT max(match_date) AS m FROM matches")
    maxd = cur.fetchone()["m"]
    cur.execute("""SELECT count(*) AS n FROM players p JOIN matches m ON m.match_id=p.match_id
                   WHERE p.canonical_id IS NULL AND m.match_date > %s""", (cutoff,))
    unassigned = cur.fetchone()["n"]
    stale_hours = None
    if maxd:
        try:
            dt = datetime.fromisoformat(str(maxd).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            stale_hours = round((now - dt).total_seconds() / 3600, 1)
        except Exception:
            pass
    problems = []
    # 24h minimum before a staleness alert (Peter, 2026-08-20): quiet nights are
    # normal — the fleet regularly hosts povdmm4/hammer sessions the hub doesn't
    # ingest, so short gaps are content, not failure. stale_hours=None (no
    # matches readable at all) still alerts immediately — that's a broken DB,
    # not a quiet server.
    if stale_hours is None or stale_hours > 24:
        problems.append(f"newest match is {stale_hours if stale_hours is not None else '?'}h old — ingestion may be stalled")
    if unassigned > 200:
        problems.append(f"{unassigned} recent player rows have no profile link — canonicalize may be stalled")
    alerted = False
    if problems:  # throttle: alert at most once every 3h while unhealthy
        cur.execute("SELECT value FROM monitor_state WHERE key='last_health_alert'")
        row = cur.fetchone()
        last = None
        if row and row["value"]:
            try:
                last = datetime.fromisoformat(row["value"])
            except Exception:
                pass
        if last is None or (now - last).total_seconds() > 3 * 3600:
            try:
                import notify
                if notify.data_health_alert(problems, maxd):
                    alerted = True
                    cur.execute("""INSERT INTO monitor_state (key, value) VALUES ('last_health_alert', %s)
                                   ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value""", (now.isoformat(),))
            except Exception:
                pass
    conn.commit()
    return {"healthy": not problems, "stale_hours": stale_hours,
            "recent_unassigned": unassigned, "problems": problems, "alerted": alerted}


@app.post("/api/admin/fleet/token")
def admin_fleet_token(authorization: str | None = Header(default=None)):
    """Generate (rotate) the low-privilege fleet incident token. The game boxes
    hold this token; it can ONLY post incident notices — never admin actions."""
    import secrets as _secrets
    _check_ladder_admin(authorization)
    tok = _secrets.token_urlsafe(24)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS monitor_state (key TEXT PRIMARY KEY, value TEXT)")
        cur.execute("""INSERT INTO monitor_state (key, value) VALUES ('fleet_incident_token', %s)
                       ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value""", (tok,))
        conn.commit()
    return {"token": tok}


@app.post("/api/fleet/incident")
def fleet_incident(authorization: str | None = Header(default=None),
                   box: str = Body(..., embed=True),
                   kind: str = Body(..., embed=True),
                   detail: str = Body(default="", embed=True)):
    """Game-server watchdogs report incidents here (port deaths, stuck-map
    diagnostics) -> Discord via the bot. Auth: the fleet incident token
    (low-privilege, admin-rotatable). Server-side throttle: one post per
    box+kind per 30 min so a crashloop can't flood the channel."""
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS monitor_state (key TEXT PRIMARY KEY, value TEXT)")
        cur.execute("SELECT value FROM monitor_state WHERE key='fleet_incident_token'")
        row = cur.fetchone()
        expected = row["value"] if row else None
        if not expected or (authorization or "").removeprefix("Bearer ") != expected:
            raise HTTPException(401, "bad fleet token")
        box = (box or "")[:40]; kind = (kind or "")[:60]; detail = (detail or "")[:500]
        now = datetime.now(timezone.utc)
        tkey = f"fleet_incident_last:{box}:{kind}"
        cur.execute("SELECT value FROM monitor_state WHERE key=%s", (tkey,))
        last = cur.fetchone()
        throttled = False
        if last and last["value"]:
            try:
                throttled = (now - datetime.fromisoformat(last["value"])).total_seconds() < 1800
            except Exception:
                pass
        if not throttled:
            try:
                import notify
                notify.send(content=(f"🛠️ **Fleet incident** — `{box}` {kind}"
                                     + (f"\n```{detail}```" if detail else "")))
            except Exception:
                pass
            cur.execute("""INSERT INTO monitor_state (key, value) VALUES (%s, %s)
                           ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value""",
                        (tkey, now.isoformat()))
        conn.commit()
    return {"ok": True, "throttled": throttled}


@app.post("/api/cron/freshness-check")
def cron_freshness_check(authorization: str | None = Header(default=None)):
    """Data-freshness watchdog — the alarm the 2026-06 silent stall lacked.
    Auth: SYNC_SECRET or CRON_SECRET. (Also runs automatically after each 2h sync.)"""
    expected = {os.environ.get("SYNC_SECRET"), os.environ.get("CRON_SECRET")} - {None, ""}
    if not expected or (authorization or "").removeprefix("Bearer ") not in expected:
        raise HTTPException(401, "bad cron token")
    with pg() as conn:
        return _evaluate_freshness(conn)


# ── Rankings ───────────────────────────────────────────────────────────────────

@app.get("/api/rankings")
def rankings(
    response: Response,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    min_matches: int = Query(10, ge=1, le=10_000),
    active: bool = Query(False, description="Only show players with a match in the last 90d"),
    region: str = Query("", description="EU/NA/SA/OC/AS/AF or empty for global"),
    limit: int = Query(500, ge=1, le=2000),
):
    # Hard floor: never show players with <5 rated matches regardless of the
    # client filter — 5 is the minimum to establish even a provisional rating.
    min_matches = max(min_matches, 5)
    # Rankings data only changes after rate.py runs (≈ daily). Cache aggressively at
    # the CDN — first request hits Cloud Run + Cloud SQL, subsequent ones served
    # from Cloudflare's edge in <50ms. stale-while-revalidate keeps it instant
    # while a background refresh fetches the new data.
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
    now = datetime.now(timezone.utc)
    recent_cutoff = (now - timedelta(days=90)).isoformat()

    with pg() as conn:
        cur = conn.cursor()
        # Pre-aggregate last_match + recent_matches ONCE for the whole mode,
        # then LEFT JOIN to ratings. The old correlated-subquery shape ran
        # 2× per row (~1900 sub-queries for 942 players) and took ~4s on Cloud
        # SQL micro; this CTE version is ~150ms.
        cur.execute("""
            WITH last_match_by_cid AS (
                SELECT p.canonical_id, MAX(m.match_date) AS last_match
                FROM players p JOIN matches m ON m.match_id = p.match_id
                WHERE m.match_mode = %(mode)s AND p.canonical_id IS NOT NULL
                GROUP BY p.canonical_id
            ),
            recent_by_cid AS (
                SELECT p.canonical_id, COUNT(*) AS recent_matches
                FROM players p JOIN matches m ON m.match_id = p.match_id
                WHERE m.match_mode = %(mode)s
                  AND m.match_date >= %(recent)s
                  AND p.canonical_id IS NOT NULL
                GROUP BY p.canonical_id
            )
            -- avg_ddr / avg_frag_diff are precomputed on the ratings row by
            -- rate.py — no per-request aggregation needed. Was a 3s CTE before.
            SELECT r.canonical_id,
                   COALESCE(pc.display_name, r.canonical_id) AS display,
                   pc.region, pc.region_confidence,
                   r.mu, r.sigma, r.conservative,
                   COALESCE(r.unique_opponents, 0) AS unique_opponents,
                   r.matches_rated, r.wins, r.losses, r.draws,
                   lm.last_match,
                   COALESCE(re.recent_matches, 0) AS recent_matches,
                   r.avg_ddr, r.avg_frag_diff
            FROM ratings r
            LEFT JOIN players_canonical pc ON pc.canonical_id = r.canonical_id
            LEFT JOIN last_match_by_cid lm ON lm.canonical_id = r.canonical_id
            LEFT JOIN recent_by_cid re ON re.canonical_id = r.canonical_id
            WHERE r.mode = %(mode)s AND r.map = '' AND r.matches_rated >= %(min)s
              AND NOT COALESCE(pc.hidden, FALSE)
        """, {"mode": mode, "min": min_matches, "recent": recent_cutoff})
        rows = cur.fetchall()
        cutoffs = _get_tier_cutoffs(cur, mode)

    out = []
    for r in rows:
        recent = r["recent_matches"] or 0
        if active and recent == 0:
            continue
        if region and (r["region"] or "") != region:
            continue
        sigma_eff = effective_sigma(r["sigma"], r["last_match"], now, r["unique_opponents"])
        conservative_eff = r["mu"] - 3 * sigma_eff
        out.append({
            "canonical_id": r["canonical_id"],
            "display": r["display"],
            "region": r["region"],
            "region_confidence": r["region_confidence"],
            "mu": round(r["mu"], 1),
            "sigma": round(r["sigma"], 1),
            "sigma_effective": round(sigma_eff, 1),
            "conservative": round(conservative_eff, 1),
            "conservative_raw": round(r["conservative"], 1),
            "matches": r["matches_rated"],
            "unique_opponents": r["unique_opponents"],
            "provisional": (sigma_eff > PROVISIONAL_SIGMA_MAX
                            or r["unique_opponents"] < DIVERSITY_THRESHOLD_OVERALL),
            "wins": r["wins"],
            "losses": r["losses"],
            "draws": r["draws"],
            "win_rate": round(r["wins"] / r["matches_rated"], 3) if r["matches_rated"] else None,
            "last_match": r["last_match"],
            "recent_matches_90d": recent,
            "active_90d": recent > 0,
            "avg_ddr": round(r["avg_ddr"], 2) if r["avg_ddr"] is not None else None,
            "avg_frag_diff": round(r["avg_frag_diff"], 1) if r["avg_frag_diff"] is not None else None,
            "tier": tier_for(r["mu"], cutoffs),
        })

    # Display convention (2026-08-17): sort by mu — the best skill estimate —
    # with provisional players (unsettled sigma / thin opponent pool) listed
    # inline but holding NO rank number. A fresh 10-0 smurf reaches mu ~2400
    # but sigma ~320, so he shows as "?" instead of displacing ranked players.
    out.sort(key=lambda x: -x["mu"])
    rank = 0
    for p in out[:limit]:
        if not p["provisional"]:
            rank += 1
            p["rank"] = rank
    return {"mode": mode, "count": len(out), "players": out[:limit]}


# ── Player profile (lightweight version — only the fields the UI actually shows on first load) ─

# NOTE: /api/players/map MUST be registered before /api/players/{canonical_id}
# or FastAPI captures 'map' as a canonical_id and the map 404s.
@app.get("/api/players/map")
def players_map(response: Response):
    """All players with geo data, for the player map. Precise lat/lon where
    known (from the config sheet) plus nationality for country-level placement.
    Public, cacheable."""
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT pc.canonical_id, pc.nick, pc.nationality, pc.lat, pc.lon,
                   COALESCE(can.display_name, pc.nick) AS display
            FROM player_configs pc
            LEFT JOIN players_canonical can ON can.canonical_id = pc.canonical_id
            WHERE pc.nationality IS NOT NULL OR pc.lat IS NOT NULL
            ORDER BY pc.nick
        """)
        return {"players": cur.fetchall()}


def _resolve_merged_canonical(cur, canonical_id: str) -> str:
    """Follow a profile that an alias/merge emptied to the profile that now owns
    its matches. aliases.yaml folds `george` into `war`, so the `george` row in
    players_canonical is left hidden with ZERO player rows — and until 2026-09-15
    /api/players/george answered 200 with matches=0 and null ratings instead of
    war's 3,300+ games. Only fires when the requested id has no player rows (a
    live profile is never rerouted). Order: canon_merges (admin merges) →
    player_name_map (a raw name whose slug is this id now maps elsewhere).
    Returns the id unchanged when nothing better exists."""
    cur.execute("SELECT 1 FROM players WHERE canonical_id = %s LIMIT 1", (canonical_id,))
    if cur.fetchone():
        return canonical_id
    cur.execute("SELECT to_regclass('canon_merges') IS NOT NULL AS ok")
    if cur.fetchone()["ok"]:
        cur.execute("SELECT target_canonical_id FROM canon_merges WHERE source_canonical_id = %s",
                    (canonical_id,))
        r = cur.fetchone()
        if r and r["target_canonical_id"] != canonical_id:
            return r["target_canonical_id"]
    # Same slug rule as name_canon._mint_new_canonical: lowercase, runs of
    # non-alphanumerics -> '_', trimmed ('War/george' -> 'war_george').
    cur.execute("""
        SELECT canonical_id, COUNT(*) AS n FROM player_name_map
        WHERE trim(both '_' from regexp_replace(lower(raw_name), '[^a-z0-9]+', '_', 'g')) = %s
          AND canonical_id <> %s
        GROUP BY canonical_id ORDER BY n DESC LIMIT 1
    """, (canonical_id, canonical_id))
    r = cur.fetchone()
    return r["canonical_id"] if r else canonical_id


@app.get("/api/players/{canonical_id}")
def player_profile(canonical_id: str):
    requested = canonical_id
    with pg() as conn:
        cur = conn.cursor()
        canonical_id = _resolve_merged_canonical(cur, canonical_id)
        cur.execute("""
            SELECT canonical_id, display_name, login, created_at, updated_at,
                   region, region_confidence, region_distribution
            FROM players_canonical WHERE canonical_id = %s
        """, (canonical_id,))
        canon = cur.fetchone()
        if not canon:
            raise HTTPException(404, "player not found")

        # Career: lifetime totals across all matches the player appears in.
        cur.execute("""
            SELECT COUNT(DISTINCT m.match_id) AS matches,
                   MIN(m.match_date) AS first_match,
                   MAX(m.match_date) AS last_match
            FROM players p JOIN matches m ON m.match_id = p.match_id
            WHERE p.canonical_id = %s
        """, (canonical_id,))
        career = cur.fetchone() or {}

        # Per-mode ratings (overall + tier).
        cur.execute("""
            SELECT mode, mu, sigma, conservative, matches_rated, wins, losses, draws,
                   unique_opponents, updated_at
            FROM ratings WHERE canonical_id = %s AND map = ''
        """, (canonical_id,))
        ratings = {"1on1": None, "2on2": None, "4on4": None}
        mode_rows = cur.fetchall()
        # Compute cutoffs lazily — one trip per mode the player is rated in.
        cutoffs_by_mode = {r["mode"]: _get_tier_cutoffs(cur, r["mode"]) for r in mode_rows}
        _now = datetime.now(timezone.utc)
        for r in mode_rows:
            # Too small / too narrow a sample to assign a division — show no tier
            # (rated=false) so a 2v2 regular who rarely duels isn't mislabelled.
            rated = _is_rated(r["matches_rated"], r["unique_opponents"])
            # Same decay the rankings board applies; the career last_match is the
            # activity anchor (per-mode last_match_date is NULL for team modes).
            sigma_eff = effective_sigma(r["sigma"], career.get("last_match"),
                                        _now, r["unique_opponents"])
            ratings[r["mode"]] = {
                "rank_provisional": (sigma_eff > PROVISIONAL_SIGMA_MAX
                                     or r["unique_opponents"] < DIVERSITY_THRESHOLD_OVERALL),
                "mu": round(r["mu"], 1),
                "sigma": round(r["sigma"], 1),
                "conservative": round(r["conservative"], 1),
                "matches": r["matches_rated"],
                "wins": r["wins"],
                "losses": r["losses"],
                "draws": r["draws"],
                "tier": tier_for(r["mu"], cutoffs_by_mode.get(r["mode"])) if rated else None,
                "rated": rated,
                "updated_at": r["updated_at"],
            }

    out = {
        "canonical_id": canon["canonical_id"],
        "display": canon["display_name"],
        "login": canon["login"],
        "career": dict(career),
        "ratings": ratings,
    }
    if canonical_id != requested:
        out["resolved_from"] = requested   # alias/merge target — client should redirect
    return out


# ── Stats leaderboards (mechanical-skill: accuracy, damage, items, etc.) ──────

def _stats_window_since(window: str) -> str:
    """ISO cutoff for a stats time window, or '' for all-time."""
    days = {"30d": 30, "90d": 90, "6mo": 182, "1yr": 365}.get(window)
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat() if days else ""


@app.get("/api/stats/leaderboards")
def stats_leaderboards(
    response: Response,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    map: str = Query("all", description="Map name or 'all'"),
    region: str = Query("all", description="EU/NA/SA/OC/AS/AF or 'all'"),
    min_matches: int = Query(25, ge=5, le=10_000),
    window: str = Query("all", description="30d/90d/6mo/1yr/all"),
    top: int = Query(10, ge=1, le=100),
):
    """Aggregate per-player stats once, slice into one top-N leaderboard per
    stat. 1on1 only for now — 2on2/4on4 wait on team rating methodology."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"
    if mode != "1on1":
        return {"mode": mode, "leaderboards": {}, "note": "Only 1on1 leaderboards are available right now."}

    sql, params = stats_pg.stats_query(mode=mode, map_name=map, region=region,
                                       min_matches=min_matches, since=_stats_window_since(window))
    with pg() as conn:
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]

    return {
        "mode": mode,
        "map": map,
        "region": region,
        "min_matches": min_matches,
        "player_count": len(rows),
        "leaderboards": stats_pg.build_leaderboards(rows, top_n=top),
    }


@app.get("/api/stats/table")
def stats_table(
    response: Response,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    map: str = Query("all"),
    region: str = Query("all"),
    min_matches: int = Query(100, ge=5, le=10_000),
    window: str = Query("all", description="30d/90d/6mo/1yr/all"),
):
    """Every qualifying player with ALL stat columns — powers the sortable,
    paginated full-table view on /stats. 1on1 only for now."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"
    if mode != "1on1":
        return {"mode": mode, "columns": [], "players": [], "note": "Only 1on1 stats are available right now."}
    sql, params = stats_pg.stats_query(mode=mode, map_name=map, region=region,
                                       min_matches=min_matches, since=_stats_window_since(window))
    with pg() as conn:
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
    return {"mode": mode, "columns": stats_pg.table_columns(), "players": stats_pg.build_table(rows)}


@app.get("/api/stats/maps")
def stats_maps(mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"), min_games: int = Query(20, ge=1)):
    """List maps with enough activity to leaderboard against. Populates the map dropdown."""
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT match_map AS map, COUNT(*) AS games
            FROM matches WHERE match_mode = %s AND match_map IS NOT NULL
            GROUP BY match_map HAVING COUNT(*) >= %s
            ORDER BY games DESC
        """, (mode, min_games))
        return {"mode": mode, "maps": [dict(r) for r in cur.fetchall()]}


# ── Servers list + per-server detail ──────────────────────────────────────────

@app.get("/api/servers")
def servers_list(response: Response, region: str = Query("", description="EU/NA/SA/OC/AS/AF or empty for all"),
                 active: bool = Query(True, description="Only servers seen live or active in last 90d"),
                 limit: int = Query(500, ge=1, le=2000)):
    """List every server with summary stats. Aggregates by HOST (port-stripped)
    so 'ny.quake.world:28501', ':28502', ':28503' show as one row, not three.
    Default: active=true filters to servers currently live in hub OR with a
    match in the last 90 days."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"
    where_clauses, params = [], []
    if region:
        where_clauses.append("host_root_geo.region = %s")
        params.append(region)
    if active:
        where_clauses.append("(host_root_geo.is_live OR agg.last_match::timestamptz >= NOW() - INTERVAL '90 days')")
    where = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    with pg() as conn:
        cur = conn.cursor()
        cur.execute(f"""
            WITH host_root_geo AS (
                -- Prefer LIVE rows (from hub) over historical DNS-only ones, then
                -- pick one row per host_root. Carries is_live so the API can filter.
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root,
                       country, region, city, lat, lon, is_live
                FROM servers
                ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST, country NULLS LAST
            ),
            match_agg AS (
                -- Count matches WITHOUT joining players (otherwise SUM gets multiplied by player count).
                SELECT split_part(server_hostname, ':', 1) AS host_root,
                       COUNT(*) AS games,
                       MAX(match_date) AS last_match,
                       MIN(match_date) AS first_match,
                       SUM(CASE WHEN match_mode='1on1' THEN 1 ELSE 0 END) AS g_1on1,
                       SUM(CASE WHEN match_mode='2on2' THEN 1 ELSE 0 END) AS g_2on2,
                       SUM(CASE WHEN match_mode='4on4' THEN 1 ELSE 0 END) AS g_4on4,
                       COUNT(DISTINCT server_hostname) AS port_count,
                       string_agg(DISTINCT server_hostname, ', ' ORDER BY server_hostname) AS ports
                FROM matches WHERE server_hostname IS NOT NULL
                GROUP BY split_part(server_hostname, ':', 1)
            ),
            player_agg AS (
                -- Separate join for unique-player count, so it doesn't multiply rows above.
                SELECT split_part(m.server_hostname, ':', 1) AS host_root,
                       COUNT(DISTINCT p.canonical_id) AS players
                FROM matches m JOIN players p ON p.match_id = m.match_id
                WHERE m.server_hostname IS NOT NULL AND p.canonical_id IS NOT NULL
                GROUP BY split_part(m.server_hostname, ':', 1)
            ),
            agg AS (
                SELECT m.host_root, m.games, m.last_match, m.first_match,
                       COALESCE(pl.players, 0) AS players,
                       m.g_1on1, m.g_2on2, m.g_4on4, m.port_count, m.ports
                FROM match_agg m LEFT JOIN player_agg pl ON pl.host_root = m.host_root
            )
            SELECT agg.host_root AS hostname,
                   host_root_geo.country, host_root_geo.region, host_root_geo.city,
                   host_root_geo.lat, host_root_geo.lon,
                   COALESCE(host_root_geo.is_live, FALSE) AS is_live,
                   agg.games, agg.last_match, agg.first_match, agg.players,
                   agg.g_1on1, agg.g_2on2, agg.g_4on4, agg.port_count, agg.ports
            FROM agg
            LEFT JOIN host_root_geo ON host_root_geo.host_root = agg.host_root
            {where}
            ORDER BY agg.games DESC
            LIMIT {limit}
        """, params)
        return {"count": cur.rowcount, "servers": [dict(r) for r in cur.fetchall()]}


@app.get("/api/servers/{host_root:path}/addresses")
def server_addresses(response: Response, host_root: str):
    """Every port on the machine(s) behind this server row, for the copy-address popup on
    /servers (Peter, 2026-11-13). Grouped by IP rather than hostname, because hosts like
    dm6.uk give each port its own name ("dm6.uk #1 antilag", "#2", ...) and the FFA port
    on the same box has a different name again."""
    import name_canon
    response.headers["Cache-Control"] = "public, max-age=60"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT DISTINCT split_part(live_address, ':', 1) AS ip FROM servers
            WHERE split_part(hostname, ':', 1) = %s AND live_address LIKE '%%:%%'
        """, (host_root,))
        ips = [r["ip"] for r in cur.fetchall() if r["ip"]]
        if not ips:
            return {"hostname": host_root, "ports": []}
        # to_jsonb(...)->>'antilag' so this works before the sync has added the column.
        cur.execute("""
            SELECT DISTINCT ON (s.live_address)
                   s.hostname, s.live_address, s.is_live, s.current_map, s.current_mode,
                   s.current_players, s.max_clients, s.last_seen_live,
                   to_jsonb(s) ->> 'antilag' AS antilag
            FROM servers s
            WHERE split_part(s.live_address, ':', 1) = ANY(%s)
            ORDER BY s.live_address, s.is_live DESC NULLS LAST, s.last_seen_live DESC NULLS LAST
        """, (ips,))
        rows = [dict(r) for r in cur.fetchall()]

    def port_of(r):
        p = r["live_address"].rsplit(":", 1)[-1]
        return int(p) if p.isdigit() else 0
    rows.sort(key=lambda r: (not r["is_live"], r["live_address"].rsplit(":", 1)[0], port_of(r)))
    return {"hostname": host_root, "ports": [{
        "address": r["live_address"], "port": port_of(r), "name": name_canon.clean_for_display(r["hostname"] or ""),
        "is_live": bool(r["is_live"]), "map": r["current_map"], "mode": r["current_mode"],
        "players": r["current_players"], "max_clients": r["max_clients"],
        "antilag": r["antilag"], "last_seen_live": r["last_seen_live"],
    } for r in rows]}


@app.get("/api/servers/{host_root:path}/detail")
def server_detail(response: Response, host_root: str):
    """Per-server deep-dive: stats + activity heatmap + top players by matches + by rating.
    host_root is the hostname WITHOUT port (we aggregate across all ports)."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"
    with pg() as conn:
        cur = conn.cursor()

        # Pick any server row for this host_root for metadata (they all share country/region)
        cur.execute("""
            SELECT * FROM servers
            WHERE split_part(hostname, ':', 1) = %s AND country IS NOT NULL
            LIMIT 1
        """, (host_root,))
        meta = cur.fetchone()
        if not meta:
            # Fall back to any row even without geo
            cur.execute("SELECT * FROM servers WHERE split_part(hostname, ':', 1) = %s LIMIT 1", (host_root,))
            meta = cur.fetchone()
            if not meta:
                raise HTTPException(404, "server not found")

        # Aggregate stats across all ports + average-games-per-week for 3mo / 12mo windows
        cur.execute("""
            WITH base AS (
                SELECT m.match_id, m.match_date, m.match_mode, p.canonical_id, p.player_ping,
                       m.server_hostname
                FROM matches m
                LEFT JOIN players p ON p.match_id = m.match_id AND p.canonical_id IS NOT NULL
                WHERE split_part(m.server_hostname, ':', 1) = %s
            )
            SELECT COUNT(DISTINCT match_id) AS games,
                   COUNT(DISTINCT canonical_id) AS players,
                   MIN(match_date) AS first_match,
                   MAX(match_date) AS last_match,
                   COUNT(DISTINCT CASE WHEN match_mode='1on1' THEN match_id END) AS g_1on1,
                   COUNT(DISTINCT CASE WHEN match_mode='2on2' THEN match_id END) AS g_2on2,
                   COUNT(DISTINCT CASE WHEN match_mode='4on4' THEN match_id END) AS g_4on4,
                   AVG(player_ping) AS avg_ping,
                   COUNT(DISTINCT server_hostname) AS port_count,
                   string_agg(DISTINCT server_hostname, ', ' ORDER BY server_hostname) AS ports,
                   COUNT(DISTINCT CASE WHEN match_date::timestamptz >= NOW() - INTERVAL '90 days' THEN match_id END) / 13.0 AS avg_games_per_week_3mo,
                   COUNT(DISTINCT CASE WHEN match_date::timestamptz >= NOW() - INTERVAL '365 days' THEN match_id END) / 52.0 AS avg_games_per_week_12mo
            FROM base
        """, (host_root,))
        stats = dict(cur.fetchone() or {})

        # Most-played map on this server (across ports)
        cur.execute("""
            SELECT match_map, COUNT(*) AS games FROM matches
            WHERE split_part(server_hostname, ':', 1) = %s AND match_map IS NOT NULL
            GROUP BY match_map ORDER BY games DESC LIMIT 5
        """, (host_root,))
        top_maps = [dict(r) for r in cur.fetchall()]

        # Top players by match count
        cur.execute("""
            SELECT p.canonical_id, COALESCE(pc.display_name, p.canonical_id) AS display,
                   COUNT(DISTINCT p.match_id) AS games
            FROM players p
            JOIN matches m ON m.match_id = p.match_id
            LEFT JOIN players_canonical pc ON pc.canonical_id = p.canonical_id
            WHERE split_part(m.server_hostname, ':', 1) = %s AND p.canonical_id IS NOT NULL
            GROUP BY p.canonical_id, pc.display_name
            ORDER BY games DESC LIMIT 8
        """, (host_root,))
        top_by_matches = [dict(r) for r in cur.fetchall()]

        # Top players by 1on1 rating who've played here ≥10 times (across ports)
        cur.execute("""
            WITH played_here AS (
                SELECT p.canonical_id, COUNT(DISTINCT p.match_id) AS games_here
                FROM players p JOIN matches m ON m.match_id = p.match_id
                WHERE split_part(m.server_hostname, ':', 1) = %s AND p.canonical_id IS NOT NULL
                GROUP BY p.canonical_id HAVING COUNT(DISTINCT p.match_id) >= 10
            )
            SELECT r.canonical_id, COALESCE(pc.display_name, r.canonical_id) AS display,
                   r.mu, r.sigma, r.conservative, COALESCE(r.unique_opponents, 0) AS unique_opponents,
                   r.matches_rated, ph.games_here
            FROM ratings r
            JOIN played_here ph ON ph.canonical_id = r.canonical_id
            LEFT JOIN players_canonical pc ON pc.canonical_id = r.canonical_id
            WHERE r.mode = '1on1' AND r.map = '' AND r.matches_rated >= 10
            ORDER BY r.conservative DESC LIMIT 8
        """, (host_root,))
        top_by_rating = []
        top_rows = cur.fetchall()
        cutoffs_1on1 = _get_tier_cutoffs(cur, "1on1") if top_rows else {}
        for r in top_rows:
            factor = diversity_factor(r["unique_opponents"], threshold=DIVERSITY_THRESHOLD_OVERALL)
            cons_eff = r["mu"] - 3 * r["sigma"] * factor
            top_by_rating.append({
                "canonical_id": r["canonical_id"],
                "display": r["display"],
                "mu": round(r["mu"], 1),
                "conservative": round(cons_eff, 1),
                "games_here": r["games_here"],
                "tier": tier_for(r["mu"], cutoffs_1on1),
            })

        # Weekly activity for the FULL history of this server (no 53-week cap).
        # Pad with zero-game weeks from first-seen-match to today so the heatmap
        # shows continuous coverage, no gaps.
        cur.execute("""
            SELECT to_char(match_date::timestamptz, 'IYYY-IW') AS week,
                   MIN(match_date::timestamptz) AS week_start, COUNT(*) AS games
            FROM matches
            WHERE split_part(server_hostname, ':', 1) = %s
            GROUP BY week ORDER BY week
        """, (host_root,))
        raw = {r["week"]: dict(r) for r in cur.fetchall()}

        # Determine the first-week to start the skeleton from. Use the earliest match
        # we have, but cap at 3 years back so we don't render absurdly wide for ancient
        # servers with thousands of empty weeks.
        from datetime import timedelta
        today = datetime.now(timezone.utc)
        first_match_iso = stats.get("first_match")
        if first_match_iso:
            try:
                first_dt = datetime.fromisoformat(first_match_iso.replace("Z", "+00:00"))
            except ValueError:
                first_dt = today - timedelta(weeks=53)
        else:
            first_dt = today - timedelta(weeks=53)
        cap = today - timedelta(weeks=52 * 3)  # 3 year cap
        start_dt = max(first_dt, cap)
        weeks_span = max(53, int((today - start_dt).days / 7) + 1)

        weekly = []
        for n in range(weeks_span - 1, -1, -1):
            dt = today - timedelta(weeks=n)
            iso_year, iso_week, _ = dt.isocalendar()
            wk_key = f"{iso_year}-{iso_week:02d}"
            existing = raw.get(wk_key)
            if existing:
                weekly.append({
                    "week": existing["week"],
                    "week_start": existing["week_start"].isoformat() if hasattr(existing["week_start"], "isoformat") else existing["week_start"],
                    "games": existing["games"],
                })
            else:
                weekly.append({"week": wk_key, "week_start": dt.isoformat(), "games": 0})

    # Per-port live state — one row per (host:port) variant. Hub data updated
    # every 2h by the periodic sync. Used by the expanded /servers view so
    # each port shows its own map/mode/players list separately, not aggregated.
    with pg() as conn2:
        pcur = conn2.cursor()
        pcur.execute("""
            SELECT hostname, live_address,
                   COALESCE(NULLIF(split_part(live_address, ':', 2), ''),
                            NULLIF(split_part(hostname, ':', 2), ''),
                            '?') AS port,
                   is_live, current_map, current_mode, current_players,
                   current_specs, max_clients, fraglimit, timelimit, teamplay, deathmatch,
                   qtv_stream_url, qtv_viewer_count, mvdsv_version,
                   current_players_json, last_seen_live
            FROM servers
            WHERE split_part(hostname, ':', 1) = %s
              AND (is_live = TRUE OR current_players_json IS NOT NULL)
            ORDER BY port, hostname
        """, (host_root,))
        ports = []
        seen_ports = set()  # dedup the trailing-junk hostname variants ("28502" vs "28502�")
        for r in pcur.fetchall():
            port = r["port"]
            if port in seen_ports:
                continue
            seen_ports.add(port)
            players = None
            if r["current_players_json"]:
                try:
                    players = json.loads(r["current_players_json"])
                except Exception:
                    players = None
            ports.append({
                "port": port,
                "hostname": r["hostname"],
                "live_address": r["live_address"],
                "is_live": r["is_live"],
                "current_map": r["current_map"],
                "current_mode": r["current_mode"],
                "current_players": r["current_players"],
                "current_specs": r["current_specs"],
                "max_clients": r["max_clients"],
                "fraglimit": r["fraglimit"],
                "timelimit": r["timelimit"],
                "qtv_stream_url": r["qtv_stream_url"],
                "qtv_viewer_count": r["qtv_viewer_count"],
                "players": players or [],
            })
        pcur.close()

    return {
        "hostname": host_root,
        "meta": dict(meta),
        "stats": stats,
        "top_maps": top_maps,
        "top_by_matches": top_by_matches,
        "top_by_rating": top_by_rating,
        "weekly_activity": weekly,
        "ports": ports,
    }


# ── Map rankings: rankings filtered to a specific map ─────────────────────────

@app.get("/api/rankings/maps/{map_name}")
def map_rankings(
    response: Response,
    map_name: str,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    min_matches: int = Query(5, ge=1, le=10_000),
    limit: int = Query(500, ge=1, le=2000),
):
    # Per-map already requires 5 by default; enforce as hard floor too.
    min_matches = max(min_matches, 5)
    """Per-map OpenSkill leaderboard. Used by the Maps deep-dive's rank pill
    link and the dedicated /rankings/maps page."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT r.canonical_id,
                   COALESCE(pc.display_name, r.canonical_id) AS display,
                   r.mu, r.sigma, r.conservative,
                   COALESCE(r.unique_opponents, 0) AS unique_opponents,
                   r.matches_rated, r.wins, r.losses, r.draws
            FROM ratings r
            LEFT JOIN players_canonical pc ON pc.canonical_id = r.canonical_id
            WHERE r.mode = %s AND r.map = %s AND r.matches_rated >= %s
        """, (mode, map_name, min_matches))
        rows = cur.fetchall()
        cutoffs = _get_tier_cutoffs(cur, mode, map_name)

    # Diversity factor is a no-op now (OpenSkill handles it natively) — sigma_eff
    # equals stored sigma. Kept for API-shape stability with the prior version.
    out = []
    for r in rows:
        factor = diversity_factor(r["unique_opponents"], threshold=DIVERSITY_THRESHOLD_PER_MAP)
        sigma_eff = r["sigma"] * factor
        conservative_eff = r["mu"] - 3 * sigma_eff
        out.append({
            "canonical_id": r["canonical_id"],
            "display": r["display"],
            "mu": round(r["mu"], 1),
            "sigma": round(r["sigma"], 1),
            "sigma_effective": round(sigma_eff, 1),
            "conservative": round(conservative_eff, 1),
            "conservative_raw": round(r["conservative"], 1),
            "matches": r["matches_rated"],
            "unique_opponents": r["unique_opponents"],
            "provisional": (sigma_eff > PROVISIONAL_SIGMA_MAX
                            or r["unique_opponents"] < DIVERSITY_THRESHOLD_PER_MAP),
            "wins": r["wins"],
            "losses": r["losses"],
            "draws": r["draws"],
            "win_rate": round(r["wins"] / r["matches_rated"], 3) if r["matches_rated"] else None,
            "tier": tier_for(r["mu"], cutoffs),
        })
    out.sort(key=lambda x: -x["mu"])
    rank = 0
    for p in out[:limit]:
        if not p["provisional"]:
            rank += 1
            p["rank"] = rank
    return {"mode": mode, "map": map_name, "count": len(out), "players": out[:limit]}


# ── Head-to-head: two players, overall + per-map breakdown + predictions ──

@app.get("/api/balancer/servers")
def balancer_servers(response: Response):
    """Live servers that have humans on them RIGHT NOW, with each roster
    resolved to canonical ids + 4on4 ratings. Feeds the Balancer page:
    pick a server -> confirm the 8 -> /api/balance does the math.
    Roster freshness = the per-minute live poll (current_players_json)."""
    import name_canon as NC
    response.headers["Cache-Control"] = "no-store"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT hostname, city, region, current_map, current_mode,
                   current_players, max_clients, current_players_json
            FROM servers
            WHERE is_live AND COALESCE(current_players, 0) > 0
            ORDER BY current_players DESC, hostname
        """)
        rows = [dict(r) for r in cur.fetchall()]
        # Not every lobby is a game: bot farms declare themselves in the server
        # name ([BOTS] ...) even when client is_bot flags lie, and qwfwd
        # proxies / QTV relays list route-through or spectator clients, not
        # players in a match. None are balanceable lobbies.
        import re as _re
        rows = [r for r in rows
                if not _re.search(r"\[\s*bots?\s*\]|qwfwd|\bqtv\b",
                                  r.get("hostname") or "", _re.I)]

        # collect every human name across servers for batch resolution
        rosters = {}
        all_names = set()
        for r in rows:
            try:
                clients = json.loads(r.get("current_players_json") or "[]")
            except Exception:
                clients = []
            def _is_bot(c):
                n = (c.get("name") or "")
                return bool(c.get("is_bot")) or n.upper().startswith("BOT:") or n.startswith("[BOT]")
            humans = [c for c in clients if not _is_bot(c)]
            rosters[r["hostname"]] = humans
            for c in humans:
                if c.get("name"):
                    all_names.add(c["name"])
        resolved = {}
        if all_names:
            names = list(all_names)
            norm = {n: NC.normalize(n) for n in names}
            cur.execute("SELECT raw_name, canonical_id FROM player_name_map WHERE raw_name = ANY(%s)",
                        (names + list(norm.values()),))
            by_raw = {r["raw_name"]: r["canonical_id"] for r in cur.fetchall()}
            # canonical ids that ARE the normalized name (covers most regulars)
            cur.execute("SELECT canonical_id FROM players_canonical WHERE canonical_id = ANY(%s)",
                        (list(set(norm.values())),))
            canon_direct = {r["canonical_id"] for r in cur.fetchall()}
            for n in names:
                cid = by_raw.get(n) or by_raw.get(norm[n]) or (norm[n] if norm[n] in canon_direct else None)
                resolved[n] = cid
        cids = sorted({c for c in resolved.values() if c})
        ratings = {}
        if cids:
            cur.execute("""SELECT r.canonical_id, r.mu, r.sigma, r.matches_rated, pc.display_name
                           FROM ratings r
                           LEFT JOIN players_canonical pc ON pc.canonical_id=r.canonical_id
                           WHERE r.mode='4on4' AND r.map='' AND r.canonical_id = ANY(%s)""", (cids,))
            ratings = {r["canonical_id"]: r for r in cur.fetchall()}

    out = []
    for r in rows:
        players = []
        for c in rosters.get(r["hostname"], []):
            cid = resolved.get(c.get("name"))
            rr = ratings.get(cid) if cid else None
            players.append({
                "name": c.get("name"), "team": c.get("team"), "ping": c.get("ping"),
                "cid": cid,
                "display": (rr["display_name"] if rr else None) or cid or c.get("name"),
                "mu": round(rr["mu"], 1) if rr else (1500.0 if cid else None),
                "games": rr["matches_rated"] if rr else 0,
                "rated": bool(rr),
                "resolved": bool(cid),
            })
        if not players:
            continue
        out.append({
            "hostname": r["hostname"], "city": r["city"], "region": r["region"],
            "map": r["current_map"], "mode": r["current_mode"],
            "humans": len(players), "max_clients": r["max_clients"],
            "players": players,
        })
    out.sort(key=lambda x: -x["humans"])
    return {"servers": out}


@app.post("/api/balancer/identify")
def balancer_identify(raw_name: str = Body(..., embed=True),
                      canonical_id: str = Body(..., embed=True)):
    """Crowd-sourced alias intel from the Balancer: someone in the lobby says
    who an unresolved name really is. NEVER merges automatically — files a
    suggestion (deduped, counted) for admin review; the balance itself uses
    the identification client-side only. Unauthenticated by design (lobby
    players aren't logged in); worst-case abuse is a noisy suggestion list."""
    raw_name = (raw_name or "").strip()[:64]
    canonical_id = (canonical_id or "").strip()[:64]
    if not raw_name or not canonical_id:
        raise HTTPException(400, "raw_name and canonical_id required")
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM players_canonical WHERE canonical_id=%s", (canonical_id,))
        if not cur.fetchone():
            raise HTTPException(404, "unknown canonical_id")
        cur.execute("""CREATE TABLE IF NOT EXISTS alias_suggestions (
                         raw_name TEXT, canonical_id TEXT, n INTEGER DEFAULT 1,
                         first_seen TIMESTAMPTZ DEFAULT now(), last_seen TIMESTAMPTZ DEFAULT now(),
                         PRIMARY KEY (raw_name, canonical_id))""")
        cur.execute("""INSERT INTO alias_suggestions (raw_name, canonical_id)
                       VALUES (%s, %s)
                       ON CONFLICT (raw_name, canonical_id)
                       DO UPDATE SET n = alias_suggestions.n + 1, last_seen = now()""",
                    (raw_name, canonical_id))
        conn.commit()
    return {"ok": True}


@app.get("/api/admin/alias-suggestions")
def admin_alias_suggestions(authorization: str | None = Header(default=None)):
    """Review queue for Balancer identifications — feed for aliases.yaml merges."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS alias_suggestions (
                         raw_name TEXT, canonical_id TEXT, n INTEGER DEFAULT 1,
                         first_seen TIMESTAMPTZ DEFAULT now(), last_seen TIMESTAMPTZ DEFAULT now(),
                         PRIMARY KEY (raw_name, canonical_id))""")
        cur.execute("""SELECT raw_name, canonical_id, n, first_seen, last_seen
                       FROM alias_suggestions ORDER BY n DESC, last_seen DESC LIMIT 200""")
        return {"suggestions": [dict(r) for r in cur.fetchall()]}


@app.get("/api/balance")
def team_balance(
    response: Response,
    players: str = Query(..., description="comma-separated canonical ids — exactly 8"),
    mode: str = Query("4on4", pattern="^(4on4)$"),
    map: str = Query("", description="optional map — uses per-map 4on4 ratings when set"),
):
    """Pickup-night team balancer. Give it the 8 players in the lobby; returns
    the most even 4v4 splits by the live 4on4 ratings (engine constants and the
    walk-forward validation live in rate.py / docs/4on4_methodology.md — the
    historic pickup average was a predicted 67/33; the optimal split of the
    same players averages 52/48). Unrated players get the blank prior (1500)
    and are flagged — treat their placement with skepticism."""
    import math
    from itertools import combinations
    response.headers["Cache-Control"] = "public, max-age=60"
    ids = [x.strip() for x in players.split(",") if x.strip()]
    if len(ids) != 8 or len(set(ids)) != 8:
        raise HTTPException(400, "need exactly 8 distinct canonical ids")
    TEAM_BETA = 200.0     # keep in lockstep with rate.py TEAM_BETA
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT r.canonical_id, r.mu, r.sigma, r.matches_rated,
                              pc.display_name
                       FROM ratings r
                       LEFT JOIN players_canonical pc ON pc.canonical_id=r.canonical_id
                       WHERE r.mode=%s AND r.map='' AND r.canonical_id = ANY(%s)""",
                    (mode, ids))
        rated = {r["canonical_id"]: r for r in cur.fetchall()}
        map_mu = {}
        if map:
            cur.execute("""SELECT canonical_id, mu FROM ratings
                           WHERE mode=%s AND map=%s AND canonical_id = ANY(%s)""",
                        (mode, map.lower(), ids))
            map_mu = {r["canonical_id"]: r["mu"] for r in cur.fetchall()}
    roster = {}
    for cid in ids:
        r = rated.get(cid)
        mu = map_mu.get(cid, r["mu"] if r else 1500.0) if map else (r["mu"] if r else 1500.0)
        roster[cid] = {
            "cid": cid,
            "display": (r["display_name"] if r else None) or cid,
            "mu": round(mu, 1),
            "mu_overall": round(r["mu"], 1) if r else 1500.0,
            "map_adjusted": bool(map) and cid in map_mu,
            "sigma": round(r["sigma"], 1) if r else 500.0,
            "games": r["matches_rated"] if r else 0,
            "rated": bool(r),
        }

    def team_p(A, B):
        dmu = sum(roster[c]["mu"] for c in A) - sum(roster[c]["mu"] for c in B)
        var = 8 * TEAM_BETA ** 2 + sum(roster[c]["sigma"] ** 2 for c in A + B)
        return 0.5 * (1.0 + math.erf(dmu / math.sqrt(2 * var)))

    anchor = ids[0]
    splits = []
    for rest in combinations(ids[1:], 3):
        A = [anchor, *rest]
        B = [c for c in ids if c not in A]
        p = team_p(A, B)
        splits.append({"team_a": A, "team_b": B,
                       "p_team_a": round(p, 3),
                       "evenness": round(abs(p - 0.5), 3)})
    splits.sort(key=lambda x: x["evenness"])

    # Big-4 map projections: the SAME top splits, re-evaluated with per-map
    # effective mus (fallback overall mu). One extra query, one round-trip.
    BIG4 = ["dm2", "dm3", "e1m2", "schloss"]
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT canonical_id, map, mu FROM ratings "
                    "WHERE mode=%s AND map = ANY(%s) AND canonical_id = ANY(%s)",
                    (mode, BIG4, ids))
        map_mu = {(r["canonical_id"], r["map"]): r["mu"] for r in cur.fetchall()}

    def team_p_on(A, B, mp):
        gm = lambda c: map_mu.get((c, mp), roster[c]["mu"])
        dmu = sum(gm(c) for c in A) - sum(gm(c) for c in B)
        var = 8 * TEAM_BETA ** 2 + sum(roster[c]["sigma"] ** 2 for c in A + B)
        return 0.5 * (1.0 + math.erf(dmu / math.sqrt(2 * var)))

    for sp in splits[:4]:
        sp["p_by_map"] = {mp: round(team_p_on(sp["team_a"], sp["team_b"], mp), 3)
                          for mp in BIG4}

    return {"mode": mode, "map": map or None, "players": [roster[c] for c in ids],
            "unrated": [c for c in ids if not roster[c]["rated"]],
            "best": splits[0], "alternatives": splits[1:4]}


@app.get("/api/h2h/team-split")
def h2h_team_split(
    response: Response,
    p1: str, p2: str,
    mode: str = Query("4on4", pattern="^(2on2|4on4)$"),
    days: int = Query(60, ge=1, le=3650),
    exclude: str = Query("", description="comma-separated canonical ids — drop any shared match where one of these players appears on either side"),
):
    """Team-mode comparison of two players across the matches they SHARED,
    split into same-team vs opposite-team games. Per split, per player:
    games, W-L, and per-game averages of the core 4on4 stats. Built 2026-08-22
    for the Cronus-vs-Omicron 60-day comparison; general-purpose."""
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    excl = [x.strip() for x in exclude.split(",") if x.strip()]
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            WITH shared AS (
              SELECT p.match_id
              FROM players p JOIN matches m ON m.match_id=p.match_id
              WHERE m.match_mode=%(mode)s
                AND m.match_date > %(cutoff)s
                AND p.canonical_id IN (%(p1)s, %(p2)s)
              GROUP BY p.match_id
              HAVING COUNT(DISTINCT p.canonical_id)=2
                 AND NOT EXISTS (SELECT 1 FROM players px
                                 WHERE px.match_id = p.match_id
                                   AND px.canonical_id = ANY(%(excl)s))
            ),
            pm AS (  -- per-match per-player rollup (rejoin rows summed)
              SELECT p.match_id, p.canonical_id AS cid,
                     MIN(p.player_team) AS team,
                     SUM(p.player_frags) AS frags, SUM(p.player_deaths) AS deaths,
                     SUM(p.player_teamkills) AS tks,
                     SUM(p.player_spawnfrags) AS spawnfrags,
                     SUM(p.player_damage_given) AS dg, SUM(p.player_damage_taken) AS dt,
                     SUM(p.player_damage_team) AS dteam,
                     SUM(p.player_lg_hits) AS lg_h, SUM(p.player_lg_attacks) AS lg_a,
                     SUM(p.player_rl_virtual) AS rl_v, SUM(p.player_rl_attacks) AS rl_a,
                     SUM(p.player_quad_taken) AS quads, SUM(p.player_ra_taken) AS ra,
                     SUM(p.player_ya_taken) AS ya, SUM(p.player_health100_taken) AS megas
              FROM players p
              WHERE p.match_id IN (SELECT match_id FROM shared)
                AND p.canonical_id IN (%(p1)s, %(p2)s)
              GROUP BY p.match_id, p.canonical_id
            ),
            tt AS (  -- full team totals decide the match result
              SELECT p.match_id, p.player_team AS team, SUM(p.player_frags) AS tf
              FROM players p WHERE p.match_id IN (SELECT match_id FROM shared)
              GROUP BY p.match_id, p.player_team
            ),
            winners AS (
              SELECT match_id,
                     (ARRAY_AGG(team ORDER BY tf DESC))[1] AS win_team,
                     COUNT(*) AS n_teams,
                     MAX(tf) = MIN(tf) AS drawn
              FROM tt GROUP BY match_id
            ),
            tagged AS (
              SELECT a.match_id,
                     CASE WHEN a.team = b.team THEN 'together' ELSE 'against' END AS split,
                     a.cid, a.team, a.frags, a.deaths, a.tks, a.spawnfrags,
                     a.dg, a.dt, a.dteam, a.lg_h, a.lg_a, a.rl_v, a.rl_a,
                     a.quads, a.ra, a.ya, a.megas,
                     CASE WHEN w.drawn THEN NULL ELSE (a.team = w.win_team) END AS won
              FROM pm a
              JOIN pm b ON b.match_id = a.match_id AND b.cid <> a.cid
              JOIN winners w ON w.match_id = a.match_id
              WHERE w.n_teams = 2
            )
            SELECT split, cid, COUNT(*) AS games,
                   COUNT(*) FILTER (WHERE won) AS wins,
                   COUNT(*) FILTER (WHERE NOT won) AS losses,
                   ROUND(AVG(frags)::numeric,1) AS frags_pg,
                   ROUND(AVG(deaths)::numeric,1) AS deaths_pg,
                   ROUND(AVG(frags - deaths)::numeric,1) AS fragdiff_pg,
                   ROUND(AVG(dg)::numeric) AS dmg_given_pg,
                   ROUND(AVG(dt)::numeric) AS dmg_taken_pg,
                   ROUND((SUM(dg)::numeric / NULLIF(SUM(dt),0))::numeric, 2) AS ddr,
                   ROUND((SUM(lg_h)::numeric / NULLIF(SUM(lg_a),0))::numeric, 3) AS lg_acc,
                   ROUND((SUM(rl_v)::numeric / NULLIF(SUM(rl_a),0))::numeric, 3) AS rl_acc,
                   ROUND(AVG(quads)::numeric,1) AS quads_pg,
                   ROUND(AVG(ra)::numeric,1) AS ra_pg,
                   ROUND(AVG(ya)::numeric,1) AS ya_pg,
                   ROUND(AVG(megas)::numeric,1) AS megas_pg,
                   ROUND(AVG(spawnfrags)::numeric,1) AS spawnfrags_pg,
                   ROUND(AVG(tks)::numeric,2) AS tks_pg,
                   ROUND(AVG(dteam)::numeric) AS team_dmg_pg
            FROM tagged
            GROUP BY split, cid
            ORDER BY split, cid
        """, {"mode": mode, "cutoff": cutoff, "p1": p1, "p2": p2, "excl": excl})
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute("""
            SELECT m.match_map, COUNT(*) AS n
            FROM matches m
            WHERE m.match_id IN (
              SELECT p.match_id FROM players p JOIN matches mm ON mm.match_id=p.match_id
              WHERE mm.match_mode=%(mode)s
                AND mm.match_date > %(cutoff)s
                AND p.canonical_id IN (%(p1)s, %(p2)s)
              GROUP BY p.match_id HAVING COUNT(DISTINCT p.canonical_id)=2
                 AND NOT EXISTS (SELECT 1 FROM players px
                                 WHERE px.match_id = p.match_id
                                   AND px.canonical_id = ANY(%(excl)s)))
            GROUP BY m.match_map ORDER BY n DESC
        """, {"mode": mode, "cutoff": cutoff, "p1": p1, "p2": p2, "excl": excl})
        maps = [dict(r) for r in cur.fetchall()]
        cur.execute("""
            WITH shared AS (
              SELECT p.match_id
              FROM players p JOIN matches m ON m.match_id=p.match_id
              WHERE m.match_mode=%(mode)s
                AND m.match_date > %(cutoff)s
                AND p.canonical_id IN (%(p1)s, %(p2)s)
              GROUP BY p.match_id
              HAVING COUNT(DISTINCT p.canonical_id)=2
                 AND NOT EXISTS (SELECT 1 FROM players px
                                 WHERE px.match_id = p.match_id
                                   AND px.canonical_id = ANY(%(excl)s))
            ),
            pm AS (
              SELECT p.match_id, p.canonical_id AS cid, MIN(p.player_team) AS team,
                     SUM(p.player_frags) AS frags
              FROM players p
              WHERE p.match_id IN (SELECT match_id FROM shared)
                AND p.canonical_id IN (%(p1)s, %(p2)s)
              GROUP BY p.match_id, p.canonical_id
            ),
            tt AS (
              SELECT p.match_id, p.player_team AS team, SUM(p.player_frags) AS tf
              FROM players p WHERE p.match_id IN (SELECT match_id FROM shared)
              GROUP BY p.match_id, p.player_team
            ),
            winners AS (
              SELECT match_id, (ARRAY_AGG(team ORDER BY tf DESC))[1] AS win_team,
                     COUNT(*) AS n_teams, MAX(tf) = MIN(tf) AS drawn
              FROM tt GROUP BY match_id
            )
            SELECT CASE WHEN a.team = b.team THEN 'together' ELSE 'against' END AS split,
                   m.match_map, COUNT(*) AS n,
                   COUNT(*) FILTER (WHERE NOT w.drawn AND a.team = w.win_team) AS p1_wins
            FROM pm a
            JOIN pm b ON b.match_id = a.match_id AND b.cid <> a.cid
            JOIN winners w ON w.match_id = a.match_id AND w.n_teams = 2
            JOIN matches m ON m.match_id = a.match_id
            WHERE a.cid = %(p1)s
            GROUP BY 1, m.match_map ORDER BY 1, n DESC
        """, {"mode": mode, "cutoff": cutoff, "p1": p1, "p2": p2, "excl": excl})
        maps_by_split = {}
        for r in cur.fetchall():
            maps_by_split.setdefault(r["split"], []).append(
                {"map": r["match_map"], "n": r["n"], "p1_wins": r["p1_wins"]})
    return {"p1": p1, "p2": p2, "mode": mode, "days": days,
            "excluded": excl or None, "splits": rows, "maps": maps,
            "maps_by_split": maps_by_split}


@app.get("/api/h2h")
def head_to_head(
    response: Response,
    p1: str = Query(..., min_length=1, description="canonical_id of player A"),
    p2: str = Query(..., min_length=1, description="canonical_id of player B"),
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    recent_limit: int = Query(20, ge=1, le=100),
    since_days: int | None = Query(None, ge=1, le=10_000,
                                   description="restrict H2H rows to last N days; null = all time"),
):
    """Compare two players: head-to-head record + per-map breakdown + per-map
    prediction (OpenSkill predict_win on per-map ratings). Powers the /h2h page.

    p1 and p2 must be canonical_ids — use /api/search to resolve names first.
    """
    if p1 == p2:
        raise HTTPException(400, "p1 and p2 must be different players")
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"

    # Local import to avoid circular pollution at module load; openskill is only
    # needed in this one endpoint for predict_win.
    from openskill.models import PlackettLuce
    model = PlackettLuce(mu=1500.0, sigma=500.0, beta=250.0)

    with pg() as conn:
        cur = conn.cursor()

        # 1. Both players' canonical metadata + overall rating
        cur.execute("""
            SELECT pc.canonical_id, pc.display_name, pc.region, pc.region_confidence,
                   r.mu, r.sigma, r.conservative, r.matches_rated, r.wins, r.losses
            FROM players_canonical pc
            LEFT JOIN ratings r ON r.canonical_id = pc.canonical_id
                                AND r.mode = %s AND r.map = ''
            WHERE pc.canonical_id = ANY(%s)
        """, (mode, [p1, p2]))
        found = {r["canonical_id"]: dict(r) for r in cur.fetchall()}
        if p1 not in found or p2 not in found:
            raise HTTPException(404, f"player not found: {set([p1, p2]) - set(found)}")

        overall_cutoffs = _get_tier_cutoffs(cur, mode)

        def shape_player(cid):
            r = found[cid]
            cons = r.get("conservative")
            return {
                "canonical_id": cid,
                "display": r["display_name"],
                "region": r["region"],
                "mu": round(r["mu"], 1) if r.get("mu") is not None else None,
                "sigma": round(r["sigma"], 1) if r.get("sigma") is not None else None,
                "conservative": round(cons, 1) if cons is not None else None,
                "matches": r.get("matches_rated"),
                "wins": r.get("wins"),
                "losses": r.get("losses"),
                "tier": tier_for(cons, overall_cutoffs) if cons else None,
            }

        player_a = shape_player(p1)
        player_b = shape_player(p2)

        # Skill-profile shape per player — 5 axes matching the profile sidebar's
        # Skill Profile radar (LG / RL / DDR / ±frag / Net dmg). Both players
        # drawn on the same pentagon so the skill-mismatch is visible.
        cur.execute("""
            SELECT canonical_id,
                   AVG(player_lg_hits::float / NULLIF(player_lg_attacks, 0)) AS lg_accuracy,
                   AVG(player_rl_virtual::float / NULLIF(player_rl_attacks, 0)) AS rl_accuracy,
                   SUM(player_damage_given)::float / NULLIF(SUM(player_damage_taken), 0) AS avg_ddr,
                   AVG(player_frags - player_deaths)::float AS avg_frag_diff,
                   AVG(player_damage_given - player_damage_taken)::float AS avg_net_dmg
            FROM players p JOIN matches m ON m.match_id = p.match_id
            WHERE p.canonical_id = ANY(%s) AND m.match_mode = %s
            GROUP BY canonical_id
        """, ([p1, p2], mode))
        weapon_shape = {r["canonical_id"]: {
            "lg_accuracy": r["lg_accuracy"],
            "rl_accuracy": r["rl_accuracy"],
            "avg_ddr": r["avg_ddr"],
            "avg_frag_diff": r["avg_frag_diff"],
            "avg_net_dmg": r["avg_net_dmg"],
        } for r in cur.fetchall()}
        player_a["weapon_shape"] = weapon_shape.get(p1, {})
        player_b["weapon_shape"] = weapon_shape.get(p2, {})

        # Population min/max per axis (rated 1on1 players, last 365d).
        # Same algorithm as /api/divisions/avg-stats — drives radar normalization
        # so Div 4 ±frag/Net dmg negative values render proportionally instead
        # of collapsing to center.
        cur.execute("""
            WITH per_player AS (
                SELECT p.canonical_id,
                       AVG(p.player_lg_hits::float / NULLIF(p.player_lg_attacks, 0)) AS lg,
                       AVG(p.player_rl_virtual::float / NULLIF(p.player_rl_attacks, 0)) AS rl,
                       SUM(p.player_damage_given)::float / NULLIF(SUM(p.player_damage_taken), 0) AS ddr,
                       AVG(p.player_frags - p.player_deaths)::float AS frag_diff,
                       AVG(p.player_damage_given - p.player_damage_taken)::float AS net_dmg
                FROM players p
                JOIN matches m ON m.match_id = p.match_id
                JOIN ratings r ON r.canonical_id = p.canonical_id
                    AND r.mode = %(mode)s AND r.map = '' AND r.matches_rated >= 10
                WHERE m.match_mode = %(mode)s
                  AND m.match_date >= (NOW() - INTERVAL '365 days')::text
                GROUP BY p.canonical_id
                HAVING COUNT(*) >= 5
            )
            SELECT MIN(lg) AS lg_min, MAX(lg) AS lg_max,
                   MIN(rl) AS rl_min, MAX(rl) AS rl_max,
                   MIN(ddr) AS ddr_min, MAX(ddr) AS ddr_max,
                   MIN(frag_diff) AS fd_min, MAX(frag_diff) AS fd_max,
                   MIN(net_dmg) AS nd_min, MAX(net_dmg) AS nd_max
            FROM per_player
        """, {"mode": mode})
        rng = cur.fetchone() or {}
        skill_profile_ranges = {
            "lg_accuracy":   {"min": rng.get("lg_min"),  "max": rng.get("lg_max")},
            "rl_accuracy":   {"min": rng.get("rl_min"),  "max": rng.get("rl_max")},
            "avg_ddr":       {"min": rng.get("ddr_min"), "max": rng.get("ddr_max")},
            "avg_frag_diff": {"min": rng.get("fd_min"),  "max": rng.get("fd_max")},
            "avg_net_dmg":   {"min": rng.get("nd_min"),  "max": rng.get("nd_max")},
        }

        # 2. H2H summary across matches in this mode (optionally within a recent time window)
        date_clause = ""
        date_param = []
        if since_days:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()
            date_clause = " AND m.match_date >= %s"
            date_param = [since_iso]
        cur.execute(f"""
            SELECT m.match_id, m.match_date, m.match_map,
                   p1.player_frags AS f1, p1.player_damage_given AS dg1, p1.player_damage_taken AS dt1,
                   p2.player_frags AS f2, p2.player_damage_given AS dg2, p2.player_damage_taken AS dt2
            FROM matches m
            JOIN players p1 ON p1.match_id = m.match_id AND p1.canonical_id = %s
            JOIN players p2 ON p2.match_id = m.match_id AND p2.canonical_id = %s
            WHERE m.match_mode = %s{date_clause}
            ORDER BY m.match_date DESC
        """, [p1, p2, mode, *date_param])
        h2h_rows = cur.fetchall()

        total = len(h2h_rows)
        a_wins = sum(1 for r in h2h_rows if (r["f1"] or 0) > (r["f2"] or 0))
        b_wins = sum(1 for r in h2h_rows if (r["f2"] or 0) > (r["f1"] or 0))
        draws = total - a_wins - b_wins
        # Aggregate damage given/taken across H2H
        a_dg = sum(r["dg1"] or 0 for r in h2h_rows)
        a_dt = sum(r["dt1"] or 0 for r in h2h_rows)
        b_dg = sum(r["dg2"] or 0 for r in h2h_rows)
        b_dt = sum(r["dt2"] or 0 for r in h2h_rows)
        h2h_summary = {
            "matches": total,
            "wins_a": a_wins,
            "wins_b": b_wins,
            "draws": draws,
            "last_match": h2h_rows[0]["match_date"] if h2h_rows else None,
            "ddr_a": round(a_dg / a_dt, 2) if a_dt > 0 else None,
            "ddr_b": round(b_dg / b_dt, 2) if b_dt > 0 else None,
        }

        # 3. Per-map breakdown: where they've played each other + per-map ratings
        # for prediction. Aggregate H2H by map.
        per_map_h2h = {}
        for r in h2h_rows:
            m_name = r["match_map"]
            if m_name not in per_map_h2h:
                per_map_h2h[m_name] = {"matches": 0, "wins_a": 0, "wins_b": 0,
                                       "a_dg": 0, "a_dt": 0, "b_dg": 0, "b_dt": 0}
            agg = per_map_h2h[m_name]
            agg["matches"] += 1
            if (r["f1"] or 0) > (r["f2"] or 0):
                agg["wins_a"] += 1
            elif (r["f2"] or 0) > (r["f1"] or 0):
                agg["wins_b"] += 1
            agg["a_dg"] += r["dg1"] or 0
            agg["a_dt"] += r["dt1"] or 0
            agg["b_dg"] += r["dg2"] or 0
            agg["b_dt"] += r["dt2"] or 0

        # Both players' per-map ratings (one query)
        cur.execute("""
            SELECT canonical_id, map, mu, sigma, conservative, matches_rated, wins, losses
            FROM ratings
            WHERE canonical_id = ANY(%s) AND mode = %s AND map != ''
        """, ([p1, p2], mode))
        per_map_rating = {}  # {(cid, map): rating dict}
        for r in cur.fetchall():
            per_map_rating[(r["canonical_id"], r["map"])] = dict(r)

        # Top-N most-played maps in this mode — the "real" map pool.
        # Excludes one-off custom/weird maps so the H2H table stays focused
        # on the maps people actually compete on.
        cur.execute("""
            SELECT match_map FROM matches
            WHERE match_mode = %s AND match_map IS NOT NULL
            GROUP BY match_map ORDER BY count(*) DESC LIMIT 20
        """, (mode,))
        top_maps = {r["match_map"] for r in cur.fetchall()}

        # Filter rule (per user 2026-05-26):
        #   - at least 1 H2H match between these two players on this map
        #   - AND the map is in the top-20 most-played maps overall
        # No "rated only" filter — H2H presence is the signal we want.
        all_maps = {m for m in per_map_h2h.keys()
                    if per_map_h2h[m]["matches"] >= 1 and m in top_maps}

        maps_out = []
        for m_name in all_maps:
            ra = per_map_rating.get((p1, m_name))
            rb = per_map_rating.get((p2, m_name))
            h2h = per_map_h2h.get(m_name, {"matches": 0, "wins_a": 0, "wins_b": 0,
                                           "a_dg": 0, "a_dt": 0, "b_dg": 0, "b_dt": 0})

            # Prediction: only if both players have a per-map rating
            pred_a = pred_b = None
            if ra and rb:
                ra_obj = model.rating(mu=ra["mu"], sigma=ra["sigma"], name=p1)
                rb_obj = model.rating(mu=rb["mu"], sigma=rb["sigma"], name=p2)
                probs = model.predict_win([[ra_obj], [rb_obj]])
                pred_a = round(probs[0], 3)
                pred_b = round(probs[1], 3)

            maps_out.append({
                "map": m_name,
                "h2h_matches": h2h["matches"],
                "h2h_wins_a": h2h["wins_a"],
                "h2h_wins_b": h2h["wins_b"],
                "h2h_ddr_a": round(h2h["a_dg"] / h2h["a_dt"], 2) if h2h["a_dt"] > 0 else None,
                "h2h_ddr_b": round(h2h["b_dg"] / h2h["b_dt"], 2) if h2h["b_dt"] > 0 else None,
                "rating_a": {"cons": round(ra["conservative"], 1), "matches": ra["matches_rated"],
                             "wins": ra["wins"], "losses": ra["losses"]} if ra else None,
                "rating_b": {"cons": round(rb["conservative"], 1), "matches": rb["matches_rated"],
                             "wins": rb["wins"], "losses": rb["losses"]} if rb else None,
                "predict_win_a": pred_a,
                "predict_win_b": pred_b,
            })
        # Sort by total H2H matches (heaviest map first), then by combined per-map exposure.
        maps_out.sort(
            key=lambda x: (
                -x["h2h_matches"],
                -((x["rating_a"]["matches"] if x["rating_a"] else 0) +
                  (x["rating_b"]["matches"] if x["rating_b"] else 0)),
            )
        )

        # 4. Recent H2H matches (capped, for the timeline)
        recent = []
        for r in h2h_rows[:recent_limit]:
            recent.append({
                "match_id": r["match_id"],
                "date": r["match_date"],
                "map": r["match_map"],
                "frags_a": r["f1"], "frags_b": r["f2"],
                "ddr_a": round((r["dg1"] or 0) / (r["dt1"] or 1), 2) if r["dt1"] else None,
                "ddr_b": round((r["dg2"] or 0) / (r["dt2"] or 1), 2) if r["dt2"] else None,
            })

        # 5. Overall prediction (using overall ratings) — single number for the headline
        overall_pred_a = overall_pred_b = None
        if player_a["mu"] is not None and player_b["mu"] is not None:
            oa = model.rating(mu=player_a["mu"], sigma=player_a["sigma"], name=p1)
            ob = model.rating(mu=player_b["mu"], sigma=player_b["sigma"], name=p2)
            probs = model.predict_win([[oa], [ob]])
            overall_pred_a = probs[0]
            # H2H blend (added 2026-08-17, backtested: 0.4115 → 0.4086 logloss on
            # pairs with ≥10 prior meetings). One global rating can't encode
            # non-transitive matchups (sane beats bogojoker 23-21 lifetime while
            # rating-only said 35% — style pairings are real). Shrink toward the
            # observed pair record with 8 pseudo-games of rating-implied prior;
            # below 10 meetings the record is too noisy to move the headline.
            H2H_MIN_GAMES, H2H_PRIOR_WEIGHT = 10, 8.0
            n_h2h = (h2h_summary.get("wins_a") or 0) + (h2h_summary.get("wins_b") or 0)
            if n_h2h >= H2H_MIN_GAMES:
                h2h_rate = h2h_summary["wins_a"] / n_h2h
                overall_pred_a = ((n_h2h * h2h_rate + H2H_PRIOR_WEIGHT * overall_pred_a)
                                  / (n_h2h + H2H_PRIOR_WEIGHT))
            overall_pred_a = round(overall_pred_a, 3)
            overall_pred_b = round(1.0 - overall_pred_a, 3)

    return {
        "mode": mode,
        "player_a": player_a,
        "player_b": player_b,
        "h2h": h2h_summary,
        "overall_predict_win_a": overall_pred_a,
        "overall_predict_win_b": overall_pred_b,
        "maps": maps_out,
        "recent_matches": recent,
        "skill_profile_ranges": skill_profile_ranges,
    }


@app.get("/api/maps")
def list_maps(mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"), min_players: int = Query(5, ge=1, le=1000)):
    """List every map that has OpenSkill ratings in this mode, sorted by how many
    players are rated on it. Powers the map dropdown on /rankings/maps."""
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT map, COUNT(*) AS players
            FROM ratings
            WHERE mode = %s AND map != ''
            GROUP BY map HAVING COUNT(*) >= %s
            ORDER BY players DESC
        """, (mode, min_players))
        return {"mode": mode, "maps": [{"map": r["map"], "players": r["players"]} for r in cur.fetchall()]}


# ── Rating history (chronological mu/sigma over time) ─────────────────────────

@app.get("/api/players/{canonical_id}/rating-history")
def rating_history(
    response: Response,
    canonical_id: str,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    map: str = Query("", description="Empty = overall mode rating; else map name"),
    limit: int = Query(20000, ge=1, le=50000),
):
    """Per-match OpenSkill trajectory for a player. Each row is one rated match
    with mu_after, sigma_after, conservative-after, delta, opponent. Used to draw
    the rating history chart on the profile page. High default limit so even players
    with multi-thousand-match histories (Cronus = 5144) get full coverage."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"

    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT match_date, opponent_cid, outcome,
                   mu_after, sigma_after, delta,
                   (mu_after - 3 * sigma_after) AS conservative_after
            FROM rating_history
            WHERE canonical_id = %s AND mode = %s AND map = %s
            ORDER BY match_date ASC
            LIMIT %s
        """, (canonical_id, mode, map, limit))
        out = []
        for r in cur.fetchall():
            out.append({
                "match_date": r["match_date"],
                "opponent_cid": r["opponent_cid"],
                "outcome": r["outcome"],
                "mu": round(r["mu_after"], 1),
                "sigma": round(r["sigma_after"], 1),
                "conservative": round(r["conservative_after"], 1),
                "delta": round(r["delta"], 2) if r["delta"] is not None else 0,
            })
    return {"canonical_id": canonical_id, "mode": mode, "map": map, "count": len(out), "points": out}


# ── Per-division weapon-stat averages (for profile donut reference rings) ────

@app.get("/api/divisions/avg-stats")
def divisions_avg_stats(
    response: Response,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    since_days: int = Query(90, ge=1, le=10_000),
):
    """For each division, return the average weapon-accuracy + item-pickup stats
    across all players currently in that division, computed over matches in the
    last `since_days`. Used by profile donuts to render a 'where you sit vs your
    division' reference marker."""
    response.headers["Cache-Control"] = "public, max-age=600, stale-while-revalidate=3600"
    since_iso = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()

    with pg() as conn:
        cur = conn.cursor()
        cutoffs = _get_tier_cutoffs(cur, mode)
        if not cutoffs:
            return {"mode": mode, "since_days": since_days, "divisions": {}}

        # Map each rated player to their current division (based on cons cutoffs),
        # then aggregate match-level stats from the players table within the window.
        # CASE chain mirrors the order of TIER_SPECS so higher cutoffs win first.
        cur.execute("""
            WITH player_div AS (
                SELECT canonical_id,
                       CASE
                           WHEN conservative >= %(c0)s THEN 'div0'
                           WHEN conservative >= %(c1)s THEN 'div1'
                           WHEN conservative >= %(c2)s THEN 'div2'
                           WHEN conservative >= %(c3)s THEN 'div3'
                           ELSE 'div4'
                       END AS div
                FROM ratings
                WHERE mode = %(mode)s AND map = '' AND matches_rated >= 10
            )
            SELECT pd.div,
                   AVG(p.player_lg_hits::float / NULLIF(p.player_lg_attacks, 0)) AS lg_accuracy,
                   AVG(p.player_rl_virtual::float / NULLIF(p.player_rl_attacks, 0)) AS rl_accuracy,
                   AVG(p.player_ssg_hits::float / NULLIF(p.player_ssg_attacks, 0)) AS ssg_accuracy,
                   AVG(p.player_sg_hits::float / NULLIF(p.player_sg_attacks, 0)) AS sg_accuracy,
                   AVG(p.player_gl_directs::float / NULLIF(p.player_gl_attacks, 0)) AS gl_accuracy,
                   AVG(p.player_ra_taken)::float AS avg_ra,
                   AVG(p.player_ya_taken)::float AS avg_ya,
                   AVG(p.player_ga_taken)::float AS avg_ga,
                   AVG(p.player_health100_taken)::float AS avg_mh,
                   -- Composite metrics used by the new 1on1-focused radar
                   SUM(p.player_damage_given)::float / NULLIF(SUM(p.player_damage_taken), 0) AS avg_ddr,
                   AVG(p.player_frags - p.player_deaths)::float AS avg_frag_diff,
                   AVG(p.player_damage_given - p.player_damage_taken)::float AS avg_net_dmg,
                   COUNT(DISTINCT pd.canonical_id) AS player_count,
                   COUNT(*) AS match_player_rows
            FROM player_div pd
            JOIN players p ON p.canonical_id = pd.canonical_id
            JOIN matches m ON m.match_id = p.match_id
            WHERE m.match_mode = %(mode)s AND m.match_date >= %(since)s
            GROUP BY pd.div
        """, {
            "mode": mode, "since": since_iso,
            "c0": cutoffs.get("div0", float("inf")),
            "c1": cutoffs.get("div1", float("inf")),
            "c2": cutoffs.get("div2", float("inf")),
            "c3": cutoffs.get("div3", float("inf")),
        })
        out = {}
        for r in cur.fetchall():
            out[r["div"]] = {
                "lg_accuracy": r["lg_accuracy"],
                "rl_accuracy": r["rl_accuracy"],
                "ssg_accuracy": r["ssg_accuracy"],
                "sg_accuracy": r["sg_accuracy"],
                "gl_accuracy": r["gl_accuracy"],
                "avg_ra": r["avg_ra"],
                "avg_ya": r["avg_ya"],
                "avg_ga": r["avg_ga"],
                "avg_mh": r["avg_mh"],
                # New Skill Profile metrics (2026-05-27) — needed by the radar overlay
                "avg_ddr": r["avg_ddr"],
                "avg_frag_diff": r["avg_frag_diff"],
                "avg_net_dmg": r["avg_net_dmg"],
                "player_count": r["player_count"],
                "match_player_rows": r["match_player_rows"],
            }
        # Population min/max per axis — drives the radar's scale so the inner
        # pentagon = worst rated player, outer pentagon = best rated player.
        # Hardcoded caps used to collapse Div 3/4 polygons toward center because
        # negative ±frag / Net dmg / sub-1.0 DDR clamped at 0. With real ranges
        # everyone's polygon sits proportionally on the same scale.
        cur.execute("""
            WITH per_player AS (
                SELECT p.canonical_id,
                       AVG(p.player_lg_hits::float / NULLIF(p.player_lg_attacks, 0)) AS lg,
                       AVG(p.player_rl_virtual::float / NULLIF(p.player_rl_attacks, 0)) AS rl,
                       SUM(p.player_damage_given)::float / NULLIF(SUM(p.player_damage_taken), 0) AS ddr,
                       AVG(p.player_frags - p.player_deaths)::float AS frag_diff,
                       AVG(p.player_damage_given - p.player_damage_taken)::float AS net_dmg
                FROM players p
                JOIN matches m ON m.match_id = p.match_id
                JOIN ratings r ON r.canonical_id = p.canonical_id
                    AND r.mode = %(mode)s AND r.map = '' AND r.matches_rated >= 10
                WHERE m.match_mode = %(mode)s AND m.match_date >= %(since)s
                GROUP BY p.canonical_id
                HAVING COUNT(*) >= 5
            )
            SELECT MIN(lg) AS lg_min, MAX(lg) AS lg_max,
                   MIN(rl) AS rl_min, MAX(rl) AS rl_max,
                   MIN(ddr) AS ddr_min, MAX(ddr) AS ddr_max,
                   MIN(frag_diff) AS fd_min, MAX(frag_diff) AS fd_max,
                   MIN(net_dmg) AS nd_min, MAX(net_dmg) AS nd_max
            FROM per_player
        """, {"mode": mode, "since": since_iso})
        rng = cur.fetchone() or {}
        ranges = {
            "lg_accuracy":   {"min": rng.get("lg_min"), "max": rng.get("lg_max")},
            "rl_accuracy":   {"min": rng.get("rl_min"), "max": rng.get("rl_max")},
            "avg_ddr":       {"min": rng.get("ddr_min"), "max": rng.get("ddr_max")},
            "avg_frag_diff": {"min": rng.get("fd_min"), "max": rng.get("fd_max")},
            "avg_net_dmg":   {"min": rng.get("nd_min"), "max": rng.get("nd_max")},
        }
    return {"mode": mode, "since_days": since_days, "divisions": out, "ranges": ranges}


# ── Full profile (drop-in replacement for the static profile JSON shape) ───────

@app.get("/api/players/{canonical_id}/full")
def player_profile_full(
    response: Response,
    canonical_id: str,
    window: str = Query("90", description="'7' | '30' | '90' | '365' | 'all'"),
):
    """Returns the same JSON shape as /profiles/{id}.json so the frontend can
    swap fetch URLs without changing render logic. Single-window for now —
    other windows are fetched lazily as the user clicks the window pill."""
    # Profile data only changes when rate.py runs (≈ daily), so cache HARD at the
    # CDN edge (5min fresh) + serve-stale-while-revalidating for a day. Long TTL
    # is what keeps origin/DB load low — the db-f1-micro can't take a per-request
    # origin hit per profile view (2026-06-03 pool-exhaustion incident).
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"

    # 'all' = no date filter (None). Otherwise it's a day count.
    window_key = window
    if window == "all":
        days = None
    else:
        try:
            days = int(window)
        except ValueError:
            raise HTTPException(400, "window must be int or 'all'")
        if days < 1 or days > 3650:
            raise HTTPException(400, "window out of range")

    requested = canonical_id
    with pg() as conn:
        cur = conn.cursor()
        # Player resolution — follow an alias/merge-emptied id (george -> war)
        canonical_id = _resolve_merged_canonical(cur, canonical_id)
        cur.execute("""
            SELECT canonical_id, display_name, login,
                   region, region_confidence, region_distribution
            FROM players_canonical WHERE canonical_id = %s
        """, (canonical_id,))
        canon = cur.fetchone()
        if not canon:
            raise HTTPException(404, "player not found")

        # Career
        career = profile_pg.career(cur, canonical_id)

        # Per-mode ratings (overall) + tier + diversity-adjusted conservative
        cur.execute("""
            SELECT mode, mu, sigma, conservative, matches_rated, wins, losses, draws, updated_at,
                   COALESCE(unique_opponents, 0) AS unique_opponents,
                   (SELECT COUNT(*) + 1 FROM ratings r2
                    WHERE r2.mode = r.mode AND r2.map = '' AND r2.mu > r.mu
                      AND r2.sigma <= 150) AS rank,
                   (SELECT COUNT(*) FROM ratings r3 WHERE r3.mode = r.mode AND r3.map = ''
                      AND r3.sigma <= 150) AS total_rated
            FROM ratings r WHERE canonical_id = %s AND map = ''
        """, (canonical_id,))
        ratings = {"1on1": None, "2on2": None, "4on4": None}
        mode_rows = cur.fetchall()
        cutoffs_by_mode = {r["mode"]: _get_tier_cutoffs(cur, r["mode"]) for r in mode_rows}
        for r in mode_rows:
            factor = diversity_factor(r["unique_opponents"], threshold=DIVERSITY_THRESHOLD_OVERALL)
            sigma_eff = r["sigma"] * factor
            conservative_eff = r["mu"] - 3 * sigma_eff
            ratings[r["mode"]] = {
                "rank_provisional": (sigma_eff > PROVISIONAL_SIGMA_MAX
                                     or r["unique_opponents"] < DIVERSITY_THRESHOLD_OVERALL),
                "mu": round(r["mu"], 1),
                "sigma": round(r["sigma"], 1),
                "sigma_effective": round(sigma_eff, 1),
                "conservative": round(conservative_eff, 1),
                "conservative_raw": round(r["conservative"], 1),
                "matches": r["matches_rated"],
                "unique_opponents": r["unique_opponents"],
                "provisional": (sigma_eff > PROVISIONAL_SIGMA_MAX
                            or r["unique_opponents"] < DIVERSITY_THRESHOLD_OVERALL),
                "wins": r["wins"],
                "losses": r["losses"],
                "draws": r["draws"],
                "rank": r["rank"],
                "total_rated": r["total_rated"],
                "tier": tier_for(r["mu"], cutoffs_by_mode.get(r["mode"])),
                "updated_at": r["updated_at"],
            }

        # Per-map OpenSkill (1on1 only for now) — tier cutoffs computed per-map.
        cur.execute("""
            SELECT map, mu, sigma, conservative, matches_rated, wins, losses, draws,
                   COALESCE(unique_opponents, 0) AS unique_opponents,
                   (SELECT COUNT(*) + 1 FROM ratings r2
                    WHERE r2.mode = r.mode AND r2.map = r.map AND r2.mu > r.mu
                      AND r2.sigma <= 150) AS rank,
                   (SELECT COUNT(*) FROM ratings r3 WHERE r3.mode = r.mode AND r3.map = r.map
                      AND r3.sigma <= 150) AS total_rated
            FROM ratings r WHERE canonical_id = %s AND mode = '1on1' AND map != ''
        """, (canonical_id,))
        map_ratings_1on1 = {}
        for r in cur.fetchall():
            factor = diversity_factor(r["unique_opponents"], threshold=DIVERSITY_THRESHOLD_PER_MAP)
            sigma_eff = r["sigma"] * factor
            conservative_eff = r["mu"] - 3 * sigma_eff
            map_ratings_1on1[r["map"]] = {
                "mu": round(r["mu"], 1),
                "sigma": round(r["sigma"], 1),
                "sigma_effective": round(sigma_eff, 1),
                "conservative": round(conservative_eff, 1),
                "conservative_raw": round(r["conservative"], 1),
                "matches": r["matches_rated"],
                "unique_opponents": r["unique_opponents"],
                "provisional": r["unique_opponents"] < DIVERSITY_THRESHOLD_PER_MAP,
                "wins": r["wins"],
                "losses": r["losses"],
                "draws": r["draws"],
                "rank": r["rank"],
                "total_rated": r["total_rated"],
            }

        # The window payload (single window — call again with ?window=30 etc to swap)
        win_payload = profile_pg.build_window(cur, canonical_id, days=days)
        # Enrich by_map_1on1 with per-map ELO for the Maps card
        for row in win_payload["by_map_1on1"]:
            mr = map_ratings_1on1.get(row["bucket"])
            if mr:
                row["rating"] = mr["mu"]
                row["mu"] = mr["mu"]
                row["sigma"] = mr["sigma"]
                row["rated_matches"] = mr["matches"]
                row["rank"] = mr["rank"]
                row["total_rated"] = mr["total_rated"]
        # No prior period for the 'all' window (there's nothing before "all time").
        win_payload["prior"] = profile_pg.build_prior(cur, canonical_id, days=days) if days else None
        win_payload["year_ago"] = None  # skip year_ago for now — rarely used, expensive

        # Recent matches list for the Recent tab + Overview's last-10 strip.
        # Shape mirrors the legacy static /profiles/*.json: match_mode/match_map
        # (not mode/map), player_frags + opponent_frags + outcome (W/L/D) for the
        # 1on1 row, accuracy fields. Profile.html's recentTable column defs
        # depend on these exact key names.
        cur.execute("""
            WITH me AS (
                SELECT m.match_id, m.match_date, m.match_mode, m.match_map,
                       m.match_dmm, m.server_hostname,
                       p.player_frags, p.player_deaths,
                       (p.player_lg_hits::float / NULLIF(p.player_lg_attacks, 0)) AS lg_acc,
                       (p.player_rl_virtual::float / NULLIF(p.player_rl_attacks, 0)) AS rl_acc
                FROM matches m JOIN players p ON p.match_id = m.match_id
                WHERE p.canonical_id = %(cid)s
                ORDER BY m.match_date DESC
                LIMIT 50
            ),
            opp AS (
                -- For 1on1 only: the other player in the match is the opponent.
                -- For 2on2/4on4 leave opponent_name = null (the recentTable shows '—').
                -- Prefer the canonical display_name (clean) over raw player_name
                -- (which has color/escape codes like cr\5onus). Fall back to
                -- canonical_id if display_name is null, then raw name as last resort.
                SELECT me.match_id,
                       MAX(COALESCE(pc.display_name, p2.canonical_id, p2.player_name))
                           FILTER (WHERE p2.canonical_id IS DISTINCT FROM %(cid)s) AS opponent_name,
                       MAX(p2.player_frags)
                           FILTER (WHERE p2.canonical_id IS DISTINCT FROM %(cid)s) AS opponent_frags
                FROM me
                JOIN players p2 ON p2.match_id = me.match_id
                LEFT JOIN players_canonical pc ON pc.canonical_id = p2.canonical_id
                WHERE me.match_mode = '1on1'
                GROUP BY me.match_id
            )
            SELECT me.match_id, me.match_date, me.match_mode, me.match_map, me.match_dmm,
                   me.server_hostname, me.player_frags, me.player_deaths,
                   me.lg_acc, me.rl_acc,
                   opp.opponent_name, opp.opponent_frags,
                   rh.delta AS rating_delta, rh.mu_after AS rating_after,
                   CASE
                       WHEN me.match_mode = '1on1' AND opp.opponent_frags IS NOT NULL THEN
                           CASE
                               WHEN me.player_frags > opp.opponent_frags THEN 'win'
                               WHEN me.player_frags < opp.opponent_frags THEN 'loss'
                               ELSE 'draw'
                           END
                       ELSE NULL  -- 2on2/4on4 outcome needs team join, skip for now
                   END AS outcome
            FROM me LEFT JOIN opp ON opp.match_id = me.match_id
            -- The overall mode rating's move for this game (map='' row; unrated games have none).
            LEFT JOIN rating_history rh ON rh.canonical_id = %(cid)s AND rh.mode = me.match_mode
                                       AND rh.map = '' AND rh.match_id = me.match_id
            ORDER BY me.match_date DESC
        """, {"cid": canonical_id})
        recent_matches = [dict(r) for r in cur.fetchall()]

    level_info = _fours_level(cur, canonical_id)
    return {
        "player": canon["display_name"],
        "canonical_id": canon["canonical_id"],
        "aliases": canonical_id,
        "career": career,
        "ratings": ratings,
        "map_ratings_1on1": map_ratings_1on1,
        **({"resolved_from": requested} if canonical_id != requested else {}),
        "windows_available": ["7", "30", "90", "365", "all"],
        "default_window": window_key,
        "windows": {window_key: win_payload},
        "recent_matches": recent_matches,
        "level": level_info,
    }


# ── Per-map breakdown ──────────────────────────────────────────────────────────

@app.get("/api/players/{canonical_id}/maps/{map_name}/opponents")
def player_opponents_on_map(canonical_id: str, map_name: str, limit: int = Query(8, ge=1, le=50)):
    """Top 1on1 opponents the player has faced ON a specific map. Used by the
    Maps deep-dive's expand panel so 'Top opponents' actually reflects the map
    you clicked on, not the player's global 1on1 H2H list."""
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            WITH my_matches AS (
                SELECT m.match_id, p.player_name, p.player_frags
                FROM players p JOIN matches m ON m.match_id = p.match_id
                WHERE p.canonical_id = %(cid)s
                  AND m.match_mode = '1on1' AND m.match_map = %(map)s
            ),
            h2h AS (
                SELECT
                    COALESCE(opp.canonical_id, opp.player_name) AS opponent_key,
                    MAX(COALESCE(pc.display_name, opp.canonical_id, opp.player_name)) AS opponent,
                    COUNT(*) AS matches,
                    SUM(CASE WHEN my.player_frags > opp.player_frags THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN my.player_frags < opp.player_frags THEN 1 ELSE 0 END) AS losses,
                    AVG(my.player_frags - opp.player_frags) AS avg_frag_diff,
                    MAX(opp.player_name) AS sample_name
                FROM my_matches my
                JOIN players opp ON opp.match_id = my.match_id AND opp.player_name <> my.player_name
                LEFT JOIN players_canonical pc ON pc.canonical_id = opp.canonical_id
                GROUP BY COALESCE(opp.canonical_id, opp.player_name)
                ORDER BY matches DESC
                LIMIT %(limit)s
            )
            SELECT * FROM h2h
        """, {"cid": canonical_id, "map": map_name, "limit": limit})
        out = []
        for r in cur.fetchall():
            out.append({
                "opponent_canonical_id": r["opponent_key"],
                "opponent": r["opponent"],
                "matches": r["matches"],
                "wins": r["wins"],
                "losses": r["losses"],
                "win_rate": round(r["wins"] / r["matches"], 3) if r["matches"] else None,
                "avg_frag_diff": round(float(r["avg_frag_diff"]), 2) if r["avg_frag_diff"] is not None else None,
            })
    return {"canonical_id": canonical_id, "map": map_name, "opponents": out}


@app.get("/api/players/{canonical_id}/maps")
def player_maps(canonical_id: str, min_matches: int = Query(5, ge=1, le=100)):
    with pg() as conn:
        cur = conn.cursor()
        # Lifetime per-map stats for this player in 1on1, joined with per-map OpenSkill.
        cur.execute("""
            WITH pm AS (
                SELECT m.match_map AS bucket,
                       COUNT(*) AS matches,
                       SUM(CASE WHEN p.player_frags > opp.player_frags THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN p.player_frags < opp.player_frags THEN 1 ELSE 0 END) AS losses,
                       AVG(p.player_frags - opp.player_frags) AS avg_frag_diff,
                       AVG(p.player_frags::float) AS avg_frags,
                       AVG(p.player_lg_hits::float / NULLIF(p.player_lg_attacks,0)) AS lg_accuracy,
                       AVG(p.player_rl_virtual::float / NULLIF(p.player_rl_attacks,0)) AS rl_accuracy,
                       MAX(m.match_date) AS last_played
                FROM players p
                JOIN matches m ON m.match_id = p.match_id AND m.match_mode = '1on1'
                JOIN players opp ON opp.match_id = p.match_id AND opp.canonical_id != p.canonical_id
                WHERE p.canonical_id = %(cid)s
                GROUP BY m.match_map
            )
            SELECT pm.*,
                   r.mu, r.sigma, r.conservative,
                   (SELECT COUNT(*) + 1 FROM ratings r2
                    WHERE r2.mode = '1on1' AND r2.map = pm.bucket
                      AND r2.conservative > r.conservative) AS rank,
                   (SELECT COUNT(*) FROM ratings r3
                    WHERE r3.mode = '1on1' AND r3.map = pm.bucket) AS total_rated
            FROM pm
            LEFT JOIN ratings r ON r.canonical_id = %(cid)s AND r.mode = '1on1' AND r.map = pm.bucket
            WHERE pm.matches >= %(min)s
            ORDER BY r.conservative DESC NULLS LAST, pm.matches DESC
        """, {"cid": canonical_id, "min": min_matches})

        out = []
        for r in cur.fetchall():
            out.append({
                "bucket": r["bucket"],
                "matches": r["matches"],
                "wins": r["wins"],
                "losses": r["losses"],
                "win_rate": round(r["wins"] / r["matches"], 3) if r["matches"] else None,
                "avg_frag_diff": round(r["avg_frag_diff"], 2) if r["avg_frag_diff"] is not None else None,
                "avg_frags": round(r["avg_frags"], 2) if r["avg_frags"] is not None else None,
                "lg_accuracy": round(r["lg_accuracy"], 3) if r["lg_accuracy"] is not None else None,
                "rl_accuracy": round(r["rl_accuracy"], 3) if r["rl_accuracy"] is not None else None,
                "last_played": r["last_played"],
                "rating": round(r["conservative"], 1) if r["conservative"] is not None else None,
                "mu": round(r["mu"], 1) if r["mu"] is not None else None,
                "sigma": round(r["sigma"], 1) if r["sigma"] is not None else None,
                "rank": r["rank"],
                "total_rated": r["total_rated"],
            })
    return {"canonical_id": canonical_id, "mode": "1on1", "maps": out}


# ── Players index ──────────────────────────────────────────────────────────────

@app.get("/api/players")
def players_index(
    threshold: int = Query(10, ge=1, le=10000),
    recent_min: int = Query(5, ge=1, le=10000),
    recent_window_days: int = Query(90, ge=1, le=3650),
):
    """Full player index — the live replacement for /profiles/index.json.
    Includes every canonical player meeting EITHER lifetime threshold OR
    recent-activity threshold (so active newcomers show up before they
    cross the lifetime bar)."""
    # match_date is stored as text; cast to timestamptz for window comparison.
    # Pass days as int and build the interval Postgres-side to avoid a string
    # concat in SQL.
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            WITH stats AS (
                SELECT p.canonical_id,
                       pc.display_name,
                       COUNT(DISTINCT p.match_id) AS matches,
                       SUM(CASE WHEN m.match_date::timestamptz >= NOW() - (%(days)s || ' days')::interval
                                THEN 1 ELSE 0 END) AS recent_matches,
                       MIN(m.match_date) AS first_seen,
                       MAX(m.match_date) AS last_seen
                FROM players p
                JOIN matches m ON m.match_id = p.match_id
                LEFT JOIN players_canonical pc ON pc.canonical_id = p.canonical_id
                WHERE p.canonical_id IS NOT NULL
                GROUP BY p.canonical_id, pc.display_name
            )
            SELECT canonical_id, display_name, matches, first_seen, last_seen
            FROM stats
            WHERE matches >= %(threshold)s OR recent_matches >= %(recent_min)s
            ORDER BY matches DESC
        """, {"days": recent_window_days, "threshold": threshold, "recent_min": recent_min})
        rows = cur.fetchall()
    players = [
        {
            "canonical_id": r["canonical_id"],
            "display": r["display_name"] or r["canonical_id"],
            "matches": r["matches"],
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
        }
        for r in rows
    ]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(players),
        "players": players,
    }


def _items_by_map(cur, maps: set) -> dict:
    """Load BSP item locations [{kind,x,y,z}] per map from map_annotations.
    Powers first-item-intent (armor-first vs weapon-first). Returns {map: items};
    maps without entity data are simply absent (intent skipped for them)."""
    maps = [m for m in maps if m]
    if not maps:
        return {}
    cur.execute(
        "SELECT map, entities->'items' AS items FROM map_annotations "
        "WHERE map = ANY(%s) AND entities ? 'items'",
        (maps,),
    )
    return {r["map"]: r["items"] for r in cur.fetchall()}


def _spawns_by_map(cur, maps: set) -> dict:
    """BSP spawn entities per map (for FSO first-spawn extraction + deep-analyze)."""
    maps = [m for m in maps if m]
    if not maps:
        return {}
    cur.execute(
        "SELECT map, entities->'spawns' AS spawns FROM map_annotations "
        "WHERE map = ANY(%s) AND entities ? 'spawns'",
        (maps,),
    )
    return {r["map"]: r["spawns"] for r in cur.fetchall()}


_COACHING_DDL = """
CREATE TABLE IF NOT EXISTS coaching_runs (
  id BIGSERIAL PRIMARY KEY, canonical_id TEXT NOT NULL, mode TEXT NOT NULL,
  run_date DATE NOT NULL, matches_analyzed INT, wins INT, losses INT,
  metrics JSONB, levers JSONB, narration TEXT, narration_source TEXT,
  created_at TIMESTAMPTZ DEFAULT now(), UNIQUE (canonical_id, mode, run_date));
CREATE TABLE IF NOT EXISTS match_analysis (
  id BIGSERIAL PRIMARY KEY, game_id BIGINT NOT NULL, canonical_id TEXT NOT NULL,
  map TEXT, result TEXT, timeline JSONB, analysis TEXT, source TEXT, model TEXT,
  created_at TIMESTAMPTZ DEFAULT now(), UNIQUE (game_id, canonical_id));
"""


def _ensure_coaching_tables(cur):
    """Idempotent: create coaching_runs + match_analysis if missing. Cheap; lets
    the feature self-provision in prod without a separate migration step."""
    cur.execute(_COACHING_DDL)
    # report column added 2026-06-03 for durable cross-session restore of the
    # last full coaching report (not just the metrics snapshot).
    cur.execute("ALTER TABLE coaching_runs ADD COLUMN IF NOT EXISTS report JSONB")


# ── Coaching (AI coach metric layer) ─────────────────────────────────────────
# Deterministic coaching primitives over a player's recent matches: item
# control, stack-at-engagement, restack efficiency, accuracy, death weapons —
# split win vs loss. The weakness engine + LLM narration sit on top of this.
# See docs/ai_coaching_platform.md. Heavy (parses N demos via mvd-api), so
# cache hard and cap N.

@app.get("/api/players/{canonical_id}/coaching/metrics")
def coaching_metrics(
    canonical_id: str,
    response: Response,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    limit: int = Query(15, ge=1, le=40),
):
    """Compute coaching primitives over the player's most recent `limit` matches
    in `mode` that have parseable demos (positive match_id = hub gameId). Returns
    per-match rows + a win/loss aggregate. Cached 1h (demos are immutable)."""
    import coaching as coaching_mod
    response.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id = %s", (canonical_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "player not found")
        display = row["display_name"]
        # Recent matches with a resolvable hub gameId + the W/L outcome.
        # hub_game_id is the demo-addressing key for BOTH epochs (new rows where
        # match_id IS the gameId, and old migrated rows where it's a negative
        # hash but hub_game_id was backfilled from the demo filename).
        cur.execute("""
            SELECT m.hub_game_id AS game_id, m.match_map AS map,
                   p.player_frags AS mf, opp.player_frags AS of,
                   p.player_spawnfrags AS my_sf, opp.player_spawnfrags AS opp_sf
            FROM players p
            JOIN matches m ON m.match_id = p.match_id AND m.match_mode = %(mode)s
            JOIN players opp ON opp.match_id = p.match_id AND opp.canonical_id <> p.canonical_id
            WHERE p.canonical_id = %(cid)s AND m.hub_game_id IS NOT NULL
            ORDER BY m.match_date DESC
            LIMIT %(limit)s
        """, {"cid": canonical_id, "mode": mode, "limit": limit})
        matches = cur.fetchall()
        items_by_map = _items_by_map(cur, {mr["map"] for mr in matches})

    per_match, results = [], []
    for mrow in matches:
        m = coaching_mod.match_metrics(mrow["game_id"], display,
                                       item_locs=items_by_map.get(mrow["map"]))
        if m is not None:
            # KTX-side spawn stats ride in from the DB row (not demo-derived).
            my_sf, opp_sf = mrow["my_sf"] or 0, mrow["opp_sf"] or 0
            m["spawnfrags"] = my_sf
            m["opp_spawnfrags"] = opp_sf
            m["spawnfrag_diff"] = my_sf - opp_sf
        per_match.append(m)
        results.append("W" if (mrow["mf"] or 0) > (mrow["of"] or 0) else "L")
    parsed = [m for m in per_match if m]
    agg = coaching_mod.aggregate(per_match, results)
    return {
        "canonical_id": canonical_id,
        "display": display,
        "mode": mode,
        "requested": len(matches),
        "parsed": len(parsed),
        "aggregate": agg,
        "matches": [
            {**m, "result": r}
            for m, r in zip(per_match, results) if m
        ],
    }


@app.get("/api/players/{canonical_id}/coaching/report")
def coaching_report(
    canonical_id: str,
    response: Response,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
    limit: int = Query(15, ge=1, le=40),
):
    """Full coaching read: metrics -> ranked weakness levers -> narration.
    The narration is LLM (Claude) when ANTHROPIC_API_KEY is configured, else a
    deterministic template. Cached 1h. This is the Coach tab's data source."""
    import coaching as coaching_mod
    import coaching_weakness
    import coaching_narrate
    import coaching_fso
    response.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id = %s", (canonical_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "player not found")
        display = row["display_name"]
        # hub_game_id is the demo-addressing key for both data epochs (see the
        # metrics endpoint above). Backfilled for ~99% of old migrated matches.
        cur.execute("""
            SELECT m.hub_game_id AS game_id, m.match_map AS map,
                   p.player_frags AS mf, opp.player_frags AS of,
                   opp.player_name AS opp_name, m.match_date AS date
            FROM players p
            JOIN matches m ON m.match_id = p.match_id AND m.match_mode = %(mode)s
            JOIN players opp ON opp.match_id = p.match_id AND opp.canonical_id <> p.canonical_id
            WHERE p.canonical_id = %(cid)s AND m.hub_game_id IS NOT NULL
            ORDER BY m.match_date DESC LIMIT %(limit)s
        """, {"cid": canonical_id, "mode": mode, "limit": limit})
        matches = cur.fetchall()
        maps = {mr["map"] for mr in matches}
        items_by_map = _items_by_map(cur, maps)
        spawn_locs_by_map = _spawns_by_map(cur, maps)
        fso_benchmark = coaching_fso.load_benchmark(cur, maps)

    per_match, results = [], []
    for mrow in matches:
        per_match.append(coaching_mod.match_metrics(
            mrow["game_id"], display, item_locs=items_by_map.get(mrow["map"])))
        results.append("W" if (mrow["mf"] or 0) > (mrow["of"] or 0) else "L")
    agg = coaching_mod.aggregate(per_match, results)
    weakness = coaching_weakness.detect(agg, mode)

    # First Spawn Optimization — extra lever (time-to-Mega vs the elite spawn_runs
    # reference). Inject into the ranked levers so the narration covers it too.
    fso = coaching_fso.player_fso(matches, display, fso_benchmark, spawn_locs_by_map)
    if fso.get("fso") is not None:
        you, elite = fso["fso"], fso["elite_fso"]
        gap = max(elite - you, 0) / (elite or 1)
        weakness.setdefault("levers", []).append({
            "key": "first_spawn_opt", "label": "First-spawn optimization", "fmt": "pct",
            "win": None, "loss": None, "you": f"{round(you * 100)}%",
            "elite": f"{round(elite * 100)}%", "self_gap": None,
            "below_benchmark": you < elite, "priority": round(gap, 3),
        })
        weakness["levers"].sort(key=lambda x: x["priority"], reverse=True)

    narration = coaching_narrate.narrate(display, mode, weakness)

    # Persist a daily snapshot so the training journal + since-first-report trends
    # accrue automatically. Upsert per (player, mode, day). Best-effort.
    recent_matches = [{
        "game_id": mr["game_id"], "map": mr["map"],
        "result": "W" if (mr["mf"] or 0) > (mr["of"] or 0) else "L",
        "my_frags": mr["mf"], "opp_frags": mr["of"], "opponent": mr["opp_name"],
        # match_date is stored as a string in this DB; isoformat() only on datetimes.
        "date": (mr["date"].isoformat() if hasattr(mr["date"], "isoformat") else mr["date"]),
    } for mr in matches]

    result_payload = {
        "canonical_id": canonical_id,
        "display": display,
        "mode": mode,
        "parsed": len([m for m in per_match if m]),
        "aggregate": agg,
        "weakness": weakness,
        "narration": narration,
        "fso": fso,
        "recent_matches": recent_matches,
    }

    # Persist a daily snapshot (journal/trends) AND the full report JSON, so the
    # Coach tab can durably restore the last analysis on open — across sessions,
    # not just the session-scoped client cache. Best-effort.
    try:
        ic = agg.get("item_control", {})
        wins, losses = agg.get("wins", 0), agg.get("losses", 0)
        snap = {
            "ra_control": ic.get("ra", {}).get("all"),
            "stack_at_kill": agg.get("stack_at_kill", {}).get("all"),
            "pct_stacked": agg.get("pct_stacked", {}).get("all"),
            "armor_first": agg.get("armor_first_rate", {}).get("all"),
            "fso": fso.get("fso"),
            "win_rate": round(wins / (wins + losses), 3) if (wins + losses) else None,
        }
        with pg() as conn:
            cur = conn.cursor()
            _ensure_coaching_tables(cur)
            cur.execute("""
                INSERT INTO coaching_runs (canonical_id, mode, run_date, matches_analyzed,
                    wins, losses, metrics, levers, narration, narration_source, report)
                VALUES (%s,%s,CURRENT_DATE,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (canonical_id, mode, run_date) DO UPDATE SET
                    matches_analyzed=EXCLUDED.matches_analyzed, wins=EXCLUDED.wins,
                    losses=EXCLUDED.losses, metrics=EXCLUDED.metrics, levers=EXCLUDED.levers,
                    narration=EXCLUDED.narration, narration_source=EXCLUDED.narration_source,
                    report=EXCLUDED.report, created_at=now()
            """, (canonical_id, mode, agg.get("matches_analyzed", 0), wins, losses,
                  json.dumps(snap), json.dumps(weakness.get("levers", [])),
                  narration.get("text"), narration.get("source"), json.dumps(result_payload)))
            conn.commit()
    except Exception:
        pass  # journal persistence is best-effort; never break the live report

    return result_payload


@app.get("/api/players/{canonical_id}/coaching/history")
def coaching_history(
    canonical_id: str,
    response: Response,
    mode: str = Query("1on1", pattern="^(1on1|2on2|4on4)$"),
):
    """Training-journal history: the persisted daily coaching snapshots for this
    player (oldest→newest), plus since-first-report deltas. Powers the journal +
    progress table. Snapshots are written by the report endpoint."""
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
    with pg() as conn:
        cur = conn.cursor()
        _ensure_coaching_tables(cur)
        cur.execute("""
            SELECT run_date, matches_analyzed, wins, losses, metrics, narration_source
            FROM coaching_runs WHERE canonical_id=%s AND mode=%s ORDER BY run_date ASC
        """, (canonical_id, mode))
        rows = cur.fetchall()
        # The most recent FULL report, for durable cross-session restore on open.
        cur.execute("""
            SELECT report FROM coaching_runs
            WHERE canonical_id=%s AND mode=%s AND report IS NOT NULL
            ORDER BY run_date DESC LIMIT 1
        """, (canonical_id, mode))
        lr = cur.fetchone()
    if not rows:
        return {"canonical_id": canonical_id, "mode": mode, "runs": [], "since_first": None, "latest_report": None}
    first, last = rows[0]["metrics"] or {}, rows[-1]["metrics"] or {}
    keys = ["ra_control", "stack_at_kill", "pct_stacked", "armor_first", "fso", "win_rate"]
    since_first = {k: {"from": first.get(k), "to": last.get(k)} for k in keys
                   if first.get(k) is not None or last.get(k) is not None}
    return {
        "canonical_id": canonical_id, "mode": mode,
        "runs": [dict(r, run_date=r["run_date"].isoformat()) for r in reversed(rows)],
        "first_report": rows[0]["run_date"].isoformat(),
        "since_first": since_first,
        "latest_report": lr["report"] if lr else None,
    }


@app.get("/api/players/{canonical_id}/matches/{game_id}/deep-analyze")
def deep_analyze_match(
    canonical_id: str,
    game_id: int,
    response: Response,
    refresh: bool = Query(False, description="recompute even if cached"),
):
    """Deep single-match review (LLM, grounded in a structured timeline). Cached
    in match_analysis — one Claude call per (game, player), since demos are
    immutable. Slow on first run (~parse + LLM); instant when cached."""
    import deep_analyze
    response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    with pg() as conn:
        cur = conn.cursor()
        _ensure_coaching_tables(cur)
        if not refresh:
            cur.execute("""SELECT game_id, map, result, timeline, analysis, source, model, created_at
                           FROM match_analysis WHERE game_id=%s AND canonical_id=%s""",
                        (game_id, canonical_id))
            cached = cur.fetchone()
            if cached:
                return {"cached": True, **cached, "created_at": cached["created_at"].isoformat()}
        cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id=%s", (canonical_id,))
        prow = cur.fetchone()
        if not prow:
            raise HTTPException(404, "player not found")
        display = prow["display_name"]
        cur.execute("""
            SELECT m.match_map AS map, p.player_frags AS mf, opp.player_frags AS of
            FROM players p
            JOIN matches m ON m.match_id = p.match_id
            JOIN players opp ON opp.match_id = p.match_id AND opp.canonical_id <> p.canonical_id
            WHERE p.canonical_id=%s AND m.hub_game_id=%s LIMIT 1
        """, (canonical_id, game_id))
        mrow = cur.fetchone()
        if not mrow:
            raise HTTPException(404, "match not found for player")
        map_name = mrow["map"]
        result = "W" if (mrow["mf"] or 0) > (mrow["of"] or 0) else "L"
        item_locs = _items_by_map(cur, {map_name}).get(map_name)
        spawn_locs = _spawns_by_map(cur, {map_name}).get(map_name)

    # LLM/parse is slow — run it OUTSIDE the pooled connection (see pg() docstring).
    out = deep_analyze.analyze(game_id, display, map_name, result, spawn_locs, item_locs)
    if not out:
        raise HTTPException(422, "match demo not analyzable")

    try:
        with pg() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO match_analysis (game_id, canonical_id, map, result, timeline, analysis, source, model)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (game_id, canonical_id) DO UPDATE SET
                    timeline=EXCLUDED.timeline, analysis=EXCLUDED.analysis,
                    source=EXCLUDED.source, model=EXCLUDED.model, created_at=now()
            """, (game_id, canonical_id, map_name, result, json.dumps(out["timeline"]),
                  out["analysis"]["text"], out["analysis"].get("source"),
                  out["analysis"].get("model")))
            conn.commit()
    except Exception:
        pass

    return {"cached": False, "game_id": game_id, "map": map_name, "result": result,
            "timeline": out["timeline"], "analysis": out["analysis"]["text"],
            "source": out["analysis"].get("source"), "model": out["analysis"].get("model")}


# ── Player configs + map ─────────────────────────────────────────────────────
# Hardware/config profiles (sens, mouse, binds, geo) seeded from the community
# sheet; editable by the profile's owner (Discord-linked) or an admin. Powers the
# profile "Config Profile" card and the player map.

@app.get("/api/players/{canonical_id}/config")
def get_player_config(canonical_id: str, response: Response):
    """A player's config profile (sens/mouse/binds/geo). Public read. No stale-while-revalidate:
    an edit must show up within a minute, not after an hour of stale copies."""
    response.headers["Cache-Control"] = "public, max-age=60"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT canonical_id, nick, nationality, lat, lon, config, source, updated_at
            FROM player_configs WHERE canonical_id = %s
        """, (canonical_id,))
        row = cur.fetchone()
    if not row:
        return {"canonical_id": canonical_id, "config": None}
    return row


@app.put("/api/players/{canonical_id}/config")
def put_player_config(
    canonical_id: str,
    config: dict = Body(..., embed=True),
    nationality: str | None = Body(default=None, embed=True),
    lat: float | None = Body(default=None, embed=True),
    lon: float | None = Body(default=None, embed=True),
    authorization: str | None = Header(default=None),
):
    """Edit a player's config profile. Owner-only since 2026-10-20 (Peter: "we should only be
    able to edit our own settings" — someone had set his grip to a slur): the signed-in Discord
    user whose linked profile is this player, a site admin, or the admin key. The previous row
    is kept in player_config_history so a vandalised value can be put back. Marks
    source='user' so the sheet re-seed won't clobber a hand-edited row."""
    expected = os.environ.get("SYNC_SECRET")
    u = None
    if expected and authorization == f"Bearer {expected}":
        who, is_admin = "admin-key", True
    else:
        u = _current_user(authorization, required=False)
        if not u:
            raise HTTPException(401, "sign in with Discord to edit a config")
        who, is_admin = (u.get("username") or u.get("discord_id") or "user"), bool(u.get("is_admin"))
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        if not is_admin:
            mine = (u or {}).get("canonical_id") or ""
            if not mine or _resolve_cid(cur, mine) != cid:
                raise HTTPException(403, "you can only edit your own config")
        cur.execute("""CREATE TABLE IF NOT EXISTS player_config_history (
            id BIGSERIAL PRIMARY KEY, canonical_id TEXT NOT NULL, config JSONB, nationality TEXT,
            source TEXT, updated_by TEXT, updated_at TIMESTAMPTZ, replaced_by TEXT,
            saved_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        cur.execute("""INSERT INTO player_config_history (canonical_id, config, nationality, source, updated_by, updated_at, replaced_by)
                       SELECT canonical_id, config, nationality, source, updated_by, updated_at, %s
                       FROM player_configs WHERE canonical_id = %s""", (who, cid))
        cur.execute("""
            INSERT INTO player_configs
                (canonical_id, nick, nationality, lat, lon, config, source, updated_by, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, 'user', %s, now())
            ON CONFLICT (canonical_id) WHERE canonical_id IS NOT NULL
            DO UPDATE SET
                nationality = COALESCE(EXCLUDED.nationality, player_configs.nationality),
                lat = COALESCE(EXCLUDED.lat, player_configs.lat),
                lon = COALESCE(EXCLUDED.lon, player_configs.lon),
                config = EXCLUDED.config,
                source = 'user', updated_by = EXCLUDED.updated_by, updated_at = now()
        """, (cid, cid, nationality, lat, lon, json.dumps(config), who))
        conn.commit()
    return {"canonical_id": cid, "saved": True, "by": who}


@app.post("/api/admin/configs/seed-from-sheet")
def admin_seed_configs(authorization: str | None = Header(default=None)):
    """One-shot (re-runnable) config setup: CREATE TABLE player_configs IF NOT
    EXISTS, then import the community config sheet. Runs inside Cloud Run (needs
    the Cloud SQL socket + outbound net to fetch the sheet). Idempotent; never
    clobbers user/admin-edited rows."""
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS player_configs (
                canonical_id  TEXT,
                nick          TEXT NOT NULL,
                nationality   TEXT,
                lat           DOUBLE PRECISION,
                lon           DOUBLE PRECISION,
                config        JSONB NOT NULL DEFAULT '{}'::jsonb,
                source        TEXT,
                updated_by    TEXT,
                updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_player_configs_cid
                       ON player_configs(canonical_id) WHERE canonical_id IS NOT NULL""")
        cur.execute("""CREATE INDEX IF NOT EXISTS idx_player_configs_nick
                       ON player_configs(LOWER(nick))""")
        conn.commit()
    return {
        "step": "seed_player_configs",
        **_run_script("seed_player_configs.py", timeout=120),
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/admin/backfill-hub-game-id")
def admin_backfill_hub_game_id(authorization: str | None = Header(default=None)):
    """One-shot (re-runnable) fix for the two-epoch match_id problem: add the
    hub_game_id column, set it = match_id for live-synced (positive) rows, then
    run backfill_hub_game_id.py to correlate the ~141k old migrated rows
    (negative match_id, no sha) to their real hub gameId via demo filename.
    hub_game_id is the demo-addressing key the coaching layer uses. Idempotent.
    Heavy: pages all ~167k hub games, ~3-5 min."""
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("ALTER TABLE matches ADD COLUMN IF NOT EXISTS hub_game_id BIGINT")
        cur.execute("""CREATE INDEX IF NOT EXISTS idx_matches_hub_game_id
                       ON matches(hub_game_id) WHERE hub_game_id IS NOT NULL""")
        cur.execute("UPDATE matches SET hub_game_id = match_id WHERE match_id > 0 AND hub_game_id IS NULL")
        conn.commit()
    return {
        "step": "backfill_hub_game_id",
        **_run_script("backfill_hub_game_id.py", timeout=900),
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/admin/maps/seed-entities")
def admin_seed_map_entities(authorization: str | None = Header(default=None)):
    """Idempotent: add map_annotations.entities column + load the BSP map-entity
    corpus (spawns + items + paired teleporters) from the mvd_analyzer read-dmg
    branch. Powers first-item-intent coaching + the upgraded annotator. ~110
    maps with data, pulls from GitHub raw, ~1-2 min."""
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("ALTER TABLE map_annotations ADD COLUMN IF NOT EXISTS entities JSONB")
        conn.commit()
    return {
        "step": "seed_map_entities",
        **_run_script("seed_map_entities.py", timeout=300),
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/admin/maps/{map_name}/extract-spawn-runs")
def admin_extract_spawn_runs(map_name: str, authorization: str | None = Header(default=None)):
    """Idempotent: build/refresh the first-spawn training runs for ONE map (top-5
    players, coverage-driven). Per-map so it fits Cloud Run's 60-min cap — the
    full 9-map build is run map-by-map (or locally). Pulls windowed 13ms buckets
    + frags from mvd-api, snaps spawns, classifies outcome, stores paths in
    spawn_runs. ~5-12 min/map depending on coverage."""
    _check_admin_auth(authorization)
    return {
        "step": "extract_spawn_runs",
        "map": map_name,
        **_run_script("extract_spawn_runs.py", "--map", map_name, timeout=3000),
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }


# ── Map annotations (spawn points + teleports) ──────────────────────────────────
# Backs the spawn/tele annotator. Geometry (loc triangle meshes) is cached in
# map_annotations.geometry by seed_map_geometry.py; spawns/teles are authored
# via the annotator UI. `locked` gates writes once a map's data is confirmed
# complete — when locked, the map serves read-only (the path to public,
# community-sourced annotation once locking is trusted).


@app.get("/api/maps/annotations")
def list_map_annotations(response: Response):
    """Index of every map that has cached geometry, with spawn/tele counts +
    lock status. Powers the annotator's map picker. Public, cacheable."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT map,
                   jsonb_array_length(spawns) AS spawn_count,
                   jsonb_array_length(teles)  AS tele_count,
                   (geometry IS NOT NULL)     AS has_geometry,
                   COALESCE(jsonb_array_length(geometry->'locs'), 0) AS loc_count,
                   locked, updated_by, updated_at
            FROM map_annotations
            ORDER BY map
        """)
        return {"maps": cur.fetchall()}


@app.get("/api/maps/{map_name}/annotations")
def get_map_annotations(map_name: str, response: Response):
    """Full annotation payload for one map: cached geometry + spawns + teles +
    lock status. The annotator loads this to render and edit. Public read."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=3600"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT map, spawns, teles, geometry, entities, locked, updated_by, updated_at
            FROM map_annotations WHERE map = %s
        """, (map_name,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, f"no annotations for map '{map_name}'")
    return row


@app.put("/api/maps/{map_name}/annotations")
def put_map_annotations(
    map_name: str,
    authorization: str | None = Header(default=None),
    spawns: list = Body(..., embed=True),
    teles: list = Body(default=[], embed=True),
):
    """Admin write: replace a map's spawns + teles. Blocked (409) if the map is
    locked. Geometry is never written here (it's seeded separately). Creates
    the row if the map doesn't exist yet (geometry stays null until seeded)."""
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT locked FROM map_annotations WHERE map = %s", (map_name,))
        row = cur.fetchone()
        if row and row["locked"]:
            raise HTTPException(409, f"map '{map_name}' is locked; unlock before editing")
        cur.execute("""
            INSERT INTO map_annotations (map, spawns, teles, updated_by, updated_at)
            VALUES (%s, %s::jsonb, %s::jsonb, 'annotator', now())
            ON CONFLICT (map) DO UPDATE SET
                spawns = EXCLUDED.spawns,
                teles = EXCLUDED.teles,
                updated_by = 'annotator',
                updated_at = now()
        """, (map_name, json.dumps(spawns), json.dumps(teles)))
        conn.commit()
    return {"map": map_name, "spawns": len(spawns), "teles": len(teles), "saved": True}


@app.post("/api/admin/maps/{map_name}/lock")
def set_map_lock(
    map_name: str,
    locked: bool = Query(...),
    authorization: str | None = Header(default=None),
):
    """Admin: set/clear the locked flag on a map. Locked maps serve read-only
    via PUT (409). This is the gate we flip once a map's spawn+tele data is
    confirmed complete, and eventually the basis for public community editing
    of only the still-unlocked maps."""
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE map_annotations SET locked = %s, updated_at = now() WHERE map = %s",
                    (locked, map_name))
        if cur.rowcount == 0:
            raise HTTPException(404, f"no annotations for map '{map_name}'")
        conn.commit()
    return {"map": map_name, "locked": locked}


# ── First-spawn runs (training data for the spawn-optimization dashboard) ────────
# spawn_runs holds, per (map, top-5 player, game), the opening-life path off their
# first spawn plus a 2-dim outcome label (items secured × opening result). Built
# by extract_spawn_runs.py. The dashboard picks a player + map and replays 3-4
# example runs per spawn point, filterable by the enemy's spawn. Where the chosen
# player lacks ≥3 examples for a spawn, we PAD from the other top-5 players on that
# map (attributed via `player`/`padded`) so every spawn has enough material.

SPAWN_TARGET_PER_SPAWN = 3


def _spawn_labels(spawns_json) -> list:
    """Spawn loc labels for a map, with index fallbacks (S1..Sn) for unlabeled
    spawns — matches extract_spawn_runs.label_spawns so frontend pills line up
    with stored own_spawn values even on un-annotated maps (e.g. metron)."""
    out = []
    for i, s in enumerate(spawns_json or []):
        out.append(s.get("loc") or f"S{i + 1}")
    return out


@app.get("/api/maps/{map_name}/spawn-runs")
def list_map_spawn_run_players(map_name: str, response: Response):
    """Which players have first-spawn training data on this map, with run counts.
    Powers the dashboard's player picker. Public, cacheable."""
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT sr.player,
                   COALESCE(pc.display_name, sr.player) AS display,
                   MIN(sr.rank_on_map) AS rank_on_map,
                   COUNT(*) AS runs,
                   COUNT(DISTINCT sr.own_spawn) AS spawns_covered
            FROM spawn_runs sr
            LEFT JOIN players_canonical pc ON pc.canonical_id = sr.player
            WHERE sr.map = %s
            GROUP BY sr.player, pc.display_name
            ORDER BY rank_on_map NULLS LAST, runs DESC
        """, (map_name,))
        players = cur.fetchall()
        cur.execute("SELECT entities->'spawns' AS s FROM map_annotations WHERE map = %s", (map_name,))
        row = cur.fetchone()
    if not players:
        raise HTTPException(404, f"no spawn runs for map '{map_name}'")
    spawns = _spawn_labels(row["s"] if row else None)
    return {"map": map_name, "spawns": spawns, "players": players}


@app.get("/api/maps/{map_name}/spawn-runs/{player}")
def get_player_spawn_runs(
    map_name: str, player: str, response: Response,
    per_spawn: int = Query(4, ge=1, le=12, description="max examples returned per spawn point"),
):
    """The selected player's first-spawn runs on this map, grouped by own spawn.
    Each spawn returns up to `per_spawn` example runs (the player's own first,
    then PADDED from other top-5 players on the map when the player has <target),
    newest first. Run rows are light (no path arrays) — fetch a path on demand via
    the /path endpoint. Client filters by enemy_spawn. Public, cacheable."""
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
    cols = ("game_id, own_spawn, enemy_spawn, items_outcome, opening_result, "
            "first_kill_ms, first_death_ms, duration_s, player, rank_on_map, match_date, "
            "(enemy_path IS NOT NULL) AS has_enemy_path")
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT entities->'spawns' AS s FROM map_annotations WHERE map = %s", (map_name,))
        row = cur.fetchone()
        spawns = _spawn_labels(row["s"] if row else None)
        # The player's own runs.
        cur.execute(f"""SELECT {cols} FROM spawn_runs
                        WHERE map=%s AND player=%s ORDER BY own_spawn, match_date DESC NULLS LAST""",
                    (map_name, player))
        own = cur.fetchall()
        # Pool from the other top-5 players, for padding sparse spawns.
        cur.execute(f"""SELECT {cols} FROM spawn_runs
                        WHERE map=%s AND player<>%s ORDER BY own_spawn, rank_on_map, match_date DESC NULLS LAST""",
                    (map_name, player))
        pool = cur.fetchall()
    if not own and not pool:
        raise HTTPException(404, f"no spawn runs for '{player}' on '{map_name}'")

    own_by_spawn: dict = {}
    for r in own:
        r["padded"] = False
        own_by_spawn.setdefault(r["own_spawn"], []).append(r)
    pool_by_spawn: dict = {}
    for r in pool:
        r["padded"] = True
        pool_by_spawn.setdefault(r["own_spawn"], []).append(r)

    spawn_keys = spawns or sorted(set(own_by_spawn) | set(pool_by_spawn))
    groups = []
    for sp in spawn_keys:
        runs = list(own_by_spawn.get(sp, []))
        own_n = len(runs)
        if own_n < SPAWN_TARGET_PER_SPAWN:
            runs += pool_by_spawn.get(sp, [])[: per_spawn - own_n]
        runs = runs[:per_spawn]
        if not runs:
            continue
        groups.append({
            "spawn": sp,
            "own_count": own_n,
            "padded_count": sum(1 for r in runs if r["padded"]),
            "runs": runs,
        })
    return {"map": map_name, "player": player, "spawns": spawn_keys, "groups": groups}


@app.get("/api/maps/{map_name}/spawn-runs/{player}/{game_id}/path")
def get_spawn_run_path(map_name: str, player: str, game_id: int, response: Response):
    """Full replay payload for one run: the player's path (and enemy path, when
    captured) as [[x,y,z],...] per 13ms bucket, plus spawn + outcome metadata.
    The `player` here is the run's actual player (which may be a padding player),
    so padded runs resolve correctly. Public, cacheable (immutable training row)."""
    response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT map, player, rank_on_map, game_id, own_spawn, enemy_spawn,
                              items_outcome, opening_result, first_kill_ms, first_death_ms,
                              duration_s, path, enemy_path
                       FROM spawn_runs WHERE map=%s AND player=%s AND game_id=%s""",
                    (map_name, player, game_id))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, f"no spawn run {game_id} for '{player}' on '{map_name}'")
    return row


# ── Speakeasy 2v2 ladder ─────────────────────────────────────────────────────
# Standings + movement engine in ladder.py. Reads are public; writes (create
# ladder, seed teams) are admin for now — captain self-serve challenge/report
# (Discord-auth gated) lands next.

def _enrich_members(cur, teams):
    """Replace member canonical_ids with {id, display} for the UI."""
    ids = sorted({m for t in teams for m in (t.get("members") or [])})
    names = {}
    if ids:
        cur.execute("SELECT canonical_id, display_name FROM players_canonical WHERE canonical_id = ANY(%s)", (ids,))
        names = {r["canonical_id"]: r["display_name"] for r in cur.fetchall()}
    for t in teams:
        t["members"] = [{"id": m, "display": names.get(m, m)} for m in (t.get("members") or [])]
    return teams


@app.get("/api/ladder")
def ladder_list():
    """Active ladders (summary). Public."""
    import ladder as _ladder
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT id, name, season, team_size, mode, map_pool, rules, status FROM ladders WHERE status='active' ORDER BY id")
        return {"ladders": cur.fetchall()}


@app.get("/api/ladder/{ladder_id}")
def ladder_detail(ladder_id: int, response: Response):
    """Full ladder: ranked teams, King of the Hill (+ weeks held), open challenges.
    Short cache — it moves on writes but reads should stay snappy."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=30, stale-while-revalidate=300"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT id, name, season, team_size, mode, map_pool, rules, status FROM ladders WHERE id=%s", (ladder_id,))
        lad = cur.fetchone()
        if not lad:
            raise HTTPException(404, "ladder not found")
        teams = _enrich_members(cur, _ladder.standings(cur, ladder_id))
        # Loss cooldown: a team that lost in the last `loss_cooldown_days` can't
        # issue challenges until cooldown_until. Attach it so the board can show a
        # countdown + disable that team's challenge buttons. A win since that loss
        # clears it (winning a defense lifts cooldown) — so only count it when the
        # team's latest decisive result is a loss.
        cd_days = (lad.get("rules") or {}).get("loss_cooldown_days", 3)
        cur.execute("""SELECT t.id,
                              max(m.played_at) FILTER (WHERE m.winner_id IS NOT NULL AND m.winner_id <> t.id AND NOT m.cooldown_waived) AS last_loss,
                              max(m.played_at) FILTER (WHERE m.winner_id = t.id) AS last_win
                       FROM ladder_teams t
                       LEFT JOIN ladder_matches m ON (m.team_a_id=t.id OR m.team_b_id=t.id) AND m.ladder_id=%s
                       WHERE t.ladder_id=%s GROUP BY t.id""", (ladder_id, ladder_id))
        cd = {}
        for r in cur.fetchall():
            if r["last_loss"] and not (r["last_win"] and r["last_win"] > r["last_loss"]):
                until = r["last_loss"] + timedelta(days=cd_days)
                if until > datetime.now(timezone.utc):
                    cd[r["id"]] = until.isoformat()
        for t in teams:
            t["cooldown_until"] = cd.get(t["id"])
        # Match record (W-L) + game/map record (W-L) per team, from reported matches.
        cur.execute("SELECT team_a_id, team_b_id, winner_id, maps, walkover FROM ladder_matches WHERE ladder_id=%s", (ladder_id,))
        rec = {}
        for r in cur.fetchall():
            a, b = r["team_a_id"], r["team_b_id"]
            for tid in (a, b):
                rec.setdefault(tid, {"mw": 0, "ml": 0, "gw": 0, "gl": 0, "wow": 0, "wol": 0})
            if r["winner_id"] and r.get("walkover"):
                # a walkover is neither a win nor a loss in the record; it is counted on its own
                rec[r["winner_id"]]["wow"] += 1
                rec[b if r["winner_id"] == a else a]["wol"] += 1
            elif r["winner_id"]:
                rec[r["winner_id"]]["mw"] += 1
                rec[b if r["winner_id"] == a else a]["ml"] += 1
            for mp in (r["maps"] or []):
                af, bf = mp.get("a_frags"), mp.get("b_frags")
                if af is None or bf is None:
                    continue
                if af > bf:
                    rec[a]["gw"] += 1; rec[b]["gl"] += 1
                elif bf > af:
                    rec[b]["gw"] += 1; rec[a]["gl"] += 1
        for t in teams:
            r = rec.get(t["id"], {"mw": 0, "ml": 0, "gw": 0, "gl": 0, "wow": 0, "wol": 0})
            t["match_w"], t["match_l"] = r["mw"], r["ml"]
            t["wo_w"], t["wo_l"] = r.get("wow", 0), r.get("wol", 0)
            t["game_w"], t["game_l"] = r["gw"], r["gl"]
        # King of the Hill: current rung-1 team + how long they've held it.
        koth = None
        top = next((t for t in teams if t.get("rung") == 1), None)
        if top:
            cur.execute("""SELECT at FROM ladder_movements WHERE ladder_id=%s AND team_id=%s AND to_rung=1
                           ORDER BY at DESC LIMIT 1""", (ladder_id, top["id"]))
            mv = cur.fetchone()
            since = mv["at"] if mv else None
            weeks = None
            if since:
                weeks = max(0, int((datetime.now(timezone.utc) - since).days // 7))
            koth = {"team_id": top["id"], "name": top["name"],
                    "since": since.isoformat() if since else None, "weeks": weeks}
        cur.execute("""
            SELECT c.id, c.challenger_id, c.challenged_id, c.rungs_up, c.status, c.deadline, c.created_at,
                   c.proposed, c.proposed_by, c.agreed_at, c.server, c.picks,
                   ca.name AS challenger, cd.name AS challenged
            FROM ladder_challenges c
            JOIN ladder_teams ca ON ca.id=c.challenger_id
            JOIN ladder_teams cd ON cd.id=c.challenged_id
            WHERE c.ladder_id=%s AND c.status IN ('open','scheduled')
            ORDER BY c.created_at DESC
        """, (ladder_id,))
        # picks included since 2026-08-04: without it the Scheduler modal
        # re-initialized a challenged player's saved picks to EMPTY on every
        # open ("i've selected times it keeps reseting it" — war, ch58).
        challenges = [dict(r,
                           deadline=r["deadline"].isoformat() if r["deadline"] else None,
                           created_at=r["created_at"].isoformat() if r["created_at"] else None,
                           agreed_at=r["agreed_at"].isoformat() if r["agreed_at"] else None,
                           proposed=r["proposed"] or [],
                           picks=r["picks"] or {})
                      for r in cur.fetchall()]
        # Archived teams: off the board, stats preserved — listed so the UI can
        # link their team pages from a quiet "Retired" section.
        cur.execute("""SELECT id, name, tag, (logo IS NOT NULL) AS has_logo
                       FROM ladder_teams WHERE ladder_id=%s AND status='archived'
                       ORDER BY name""", (ladder_id,))
        retired = [dict(r) for r in cur.fetchall()]
    return {"ladder": lad, "teams": teams, "koth": koth, "challenges": challenges,
            "retired": retired}


@app.post("/api/admin/ladder/create")
def admin_ladder_create(authorization: str | None = Header(default=None),
                        name: str = Body(..., embed=True),
                        map_pool: list = Body(default=[], embed=True),
                        rules: dict = Body(default={}, embed=True),
                        team_size: int = Body(default=2, embed=True),
                        mode: str | None = Body(default=None, embed=True),
                        season: str | None = Body(default=None, embed=True)):
    """Create a ladder (ladder-admin). Idempotent on name. team_size=1 makes a
    1v1 (duel) ladder: each "team" is one player and games are matched in the
    hub's 1on1 mode. `mode` defaults from team_size."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    if team_size not in (1, 2, 4):
        raise HTTPException(400, "team_size must be 1, 2 or 4")
    mode = mode or _ladder.mode_for_size(team_size)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""INSERT INTO ladders (name, season, team_size, mode, map_pool, rules)
                       VALUES (%s,%s,%s,%s,%s,%s)
                       ON CONFLICT DO NOTHING RETURNING id""",
                    (name, season, team_size, mode, json.dumps(map_pool), json.dumps(rules)))
        row = cur.fetchone()
        if not row:
            cur.execute("SELECT id FROM ladders WHERE name=%s", (name,))
            row = cur.fetchone()
        conn.commit()
    return {"ladder_id": row["id"], "name": name}


@app.post("/api/admin/ladder/{ladder_id}/open")
def admin_ladder_open(ladder_id: int, authorization: str | None = Header(default=None),
                      open: bool = Body(..., embed=True)):
    """Open/close the ladder for player challenging (ladder-admin). Stored in
    rules.open. Closed = pre-launch: players can't challenge, board shows a
    'not open yet' banner; admins can still arrange challenges for testing."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("UPDATE ladders SET rules = COALESCE(rules,'{}'::jsonb) || %s::jsonb WHERE id=%s RETURNING rules",
                    (json.dumps({"open": bool(open)}), ladder_id))
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(404, "ladder not found")
    return {"ladder_id": ladder_id, "open": bool(open)}


@app.post("/api/admin/ladder/{ladder_id}/rules")
def admin_ladder_rules(ladder_id: int, authorization: str | None = Header(default=None),
                       patch: dict = Body(..., embed=True)):
    """Merge a patch into the ladder's rules JSONB (ladder-admin). Only known
    tunables are accepted — added 2026-07-21 to flip auto_forfeit without a
    deploy. auto_forfeit=true makes the tick resolve expired challenges
    unattended: <2-evening offers cancel with no movement; challenger-stalled
    offers (challenged team posted, challenger never picked) cancel with no
    movement; otherwise the challenged team forfeits per the ladder rules."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    def _iso_or_null(v):
        # signup_until (2026-09-23): end of the sign-up window shown on the board
        # ("join by Fri Sep 26, then we seed"). ISO-8601 UTC; null clears it.
        if v in (None, "", False):
            return None
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    ALLOWED = {"auto_forfeit": bool, "auto_resolve": bool, "min_offer_hours": int,
               "forfeit_days": int, "short_window_days": int,
               "loss_cooldown_days": int, "best_of": int, "rung_jump": int,
               "timelimit": int, "signup_until": _iso_or_null}
    clean = {}
    for k, v in (patch or {}).items():
        if k not in ALLOWED:
            raise HTTPException(400, f"unknown rules key: {k}")
        try:
            clean[k] = ALLOWED[k](v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"bad value for {k}")
    if not clean:
        raise HTTPException(400, "empty patch")
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("UPDATE ladders SET rules = COALESCE(rules,'{}'::jsonb) || %s::jsonb WHERE id=%s RETURNING rules",
                    (json.dumps(clean), ladder_id))
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(404, "ladder not found")
    return {"ladder_id": ladder_id, "rules": row["rules"]}


@app.post("/api/admin/ladder/{ladder_id}/maps")
def admin_ladder_maps(ladder_id: int, authorization: str | None = Header(default=None),
                      map_pool: list = Body(..., embed=True)):
    """Replace the ladder's map pool (ladder-admin). Added 2026-09-24 so the pool can
    change without a deploy (1v1 went from 7 to 8 maps). Lowercase map names, order kept."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    pool = []
    for m in map_pool or []:
        m = str(m or "").strip().lower()
        if not m or not all(c.isalnum() or c in "_-" for c in m):
            raise HTTPException(400, f"bad map name: {m!r}")
        if m not in pool:
            pool.append(m)
    if len(pool) < 3:
        raise HTTPException(400, "a pool needs at least 3 maps for a Bo3")
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("UPDATE ladders SET map_pool=%s::jsonb WHERE id=%s RETURNING map_pool",
                    (json.dumps(pool), ladder_id))
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(404, "ladder not found")
    return {"ladder_id": ladder_id, "map_pool": row["map_pool"]}


@app.post("/api/admin/ladder/{ladder_id}/teams")
def admin_ladder_add_team(ladder_id: int, authorization: str | None = Header(default=None),
                         name: str = Body(..., embed=True),
                         members: list = Body(default=[], embed=True),
                         rung: int | None = Body(default=None, embed=True)):
    """Add/seed a team (ladder-admin). rung=N seeds at that rung; omit → bottom."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""INSERT INTO ladder_teams (ladder_id, name, members, rung)
                       VALUES (%s,%s,%s,%s)
                       ON CONFLICT (ladder_id, name) DO UPDATE SET members=EXCLUDED.members
                       RETURNING id""", (ladder_id, name, json.dumps(members), rung))
        tid = cur.fetchone()["id"]
        if rung is not None:
            cur.execute("""INSERT INTO ladder_movements (ladder_id, team_id, to_rung, reason)
                           VALUES (%s,%s,%s,'seed')""", (ladder_id, tid, rung))
        else:
            _ladder.place_new_team(cur, ladder_id, tid)
        conn.commit()
    return {"team_id": tid, "name": name}


def _norm_tag(tag: str | None) -> str | None:
    """QW clan tag: trimmed, max 6 chars (Peter said 2–4, allow a little slack).
    Empty → None."""
    if not tag:
        return None
    t = tag.strip()[:6]
    return t or None


@app.post("/api/ladder/{ladder_id}/team/signup")
def ladder_team_signup(ladder_id: int, authorization: str | None = Header(default=None),
                       name: str | None = Body(default=None, embed=True),
                       tag: str | None = Body(default=None, embed=True),
                       teammate_canonical_id: str | None = Body(default=None, embed=True),
                       members: list | None = Body(default=None, embed=True),
                       logo: str | None = Body(default=None, embed=True)):
    """A captain registers a team: themselves + (team_size - 1) teammates (by
    canonical_id; `teammate_canonical_id` is the 2v2 form, `members` the generic
    list), a team name, and an optional logo (data URI). Lands as PENDING for
    admin approval — never auto-placed.
    On a 1v1 ladder there is nothing to review: the entry IS the linked profile
    (name = the profile's display name, no tag/logo/teammate — whatever the client
    sent is ignored), so it's registered ACTIVE at the bottom rung right away.
    Admins reseed by drag-reorder before opening. Requires a linked player profile."""
    import ladder as _ladder
    user = _current_user(authorization, required=True)
    cid = user.get("canonical_id")
    if not cid:
        raise HTTPException(403, "link your player profile first")
    logo_bytes, logo_type = _parse_logo_data_uri(logo)
    tag = _norm_tag(tag)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT id, name, team_size, rules FROM ladders WHERE id=%s AND status='active'", (ladder_id,))
        lad = cur.fetchone()
        _notify_route(cur, ladder_id=ladder_id)
        if not lad:
            raise HTTPException(404, "ladder not found")
        size = int(lad["team_size"] or 2)
        ladder_name = lad["name"]
        ladder_open = bool((lad["rules"] or {}).get("open"))   # before seeding there is no order to announce
        roster = [cid]
        extra = [(m or "").strip() for m in (members or []) if (m or "").strip() and m != cid]
        if teammate_canonical_id and teammate_canonical_id != cid and teammate_canonical_id not in extra:
            extra.append(teammate_canonical_id)
        if size <= 1:
            extra = []          # a duel entry is one player, whatever the client sent
        if len(extra) > size - 1:
            raise HTTPException(400, f"teams on this ladder have {size} players")
        for m in extra:
            cur.execute("SELECT 1 FROM players_canonical WHERE canonical_id=%s", (m,))
            if not cur.fetchone():
                raise HTTPException(404, f"teammate player not found: {m}")
            roster.append(m)
        solo = size <= 1
        name = (name or "").strip()
        if solo:
            # the entry is the linked profile: validated nick, nothing else to fill in
            cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id=%s", (cid,))
            r = cur.fetchone()
            name = (r and r["display_name"]) or cid
            tag, logo_bytes, logo_type = None, None, None
        elif not name:
            raise HTTPException(400, "give your team a name")
        try:
            cur.execute("""INSERT INTO ladder_teams
                             (ladder_id, name, tag, members, rung, active, status, created_by, logo, logo_type)
                           VALUES (%s,%s,%s,%s,NULL,%s,%s,%s,%s,%s) RETURNING id""",
                        (ladder_id, name, tag, json.dumps(roster), solo, 'active' if solo else 'pending',
                         user["discord_id"], psycopg2.Binary(logo_bytes) if logo_bytes else None, logo_type))
        except psycopg2.errors.UniqueViolation:
            conn.rollback()
            raise HTTPException(409, "you're already signed up on this ladder" if solo else "that team name is already taken")
        tid = cur.fetchone()["id"]
        rung = _ladder.place_new_team(cur, ladder_id, tid) if solo else None
        # resolve member display names for the notification
        cur.execute("SELECT canonical_id, display_name FROM players_canonical WHERE canonical_id = ANY(%s)", (roster,))
        dn = {r["canonical_id"]: r["display_name"] for r in cur.fetchall()}
        names = [dn.get(m, m) for m in roster]
        conn.commit()
    try:
        import notify
        notify.team_signup(name, tag, names, pending=not solo, ladder=ladder_name, solo=solo, rung=rung if ladder_open else None)
    except Exception:
        pass
    return {"team_id": tid, "name": name, "status": "active" if solo else "pending", "rung": rung}


@app.post("/api/ladder/team/{team_id}/edit")
def ladder_team_edit(team_id: int, authorization: str | None = Header(default=None),
                     name: str | None = Body(default=None, embed=True),
                     tag: str | None = Body(default=None, embed=True),
                     teammate_canonical_id: str | None = Body(default=None, embed=True),
                     members: list | None = Body(default=None, embed=True),
                     logo: str | None = Body(default=None, embed=True),
                     remove_logo: bool = Body(default=False, embed=True)):
    """Edit a team's name/tag/roster/logo. Allowed for a roster member of the
    team (captain self-serve) OR any ladder admin (SYNC_SECRET or is_admin).
    Admins may pass `members` to set the full roster (assign player profiles
    after registration); captains use `teammate_canonical_id`. Only provided
    fields change."""
    import ladder as _ladder
    # Admins authenticate via SYNC_SECRET (god panel) or Discord is_admin;
    # captains via their Discord JWT (must be on the roster).
    expected = os.environ.get("SYNC_SECRET")
    is_admin, user = False, None
    if expected and authorization == f"Bearer {expected}":
        is_admin = True
    else:
        user = _current_user(authorization, required=True)
        is_admin = bool(user.get("is_admin"))
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT t.id, t.ladder_id, t.members, t.created_by, l.team_size
                       FROM ladder_teams t JOIN ladders l ON l.id=t.ladder_id WHERE t.id=%s""", (team_id,))
        t = cur.fetchone()
        if not t:
            raise HTTPException(404, "team not found")
        team_size = int(t.get("team_size") or 2)
        existing = list(t["members"] or [])
        if not is_admin:
            cid = user.get("canonical_id")
            if not (user["discord_id"] == t["created_by"] or (cid and cid in existing)):
                raise HTTPException(403, "you can only edit your own team")
        sets, vals = [], []
        if name is not None and name.strip():
            sets.append("name=%s"); vals.append(name.strip())
        if tag is not None:
            sets.append("tag=%s"); vals.append(_norm_tag(tag))
        # Admin path: set the whole roster verbatim. Captain path: replace the
        # teammate slot, keeping the captain (first member).
        new_members = None
        if members is not None and is_admin:
            new_members = []
            for m in members:
                m = (m or "").strip()
                if not m or m in new_members:
                    continue
                cur.execute("SELECT 1 FROM players_canonical WHERE canonical_id=%s", (m,))
                if not cur.fetchone():
                    raise HTTPException(404, f"player not found: {m}")
                new_members.append(m)
        elif teammate_canonical_id is not None and team_size >= 2:
            cap = existing[0] if existing else (user.get("canonical_id") if user else None)
            new_members = [cap] if cap else []
            if teammate_canonical_id and teammate_canonical_id != cap:
                cur.execute("SELECT 1 FROM players_canonical WHERE canonical_id=%s", (teammate_canonical_id,))
                if not cur.fetchone():
                    raise HTTPException(404, "teammate player not found")
                new_members.append(teammate_canonical_id)
        if new_members is not None:
            sets.append("members=%s"); vals.append(json.dumps(new_members))
        if remove_logo:
            sets.append("logo=NULL"); sets.append("logo_type=NULL")
        elif logo:
            lb, lt = _parse_logo_data_uri(logo)
            sets.append("logo=%s"); vals.append(psycopg2.Binary(lb))
            sets.append("logo_type=%s"); vals.append(lt)
        if not sets:
            raise HTTPException(400, "nothing to update")
        vals.append(team_id)
        try:
            cur.execute(f"UPDATE ladder_teams SET {', '.join(sets)} WHERE id=%s", vals)
        except psycopg2.errors.UniqueViolation:
            conn.rollback()
            raise HTTPException(409, "that team name is already taken")
        conn.commit()
    return {"team_id": team_id, "updated": True}


@app.get("/api/admin/ladder/{ladder_id}/teams/pending")
def admin_ladder_pending(ladder_id: int, authorization: str | None = Header(default=None)):
    """Pending team signups awaiting approval (ladder-admin)."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT id, name, tag, members, created_by, created_at,
                              (logo IS NOT NULL) AS has_logo
                       FROM ladder_teams
                       WHERE ladder_id=%s AND status='pending'
                       ORDER BY created_at""", (ladder_id,))
        teams = [dict(r, created_at=r["created_at"].isoformat() if r["created_at"] else None)
                 for r in cur.fetchall()]
        teams = _enrich_members(cur, teams)
    return {"pending": teams}


@app.post("/api/admin/ladder/{ladder_id}/reorder")
def admin_ladder_reorder(ladder_id: int, authorization: str | None = Header(default=None),
                         order: list = Body(..., embed=True)):
    """Set the rung order directly (admin drag-and-drop). `order` is the list of
    team_ids top-to-bottom → rungs 1..N. Ladder-admin."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        # validate the ids belong to this ladder + are active
        cur.execute("SELECT id, rung FROM ladder_teams WHERE ladder_id=%s AND active", (ladder_id,))
        valid = {r["id"]: r["rung"] for r in cur.fetchall()}
        ids = [int(t) for t in order if int(t) in valid]
        if set(ids) != set(valid):
            raise HTTPException(400, "order must include exactly the active teams")
        for i, tid in enumerate(ids, 1):
            if valid[tid] != i:
                cur.execute("UPDATE ladder_teams SET rung=%s WHERE id=%s", (i, tid))
                cur.execute("""INSERT INTO ladder_movements (ladder_id, team_id, from_rung, to_rung, reason)
                               VALUES (%s,%s,%s,%s,'admin')""", (ladder_id, tid, valid[tid], i))
        conn.commit()
    return {"ladder_id": ladder_id, "order": ids}


@app.post("/api/admin/ladder/team/{team_id}/approve")
def admin_ladder_team_approve(team_id: int, authorization: str | None = Header(default=None)):
    """Approve a pending team → activate it + place at the bottom rung (ladder-admin)."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT id, ladder_id, name, status FROM ladder_teams WHERE id=%s", (team_id,))
        t = cur.fetchone()
        _notify_route(cur, team_id=team_id)
        if not t:
            raise HTTPException(404, "team not found")
        if t["status"] != "pending":
            raise HTTPException(409, "team is not pending")
        cur.execute("UPDATE ladder_teams SET status='active', active=TRUE WHERE id=%s", (team_id,))
        rung = _ladder.place_new_team(cur, t["ladder_id"], team_id)
        conn.commit()
    try:
        import notify
        notify.send(embed={"title": f"✅ {notify.unit(cap=True)} approved",
                           "description": f"**{t['name']}** joins the ladder at rung {rung}.",
                           "color": 0x22C55E})
    except Exception:
        pass
    return {"team_id": team_id, "status": "active", "rung": rung}


@app.post("/api/admin/ladder/team/{team_id}/reject")
def admin_ladder_team_reject(team_id: int, authorization: str | None = Header(default=None)):
    """Reject a pending team signup (ladder-admin)."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("UPDATE ladder_teams SET status='rejected', active=FALSE WHERE id=%s AND status='pending' RETURNING name",
                    (team_id,))
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(404, "no pending team with that id")
    return {"team_id": team_id, "status": "rejected"}


@app.post("/api/admin/ladder/team/{team_id}/remove")
def admin_ladder_team_remove(team_id: int, authorization: str | None = Header(default=None),
                             quiet: bool = Body(default=False, embed=True)):
    """Remove an ACTIVE team from the ladder: deactivate it, COMPACT the rungs
    (every active team below moves up one to close the gap), and cancel its open/
    scheduled challenges. Keeps the row (matches/history reference it). Ladder-admin.
    quiet=true skips the Discord post (duplicate / mistaken entries)."""
    import ladder as _ladder
    import notify
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT ladder_id, name, rung FROM ladder_teams WHERE id=%s AND active", (team_id,))
        t = cur.fetchone()
        _notify_route(cur, team_id=team_id)
        if not t:
            raise HTTPException(404, "no active team with that id")
        ladder_id, name, rung = t["ladder_id"], t["name"], t["rung"]
        cur.execute("UPDATE ladder_teams SET active=FALSE, status='withdrawn', rung=NULL WHERE id=%s", (team_id,))
        if rung is not None:
            cur.execute("UPDATE ladder_teams SET rung=rung-1 WHERE ladder_id=%s AND active AND rung > %s",
                        (ladder_id, rung))
        cur.execute("""UPDATE ladder_challenges SET status='cancelled', resolved_at=now()
                       WHERE (challenger_id=%s OR challenged_id=%s) AND status IN ('open','scheduled')
                       RETURNING id""", (team_id, team_id))
        cancelled = [r["id"] for r in cur.fetchall()]
        conn.commit()
    if not quiet:
        try:
            notify.send(content=(f"🚫 **{name}** has been removed from the KOTH ladder — {notify.unit(True)} below shift up one rung."
                                 + (f" ({len(cancelled)} open challenge(s) cancelled.)" if cancelled else "")))
        except Exception:
            pass
    return {"removed": team_id, "name": name, "was_rung": rung, "cancelled_challenges": cancelled}


@app.post("/api/admin/ladder/team/{team_id}/restore")
def admin_ladder_team_restore(team_id: int, authorization: str | None = Header(default=None),
                              quiet: bool = Body(default=False, embed=True)):
    """Put a removed (withdrawn) or retired (archived) team back on the ladder at the
    bottom rung, same row so its history comes with it (Peter, 2026-11-14: blaze).
    It can challenge straight away like any new entrant. Ladder-admin."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT id, ladder_id, name, status FROM ladder_teams WHERE id=%s", (team_id,))
        t = cur.fetchone()
        _notify_route(cur, team_id=team_id)
        if not t:
            raise HTTPException(404, "team not found")
        if t["status"] not in ("withdrawn", "archived"):
            raise HTTPException(409, f"team is {t['status']}, not removed or retired")
        cur.execute("UPDATE ladder_teams SET status='active', active=TRUE WHERE id=%s", (team_id,))
        rung = _ladder.place_new_team(cur, t["ladder_id"], team_id)
        conn.commit()
    if not quiet:
        try:
            import notify
            notify.send(content=f"↩️ **{t['name']}** is back on the KOTH ladder at rung {rung}.")
        except Exception:
            pass
    return {"team_id": team_id, "name": t["name"], "status": "active", "rung": rung}


@app.get("/api/ladder/team/{team_id}")
def ladder_team_get(team_id: int):
    """Single team (enriched members + tag + has_logo + status). Public — used to
    open Team Settings (works for pending teams not yet on the board)."""
    import ladder as _ladder
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT id, ladder_id, name, tag, members, rung, status,
                              (logo IS NOT NULL) AS has_logo
                       FROM ladder_teams WHERE id=%s""", (team_id,))
        t = cur.fetchone()
        if not t:
            raise HTTPException(404, "team not found")
        t = _enrich_members(cur, [dict(t)])[0]
    return t


# ── Enhanced (mvd-api) per-player stats for ladder games ─────────────────────
_MVD_API = os.environ.get("MVD_API_BASE", "https://deepfrag-mvd-api-751658372467.us-central1.run.app")
# The mvd-api parser schema version we currently deploy (LOS branch = 37). Each
# parsed game records the version it was parsed at (enh_game_meta); we never
# re-parse a game already done at >= this version. **Bump this whenever the
# mvd-api image is rebuilt off a newer schema** so existing games re-ingest.
ENH_PARSER_VERSION = 37


# ── Duel advanced metrics (demo-derived) ────────────────────────────────────
# Per player per duel, computed from the demo. duel_adv.py does one game from the mvd-api
# (same definitions and fitted models as tools/mvd_features/duel_corpus.py, which built the
# history up to 2026-09-11 from locally parsed demos). New games are scored by the ladder
# tick (_stats_catchup) a few at a time; tools/duel_adv/extract_duel_adv.py backfills in
# bulk. Definitions: docs/advanced_metrics.md.
# Keyed on hub_game_id like ladder_enh_stats (the demo-addressing key).
# model_version 2 adds item timing detail (mh_waits .. ra_all); version 1 rows have NULLs there.
DUEL_ADV_VERSION = 2
DUEL_ADV_COLS = ["hub_game_id", "canonical_id", "played_at", "map", "opponent_id", "win", "minutes",
                 "frags", "kills", "deaths", "adj_kills", "dmg", "taken", "stacked_given", "stacked_taken",
                 "spawn_deaths", "spawnfrags_vs", "chained_real",
                 "fights", "started", "started_behind", "started_ahead",
                 "even_w", "even_n", "behind_w", "behind_n", "ahead_w", "ahead_n",
                 "item_first", "ra", "ra_on_timer", "ya", "mh", "plus_minus",
                 "mh_waits", "mh_kept", "mh_lost", "mh_all", "ra_waits", "ra_all", "model_version"]
_DUEL_ADV_READY = False


def _duel_adv_ensure(cur):
    """Create / migrate the duel tables once per process. Commits, so call it before
    any other work on the connection."""
    global _DUEL_ADV_READY
    if _DUEL_ADV_READY:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS duel_advanced_stats (
        hub_game_id BIGINT NOT NULL, canonical_id TEXT NOT NULL,
        played_at TIMESTAMPTZ, map TEXT, opponent_id TEXT, win SMALLINT, minutes REAL,
        frags INT, kills INT, deaths INT, adj_kills REAL, dmg INT, taken INT,
        stacked_given INT, stacked_taken INT,
        spawn_deaths INT, spawnfrags_vs INT, chained_real INT,
        fights INT, started INT, started_behind INT, started_ahead INT,
        even_w INT, even_n INT, behind_w INT, behind_n INT, ahead_w INT, ahead_n INT,
        item_first INT, ra INT, ra_on_timer INT, ya INT, mh INT,
        plus_minus REAL, model_version INT NOT NULL DEFAULT 1,
        PRIMARY KEY (hub_game_id, canonical_id))""")
    cur.execute("CREATE INDEX IF NOT EXISTS duel_adv_cid ON duel_advanced_stats (canonical_id, played_at DESC)")
    for col, typ in (("mh_waits", "INT[]"), ("mh_kept", "INT"), ("mh_lost", "INT"), ("mh_all", "INT"),
                     ("ra_waits", "INT[]"), ("ra_all", "INT")):
        cur.execute(f"ALTER TABLE duel_advanced_stats ADD COLUMN IF NOT EXISTS {col} {typ}")
    # games that cannot be scored (aborted, not a real duel, names that do not line up), so
    # nothing retries them forever. "no demo" and "error: ..." are retried after a few hours.
    cur.execute("""CREATE TABLE IF NOT EXISTS duel_adv_skip (
        hub_game_id BIGINT PRIMARY KEY, version INT NOT NULL, reason TEXT,
        at TIMESTAMPTZ NOT NULL DEFAULT now())""")
    cur.connection.commit()
    _DUEL_ADV_READY = True


def _check_sync_secret(authorization):
    expected = os.environ.get("SYNC_SECRET")
    if not expected or authorization != f"Bearer {expected}":
        raise HTTPException(401, "unauthorized")


def _duel_adv_upsert(cur, rows):
    """Upsert DUEL_ADV_COLS dicts (last row wins per game + player). Returns the count."""
    cols = DUEL_ADV_COLS
    uniq = {(r.get("hub_game_id"), r.get("canonical_id")): r for r in rows}
    vals = [tuple(r.get(c) if c != "model_version" else int(r.get(c) or 1) for c in cols) for r in uniq.values()]
    if not vals:
        return 0
    sets = ", ".join(f"{c}=EXCLUDED.{c}" for c in cols if c not in ("hub_game_id", "canonical_id"))
    psycopg2.extras.execute_values(
        cur, f"INSERT INTO duel_advanced_stats ({', '.join(cols)}) VALUES %s "
             f"ON CONFLICT (hub_game_id, canonical_id) DO UPDATE SET {sets}", vals, page_size=500)
    return len(vals)


def _duel_adv_skip(cur, skips):
    """Record games that could not be scored: [{hub_game_id, reason}]."""
    vals = [(int(s["hub_game_id"]), DUEL_ADV_VERSION, str(s.get("reason") or "")[:80]) for s in skips]
    if vals:
        psycopg2.extras.execute_values(
            cur, """INSERT INTO duel_adv_skip (hub_game_id, version, reason) VALUES %s
                    ON CONFLICT (hub_game_id) DO UPDATE SET version=EXCLUDED.version, reason=EXCLUDED.reason, at=now()""", vals)
    return len(vals)


def _duel_adv_pending(cur, days, limit):
    """Duels in the last `days` not scored at the current version, newest first:
    [{gid, map, date, sha, players: [{cid, name}, {cid, name}]}] (sha = the demo file)."""
    cur.execute("""SELECT m.hub_game_id AS gid, m.match_map AS map, m.match_date AS date,
                          MAX(m.match_demo_sha256) AS sha,
                          json_agg(json_build_object('cid', p.canonical_id, 'name', p.player_name)) AS players
                   FROM matches m JOIN players p ON p.match_id = m.match_id
                   WHERE m.match_mode = '1on1' AND m.hub_game_id IS NOT NULL AND m.hub_game_id > 0
                     AND COALESCE(m.has_bots, 0) = 0 AND p.canonical_id IS NOT NULL
                     AND m.match_date::timestamptz >= now() - make_interval(days => %s)
                     AND NOT EXISTS (SELECT 1 FROM duel_advanced_stats d
                                     WHERE d.hub_game_id = m.hub_game_id AND d.model_version >= %s)
                     AND NOT EXISTS (SELECT 1 FROM duel_adv_skip s
                                     WHERE s.hub_game_id = m.hub_game_id AND s.version >= %s
                                       AND ((s.reason <> 'no demo' AND s.reason NOT LIKE 'error%%')
                                            OR s.at > now() - interval '6 hours'))
                   GROUP BY m.hub_game_id, m.match_map, m.match_date
                   HAVING COUNT(*) = 2
                   ORDER BY m.match_date DESC LIMIT %s""", (days, DUEL_ADV_VERSION, DUEL_ADV_VERSION, limit))
    return [dict(r) for r in cur.fetchall()]


@app.get("/api/admin/duel-advanced/todo")
def admin_duel_adv_todo(authorization: str | None = Header(default=None),
                        days: int = 60, limit: int = Query(500, le=5000)):
    """Duels the advanced-stats extractor has not scored yet (newest first). God key."""
    _check_sync_secret(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _duel_adv_ensure(cur)
        return {"version": DUEL_ADV_VERSION, "games": _duel_adv_pending(cur, days, limit)}


@app.post("/api/admin/duel-advanced/load")
def admin_duel_adv_load(authorization: str | None = Header(default=None), rows: list = Body(..., embed=True),
                        skips: list = Body(default=[], embed=True)):
    """Bulk upsert of per-player-per-duel advanced rows (god key). Batches of up
    to 2000; a row is the DUEL_ADV_COLS dict. Re-sending a game overwrites it, so
    a model refit just re-pushes with a higher model_version. `skips` =
    [{hub_game_id, reason}] for games that could not be scored."""
    _check_sync_secret(authorization)
    if not isinstance(rows, list) or len(rows) > 2000 or not isinstance(skips, list) or len(skips) > 2000:
        raise HTTPException(400, "rows and skips must be lists of at most 2000")
    with pg() as conn:
        cur = conn.cursor()
        _duel_adv_ensure(cur)
        try:
            n = _duel_adv_upsert(cur, rows)
            k = _duel_adv_skip(cur, skips)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise HTTPException(400, "bad row")
        conn.commit()
    _DUEL_LADDER_CACHE.clear()
    return {"upserted": n, "skipped": k}


def _stats_catchup(max_games=3, budget_s=15.0):
    """Score the newest duels that have no advanced stats / movement rows yet: a few per
    ladder tick, so a ladder match shows up in the Stats tab without anyone running a
    script. Each game is five small mvd-api calls for the duel numbers and one 7 MB track
    for movement; no DB connection is held while fetching. No new game is started once
    `budget_s` has passed (the tick's scheduler deadline is 120 s). Never raises."""
    t0 = time.time()
    out = {"duel_adv": 0, "duel_adv_skipped": 0, "movement": 0}
    try:
        import coaching as C
        import duel_adv as DA
        import movement as MV
        get = lambda path: C._get(path, timeout=15)   # noqa: E731
        with pg() as conn:
            cur = conn.cursor()
            _duel_adv_ensure(cur)
            _movement_ensure(cur)
            conn.commit()
            duels = _duel_adv_pending(cur, 14, max_games)
            moves = _movement_pending(cur, "1on1", 14, max_games)
        for g in duels:
            if time.time() - t0 > budget_s:
                break
            try:
                rows, reason = DA.rows_for_game(g, get)
            except Exception as e:
                rows, reason = None, f"error: {type(e).__name__}"
            with pg() as conn:
                cur = conn.cursor()
                if rows:
                    out["duel_adv"] += 1 if _duel_adv_upsert(cur, rows) else 0
                else:
                    out["duel_adv_skipped"] += _duel_adv_skip(cur, [{"hub_game_id": g["gid"], "reason": reason}])
                conn.commit()
        for g in moves:
            if time.time() - t0 > budget_s:
                break
            try:
                rows = MV.rows_for_game(g, get, "1on1", MOVEMENT_VERSION)
            except Exception:
                continue
            with pg() as conn:
                cur = conn.cursor()
                out["movement"] += 1 if _movement_upsert(cur, rows) else 0
                conn.commit()
        if out["duel_adv"] or out["movement"]:
            _DUEL_LADDER_CACHE.clear()
            _MOVEMENT_POOL.clear()
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:120]}"
    # the strafe-coach server's practice sessions: one small http GET, skipped if the file has not grown
    if time.time() - t0 < budget_s:
        try:
            out["trainer"] = _trainer_pull()
        except Exception as e:
            out["trainer_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    # keep the played-time rank table warm so the Time tab never waits for the 4 s scan
    if time.time() - t0 < budget_s:
        try:
            with pg() as conn:
                _playtime_rank(conn.cursor(), PLAYTIME_SINCE, max_age=600)
        except Exception as e:
            out["playtime_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    out["seconds"] = round(time.time() - t0, 1)
    return out


# ── Strafe-coach trainer sessions ──────────────────────────────────────────────────────────────
# The patched KTX on the Denver coach port appends one JSON line per practice session to its
# demos/ folder (tools/ktx_strafecoach/README.md has the format). QTV serves that folder over
# http, so the ladder tick pulls the file and keeps what is new: no secret on the game box.
TRAINER_LOGS = {"den.qwsrv.com:29001": "http://den.qwsrv.com:28000/demos/strafecoach_sessions.txt"}
_TRAINER_READY = False
_TRAINER_SEEN = {}   # url -> byte length at the last pull; the file only ever grows


def _trainer_ensure(cur):
    global _TRAINER_READY
    if _TRAINER_READY:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS trainer_sessions (
                     server       TEXT NOT NULL,
                     player_name  TEXT NOT NULL,
                     started_at   TIMESTAMPTZ NOT NULL,
                     ended_at     TIMESTAMPTZ,
                     canonical_id TEXT,
                     map          TEXT,
                     minutes      REAL,
                     hops         INT,
                     gaining      INT,
                     avg_gain     REAL,
                     best_hop     REAL,
                     best_chain   INT,
                     top_speed    INT,
                     circle_jump  INT,
                     pace         INT,
                     lost         INT,
                     miss         JSONB NOT NULL DEFAULT '{}'::jsonb,
                     reason       TEXT,
                     PRIMARY KEY (server, player_name, started_at))""")
    cur.execute("CREATE INDEX IF NOT EXISTS trainer_sessions_cid ON trainer_sessions (canonical_id, started_at DESC)")
    _TRAINER_READY = True


def _trainer_resolve(cur, name):
    """A session's player name -> canonical id, the way the live server rosters do it: the
    raw-name map first (aliases.yaml lands there), then the normalized name as an id."""
    import name_canon as NC
    norm = NC.normalize(name)
    cur.execute("SELECT raw_name, canonical_id FROM player_name_map WHERE raw_name = ANY(%s)", ([name, norm],))
    by_raw = {r["raw_name"]: r["canonical_id"] for r in cur.fetchall()}
    if by_raw.get(name) or by_raw.get(norm):
        return by_raw.get(name) or by_raw.get(norm)
    cur.execute("SELECT 1 FROM players_canonical WHERE canonical_id = %s", (norm,))
    return norm if cur.fetchone() else None


def _trainer_pull(timeout_s=6.0):
    """Fetch every trainer log and store the sessions not stored yet. Returns how many were
    added. A missing file (nobody has finished a session yet) is not an error."""
    import urllib.request
    added = 0
    for server, url in TRAINER_LOGS.items():
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as r:
                raw = r.read()
        except Exception:
            continue
        if _TRAINER_SEEN.get(url) == len(raw):
            continue
        rows = []
        for line in raw.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("name") and d.get("start"):
                rows.append(d)
        with pg() as conn:
            cur = conn.cursor()
            _trainer_ensure(cur)
            cids = {}
            for d in rows:
                if d["name"] not in cids:
                    cids[d["name"]] = _trainer_resolve(cur, d["name"])
                cur.execute("""INSERT INTO trainer_sessions (server, player_name, started_at, ended_at, canonical_id, map,
                                   minutes, hops, gaining, avg_gain, best_hop, best_chain, top_speed, circle_jump, pace,
                                   lost, miss, reason)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                               ON CONFLICT (server, player_name, started_at) DO NOTHING""",
                            (server, d["name"], d["start"], d.get("end") or None, cids[d["name"]], d.get("map"),
                             d.get("min"), d.get("hops"), d.get("gaining"), d.get("avg"), d.get("best_hop"),
                             d.get("best_chain"), d.get("top_speed"), d.get("cj"), d.get("pace"), d.get("lost"),
                             json.dumps(d.get("miss") or {}), d.get("reason")))
                added += cur.rowcount
            # a name nobody knew when its session was stored may be an alias by now
            cur.execute("SELECT DISTINCT player_name FROM trainer_sessions WHERE canonical_id IS NULL LIMIT 50")
            for r in cur.fetchall():
                cid = _trainer_resolve(cur, r["player_name"])
                if cid:
                    cur.execute("UPDATE trainer_sessions SET canonical_id = %s WHERE player_name = %s AND canonical_id IS NULL",
                                (cid, r["player_name"]))
            conn.commit()
        _TRAINER_SEEN[url] = len(raw)
    return added


def _trainer_sessions(cur, canonical_id, limit=8):
    """The newest practice sessions for the Movement card, plus totals."""
    _trainer_ensure(cur)
    cur.execute("""SELECT server, started_at, map, minutes, hops, gaining, avg_gain, best_hop, best_chain, top_speed,
                          circle_jump, pace, lost, miss, reason
                   FROM trainer_sessions WHERE canonical_id = %s ORDER BY started_at DESC LIMIT %s""", (canonical_id, limit))
    rows = cur.fetchall()
    cur.execute("SELECT COUNT(*) AS n, COALESCE(SUM(hops), 0) AS hops FROM trainer_sessions WHERE canonical_id = %s", (canonical_id,))
    tot = cur.fetchone()
    return {"session_count": int(tot["n"] or 0), "session_hops": int(tot["hops"] or 0),
            "sessions": [{"server": r["server"], "start": r["started_at"].isoformat(), "map": r["map"],
                          "min": r["minutes"], "hops": r["hops"], "gaining": r["gaining"], "avg": r["avg_gain"],
                          "best_hop": r["best_hop"], "best_chain": r["best_chain"], "top_speed": r["top_speed"],
                          "cj": r["circle_jump"], "pace": r["pace"], "lost": r["lost"], "miss": r["miss"] or {},
                          "reason": r["reason"]} for r in rows]}


# ── Played time: hours in matches, from every game a player's POV appears in ────────────────────
# matches.match_duration_secs is the real clock (overtime and early ends included), so hours
# played = the sum over the player's games. Idle outside matches is not in the hub data at all.
PLAYTIME_SINCE = "2024-01-01"
_PLAYTIME_RANK = {}   # since -> (built_at, {canonical_id: hours}) for the rank line


def _playtime_rank(cur, since, max_age=900):
    """Hours per player since `since`, for the rank line. A 4 s scan of the whole base, so it
    is cached and the ladder tick refreshes it (max_age 600) before a visitor's copy (900)
    goes stale. match_date is ISO text, so the text comparison is the day cut the index knows."""
    hit = _PLAYTIME_RANK.get(since)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    cur.execute("""SELECT canonical_id, SUM(secs) / 3600.0 AS hours FROM (
                     SELECT DISTINCT p.canonical_id, m.match_id, m.match_duration_secs AS secs
                     FROM players p JOIN matches m ON m.match_id = p.match_id
                     WHERE p.canonical_id IS NOT NULL AND COALESCE(m.has_bots, 0) = 0 AND m.match_date >= %s) x
                   GROUP BY canonical_id""", (since,))
    table = {r["canonical_id"]: float(r["hours"]) for r in cur.fetchall()}
    _PLAYTIME_RANK[since] = (time.time(), table)
    return table


@app.get("/api/players/{canonical_id}/playtime")
def player_playtime(canonical_id: str, since: str = PLAYTIME_SINCE, tz: str = "UTC"):
    """Hours in matches since `since`, cut every way a player asks: per day, per active day,
    by year / month / mode / weekday / hour of day, sessions (games less than 45 minutes
    apart), best day, streaks, and the rank among everyone by hours. Days are bucketed in `tz`
    (the viewer's browser zone) so a Friday-night session is a Friday."""
    import datetime as dt
    import re
    import statistics
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
        raise HTTPException(400, "since must be YYYY-MM-DD")
    with pg() as conn:
        cur = conn.cursor()
        try:
            cur.execute("SELECT (now() AT TIME ZONE %s) AS t", (tz,))
            cur.fetchone()
        except Exception:
            conn.rollback()
            tz = "UTC"
        canonical_id = _resolve_merged_canonical(cur, canonical_id)
        # the player's match ids first, then those matches by primary key. Written as one join
        # (or an IN subquery) the planner walks every match since 2024: 1.3 s against 0.4 s.
        cur.execute("SELECT DISTINCT match_id FROM players WHERE canonical_id = %s", (canonical_id,))
        ids = [r["match_id"] for r in cur.fetchall()]
        cur.execute("""SELECT m.match_id, m.match_mode AS mode, m.match_map AS map, m.match_duration_secs AS secs,
                              (m.match_date::timestamptz AT TIME ZONE %s) AS t
                       FROM matches m
                       WHERE m.match_id = ANY(%s) AND COALESCE(m.has_bots, 0) = 0 AND m.match_date >= %s
                       ORDER BY t""", (tz, ids, since))
        games = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT (now() AT TIME ZONE %s)::date AS today", (tz,))
        today = cur.fetchone()["today"]
        rank_table = _playtime_rank(cur, since)

    out = {"canonical_id": canonical_id, "since": since, "tz": tz, "games": len(games), "hours": 0.0}
    if not games:
        return out
    secs_total = sum(g["secs"] or 0 for g in games)
    first_day, last_day = games[0]["t"].date(), games[-1]["t"].date()
    start_day = max(first_day, dt.date.fromisoformat(since))
    days_span = max(1, (today - start_day).days + 1)
    per_day = {}
    for g in games:
        d = g["t"].date()
        per_day.setdefault(d, [0, 0])
        per_day[d][0] += g["secs"] or 0
        per_day[d][1] += 1
    active_days = len(per_day)

    def bucket(key):
        acc = {}
        for g in games:
            k = key(g)
            acc.setdefault(k, [0, 0])
            acc[k][0] += g["secs"] or 0
            acc[k][1] += 1
        return acc

    def rows(acc, name, order=None):
        keys = order if order is not None else sorted(acc)
        return [{name: k, "hours": round(acc.get(k, [0, 0])[0] / 3600.0, 1), "games": acc.get(k, [0, 0])[1]} for k in keys]

    by_mode = bucket(lambda g: g["mode"] or "?")
    by_year = bucket(lambda g: g["t"].year)
    by_month = bucket(lambda g: g["t"].strftime("%Y-%m"))
    by_weekday = bucket(lambda g: g["t"].weekday())
    by_hour = bucket(lambda g: g["t"].hour)
    by_map = bucket(lambda g: g["map"] or "?")

    # every month from the start month to this month, so the chart has no gaps
    months, y, m = [], start_day.year, start_day.month
    while (y, m) <= (today.year, today.month):
        months.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    for yr in by_year:
        y0 = max(dt.date(yr, 1, 1), start_day)
        y1 = min(dt.date(yr, 12, 31), today)
        by_year[yr].append(max(1, (y1 - y0).days + 1))

    # sessions: games less than 45 minutes apart belong together
    sessions = []
    for g in games:
        start, end = g["t"], g["t"] + dt.timedelta(seconds=g["secs"] or 0)
        if sessions and (start - sessions[-1]["end"]).total_seconds() <= 45 * 60:
            sessions[-1]["end"] = max(sessions[-1]["end"], end)
            sessions[-1]["games"] += 1
            sessions[-1]["secs"] += g["secs"] or 0
        else:
            sessions.append({"start": start, "end": end, "games": 1, "secs": g["secs"] or 0})
    wall = [(s["end"] - s["start"]).total_seconds() / 3600.0 for s in sessions]
    longest = max(sessions, key=lambda s: (s["end"] - s["start"]).total_seconds())

    # streaks of consecutive active days
    days_sorted = sorted(per_day)
    best_streak = cur_streak = 1
    for a, b in zip(days_sorted, days_sorted[1:]):
        cur_streak = cur_streak + 1 if (b - a).days == 1 else 1
        best_streak = max(best_streak, cur_streak)
    streak_now = 0
    d = today
    while d in per_day:
        streak_now += 1
        d -= dt.timedelta(days=1)
    if streak_now == 0 and (today - dt.timedelta(days=1)) in per_day:   # today not played yet
        d = today - dt.timedelta(days=1)
        while d in per_day:
            streak_now += 1
            d -= dt.timedelta(days=1)
    best_day = max(per_day.items(), key=lambda kv: kv[1][0])

    hours = secs_total / 3600.0
    ranked = sorted(rank_table.values(), reverse=True)
    mine = rank_table.get(canonical_id, hours)
    out.update({
        "hours": round(hours, 1),
        "first": games[0]["t"].isoformat(), "last": games[-1]["t"].isoformat(),
        "days_span": days_span, "active_days": active_days,
        "per_day": round(hours / days_span, 2), "per_active_day": round(hours / active_days, 2),
        "per_week": round(hours * 7 / days_span, 1),
        "avg_game_min": round(secs_total / len(games) / 60.0, 1),
        "by_mode": sorted(rows(by_mode, "mode"), key=lambda r: -r["hours"]),
        "by_year": [{"year": yr, "hours": round(v[0] / 3600.0, 1), "games": v[1], "days": v[2],
                     "per_day": round(v[0] / 3600.0 / v[2], 2)} for yr, v in sorted(by_year.items())],
        "by_month": rows(by_month, "month", months),
        "by_weekday": rows(by_weekday, "weekday", list(range(7))),
        "by_hour": rows(by_hour, "hour", list(range(24))),
        "by_map": sorted(rows(by_map, "map"), key=lambda r: -r["hours"])[:8],
        "sessions": {"count": len(sessions), "median_hours": round(statistics.median(wall), 1),
                     "median_games": statistics.median(s["games"] for s in sessions),
                     "longest": {"date": longest["start"].date().isoformat(), "hours": round(wall[sessions.index(longest)], 1),
                                 "games": longest["games"]}},
        "best_day": {"date": best_day[0].isoformat(), "hours": round(best_day[1][0] / 3600.0, 1), "games": best_day[1][1]},
        "streak": {"best": best_streak, "current": streak_now},
        "rank": {"pos": 1 + sum(1 for h in ranked if h > mine), "of": len(ranked),
                 "pct": round(100.0 * sum(1 for h in ranked if h < mine) / max(1, len(ranked)))},
    })
    return out


@app.post("/api/admin/trainer/pull")
def admin_trainer_pull(authorization: str | None = Header(default=None)):
    """Pull the trainer logs now instead of waiting for the ladder tick (god key)."""
    _check_sync_secret(authorization)
    _TRAINER_SEEN.clear()
    return {"ok": True, "added": _trainer_pull()}


# ── Movement report: per-hop air-strafe analysis from demos (maths in movement.py) ────────────
# One row per player per game (each game is a 7 MB raw track from the mvd-api). New duels are
# done a few per ladder tick (_stats_catchup); tools/movement/extract_movement.py backfills in bulk.
MOVEMENT_VERSION = 1
_MOVEMENT_READY = False
_MOVEMENT_POOL: dict = {}      # mode -> (expires_at, pool)
# key, label, unit, how to weight across games ('hops' | 'minutes'), which way is better (or None)
MOVEMENT_METRICS = [
    ("gain_med",     "Speed gained per hop",          "ups",   "hops",    "high"),
    ("gaining_pct",  "Hops that gain speed",          "%",     "hops",    "high"),
    ("eff_mean",     "Share of the possible gain",    "%",     "hops",    "high"),
    ("turn_med",     "Turn rate while hopping",       "deg/s", "hops",    "high"),
    ("chain_p90",    "Long hop chains",               "hops",  "minutes", "high"),
    ("over_400_pct", "Time above 400 speed",          "%",     "minutes", "high"),
    ("speed_p90",    "Cruising top speed",            "ups",   "minutes", "high"),
    ("speed_p50",    "Typical speed",                 "ups",   "minutes", "high"),
    ("bumped_pct",   "Hops cut short (walls, braking)", "%",   "hops",    None),
    ("hops_per_min", "Hops per minute",               "",      "minutes", None),
]


def _movement_ensure(cur):
    global _MOVEMENT_READY
    if _MOVEMENT_READY:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS movement_games (
                     hub_game_id  BIGINT NOT NULL,
                     canonical_id TEXT NOT NULL,
                     player_name  TEXT,
                     map          TEXT,
                     played_at    TIMESTAMPTZ,
                     mode         TEXT NOT NULL DEFAULT '1on1',
                     version      INT NOT NULL DEFAULT 1,
                     clean_hops   INT,
                     minutes      REAL,
                     metrics      JSONB NOT NULL DEFAULT '{}'::jsonb,
                     PRIMARY KEY (hub_game_id, canonical_id))""")
    cur.execute("CREATE INDEX IF NOT EXISTS movement_games_cid ON movement_games (canonical_id, played_at DESC)")
    _MOVEMENT_READY = True


def _movement_pending(cur, mode, days, limit):
    """Games with no movement rows at the current version, newest first:
    [{gid, map, date, players: [{cid, name}]}]."""
    cur.execute("""SELECT m.hub_game_id AS gid, m.match_map AS map, m.match_date AS date,
                          json_agg(json_build_object('cid', p.canonical_id, 'name', p.player_name)) AS players
                   FROM matches m JOIN players p ON p.match_id = m.match_id
                   WHERE m.match_mode = %s AND m.hub_game_id IS NOT NULL AND m.hub_game_id > 0
                     AND COALESCE(m.has_bots, 0) = 0 AND p.canonical_id IS NOT NULL
                     AND m.match_date::timestamptz >= now() - make_interval(days => %s)
                     AND NOT EXISTS (SELECT 1 FROM movement_games g
                                     WHERE g.hub_game_id = m.hub_game_id AND g.version >= %s)
                   GROUP BY m.hub_game_id, m.match_map, m.match_date
                   ORDER BY m.match_date DESC LIMIT %s""", (mode, days, MOVEMENT_VERSION, limit))
    return [dict(r) for r in cur.fetchall()]


def _movement_upsert(cur, rows):
    """Upsert movement rows (last row wins per game + player). Returns the count."""
    vals = []
    for r in {(r.get("hub_game_id"), r.get("canonical_id")): r for r in rows}.values():
        vals.append((int(r["hub_game_id"]), str(r["canonical_id"]), r.get("player_name"), r.get("map"),
                     r.get("played_at"), r.get("mode") or "1on1", int(r.get("version") or MOVEMENT_VERSION),
                     r.get("clean_hops"), r.get("minutes"), json.dumps(r.get("metrics") or {})))
    if vals:
        psycopg2.extras.execute_values(
            cur, """INSERT INTO movement_games (hub_game_id, canonical_id, player_name, map, played_at, mode,
                                                 version, clean_hops, minutes, metrics) VALUES %s
                    ON CONFLICT (hub_game_id, canonical_id) DO UPDATE SET
                      player_name=EXCLUDED.player_name, map=EXCLUDED.map, played_at=EXCLUDED.played_at,
                      mode=EXCLUDED.mode, version=EXCLUDED.version, clean_hops=EXCLUDED.clean_hops,
                      minutes=EXCLUDED.minutes, metrics=EXCLUDED.metrics""", vals, page_size=500)
    return len(vals)


@app.get("/api/admin/movement/todo")
def admin_movement_todo(authorization: str | None = Header(default=None), mode: str = "1on1",
                        days: int = 45, limit: int = Query(500, le=5000)):
    """Games the movement extractor has not processed yet (newest first), each with the
    players to analyse: [{gid, map, date, players: [{cid, name}]}]. God key."""
    _check_sync_secret(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _movement_ensure(cur)
        conn.commit()
        return {"version": MOVEMENT_VERSION, "games": _movement_pending(cur, mode, days, limit)}


@app.post("/api/admin/movement/load")
def admin_movement_load(authorization: str | None = Header(default=None), rows: list = Body(..., embed=True)):
    """Bulk upsert of movement rows (god key): {hub_game_id, canonical_id, player_name, map,
    played_at, mode, version, clean_hops, minutes, metrics}. A player the extractor could not
    find in the demo is sent with empty metrics so the game is not retried forever."""
    _check_sync_secret(authorization)
    if not isinstance(rows, list) or len(rows) > 2000:
        raise HTTPException(400, "rows must be a list of at most 2000")
    with pg() as conn:
        cur = conn.cursor()
        _movement_ensure(cur)
        try:
            n = _movement_upsert(cur, rows)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise HTTPException(400, "bad row")
        conn.commit()
    _MOVEMENT_POOL.clear()
    _DUEL_LADDER_CACHE.clear()
    return {"upserted": n}


def _movement_agg_sql(where: str, group: str) -> str:
    """Weighted per-group means of every metric over a player's most recent 40 usable games."""
    cols = []
    for key, _label, _unit, w, _better in MOVEMENT_METRICS:
        wcol = "clean_hops" if w == "hops" else "minutes"
        cols.append(f"SUM((metrics->>'{key}')::float * {wcol}) FILTER (WHERE metrics ? '{key}' AND (metrics->>'{key}') IS NOT NULL)"
                    f" / NULLIF(SUM({wcol}) FILTER (WHERE metrics ? '{key}' AND (metrics->>'{key}') IS NOT NULL), 0) AS {key}")
    return f"""SELECT {group}, COUNT(*) AS games, SUM(clean_hops) AS hops, MAX(played_at) AS latest,
                      MAX((metrics->>'chain_max')::float) AS chain_max, {', '.join(cols)}
               FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY canonical_id ORDER BY played_at DESC) AS rn
                     FROM movement_games WHERE mode = %s AND clean_hops >= 8 {where}) t
               WHERE rn <= 40 GROUP BY {group}"""


def _movement_pool(cur, mode: str) -> dict:
    """Every analysed player's own averages (5+ games) -> sorted values per metric, cached 15 min."""
    hit = _MOVEMENT_POOL.get(mode)
    if hit and hit[0] > time.time():
        return hit[1]
    cur.execute(_movement_agg_sql("", "canonical_id") + " HAVING COUNT(*) >= 5", (mode,))
    rows = cur.fetchall()
    pool = {"players": len(rows)}
    for key, *_ in MOVEMENT_METRICS:
        pool[key] = sorted(float(r[key]) for r in rows if r[key] is not None)
    _MOVEMENT_POOL[mode] = (time.time() + 900, pool)
    return pool


@app.get("/api/players/{canonical_id}/movement")
def player_movement(canonical_id: str, mode: str = "1on1"):
    """Movement report for the AI Coach: what each hop gains, how fast the player turns while
    hopping, how long the chains run and how much of the game is spent at speed, each next to
    the middle player and the top quarter of everyone analysed. Plus the same per map."""
    def pick(vals, q):
        return vals[min(len(vals) - 1, int(len(vals) * q))] if vals else None

    trainer = {"server": "den.qwsrv.com:29001", "command": "strafecoach"}
    with pg() as conn:
        cur = conn.cursor()
        _movement_ensure(cur)
        conn.commit()
        trainer.update(_trainer_sessions(cur, canonical_id))
        conn.commit()
        cur.execute(_movement_agg_sql("AND canonical_id = %s", "canonical_id"), (mode, canonical_id))
        me = cur.fetchone()
        if not me:
            return {"canonical_id": canonical_id, "mode": mode, "games": 0, "metrics": [], "maps": [], "read": [],
                    "trainer": trainer}
        pool = _movement_pool(cur, mode)
        cur.execute(_movement_agg_sql("AND canonical_id = %s", "canonical_id, map") + " HAVING COUNT(*) >= 3 ORDER BY COUNT(*) DESC",
                    (mode, canonical_id))
        map_rows = cur.fetchall()

    metrics = []
    for key, label, unit, _w, better in MOVEMENT_METRICS:
        you = None if me[key] is None else round(float(me[key]), 1)
        vals = pool.get(key) or []
        rank = None
        if you is not None and len(vals) >= 8:
            below = sum(1 for v in vals if v < you)
            rank = round(100.0 * below / len(vals))
        metrics.append({"key": key, "label": label, "unit": unit, "better": better, "you": you,
                        "median": None if not vals else round(pick(vals, 0.5), 1),
                        "top": None if not vals else round(pick(vals, 0.75), 1),
                        "rank": rank})
    by = {m["key"]: m for m in metrics}

    read = []
    g, t = by["gain_med"], by["turn_med"]
    if g["you"] is not None:
        line = f"A typical hop of yours gains {g['you']:g} ups"
        if g["top"] is not None:
            line += f"; the top quarter of players gain {g['top']:g}"
        read.append(line + ".")
    if t["you"] is not None and t["top"] is not None:
        if t["you"] < t["top"] - 5:
            read.append(f"Gain comes from turning faster while your view stays just behind your direction of travel. "
                        f"You turn at {t['you']:g} degrees a second in the air; the top quarter turn at {t['top']:g}.")
        else:
            read.append(f"Your turn rate in the air ({t['you']:g} degrees a second) is already with the top quarter.")
    weakest = [m for m in metrics if m["better"] and m["rank"] is not None and m["key"] in
               ("gaining_pct", "chain_p90", "over_400_pct", "speed_p90")]
    if weakest:
        w = min(weakest, key=lambda m: m["rank"])
        if w["rank"] < 40:
            read.append(f"Furthest behind: {w['label'].lower()} ({w['you']:g}{w['unit'] if w['unit'] == '%' else ' ' + w['unit'] if w['unit'] else ''}, "
                        f"middle player {w['median']:g}).")

    maps = [{"map": r["map"], "games": r["games"],
             **{k: (None if r[k] is None else round(float(r[k]), 1))
                for k in ("gain_med", "gaining_pct", "turn_med", "over_400_pct", "speed_p90")}} for r in map_rows]
    return {"canonical_id": canonical_id, "mode": mode, "games": me["games"], "hops": int(me["hops"] or 0),
            "latest": me["latest"].isoformat() if me["latest"] else None,
            "chain_max": None if me["chain_max"] is None else int(me["chain_max"]),
            "pool_players": pool.get("players", 0), "metrics": metrics, "maps": maps, "read": read,
            "trainer": trainer}


_DUEL_ADV_AGG = """
    COUNT(*) AS games, ROUND(AVG(win)*100.0, 1) AS win_pct, ROUND(SUM(minutes)::numeric, 0) AS minutes,
    ROUND((SUM(frags)/NULLIF(SUM(minutes),0))::numeric, 2) AS frags_pm,
    ROUND((SUM(deaths)/NULLIF(SUM(minutes),0))::numeric, 2) AS deaths_pm,
    ROUND((SUM(adj_kills)/NULLIF(SUM(minutes),0))::numeric, 2) AS adj_kills_pm,
    ROUND((SUM(dmg)/NULLIF(SUM(minutes),0))::numeric, 0) AS dmg_pm,
    ROUND((SUM(dmg)::float/NULLIF(SUM(taken),0))::numeric, 3) AS ddr,
    ROUND((SUM(stacked_given)::float/NULLIF(SUM(stacked_taken),0))::numeric, 3) AS sddr,
    ROUND((100.0*SUM(spawn_deaths)/NULLIF(SUM(deaths),0))::numeric, 1) AS spawn_death_pct,
    ROUND((100.0*SUM(chained_real)/NULLIF(SUM(deaths),0))::numeric, 1) AS chained_real_pct,
    ROUND((100.0*SUM(started)/NULLIF(SUM(fights),0))::numeric, 1) AS started_pct,
    ROUND((100.0*SUM(started_behind)/NULLIF(SUM(started),0))::numeric, 1) AS started_behind_pct,
    ROUND((100.0*SUM(even_w)/NULLIF(SUM(even_n),0))::numeric, 1) AS even_win_pct, SUM(even_n) AS even_n,
    ROUND((100.0*SUM(behind_w)/NULLIF(SUM(behind_n),0))::numeric, 1) AS behind_win_pct, SUM(behind_n) AS behind_n,
    ROUND((100.0*SUM(ahead_w)/NULLIF(SUM(ahead_n),0))::numeric, 1) AS ahead_win_pct, SUM(ahead_n) AS ahead_n,
    ROUND((100.0*SUM(item_first)/NULLIF(SUM(deaths),0))::numeric, 1) AS item_first_pct,
    ROUND(AVG(ra)::numeric, 2) AS ra_pg, ROUND((100.0*SUM(ra_on_timer)/NULLIF(SUM(ra),0))::numeric, 1) AS ra_on_timer_pct,
    ROUND(AVG(ya)::numeric, 2) AS ya_pg, ROUND(AVG(mh)::numeric, 2) AS mh_pg,
    ROUND((SUM(plus_minus)/COUNT(*))::numeric, 2) AS plus_minus_pg,
    ROUND((SUM(plus_minus)/NULLIF(SUM(minutes),0))::numeric, 3) AS plus_minus_pm
"""


@app.get("/api/players/{canonical_id}/advanced")
def player_advanced(canonical_id: str, response: Response,
                    window: str = Query("365", description="'30' | '90' | '365' | 'all'"),
                    limit: int = Query(25, le=100)):
    """Demo-derived duel metrics for one player: window aggregates, per-map split,
    the last N games, and a pool baseline (players with 50+ duels in the same
    window) so every number has a reference. Public."""
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=1800"
    days = None if window == "all" else int(window) if window.isdigit() else 365
    since_sql = "AND played_at >= now() - (%(days)s || ' days')::interval" if days else ""
    params = {"cid": canonical_id, "days": str(days) if days else None, "lim": limit}
    with pg() as conn:
        cur = conn.cursor()
        _duel_adv_ensure(cur)
        cur.execute(f"SELECT {_DUEL_ADV_AGG} FROM duel_advanced_stats WHERE canonical_id=%(cid)s {since_sql}", params)
        career = cur.fetchone()
        if not career or not career["games"]:
            return {"canonical_id": canonical_id, "mode": "1on1", "window": window, "games": 0,
                    "career": None, "by_map": [], "recent": [], "baseline": None, "model_version": DUEL_ADV_VERSION}
        cur.execute(f"""SELECT map, {_DUEL_ADV_AGG} FROM duel_advanced_stats
                        WHERE canonical_id=%(cid)s {since_sql} GROUP BY map ORDER BY COUNT(*) DESC""", params)
        by_map = cur.fetchall()
        cur.execute("""SELECT hub_game_id, played_at, map, opponent_id, win, minutes, frags, deaths, adj_kills, dmg, taken,
                              CASE WHEN stacked_taken > 0 THEN ROUND((stacked_given::float/stacked_taken)::numeric, 2) END AS sddr,
                              spawn_deaths, chained_real, started, started_behind, even_w, even_n, item_first, ra, ra_on_timer,
                              ROUND(plus_minus::numeric, 1) AS plus_minus
                       FROM duel_advanced_stats WHERE canonical_id=%(cid)s ORDER BY played_at DESC LIMIT %(lim)s""", params)
        recent = cur.fetchall()
        # pool baseline: the average active duelist over the same window
        cur.execute(f"""SELECT {_DUEL_ADV_AGG} FROM duel_advanced_stats
                        WHERE canonical_id IN (SELECT canonical_id FROM duel_advanced_stats WHERE TRUE {since_sql}
                                               GROUP BY canonical_id HAVING COUNT(*) >= 50) {since_sql}""", params)
        baseline = cur.fetchone()
    return {"canonical_id": canonical_id, "mode": "1on1", "window": window, "games": career["games"],
            "career": career, "by_map": by_map, "recent": recent, "baseline": baseline,
            "model_version": DUEL_ADV_VERSION}


# ── Fours advanced metrics + the 4on4 coach ─────────────────────────────────
# Per player per fours game from the demo corpus (tools/mvd_features, pushed by
# push_fours_adv.py). The coach (coaching_fours.py) reads this table only — no
# per-report demo parsing. Framework: docs/coaching_4on4.md.
FOURS_ADV_VERSION = 1
FOURS_ADV_COLS = ["hub_game_id", "canonical_id", "played_at", "map", "team", "win", "minutes",
                  "frags", "kills", "deaths", "adj_kills", "dmg", "taken", "stacked_given", "stacked_taken",
                  "spawn_deaths", "chained_real", "multi", "take_ra", "take_ya", "take_mh", "take_quad", "take_pent",
                  "ra_on_timer", "ra_median_wait_s", "quad_runs", "quad_full_runs", "quad_frags_full", "quad_died", "quad_wasted",
                  "rockets_fired", "rl_dmg", "rl_connect_pct",
                  "fights", "started", "started_behind", "started_ahead", "even_w", "even_n", "behind_w", "behind_n", "ahead_w", "ahead_n",
                  "teamkills", "tk_launcher", "team_dmg",
                  "plus_minus", "expected", "above_avg", "above_repl", "agi",
                  "game_ra", "game_ya", "game_mh", "game_quad",
                  "quad_spawns", "quad_contests", "quad_contest_takes", "quad_contest_died", "model_version"]


def _fours_adv_ensure(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS fours_advanced_stats (
        hub_game_id BIGINT NOT NULL, canonical_id TEXT NOT NULL,
        played_at TIMESTAMPTZ, map TEXT, team TEXT, win SMALLINT, minutes REAL,
        frags INT, kills INT, deaths INT, adj_kills REAL, dmg INT, taken INT, stacked_given INT, stacked_taken INT,
        spawn_deaths INT, chained_real INT, multi INT, take_ra INT, take_ya INT, take_mh INT, take_quad INT, take_pent INT,
        ra_on_timer INT, ra_median_wait_s REAL, quad_runs INT, quad_full_runs INT, quad_frags_full INT, quad_died INT, quad_wasted INT,
        rockets_fired INT, rl_dmg INT, rl_connect_pct REAL,
        fights INT, started INT, started_behind INT, started_ahead INT, even_w INT, even_n INT, behind_w INT, behind_n INT, ahead_w INT, ahead_n INT,
        teamkills INT, tk_launcher INT, team_dmg INT,
        plus_minus REAL, expected REAL, above_avg REAL, above_repl REAL, agi REAL, model_version INT NOT NULL DEFAULT 1,
        PRIMARY KEY (hub_game_id, canonical_id))""")
    cur.execute("CREATE INDEX IF NOT EXISTS fours_adv_cid ON fours_advanced_stats (canonical_id, played_at DESC)")
    # 2026-09-20: per-game item totals so item levers can be SHARES (map-fair: dm2 has two reds)
    for c in ("game_ra", "game_ya", "game_mh", "game_quad", "quad_spawns", "quad_contests", "quad_contest_takes", "quad_contest_died"):
        cur.execute(f"ALTER TABLE fours_advanced_stats ADD COLUMN IF NOT EXISTS {c} INT")


@app.post("/api/admin/fours-advanced/load")
def admin_fours_adv_load(authorization: str | None = Header(default=None), rows: list = Body(..., embed=True)):
    """Bulk upsert of per-player-per-fours rows (god key), batches of up to 2000."""
    _check_sync_secret(authorization)
    if not isinstance(rows, list) or len(rows) > 2000:
        raise HTTPException(400, "rows must be a list of at most 2000")
    cols = FOURS_ADV_COLS
    # last row wins per key: ON CONFLICT DO UPDATE cannot touch the same row twice in one statement
    uniq = {(r.get("hub_game_id"), r.get("canonical_id")): r for r in rows}
    vals = [tuple(r.get(c) if c != "model_version" else int(r.get(c) or FOURS_ADV_VERSION) for c in cols) for r in uniq.values()]
    with pg() as conn:
        cur = conn.cursor()
        _fours_adv_ensure(cur)
        sets = ", ".join(f"{c}=EXCLUDED.{c}" for c in cols if c not in ("hub_game_id", "canonical_id"))
        psycopg2.extras.execute_values(
            cur, f"INSERT INTO fours_advanced_stats ({', '.join(cols)}) VALUES %s "
                 f"ON CONFLICT (hub_game_id, canonical_id) DO UPDATE SET {sets}", vals, page_size=500)
        conn.commit()
    return {"upserted": len(vals)}


def _fours_rows(cur, canonical_id, limit=None):
    cur.execute("SELECT * FROM fours_advanced_stats WHERE canonical_id=%s ORDER BY played_at" + (f" DESC LIMIT {int(limit)}" if limit else ""),
                (canonical_id,))
    rows = [dict(r) for r in cur.fetchall()]
    return list(reversed(rows)) if limit else rows


_FOURS_POOL = {"at": 0.0, "base": None}


def _fours_pool(cur):
    """Level medians + pool SDs from every active player's last 40 fours (15+ games
    in the last year). Cached 10 minutes per instance — it moves nightly, not per request."""
    import coaching_fours as CF
    now = time.time()
    if _FOURS_POOL["base"] and _FOURS_POOL["base"].get("n") and now - _FOURS_POOL["at"] < 600:
        return _FOURS_POOL["base"]
    cur.execute("""SELECT * FROM fours_advanced_stats
                   WHERE canonical_id IN (SELECT canonical_id FROM fours_advanced_stats
                                          WHERE played_at >= now() - interval '365 days'
                                          GROUP BY canonical_id HAVING COUNT(*) >= %s)
                   ORDER BY canonical_id, played_at""", (CF.LEVEL_MIN_GAMES,))
    players = {}
    for r in cur.fetchall():
        players.setdefault(r["canonical_id"], []).append(dict(r))
    base = CF.pool_baselines({k: v[-CF.LEVEL_WINDOW:] for k, v in players.items()})
    _FOURS_POOL.update(at=now, base=base)
    return base


def _fours_level(cur, canonical_id):
    """Compact public level for the profile header (None when the table is empty
    or the player has no fours). Never raises."""
    try:
        import coaching_fours as CF
        _fours_adv_ensure(cur)
        rows = _fours_rows(cur, canonical_id, limit=CF.LEVEL_WINDOW)
        if not rows:
            return None
        m = CF.metrics(rows)
        lvl = CF.level_for(m.get("above_avg"), m.get("games", 0))
        gates = CF.gate_status(m, lvl["level"], _fours_pool(cur)) if lvl["placed"] else []
        return {"level": lvl["level"], "name": lvl["name"], "placed": lvl["placed"], "blurb": lvl["blurb"],
                "above_avg_pg": round(m["above_avg"], 1), "games": m["games"], "window": CF.LEVEL_WINDOW,
                "gates_passed": sum(1 for g in gates if g["passed"]), "gates": len(gates),
                "last_game": str(rows[-1].get("played_at"))}
    except Exception:
        return None


@app.get("/api/coaching/fours/levels")
def coaching_fours_levels(response: Response):
    """The level system explained from the engine itself: the five levels and
    their bands, the gates out of each level, the lever library (what is coached
    at each level, why, and the drill), the focus rules, and the live medians of
    every lever per level from the active pool. Public; feeds /levels."""
    import coaching_fours as CF
    response.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    pool = None
    try:
        with pg() as conn:
            cur = conn.cursor()
            _fours_adv_ensure(cur)
            pool = _fours_pool(cur)
    except Exception:
        pool = None
    levers = {k: {"key": k, "label": L["label"], "higher_better": L["higher_better"], "fmt": L["fmt"],
                  "levels": sorted(L["levels"]), "why": L["why"], "drill": L["drill"],
                  "map_excl": sorted(L.get("map_excl", []))} for k, L in CF.LEVERS.items()}
    return {
        "levels": [{**L, "gates": CF.GATES.get(L["level"], [])} for L in CF.LEVELS],
        "levers": levers, "outcomes": CF.OUTCOMES,
        "rules": {"level_window_games": CF.LEVEL_WINDOW, "min_games": CF.LEVEL_MIN_GAMES, "focus_window_games": CF.FOCUS_WINDOW_GAMES,
                  "min_split": CF.MIN_SPLIT, "active_days": CF.ACTIVE_DAYS, "ra_excluded_maps": sorted(CF.RA_EXCLUDED_MAPS)},
        "map_items": CF.MAP_ITEMS, "map_notes": CF.MAP_NOTES,
        "pool": ({"n": pool["n"], "levels": {str(k): {"n": v["n"], "median": v["median"], "line": v.get("line", {})} for k, v in pool["levels"].items()},
                  "maps": {mp: {"n": mv["n"], "levels": {str(k): {"n": v["n"], "median": v["median"], "line": v.get("line", {})} for k, v in mv["levels"].items()}}
                           for mp, mv in (pool.get("maps") or {}).items()}} if pool else None),
    }


@app.get("/api/players/{canonical_id}/coaching/fours")
def coaching_fours_report(canonical_id: str, response: Response, narrate: bool = Query(True),
                          renarrate: bool = Query(False), authorization: str | None = Header(default=None)):
    """The 4on4 coach: level + gates, ranked levers for that level, the single
    focus prescription (kept open for 10 games, then graded), last games with the
    two metrics that explain each, and a narration. Persists the day's run to
    coaching_runs (mode='4on4') so the next run can grade this prescription."""
    import coaching_fours as CF
    import coaching_narrate
    response.headers["Cache-Control"] = "private, max-age=600"
    with pg() as conn:
        cur = conn.cursor()
        _fours_adv_ensure(cur); _ensure_coaching_tables(cur)
        # /coach/p/Schotty (display-cased or an alias id) must find the same rows as /coach/p/schotty
        cur.execute("""SELECT canonical_id FROM players_canonical WHERE canonical_id=%s OR LOWER(canonical_id)=LOWER(%s)
                       ORDER BY (canonical_id=%s) DESC LIMIT 1""", (canonical_id, canonical_id, canonical_id))
        hit = cur.fetchone()
        if hit: canonical_id = hit["canonical_id"]
        canonical_id = _resolve_merged_canonical(cur, canonical_id)
        cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id=%s", (canonical_id,))
        pr = cur.fetchone(); display = (pr and pr["display_name"]) or canonical_id
        rows = _fours_rows(cur, canonical_id)
        if not rows:
            return {"canonical_id": canonical_id, "display": display, "mode": "4on4", "games": 0,
                    "level": {"level": 0, "name": "Unplaced", "placed": False}, "narration": None}
        base = _fours_pool(cur)
        cur.execute("""SELECT levers, narration, narration_source, matches_analyzed, run_date FROM coaching_runs
                       WHERE canonical_id=%s AND mode='4on4' ORDER BY run_date DESC, id DESC LIMIT 1""", (canonical_id,))
        prev_run = cur.fetchone()
        prev_focus = ((prev_run or {}).get("levers") or {}).get("focus") if prev_run else None
        report = CF.build_report(rows, base, prev_focus, display)
        report["canonical_id"] = canonical_id; report["games_total"] = len(rows)
        # Narration is a model call (seconds, and it costs): reuse today's text when nothing it
        # was written about has changed (same day, same game count, same focus lever). A new
        # night of games or a new focus gets a fresh read.
        same_day = prev_run and str(prev_run.get("run_date")) == str(datetime.now(timezone.utc).date())
        same_focus = prev_run and (((prev_run.get("levers") or {}).get("focus") or {}).get("lever") == ((report.get("focus") or {}).get("lever")))
        reusable = (same_day and same_focus and prev_run.get("narration") and prev_run.get("narration_source") == "llm"
                    and prev_run.get("matches_analyzed") == report["level"]["games"])
        # renarrate=1 with the admin key forces a new read (to check a prompt change); players get
        # the new voice on their next day or next night of games without spending a call per view.
        _sec = os.environ.get("SYNC_SECRET")
        if renarrate and _sec and authorization == f"Bearer {_sec}":
            reusable = False
        if not narrate:
            report["narration"] = None
        elif reusable:
            report["narration"] = {"text": prev_run["narration"], "source": "llm", "reason": None, "cached": True}
        else:
            report["narration"] = coaching_narrate.narrate_fours(report)
        try:
            cur.execute("""INSERT INTO coaching_runs (canonical_id, mode, run_date, matches_analyzed, wins, losses, metrics, levers, narration, narration_source)
                           VALUES (%s,'4on4',CURRENT_DATE,%s,%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (canonical_id, mode, run_date) DO UPDATE SET matches_analyzed=EXCLUDED.matches_analyzed,
                             wins=EXCLUDED.wins, losses=EXCLUDED.losses, metrics=EXCLUDED.metrics, levers=EXCLUDED.levers,
                             narration=EXCLUDED.narration, narration_source=EXCLUDED.narration_source""",
                        (canonical_id, report["level"]["games"], report["record"]["wins"], report["record"]["losses"],
                         json.dumps(report["metrics"], default=str),
                         json.dumps({"focus": report["focus"], "previous": report["previous"], "ranked": report["levers"], "level": report["level"]}, default=str),
                         (report["narration"] or {}).get("text"), (report["narration"] or {}).get("source")))
            conn.commit()
        except Exception:
            conn.rollback()
    return report


def _enh_ensure(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS ladder_enh_stats (
        hub_game_id BIGINT NOT NULL, canonical_id TEXT NOT NULL,
        given INT DEFAULT 0, taken INT DEFAULT 0, ewep INT DEFAULT 0,
        rl_dmg INT DEFAULT 0, lg_dmg INT DEFAULT 0,
        rockets_dmg INT DEFAULT 0, rockets_direct INT DEFAULT 0, rockets_splash INT DEFAULT 0,
        rocket_dmg_sum INT DEFAULT 0, insight_ms BIGINT DEFAULT 0,
        react_sum_ms BIGINT DEFAULT 0, react_n INT DEFAULT 0,
        frags INT DEFAULT 0, deaths INT DEFAULT 0,
        PRIMARY KEY (hub_game_id, canonical_id))""")
    # one row per parsed game: which parser schema version produced its enhanced
    # data, so we parse each demo exactly once per parser version (never twice).
    cur.execute("""CREATE TABLE IF NOT EXISTS enh_game_meta (
        hub_game_id BIGINT PRIMARY KEY, schema_version INT NOT NULL,
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now())""")


def _mvd_get(path):
    """Return (json, schema_version) — the X-Schema-Version header records exactly
    which parser version produced this response."""
    import urllib.request
    with urllib.request.urlopen(_MVD_API + path, timeout=110) as r:
        ver = r.headers.get("X-Schema-Version")
        return json.loads(r.read()), (int(ver) if ver and str(ver).isdigit() else None)


def _enh_norm(s):
    """Collapse a QW name to a match key. Uses name_canon.normalize() (un-escapes
    \\5/\\x9c color/byte codes + strips color + regional prefix) THEN removes every
    non-alphanumeric — so the players-table raw form ('\\5w\\5d\\x9c\\5cha\\5r') and
    the mvd-api rendered form ('wd.char') both collapse to 'wdchar'."""
    import re
    try:
        from name_canon import normalize
        s = normalize(str(s))
    except Exception:
        s = str(s).lower()
    return re.sub(r"[^a-z0-9]", "", s)


def _ingest_enh_game(cur, hid):
    """Pull mvd-api enhanced stats for ONE hub game and upsert per-player rows,
    keyed by canonical_id (mapped via the already-ingested players rows for this
    game — reuses the existing canonicalization, no name re-resolution)."""
    cur.execute("""SELECT p.player_name, p.canonical_id FROM players p
                   JOIN matches m ON m.match_id=p.match_id
                   WHERE m.hub_game_id=%s AND p.canonical_id IS NOT NULL""", (hid,))
    name2cid = {}
    for r in cur.fetchall():
        name2cid[r["player_name"]] = r["canonical_id"]
        name2cid.setdefault(_enh_norm(r["player_name"]), r["canonical_id"])   # robust fallback key
    dmg, ver = _mvd_get(f"/v1/demos/gameId:{hid}/damage")
    los, _ = _mvd_get(f"/v1/demos/gameId:{hid}/los")
    frags, _ = _mvd_get(f"/v1/demos/gameId:{hid}/frags")
    P = {}
    def g(n): return P.setdefault(n, {"given":0,"taken":0,"ewep":0,"rl":0,"lg":0,"rd":0,
        "rdir":0,"rspl":0,"rsum":0,"ins":0,"rsum_ms":0,"rn":0,"f":0,"d":0})
    for n, b in (dmg.get("byPlayer") or {}).items():
        p=g(n); p["given"]+=b.get("given",0); p["taken"]+=b.get("taken",0); p["ewep"]+=b.get("ewep",0)
        bw=b.get("byWeapon",{}); p["rl"]+=bw.get("rl",0); p["lg"]+=bw.get("lg",0)
    for e in dmg.get("events",[]):
        if e.get("weapon")=="rl" and not e.get("isSelf") and e.get("damage",0)>0:
            p=g(e["attacker"]); p["rd"]+=1; p["rsum"]+=e["damage"]
            p["rspl" if e.get("isSplash") else "rdir"]+=1
    names=[pl["name"] for pl in los.get("players",[])]
    ev=[e for e in dmg.get("events",[]) if not e.get("isSelf") and e.get("damage",0)>0]
    for pl in los.get("players",[]):
        looker=pl["name"]; p=g(looker)
        for tr in pl.get("los",[]):
            seen=names[tr["o"]] if tr["o"]<len(names) else None
            for iv in tr.get("iv",[]):
                p["ins"]+=max(0, iv["e"]-iv["s"])
                hits=[e["time"] for e in ev if e["attacker"]==looker and e["victim"]==seen and iv["s"]<=e["time"]<=iv["e"]+250]
                if hits:
                    r=min(hits)-iv["s"]
                    if 0<=r<=2000: p["rsum_ms"]+=r; p["rn"]+=1
    for f in ((frags.get("frags") if isinstance(frags,dict) else frags) or []):
        if f.get("killer"): g(f["killer"])["f"]+=1
        if f.get("victim"): g(f["victim"])["d"]+=1
    n_written=0
    for name, p in P.items():
        cid = name2cid.get(name) or name2cid.get(_enh_norm(name))
        if not cid:
            continue   # not a canonicalised ladder player in this game
        cur.execute("""INSERT INTO ladder_enh_stats (hub_game_id,canonical_id,given,taken,ewep,rl_dmg,lg_dmg,
            rockets_dmg,rockets_direct,rockets_splash,rocket_dmg_sum,insight_ms,react_sum_ms,react_n,frags,deaths)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (hub_game_id,canonical_id) DO UPDATE SET
              given=EXCLUDED.given,taken=EXCLUDED.taken,ewep=EXCLUDED.ewep,rl_dmg=EXCLUDED.rl_dmg,lg_dmg=EXCLUDED.lg_dmg,
              rockets_dmg=EXCLUDED.rockets_dmg,rockets_direct=EXCLUDED.rockets_direct,rockets_splash=EXCLUDED.rockets_splash,
              rocket_dmg_sum=EXCLUDED.rocket_dmg_sum,insight_ms=EXCLUDED.insight_ms,react_sum_ms=EXCLUDED.react_sum_ms,
              react_n=EXCLUDED.react_n,frags=EXCLUDED.frags,deaths=EXCLUDED.deaths""",
            (hid, cid, p["given"],p["taken"],p["ewep"],p["rl"],p["lg"],p["rd"],p["rdir"],p["rspl"],
             p["rsum"],p["ins"],p["rsum_ms"],p["rn"],p["f"],p["d"]))
        n_written+=1
    # record the parser version this game was parsed at (parse-once-per-version)
    cur.execute("""INSERT INTO enh_game_meta (hub_game_id, schema_version, ingested_at)
                   VALUES (%s,%s,now()) ON CONFLICT (hub_game_id) DO UPDATE SET
                     schema_version=EXCLUDED.schema_version, ingested_at=now()""",
                (hid, ver or ENH_PARSER_VERSION))
    return n_written


def _enh_aggregate(cur, hub_ids):
    """Aggregate enh_stats across a set of hub games → per-player derived metrics."""
    if not hub_ids:
        return []
    cur.execute("""SELECT e.canonical_id AS cid, COALESCE(pc.display_name, e.canonical_id) AS name,
                          COUNT(*) AS maps, SUM(given) given, SUM(taken) taken, SUM(ewep) ewep,
                          SUM(rl_dmg) rl, SUM(lg_dmg) lg, SUM(rockets_dmg) rd, SUM(rockets_direct) rdir,
                          SUM(rockets_splash) rspl, SUM(rocket_dmg_sum) rsum, SUM(insight_ms) ins,
                          SUM(react_sum_ms) rsum_ms, SUM(react_n) rn, SUM(frags) f, SUM(deaths) d
                   FROM ladder_enh_stats e
                   LEFT JOIN players_canonical pc ON pc.canonical_id=e.canonical_id
                   WHERE e.hub_game_id = ANY(%s) GROUP BY e.canonical_id, pc.display_name""", (list(hub_ids),))
    out=[]
    for r in cur.fetchall():
        rl_lg=(r["rl"] or 0)+(r["lg"] or 0)
        m=max(1, r["maps"] or 1)   # PER-MAP averages so players with different game
        def pm(v, d=1): return round((v or 0)/m, d)   # counts are comparable
        out.append({"canonical_id":r["cid"],"name":r["name"],"maps":r["maps"],
            "damage":pm(r["given"],0),"taken":pm(r["taken"],0),
            "ewep_pct":round(100*(r["ewep"] or 0)/r["given"]) if r["given"] else 0,
            "rl_pref":round(100*(r["rl"] or 0)/rl_lg) if rl_lg else 0,
            "rockets_dmg":pm(r["rd"]),"rockets_direct":pm(r["rdir"]),"rockets_splash":pm(r["rspl"]),
            "avg_rocket":round((r["rsum"] or 0)/r["rd"]) if r["rd"] else 0,
            "react_ms":round((r["rsum_ms"] or 0)/r["rn"]) if r["rn"] else None,
            "frags":pm(r["f"]),"deaths":pm(r["d"]),"frag_diff":pm((r["f"] or 0)-(r["d"] or 0))})
    out.sort(key=lambda x:-x["damage"])
    return out


@app.post("/api/admin/ladder/ingest-enhanced")
def admin_ingest_enhanced(authorization: str | None = Header(default=None), limit: int = Query(8, le=40),
                          force: bool = Query(False)):
    """Admin: pull mvd-api enhanced stats for ladder games not yet ingested (batched
    — call repeatedly until remaining=0). Resumable; each game upserts on success.
    force=true re-ingests ALL games (ignores the version-skip) — use after a
    parser-mapping fix."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur); _enh_ensure(cur)
        cur.execute("SELECT maps, hub_game_ids FROM ladder_matches")
        all_ids = set()
        for r in cur.fetchall():
            for mp in (r["maps"] or []):
                if mp.get("hub_game_id"): all_ids.add(int(mp["hub_game_id"]))
            for g in (r["hub_game_ids"] or []):
                if g is not None: all_ids.add(int(g))
        # already parsed at the CURRENT parser version → skip (never re-parse);
        # games parsed at an older version fall back into todo so they refresh.
        done = set()
        if not force:
            cur.execute("SELECT hub_game_id FROM enh_game_meta WHERE schema_version >= %s",
                        (ENH_PARSER_VERSION,))
            done = {r["hub_game_id"] for r in cur.fetchall()}
        todo = sorted(all_ids - done)
        conn.commit()
    ingested, errors = [], []
    for hid in todo[:limit]:
        try:
            with pg() as conn:
                cur = conn.cursor(); n = _ingest_enh_game(cur, hid); conn.commit()
            ingested.append({"game": hid, "players": n})
        except Exception as e:
            errors.append({"game": hid, "error": str(e)[:120]})
    return {"ingested": ingested, "errors": errors,
            "remaining": max(0, len(todo) - limit), "total_games": len(all_ids)}


@app.get("/api/admin/ladder/enh-debug/{hid}")
def admin_enh_debug(hid: int, authorization: str | None = Header(default=None)):
    """Diagnostic: players-table names/canon for a game vs mvd-api byPlayer names +
    how each mvd name resolves. Find why a player isn't mapping."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT p.player_name, p.canonical_id, p.player_frags
                       FROM players p JOIN matches m ON m.match_id=p.match_id
                       WHERE m.hub_game_id=%s""", (hid,))
        ptbl = [{"player_name": r["player_name"], "canonical_id": r["canonical_id"], "frags": r["player_frags"]} for r in cur.fetchall()]
    dmg, _ = _mvd_get(f"/v1/demos/gameId:{hid}/damage")
    mvd_names = sorted((dmg.get("byPlayer") or {}).keys())
    name2cid = {}
    for r in ptbl:
        if r["canonical_id"]:
            name2cid[r["player_name"]] = r["canonical_id"]
            name2cid.setdefault(_enh_norm(r["player_name"]), r["canonical_id"])
    known = set(name2cid.values())
    resolved = {n: {"cid": name2cid.get(n) or name2cid.get(_enh_norm(n)), "key": _enh_norm(n)} for n in mvd_names}
    return {"players_table": ptbl, "mvd_names": mvd_names, "resolved": resolved}


@app.get("/api/ladder/{ladder_id}/enhanced-stats")
def ladder_enhanced_stats(ladder_id: int, response: Response):
    """Enhanced-stats leaderboard for a ladder: per-player aggregate across all
    ingested ladder games (damage, EWep, rockets, spot-to-fire reaction, frags)."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=120"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur); _enh_ensure(cur)
        cur.execute("SELECT maps, hub_game_ids FROM ladder_matches WHERE ladder_id=%s", (ladder_id,))
        hub_ids=set()
        for r in cur.fetchall():
            for mp in (r["maps"] or []):
                if mp.get("hub_game_id"): hub_ids.add(int(mp["hub_game_id"]))
            for g in (r["hub_game_ids"] or []):
                if g is not None: hub_ids.add(int(g))
        players = _enh_aggregate(cur, hub_ids)
        # tag team tag from active rosters
        cur.execute("SELECT tag, members FROM ladder_teams WHERE ladder_id=%s AND status='active'", (ladder_id,))
        cid_tag={}
        for t in cur.fetchall():
            for m in (t["members"] or []): cid_tag[m]=t["tag"]
        for p in players: p["team"]=cid_tag.get(p["canonical_id"])
    return {"players": players}


@app.get("/api/ladder/match/{match_id}/enhanced")
def ladder_match_enhanced(match_id: int, response: Response):
    """Enhanced (mvd-api) per-player stats for ONE reported match — aggregated over
    that match's maps. Powers the enhanced block on the match-detail modal + the
    preview page's prior-meeting section. Empty until that match's demos are ingested."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=120"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur); _enh_ensure(cur)
        cur.execute("SELECT team_a_id, team_b_id, maps, hub_game_ids FROM ladder_matches WHERE id=%s", (match_id,))
        m = cur.fetchone()
        if not m:
            raise HTTPException(404, "match not found")
        hub_ids = set()
        for mp in (m["maps"] or []):
            if mp.get("hub_game_id"): hub_ids.add(int(mp["hub_game_id"]))
        for g in (m["hub_game_ids"] or []):
            if g is not None: hub_ids.add(int(g))
        players = _enh_aggregate(cur, hub_ids)
        cur.execute("SELECT id, tag, members FROM ladder_teams WHERE id = ANY(%s)",
                    ([m["team_a_id"], m["team_b_id"]],))
        cid_tag = {}
        for t in cur.fetchall():
            for mem in (t["members"] or []): cid_tag[mem] = t["tag"]
        for p in players: p["team"] = cid_tag.get(p["canonical_id"])
    return {"players": players}


# ── KOTH 1v1 Stats tab: demo-derived duel numbers per ladder player ─────────
# Two lenses over duel_advanced_stats + movement_games for the ladder's active players:
# "ladder" = the maps played in ladder matches (shown first), "recent" = every duel they
# played in the last DUEL_LENS_DAYS, any opponent. Each lens is also cut by how the opponent
# was rated going into the game (even / higher / lower), because a player who mostly plays
# up has every overall number dragged down by it. No +/-: in a duel that is the score.
DUEL_LENS_DAYS = 90
ITEM_ON_TIME_MS = 3000             # RA / mega "timing" = taken within 3 s of coming back
# Rating gap (global 1on1 mu before the game) that splits "evenly matched" from playing up or
# down. Measured on 22,446 duels between settled ratings: inside 200 the higher-rated player
# wins 60%; at 200-250 he wins 74%, 300-400 82%, 500+ 95%.
DUEL_OPP_GAP = 200
_DUEL_LADDER_CACHE: dict = {}      # ladder_id -> (expires_at, payload)

# One row per player per game for both lenses, with the rating gap (mine minus the opponent's)
# and KTX's own end-of-match average speed attached.
_DUEL_GAME_SQL = """
    SELECT d.hub_game_id, d.canonical_id, d.win, d.minutes, d.dmg, d.stacked_given, d.stacked_taken,
           d.even_w, d.even_n, d.started, d.started_behind, d.ra, d.ra_all, d.mh, d.mh_all,
           d.mh_kept, d.mh_lost, d.mh_waits, d.ra_waits,
           (d.played_at >= now() - make_interval(days => %(days)s)) AS recent,
           (SELECT MAX(p.player_speed_avg) FROM players p
             WHERE p.match_id = m.match_id AND p.canonical_id = d.canonical_id) AS speed_avg,
           a.mu_before - b.mu_before AS gap
    FROM duel_advanced_stats d
    LEFT JOIN matches m ON m.hub_game_id = d.hub_game_id
    LEFT JOIN rating_history a ON a.match_id = m.match_id AND a.canonical_id = d.canonical_id
                              AND a.mode = '1on1' AND a.map = ''
    LEFT JOIN rating_history b ON b.match_id = m.match_id AND b.canonical_id = d.opponent_id
                              AND b.mode = '1on1' AND b.map = ''
    WHERE d.canonical_id = ANY(%(cids)s)
      AND (d.played_at >= now() - make_interval(days => %(days)s) OR d.hub_game_id = ANY(%(gids)s))"""
_DUEL_MOVE_GAME_SQL = """
    SELECT hub_game_id, canonical_id, clean_hops, minutes, (metrics->>'speed_p90')::float AS p90
    FROM movement_games
    WHERE mode = '1on1' AND clean_hops >= 8 AND canonical_id = ANY(%(cids)s)
      AND (played_at >= now() - make_interval(days => %(days)s) OR hub_game_id = ANY(%(gids)s))"""


def _duel_rows(games, moves, entrants):
    """Aggregate per-game rows into one row per ladder player. A number is None until it has
    enough behind it to mean something (5 decided even fights, 5 megas, 30 hops, ...)."""
    from collections import defaultdict
    T = defaultdict(lambda: defaultdict(float))

    def pct(n, d, floor):
        return round(100.0 * n / d, 1) if d >= floor else None

    for g in games:
        t = T[g["canonical_id"]]
        t["games"] += 1
        for k in ("win", "minutes", "dmg", "stacked_given", "stacked_taken", "even_w", "even_n",
                  "started", "started_behind", "mh_kept", "mh_lost"):
            t[k] += g[k] or 0
        for item in ("ra", "mh"):
            if g[item + "_all"] is not None:            # version-2 rows only: both players' totals known
                t[item] += g[item] or 0
                t[item + "_all"] += g[item + "_all"]
            waits = g[item + "_waits"] or []
            t[item + "_timed"] += len(waits)
            t[item + "_on_time"] += sum(1 for w in waits if w <= ITEM_ON_TIME_MS)
        if g["speed_avg"]:
            t["speed_sum"] += g["speed_avg"]
            t["speed_n"] += 1
        m = moves.get((g["hub_game_id"], g["canonical_id"]))
        if m:
            t["hops"] += m["clean_hops"] or 0
            if m["p90"] is not None and m["minutes"]:
                t["p90_w"] += m["p90"] * m["minutes"]
                t["p90_min"] += m["minutes"]
    out = []
    for cid, t in T.items():
        e, games_n, wins = entrants[cid], int(t["games"]), int(t["win"])
        out.append({
            "canonical_id": cid, "name": e["name"], "team_id": e["team_id"], "rung": e["rung"],
            "games": games_n, "wins": wins, "losses": games_n - wins,
            "even_win_pct": pct(t["even_w"], t["even_n"], 5), "even_n": int(t["even_n"]),
            "stacked_ratio": round(t["stacked_given"] / t["stacked_taken"], 2) if t["stacked_taken"] >= 200 else None,
            "dmg_pm": round(t["dmg"] / t["minutes"]) if t["minutes"] else None,
            "behind_pct": pct(t["started_behind"], t["started"], 10),
            "ra_share": pct(t["ra"], t["ra_all"], 5),
            "ra_on_time_pct": pct(t["ra_on_time"], t["ra_timed"], 5), "ra_timed": int(t["ra_timed"]),
            "mh_on_time_pct": pct(t["mh_on_time"], t["mh_timed"], 5), "mh_timed": int(t["mh_timed"]),
            "mh_held_pct": pct(t["mh_kept"], t["mh_kept"] + t["mh_lost"], 5),
            "mh_share": pct(t["mh"], t["mh_all"], 5),
            # movement: the speed held for the fastest tenth of the game (from the demo track), and
            # the plain average the end-of-match stats report
            "top_speed": round(t["p90_w"] / t["p90_min"]) if t["hops"] >= 30 and t["p90_min"] else None,
            "avg_speed": round(t["speed_sum"] / t["speed_n"]) if t["speed_n"] else None,
        })
    out.sort(key=lambda p: (p["rung"] is None, p["rung"] or 0, p["name"].lower()))
    return out


@app.get("/api/ladder/{ladder_id}/duel-stats")
def ladder_duel_stats(ladder_id: int, response: Response):
    """Advanced (demo-derived) numbers for a duel ladder's players. Two lenses: `ladder`
    (maps played in ladder matches) and `recent` (all their duels, last DUEL_LENS_DAYS).
    Each has `players` (every opponent) and `opp` = the same rows for games where the
    opponent was rated within DUEL_OPP_GAP (`even`), that much `higher`, or that much `lower`."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=120"
    hit = _DUEL_LADDER_CACHE.get(ladder_id)
    if hit and hit[0] > time.time():
        return hit[1]
    with pg() as conn:
        cur = conn.cursor()
        _duel_adv_ensure(cur)
        _ladder.ensure_schema(cur)
        _movement_ensure(cur)
        conn.commit()
        cur.execute("SELECT id, name, members, rung FROM ladder_teams WHERE ladder_id=%s AND status='active'", (ladder_id,))
        entrants = {}
        for t in cur.fetchall():
            for cid in (t["members"] or []):
                entrants[cid] = {"name": t["name"], "team_id": t["id"], "rung": t["rung"]}
        cur.execute("SELECT maps, hub_game_ids FROM ladder_matches WHERE ladder_id=%s", (ladder_id,))
        gids = set()
        for r in cur.fetchall():
            for mp in (r["maps"] or []):
                if mp.get("hub_game_id"):
                    gids.add(int(mp["hub_game_id"]))
            for g in (r["hub_game_ids"] or []):
                if g is not None:
                    gids.add(int(g))
        games, moves = [], {}
        if entrants:
            q = {"cids": list(entrants), "gids": list(gids), "days": DUEL_LENS_DAYS}
            cur.execute(_DUEL_GAME_SQL, q)
            games = list({(r["hub_game_id"], r["canonical_id"]): r for r in cur.fetchall()}.values())
            cur.execute(_DUEL_MOVE_GAME_SQL, q)
            moves = {(r["hub_game_id"], r["canonical_id"]): r for r in cur.fetchall()}

    def lens(pick):
        mine = [g for g in games if pick(g)]
        rated = [g for g in mine if g["gap"] is not None]
        return {"players": _duel_rows(mine, moves, entrants),
                "opp": {"even": _duel_rows([g for g in rated if abs(g["gap"]) < DUEL_OPP_GAP], moves, entrants),
                        "higher": _duel_rows([g for g in rated if g["gap"] <= -DUEL_OPP_GAP], moves, entrants),
                        "lower": _duel_rows([g for g in rated if g["gap"] >= DUEL_OPP_GAP], moves, entrants)}}

    ladder_lens = lens(lambda g: g["hub_game_id"] in gids)
    payload = {"ladder_id": ladder_id, "days": DUEL_LENS_DAYS, "on_time_ms": ITEM_ON_TIME_MS,
               "opp_gap": DUEL_OPP_GAP,
               "default": "ladder" if ladder_lens["players"] else "recent",   # ladder matches first; overall until there are any
               "entrants": len(entrants),
               "lenses": {"ladder": {"maps": len(gids), **ladder_lens},
                          "recent": lens(lambda g: g["recent"])}}
    _DUEL_LADDER_CACHE[ladder_id] = (time.time() + 120, payload)
    return payload


# ── Head-to-head duel report (the /non-entity page): record by map, standard numbers, advanced numbers ──
_VS_STANDARD_SQL = """
    SELECT p.canonical_id, COUNT(*) AS games,
           AVG(p.player_frags) AS frags, AVG(p.player_deaths) AS deaths,
           AVG(p.player_damage_given) AS dmg_given, AVG(p.player_damage_taken) AS dmg_taken,
           AVG(p.player_ra_taken) AS ra, AVG(p.player_ya_taken) AS ya, AVG(p.player_health100_taken) AS mh,
           100.0 * SUM(p.player_sg_hits) / NULLIF(SUM(p.player_sg_attacks), 0) AS sg,
           100.0 * SUM(p.player_lg_hits) / NULLIF(SUM(p.player_lg_attacks), 0) AS lg,
           100.0 * SUM(p.player_rl_directs) / NULLIF(SUM(p.player_rl_attacks), 0) AS rl,
           AVG(NULLIF(p.player_speed_avg, 0)) AS speed
    FROM players p JOIN matches m ON m.match_id = p.match_id
    WHERE m.hub_game_id = ANY(%(gids)s) AND p.canonical_id = ANY(%(cids)s) GROUP BY p.canonical_id"""
_VS_GAME_SQL = """
    SELECT d.hub_game_id, d.canonical_id, d.win, d.minutes, d.dmg, d.stacked_given, d.stacked_taken,
           d.even_w, d.even_n, d.started, d.started_behind, d.ra, d.ra_all, d.mh, d.mh_all,
           d.mh_kept, d.mh_lost, d.mh_waits, d.ra_waits, TRUE AS recent,
           (SELECT MAX(p.player_speed_avg) FROM players p
             WHERE p.match_id = m.match_id AND p.canonical_id = d.canonical_id) AS speed_avg, NULL::float AS gap
    FROM duel_advanced_stats d LEFT JOIN matches m ON m.hub_game_id = d.hub_game_id
    WHERE d.canonical_id = ANY(%(cids)s) AND d.opponent_id = ANY(%(cids)s)
      AND d.played_at >= now() - make_interval(days => %(days)s)"""


@app.get("/api/duel/vs")
def duel_vs(response: Response, a: str = Query(..., min_length=1), b: str = Query(..., min_length=1),
            days: int = Query(90, ge=1, le=3650)):
    """Everything about the duels between two players in the last `days`: record by map, the
    end-of-match numbers for both, and the demo-derived advanced numbers for both (same
    definitions as the ladder's Advanced Metrics tab). Public."""
    if a == b:
        raise HTTPException(400, "two different players, please")
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
    cids = [a, b]
    with pg() as conn:
        cur = conn.cursor()
        _duel_adv_ensure(cur)
        _movement_ensure(cur)
        conn.commit()
        cur.execute("SELECT canonical_id, display_name FROM players_canonical WHERE canonical_id = ANY(%s)", (cids,))
        names = {r["canonical_id"]: r["display_name"] or r["canonical_id"] for r in cur.fetchall()}
        if len(names) < 2:
            raise HTTPException(404, "player not found")
        cur.execute("""SELECT m.hub_game_id, m.match_date, m.match_map, pa.player_frags AS fa, pb.player_frags AS fb
                       FROM matches m
                       JOIN players pa ON pa.match_id = m.match_id AND pa.canonical_id = %s
                       JOIN players pb ON pb.match_id = m.match_id AND pb.canonical_id = %s
                       WHERE m.match_mode = '1on1' AND m.hub_game_id > 0 AND COALESCE(m.has_bots, 0) = 0
                         AND m.match_date::timestamptz >= now() - make_interval(days => %s)
                       ORDER BY m.match_date DESC""", (a, b, days))
        games = [dict(r) for r in cur.fetchall()]
        gids = [g["hub_game_id"] for g in games]
        standard, adv = {}, []
        if gids:
            cur.execute(_VS_STANDARD_SQL, {"gids": gids, "cids": cids})
            standard = {r["canonical_id"]: {k: (round(float(v), 1) if v is not None else None) for k, v in dict(r).items() if k not in ("canonical_id", "games")}
                        for r in cur.fetchall()}
            cur.execute(_VS_GAME_SQL, {"cids": cids, "days": days})
            rows = list({(r["hub_game_id"], r["canonical_id"]): r for r in cur.fetchall()}.values())
            cur.execute(_DUEL_MOVE_GAME_SQL, {"cids": cids, "days": days, "gids": gids})
            moves = {(r["hub_game_id"], r["canonical_id"]): r for r in cur.fetchall()}
            entrants = {c: {"name": names[c], "team_id": None, "rung": None} for c in cids}
            adv = _duel_rows(rows, moves, entrants)
    by_map = {}
    for g in games:
        mp = by_map.setdefault(g["match_map"], {"map": g["match_map"], "games": 0, "wins_a": 0, "wins_b": 0, "frags_a": 0, "frags_b": 0})
        mp["games"] += 1
        mp["frags_a"] += g["fa"] or 0
        mp["frags_b"] += g["fb"] or 0
        if (g["fa"] or 0) > (g["fb"] or 0):
            mp["wins_a"] += 1
        elif (g["fb"] or 0) > (g["fa"] or 0):
            mp["wins_b"] += 1
    for mp in by_map.values():
        mp["avg_a"] = round(mp["frags_a"] / mp["games"], 1)
        mp["avg_b"] = round(mp["frags_b"] / mp["games"], 1)
    wins_a = sum(1 for g in games if (g["fa"] or 0) > (g["fb"] or 0))
    wins_b = sum(1 for g in games if (g["fb"] or 0) > (g["fa"] or 0))
    return {"a": {"canonical_id": a, "name": names[a]}, "b": {"canonical_id": b, "name": names[b]}, "days": days,
            "games": len(games), "wins_a": wins_a, "wins_b": wins_b,
            "first": games[-1]["match_date"] if games else None, "last": games[0]["match_date"] if games else None,
            "maps": sorted(by_map.values(), key=lambda m: -m["games"]),
            "standard": standard,
            "advanced": {r["canonical_id"]: r for r in adv},
            "recent": [{"game_id": g["hub_game_id"], "date": g["match_date"], "map": g["match_map"], "fa": g["fa"], "fb": g["fb"]} for g in games[:12]]}


def _team_summary(team_id):
    """Assemble a team's home-page summary (header + record + team-scoped match
    history + per-map record + aggregate team stats + per-player stats). Shared by
    the team page AND the match-preview endpoint. Returns None if no such team."""
    import ladder as _ladder
    from collections import defaultdict
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT id, ladder_id, name, tag, members, rung, status,
                              (logo IS NOT NULL) AS has_logo
                       FROM ladder_teams WHERE id=%s""", (team_id,))
        t = cur.fetchone()
        if not t:
            return None
        team = _enrich_members(cur, [dict(t)])[0]
        ladder_id = t["ladder_id"]
        roster = list(t["members"] or [])

        # ── match history (this team only), normalised to us/them ──
        cur.execute("""SELECT m.id, m.team_a_id, m.team_b_id, m.score_a, m.score_b, m.winner_id, m.walkover,
                              m.maps, m.played_at, ta.name AS a_name, tb.name AS b_name,
                              (ta.logo IS NOT NULL) AS a_logo, (tb.logo IS NOT NULL) AS b_logo
                       FROM ladder_matches m
                       JOIN ladder_teams ta ON ta.id=m.team_a_id
                       JOIN ladder_teams tb ON tb.id=m.team_b_id
                       WHERE m.ladder_id=%s AND (m.team_a_id=%s OR m.team_b_id=%s)
                       ORDER BY m.played_at DESC NULLS LAST, m.id DESC""",
                    (ladder_id, team_id, team_id))
        matches = []
        mw = ml = gw = gl = wow = wol = 0
        map_rec = defaultdict(lambda: {"w": 0, "l": 0, "big_w": None, "big_l": None})
        for r in cur.fetchall():
            us_a = (r["team_a_id"] == team_id)
            opp_name = r["b_name"] if us_a else r["a_name"]
            opp_id = r["team_b_id"] if us_a else r["team_a_id"]
            opp_logo = r["b_logo"] if us_a else r["a_logo"]
            our_score = (r["score_a"] if us_a else r["score_b"]) or 0
            their_score = (r["score_b"] if us_a else r["score_a"]) or 0
            won = (r["winner_id"] == team_id)
            if r["winner_id"] and r.get("walkover"):
                wow, wol = (wow + 1, wol) if won else (wow, wol + 1)   # walkovers sit outside the W-L record
            elif r["winner_id"]:
                mw, ml = (mw + 1, ml) if won else (mw, ml + 1)
            out_maps = []
            for mp in (r["maps"] or []):
                af, bf = mp.get("a_frags"), mp.get("b_frags")
                ours = af if us_a else bf
                theirs = bf if us_a else af
                out_maps.append({"map": mp.get("map"), "our_frags": ours, "their_frags": theirs})
                if ours is not None and theirs is not None:
                    nm = mp.get("map") or "?"
                    if ours > theirs:
                        gw += 1; map_rec[nm]["w"] += 1; margin = ours - theirs
                        if not map_rec[nm]["big_w"] or margin > map_rec[nm]["big_w"]["margin"]:
                            map_rec[nm]["big_w"] = {"score": f"{ours}–{theirs}", "opp": opp_name, "margin": margin}
                    elif theirs > ours:
                        gl += 1; map_rec[nm]["l"] += 1; margin = theirs - ours
                        if not map_rec[nm]["big_l"] or margin > map_rec[nm]["big_l"]["margin"]:
                            map_rec[nm]["big_l"] = {"score": f"{ours}–{theirs}", "opp": opp_name, "margin": margin}
            matches.append({
                "id": r["id"], "opponent": opp_name, "opponent_id": opp_id, "opponent_logo": opp_logo,
                "our_score": our_score, "their_score": their_score, "won": won, "maps": out_maps,
                "walkover": bool(r.get("walkover")),
                "played_at": r["played_at"].isoformat() if r.get("played_at") else None,
            })
        team["match_w"], team["match_l"], team["game_w"], team["game_l"] = mw, ml, gw, gl
        team["wo_w"], team["wo_l"] = wow, wol

        map_stats = []
        for nm, rec in map_rec.items():
            tot = rec["w"] + rec["l"]
            map_stats.append({"map": nm, "w": rec["w"], "l": rec["l"], "win_rate": _pct(rec["w"], tot),
                              "biggest_w": rec["big_w"], "biggest_l": rec["big_l"]})
        map_stats.sort(key=lambda x: -(x["w"] + x["l"]))

        # ── hub_game_ids for this team's matches → KTX stat join ──
        cur.execute("""SELECT hub_game_ids FROM ladder_matches
                       WHERE ladder_id=%s AND (team_a_id=%s OR team_b_id=%s)""",
                    (ladder_id, team_id, team_id))
        hub_ids = set()
        for r in cur.fetchall():
            hub_ids.update(int(g) for g in (r["hub_game_ids"] or []) if g is not None)
        hub_ids = list(hub_ids)

        team_stats, players = {}, []
        if roster and hub_ids:
            cur.execute("""SELECT mt.hub_game_id AS g, SUM(p.player_frags) AS f, SUM(p.player_deaths) AS d,
                                  SUM(p.player_suicides) AS sui, SUM(p.player_teamkills) AS tk,
                                  SUM(p.player_damage_given) AS gvn, SUM(p.player_damage_taken) AS tkn,
                                  SUM(p.player_ya_taken) AS ya, SUM(p.player_ra_taken) AS ra,
                                  SUM(p.player_health100_taken) AS mh,
                                  SUM(p.player_sg_hits) AS sgh, SUM(p.player_sg_attacks) AS sga,
                                  SUM(p.player_lg_hits) AS lgh, SUM(p.player_lg_attacks) AS lga,
                                  SUM(p.player_rl_directs) AS rlh, SUM(p.player_rl_attacks) AS rla,
                                  SUM(p.player_quad_taken) AS q
                           FROM players p JOIN matches mt ON mt.match_id=p.match_id
                           WHERE mt.hub_game_id = ANY(%s) AND p.canonical_id = ANY(%s)
                           GROUP BY mt.hub_game_id""", (hub_ids, roster))
            g = cur.fetchall(); n = len(g)
            if n:
                def avg(k): return round(sum((x[k] or 0) for x in g) / n, 1)
                sf = sum(x["f"] or 0 for x in g); sd = sum(x["d"] or 0 for x in g)
                team_stats = {"maps": n, "eff": _pct(sf, sf + sd), "frags": avg("f"), "deaths": avg("d"),
                              "suicides": avg("sui"), "tk": avg("tk"), "dmg_given": avg("gvn"), "dmg_taken": avg("tkn"),
                              "ya": avg("ya"), "ra": avg("ra"), "mh": avg("mh"),
                              "sg": _pct(sum(x["sgh"] or 0 for x in g), sum(x["sga"] or 0 for x in g)),
                              "lg": _pct(sum(x["lgh"] or 0 for x in g), sum(x["lga"] or 0 for x in g)),
                              # RL direct HITS / map (not accuracy %): in 2on2 weapon-stay is on,
                              # so RL ammo is never scarce and RL% barely matters — direct-hit
                              # volume is the meaningful signal. (RL% matters for 4on4 no-stay.)
                              "rl": avg("rlh"),
                              "quad": avg("q")}
            cur.execute("""SELECT p.canonical_id AS cid, COUNT(*) AS maps,
                                  SUM(p.player_frags) AS f, SUM(p.player_deaths) AS d,
                                  SUM(p.player_damage_given) AS gvn, SUM(p.player_damage_taken) AS tkn,
                                  SUM(p.player_ya_taken) AS ya, SUM(p.player_ra_taken) AS ra,
                                  SUM(p.player_health100_taken) AS mh,
                                  SUM(p.player_sg_hits) AS sgh, SUM(p.player_sg_attacks) AS sga,
                                  SUM(p.player_lg_hits) AS lgh, SUM(p.player_lg_attacks) AS lga,
                                  SUM(p.player_rl_directs) AS rlh, SUM(p.player_rl_attacks) AS rla,
                                  SUM(p.player_quad_taken) AS q,
                                  COALESCE(pc.display_name, p.player_name) AS display
                           FROM players p JOIN matches mt ON mt.match_id=p.match_id
                           LEFT JOIN players_canonical pc ON pc.canonical_id=p.canonical_id
                           WHERE mt.hub_game_id = ANY(%s) AND p.canonical_id = ANY(%s)
                           GROUP BY p.canonical_id, display""", (hub_ids, roster))
            for r in cur.fetchall():
                nm = r["maps"] or 0
                def pa(k): return round((r[k] or 0) / nm, 1) if nm else 0
                sf = r["f"] or 0; sd = r["d"] or 0
                players.append({"canonical_id": r["cid"], "name": r["display"], "maps": nm,
                                "eff": _pct(sf, sf + sd), "frags": pa("f"), "deaths": pa("d"),
                                "ya": pa("ya"), "ra": pa("ra"), "mh": pa("mh"),
                                "sg": _pct(r["sgh"] or 0, r["sga"] or 0), "lg": _pct(r["lgh"] or 0, r["lga"] or 0),
                                # RL DIRECT HITS / map (not accuracy %) — see team-stats note
                                "rl": pa("rlh"), "quad": pa("q"),
                                "dmg_given": pa("gvn"), "dmg_taken": pa("tkn")})
            players.sort(key=lambda x: -(x["eff"] or 0))
    return {"team": team, "matches": matches, "map_stats": map_stats,
            "team_stats": team_stats, "players": players}


@app.get("/api/ladder/team/{team_id}/summary")
def ladder_team_summary(team_id: int, response: Response):
    """Full team home page (mirrors thebig4 Team Details). See _team_summary."""
    response.headers["Cache-Control"] = "public, max-age=60"
    s = _team_summary(team_id)
    if not s:
        raise HTTPException(404, "team not found")
    return s


def _round5(x):
    return int(round(x / 5.0) * 5)


def _round_half(x):
    return round(x * 2) / 2.0


def _american_ml(w):
    """American moneyline from win prob `w`, with a light two-sided vig so the
    favourite/dog lines look like a real (for-fun) book."""
    w = min(0.85, max(0.15, w))
    if w >= 0.5:
        return -_round5((w / (1 - w)) * 100 * 1.07)
    return _round5(((1 - w) / w) * 100 * 0.90)


@app.get("/api/ladder/challenge/{challenge_id}/preview")
def ladder_challenge_preview(challenge_id: int, response: Response):
    """Match preview + prediction for a scheduled/open challenge, built from the two
    teams' ACTUAL 2v2 ladder results (head-to-head outcome, maps won, series frag
    share) — NOT 1on1 ratings. Deliberately humble while data is thin: the win prob
    is shrunk toward 50% for small samples and clamped to [15,85]%. Also returns
    moneyline (both sides), a total-frags O/U, and first-pick predictions, plus both
    full team summaries for the tale-of-the-tape + players tables."""
    import ladder as _ladder
    import math
    response.headers["Cache-Control"] = "public, max-age=60"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT id, ladder_id, challenger_id, challenged_id, status,
                              agreed_at, deadline, rungs_up, server
                       FROM ladder_challenges WHERE id=%s""", (challenge_id,))
        ch = cur.fetchone()
        if not ch:
            raise HTTPException(404, "challenge not found")
    # team summaries (each opens its own short-lived connection — sequential, safe)
    A = _team_summary(ch["challenger_id"])   # challenger
    B = _team_summary(ch["challenged_id"])   # defender
    if not A or not B:
        raise HTTPException(404, "team not found")

    # ── head-to-head between these two teams (from challenger's match list) ──
    h2h = [m for m in A["matches"] if m["opponent_id"] == ch["challenged_id"]]
    maps_a = maps_b = frags_a = frags_b = series_a = series_b = 0
    for m in h2h:
        if m["won"]:
            series_a += 1
        elif m["our_score"] != m["their_score"]:
            series_b += 1
        for mp in m["maps"]:
            of, tf = mp.get("our_frags"), mp.get("their_frags")
            if of is None or tf is None:
                continue
            frags_a += of; frags_b += tf
            if of > tf:
                maps_a += 1
            elif tf > of:
                maps_b += 1
    n_maps = maps_a + maps_b
    total_h2h = frags_a + frags_b

    # ── win probability for the challenger (A) ──
    if n_maps > 0:
        map_share = maps_a / n_maps
        frag_share = frags_a / total_h2h if total_h2h else 0.5
        raw = 0.5 * map_share + 0.5 * frag_share
        shrink = n_maps / (n_maps + 4.0)              # regress to 0.5 for small n
        prob_a = 0.5 + shrink * (raw - 0.5)
        conf = "low" if n_maps <= 3 else ("medium" if n_maps <= 8 else "high")
        basis = [f"head-to-head maps {maps_a}–{maps_b}",
                 f"series frags {frags_a}–{frags_b}"]
    else:
        ts_a, ts_b = (A["team_stats"] or {}), (B["team_stats"] or {})
        ea, eb = (ts_a.get("eff") or 50.0), (ts_b.get("eff") or 50.0)
        fa, fb = (ts_a.get("frags") or 0), (ts_b.get("frags") or 0)
        sig = (ea - eb) / 10.0 + (fa - fb) / 40.0
        prob_a = 0.5 + 0.5 * (1.0 / (1.0 + math.exp(-0.4 * sig)) - 0.5)   # heavy shrink
        conf = "low"
        basis = ["no prior meeting", f"team efficiency {ea}% vs {eb}%"]
    prob_a = min(0.85, max(0.15, prob_a))
    prob_b = 1 - prob_a

    # ── derived markets ──
    p = max(prob_a, prob_b)
    e_maps = 2 * (p * p + (1 - p) * (1 - p)) + 3 * (2 * p * (1 - p))   # Bo3 expected maps
    per_map = (total_h2h / n_maps) if n_maps else \
        (((A["team_stats"] or {}).get("frags") or 50) + ((B["team_stats"] or {}).get("frags") or 50))
    total_line = _round_half(per_map * e_maps)

    def first_pick(summary):
        best = None
        for ms in summary["map_stats"]:
            bw = ms.get("biggest_w")
            if bw and (best is None or bw["margin"] > best[1]):
                best = (ms["map"], bw["margin"])
        return best[0] if best else None

    pick_team = A["team"] if prob_a >= prob_b else B["team"]
    a_team, b_team = A["team"], B["team"]
    fp_a, fp_b = first_pick(A), first_pick(B)
    prediction = {
        "win_prob_challenger": round(prob_a, 3), "win_prob_defender": round(prob_b, 3),
        "pick": "challenger" if prob_a >= prob_b else "defender",
        "pick_name": pick_team["name"], "pick_tag": pick_team["tag"],
        "confidence": conf, "basis": basis,
        "moneyline_challenger": _american_ml(prob_a),
        "moneyline_defender": _american_ml(prob_b),
        "total_frags_line": total_line, "expected_maps": round(e_maps, 1),
        "first_pick_challenger": fp_a, "first_pick_defender": fp_b,
        "h2h": {"played": n_maps > 0, "series_a": series_a, "series_b": series_b,
                "maps_a": maps_a, "maps_b": maps_b, "frags_a": frags_a, "frags_b": frags_b},
    }

    # ── preview ARTICLE (LLM, grounded in the data; cached per challenge+inputs) ──
    # Never let the article break the prediction — it's a nice-to-have on top.
    try:
        article, art_source = _ladder_preview_article(ch, A, B, prediction, prob_a, prob_b)
    except Exception:
        article, art_source = None, None

    return {
        "challenge": {"id": ch["id"], "status": ch["status"], "rungs_up": ch["rungs_up"],
                      "server": ch["server"],
                      "agreed_at": ch["agreed_at"].isoformat() if ch.get("agreed_at") else None},
        "challenger": A, "defender": B, "prediction": prediction,
        "preview_article": article, "article_source": art_source,
    }


def _ladder_preview_article(ch, A, B, prediction, prob_a, prob_b):
    """Build the structured context, generate the preview article (LLM w/ template
    fallback), and cache it per (challenge, inputs-hash) so we only call the LLM when
    the underlying data changes. Returns (text, source)."""
    import ladder_preview_narrate as _narr
    import hashlib
    a_team, b_team = A["team"], B["team"]
    a_ids = [m["id"] for m in (a_team.get("members") or [])]
    b_ids = [m["id"] for m in (b_team.get("members") or [])]

    # member 1on1 ratings + division (for storylines) + cache lookup
    member_meta, cached = {}, None
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS ladder_match_previews (
                         challenge_id BIGINT PRIMARY KEY, inputs_hash TEXT,
                         article TEXT, source TEXT, created_at TIMESTAMPTZ DEFAULT now())""")
        conn.commit()
        try:
            from tiers import tier_for
            cutoffs = _get_tier_cutoffs(cur, "1on1")
            if a_ids + b_ids:
                cur.execute("""SELECT canonical_id, mu, conservative, wins, losses, avg_frag_diff,
                                      matches_rated, unique_opponents
                               FROM ratings WHERE mode='1on1' AND map='' AND canonical_id = ANY(%s)""",
                            (a_ids + b_ids,))
                for r in cur.fetchall():
                    # Don't hand the writer a division for players the engine can't
                    # grade — too few/narrow 1v1 sample (e.g. a 2v2 specialist).
                    rated = _is_rated(r["matches_rated"], r["unique_opponents"])
                    t = tier_for(r["conservative"], cutoffs) if rated else None
                    member_meta[r["canonical_id"]] = {
                        "rating_mu": (round(r["mu"]) if r["mu"] is not None else None) if rated else None,
                        "division": (t or {}).get("name") if rated else f'unrated ({r["matches_rated"] or 0} duels — too few to grade)',
                        "career_wl": f'{r["wins"]}-{r["losses"]}',
                        "avg_frag_diff": round(r["avg_frag_diff"], 1) if r["avg_frag_diff"] is not None else None,
                    }
        except Exception:
            member_meta = {}
        cur.execute("SELECT inputs_hash, article, source FROM ladder_match_previews WHERE challenge_id=%s",
                    (ch["id"],))
        cached = cur.fetchone()

    def roster(team):
        return [{"name": m["display"], **member_meta.get(m["id"], {})} for m in (team.get("members") or [])]

    def slim_stats(ts):
        # Only feed the LLM clearly-labeled headline stats. Passing the full dict
        # (ya/mh/sg/quad/dmg…) gives it stray numbers it cross-wires into the wrong
        # stat (e.g. citing a team's ya as a player's RL directs).
        if not ts:
            return {}
        return {k: ts.get(k) for k in ("maps", "eff", "frags", "deaths", "lg", "rl") if ts.get(k) is not None}

    plines = []
    for s, tg in ((A, a_team["tag"]), (B, b_team["tag"])):
        for p in (s.get("players") or []):
            plines.append({"name": p["name"], "team_tag": tg, "eff": p["eff"],
                           "frags_per_map": p["frags"], "rl_directs_per_map": p["rl"]})
    plines.sort(key=lambda x: -(x["frags_per_map"] or 0))

    meeting = next((m for m in A["matches"] if m["opponent_id"] == b_team["id"]), None)
    h2h_maps, result = [], None
    if meeting:
        for mp in meeting["maps"]:
            of, tf = mp.get("our_frags"), mp.get("their_frags")
            wt = a_team["tag"] if (of or 0) > (tf or 0) else b_team["tag"]
            h2h_maps.append({"map": mp["map"], "A_frags": of, "B_frags": tf, "winner_tag": wt})
        win_name = a_team["name"] if meeting["won"] else b_team["name"]
        ws, ls = max(meeting["our_score"], meeting["their_score"]), min(meeting["our_score"], meeting["their_score"])
        result = f"{win_name} won {ws}–{ls}" + (f" on {meeting['played_at'][:10]}" if meeting.get("played_at") else "")

    h = prediction["h2h"]
    ctx = {
        "stakes": f"{a_team['name']} (rung {a_team['rung']}) challenges up to {b_team['name']} "
                  f"(rung {b_team['rung']}); best-of-3; winner takes rung {b_team['rung']}",
        "when": ch["agreed_at"].isoformat() if ch.get("agreed_at") else "TBD",
        "prediction": {
            "pick": prediction["pick_name"],
            "pick_win_pct": round(max(prob_a, prob_b) * 100),
            "underdog_win_pct": round(min(prob_a, prob_b) * 100),
            "confidence": prediction["confidence"],
            "moneyline": {a_team["tag"]: prediction["moneyline_challenger"],
                          b_team["tag"]: prediction["moneyline_defender"]},
            "total_frags_ou": prediction["total_frags_line"],
            "first_picks": {a_team["tag"]: prediction["first_pick_challenger"],
                            b_team["tag"]: prediction["first_pick_defender"]},
        },
        "teams": {
            "challenger": {"name": a_team["name"], "tag": a_team["tag"], "rung": a_team["rung"],
                           "ladder_record": f'{a_team["match_w"]}-{a_team["match_l"]} '
                                            f'(maps {a_team["game_w"]}-{a_team["game_l"]})',
                           "roster": roster(a_team), "team_stats_per_map": slim_stats(A["team_stats"])},
            "defender": {"name": b_team["name"], "tag": b_team["tag"], "rung": b_team["rung"],
                         "ladder_record": f'{b_team["match_w"]}-{b_team["match_l"]} '
                                          f'(maps {b_team["game_w"]}-{b_team["game_l"]})',
                         "roster": roster(b_team), "team_stats_per_map": slim_stats(B["team_stats"])},
        },
        "head_to_head": {"played": h["played"], "result": result, "maps": h2h_maps,
                         "series_frags": {a_team["tag"]: h["frags_a"], b_team["tag"]: h["frags_b"]}},
        "player_lines_from_meeting": plines,
    }
    # "pv2" = prompt version — bump to bust cached articles when the prompt changes
    inputs_hash = hashlib.sha256(("pv3|" + json.dumps(ctx, sort_keys=True, default=str)).encode()).hexdigest()[:16]

    if cached and cached["inputs_hash"] == inputs_hash and cached["article"]:
        return cached["article"], cached["source"]

    out = _narr.narrate(ctx)   # LLM call — done OUTSIDE any pooled connection
    try:
        with pg() as conn:
            cur = conn.cursor()
            cur.execute("""INSERT INTO ladder_match_previews (challenge_id, inputs_hash, article, source)
                           VALUES (%s,%s,%s,%s)
                           ON CONFLICT (challenge_id) DO UPDATE SET
                             inputs_hash=EXCLUDED.inputs_hash, article=EXCLUDED.article,
                             source=EXCLUDED.source, created_at=now()""",
                        (ch["id"], inputs_hash, out["text"], out["source"]))
            conn.commit()
    except Exception:
        pass
    return out["text"], out["source"]


@app.get("/api/ladder/team/{team_id}/logo")
def ladder_team_logo(team_id: int):
    """Serve a team's logo image (public). Long browser cache — logos rarely change."""
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT logo, logo_type FROM ladder_teams WHERE id=%s", (team_id,))
        row = cur.fetchone()
    if not row or not row["logo"]:
        raise HTTPException(404, "no logo")
    data = bytes(row["logo"])
    return Response(content=data, media_type=row["logo_type"] or "image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


def _team_row(cur, ladder_id, team_id):
    cur.execute("SELECT id, name, members, rung, active FROM ladder_teams WHERE id=%s AND ladder_id=%s",
                (team_id, ladder_id))
    return cur.fetchone()


# ── Ladder stats (team stats, map stats, match deep-dive) ────────────────────
# All derive from ladder_matches (maps:[{map,a_frags,b_frags,hub_game_id}]) and
# the per-player KTX stats already ingested into players/matches.

@app.get("/api/ladder/{ladder_id}/matches")
def ladder_matches_list(ladder_id: int, response: Response, limit: int = Query(50, le=200)):
    """Reported matches for a ladder (newest first) — powers the reports list and
    links into the match deep-dive."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=60"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT m.id, m.team_a_id, m.team_b_id, m.score_a, m.score_b, m.winner_id, m.walkover,
                              m.maps, m.played_at, ta.name AS a_name, tb.name AS b_name,
                              (ta.logo IS NOT NULL) AS a_logo, (tb.logo IS NOT NULL) AS b_logo
                       FROM ladder_matches m
                       JOIN ladder_teams ta ON ta.id=m.team_a_id
                       JOIN ladder_teams tb ON tb.id=m.team_b_id
                       WHERE m.ladder_id=%s ORDER BY m.played_at DESC NULLS LAST, m.id DESC LIMIT %s""",
                    (ladder_id, limit))
        out = []
        for r in cur.fetchall():
            d = dict(r)
            d["played_at"] = d["played_at"].isoformat() if d.get("played_at") else None
            out.append(d)
    return {"matches": out}


def _pct(num, den):
    return round(100.0 * num / den, 1) if den else 0.0


@app.get("/api/ladder/match/{match_id}")
def ladder_match_detail(match_id: int, response: Response):
    """Single-match deep-dive: per-map scorelines + per-player KTX stats for each
    map (joined via the map's hub_game_id)."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=20"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT m.*, ta.name AS a_name, tb.name AS b_name,
                              (ta.logo IS NOT NULL) AS a_logo, (tb.logo IS NOT NULL) AS b_logo
                       FROM ladder_matches m
                       JOIN ladder_teams ta ON ta.id=m.team_a_id
                       JOIN ladder_teams tb ON tb.id=m.team_b_id WHERE m.id=%s""", (match_id,))
        m = cur.fetchone()
        if not m:
            raise HTTPException(404, "match not found")
        maps = list(m["maps"] or [])
        out_maps = []
        for mp in maps:
            hid = mp.get("hub_game_id")
            players = []
            if hid:
                cur.execute("""SELECT p.canonical_id, p.player_name,
                                      p.player_frags AS frags, p.player_deaths AS deaths,
                                      p.player_damage_given AS dmg, p.player_ra_taken AS ra,
                                      p.player_ya_taken AS ya, p.player_quad_taken AS quad,
                                      p.player_rl_attacks AS rl_a, p.player_rl_directs AS rl_h,
                                      p.player_lg_attacks AS lg_a, p.player_lg_hits AS lg_h,
                                      COALESCE(pc.display_name, p.player_name) AS display
                               FROM players p
                               JOIN matches mt ON mt.match_id = p.match_id
                               LEFT JOIN players_canonical pc ON pc.canonical_id = p.canonical_id
                               WHERE mt.hub_game_id = %s
                               ORDER BY p.player_frags DESC NULLS LAST""", (hid,))
                for r in cur.fetchall():
                    players.append({
                        "name": r["display"] or r["player_name"], "canonical_id": r["canonical_id"],
                        "frags": r["frags"], "deaths": r["deaths"],
                        "eff": _pct(r["frags"] or 0, (r["frags"] or 0) + (r["deaths"] or 0)),
                        "rl": _pct(r["rl_h"] or 0, r["rl_a"] or 0), "lg": _pct(r["lg_h"] or 0, r["lg_a"] or 0),
                        "ra": r["ra"], "ya": r["ya"], "quad": r["quad"], "dmg": r["dmg"],
                    })
            out_maps.append({"map": mp.get("map"), "a_frags": mp.get("a_frags"),
                             "b_frags": mp.get("b_frags"), "hub_game_id": hid, "players": players})
    return {
        "id": m["id"], "a_name": m["a_name"], "b_name": m["b_name"],
        "a_id": m["team_a_id"], "b_id": m["team_b_id"], "a_logo": m["a_logo"], "b_logo": m["b_logo"],
        "score_a": m["score_a"], "score_b": m["score_b"], "winner_id": m["winner_id"],
        "walkover": bool(m.get("walkover")),
        "played_at": m["played_at"].isoformat() if m.get("played_at") else None,
        "maps": out_maps,
    }


@app.get("/api/ladder/{ladder_id}/map-stats")
def ladder_map_stats(ladder_id: int, response: Response):
    """Map analytics over reported maps: most played, first pick, decider, closest,
    blowouts, high scoring."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=20"
    from collections import Counter
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT m.maps, ta.name AS a, tb.name AS b
                       FROM ladder_matches m
                       JOIN ladder_teams ta ON ta.id=m.team_a_id
                       JOIN ladder_teams tb ON tb.id=m.team_b_id WHERE m.ladder_id=%s""", (ladder_id,))
        rows = cur.fetchall()
    played, firstpick, decider = Counter(), Counter(), Counter()
    totals, counts = Counter(), Counter()    # for avg combined frags
    games = []                               # for closest/blowouts
    total_maps = 0
    for r in rows:
        maps = list(r["maps"] or [])
        aw = bw = 0
        clinched = False   # decider = the CLINCHING map (a team's 2nd win), not the
                           # last one played — dead-rubber games after the clinch
                           # still count for played/scoring but aren't the decider.
        for i, mp in enumerate(maps):
            name = mp.get("map")
            if not name:
                continue
            a, b = mp.get("a_frags"), mp.get("b_frags")
            played[name] += 1; total_maps += 1
            if i == 0:
                firstpick[name] += 1
            if a is not None and b is not None:
                totals[name] += (a + b); counts[name] += 1
                games.append({"map": name, "a": a, "b": b, "diff": abs(a - b),
                              "total": a + b, "label": f"{r['a']} vs {r['b']}"})
                if not clinched:
                    if a > b:
                        aw += 1
                    elif b > a:
                        bw += 1
                    if aw == 2 or bw == 2:
                        decider[name] += 1; clinched = True
    def top(counter, n=6):
        return [{"map": k, "count": v, "pct": _pct(v, total_maps)} for k, v in counter.most_common(n)]
    high = sorted(((k, round(totals[k] / counts[k], 1)) for k in counts), key=lambda x: -x[1])
    return {
        "total_maps": total_maps,
        "most_played": top(played),
        "first_pick": [{"map": k, "count": v, "pct": _pct(v, sum(firstpick.values()))} for k, v in firstpick.most_common(6)],
        "decider": [{"map": k, "count": v, "pct": _pct(v, sum(decider.values()))} for k, v in decider.most_common(6)],
        "closest": sorted(games, key=lambda g: g["diff"])[:5],
        "blowouts": sorted(games, key=lambda g: -g["diff"])[:5],
        "high_scoring": [{"map": k, "avg": v} for k, v in high[:6]],
    }


@app.get("/api/ladder/{ladder_id}/team-stats")
def ladder_team_stats(ladder_id: int, response: Response):
    """Per-team, per-map averages from the rostered players' KTX stats across the
    team's reported matches. Mirrors thebig4's Team Statistics table."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=20"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        # active teams + rosters
        cur.execute("""SELECT id, name, tag, members, (logo IS NOT NULL) AS has_logo
                       FROM ladder_teams WHERE ladder_id=%s AND status='active'""", (ladder_id,))
        teams = cur.fetchall()
        # hub_game_ids per team from their matches
        cur.execute("""SELECT team_a_id, team_b_id, hub_game_ids FROM ladder_matches WHERE ladder_id=%s""", (ladder_id,))
        team_games = {}
        for r in cur.fetchall():
            for tid in (r["team_a_id"], r["team_b_id"]):
                team_games.setdefault(tid, set()).update(int(g) for g in (r["hub_game_ids"] or []) if g is not None)

        out = []
        for t in teams:
            roster = list(t["members"] or [])
            hub_ids = list(team_games.get(t["id"], set()))
            row = {"team_id": t["id"], "name": t["name"], "tag": t["tag"], "has_logo": t["has_logo"], "maps": 0}
            if roster and hub_ids:
                # one row per (player, map-game); we average team totals across map-games
                cur.execute("""SELECT mt.hub_game_id AS g,
                                      SUM(p.player_frags) AS f, SUM(p.player_deaths) AS d,
                                      SUM(p.player_suicides) AS sui, SUM(p.player_teamkills) AS tk,
                                      SUM(p.player_damage_given) AS gvn, SUM(p.player_damage_taken) AS tkn,
                                      SUM(p.player_ya_taken) AS ya, SUM(p.player_ra_taken) AS ra,
                                      SUM(p.player_health100_taken) AS mh,
                                      SUM(p.player_sg_hits) AS sgh, SUM(p.player_sg_attacks) AS sga,
                                      SUM(p.player_lg_hits) AS lgh, SUM(p.player_lg_attacks) AS lga,
                                      SUM(p.player_rl_directs) AS rlh, SUM(p.player_rl_attacks) AS rla,
                                      SUM(p.player_quad_taken) AS q
                               FROM players p
                               JOIN matches mt ON mt.match_id = p.match_id
                               WHERE mt.hub_game_id = ANY(%s) AND p.canonical_id = ANY(%s)
                               GROUP BY mt.hub_game_id""", (hub_ids, roster))
                g = cur.fetchall()
                n = len(g)
                row["maps"] = n
                if n:
                    def avg(k): return round(sum((x[k] or 0) for x in g) / n, 1)
                    sf, sd = sum(x["f"] or 0 for x in g), sum(x["d"] or 0 for x in g)
                    row.update({
                        "eff": _pct(sf, sf + sd), "frags": avg("f"), "deaths": avg("d"),
                        "suicides": avg("sui"), "tk": avg("tk"),
                        "dmg_given": avg("gvn"), "dmg_taken": avg("tkn"),
                        "ya": avg("ya"), "ra": avg("ra"), "mh": avg("mh"),
                        "sg": _pct(sum(x["sgh"] or 0 for x in g), sum(x["sga"] or 0 for x in g)),
                        "lg": _pct(sum(x["lgh"] or 0 for x in g), sum(x["lga"] or 0 for x in g)),
                        "rl": _pct(sum(x["rlh"] or 0 for x in g), sum(x["rla"] or 0 for x in g)),
                        "quad": avg("q"),
                    })
            out.append(row)
    out.sort(key=lambda x: -(x.get("eff") or 0))
    return {"teams": out}


@app.get("/api/ladder/{ladder_id}/player-stats")
def ladder_player_stats(ladder_id: int, response: Response):
    """Per-player, per-map averages from KTX stats across the ladder's reported
    matches (decisive maps only). Same columns as Team Stats, ranked by efficiency."""
    import ladder as _ladder
    response.headers["Cache-Control"] = "public, max-age=20"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT hub_game_ids FROM ladder_matches WHERE ladder_id=%s", (ladder_id,))
        game_ids = set()
        for r in cur.fetchall():
            game_ids.update(int(g) for g in (r["hub_game_ids"] or []) if g is not None)
        # canonical_id -> (team name, tag) from active rosters
        cur.execute("SELECT name, tag, members FROM ladder_teams WHERE ladder_id=%s AND status='active'", (ladder_id,))
        cid_team = {}
        for t in cur.fetchall():
            for m in (t["members"] or []):
                cid_team[m] = (t["name"], t["tag"])
        if not game_ids:
            return {"players": []}
        cur.execute("""SELECT p.canonical_id AS cid, mt.hub_game_id AS g,
                              p.player_frags AS f, p.player_deaths AS d, p.player_suicides AS sui,
                              p.player_teamkills AS tk, p.player_damage_given AS gvn, p.player_damage_taken AS tkn,
                              p.player_ya_taken AS ya, p.player_ra_taken AS ra, p.player_health100_taken AS mh,
                              p.player_sg_hits AS sgh, p.player_sg_attacks AS sga,
                              p.player_lg_hits AS lgh, p.player_lg_attacks AS lga,
                              p.player_rl_directs AS rlh, p.player_rl_attacks AS rla, p.player_quad_taken AS q,
                              COALESCE(pc.display_name, p.player_name) AS display
                       FROM players p
                       JOIN matches mt ON mt.match_id = p.match_id
                       LEFT JOIN players_canonical pc ON pc.canonical_id = p.canonical_id
                       WHERE mt.hub_game_id = ANY(%s) AND p.canonical_id IS NOT NULL""",
                    (list(game_ids),))
        from collections import defaultdict
        byp = defaultdict(list)
        disp = {}
        for r in cur.fetchall():
            byp[r["cid"]].append(r)
            disp[r["cid"]] = r["display"]
        out = []
        for cid, g in byp.items():
            n = len(g)
            def avg(k): return round(sum((x[k] or 0) for x in g) / n, 1)
            sf = sum(x["f"] or 0 for x in g)
            sd = sum(x["d"] or 0 for x in g)
            team = cid_team.get(cid)
            out.append({
                "canonical_id": cid, "name": disp.get(cid, cid),
                "team": team[0] if team else None, "tag": team[1] if team else None, "maps": n,
                "eff": _pct(sf, sf + sd), "frags": avg("f"), "deaths": avg("d"),
                "suicides": avg("sui"), "tk": avg("tk"), "dmg_given": avg("gvn"), "dmg_taken": avg("tkn"),
                "ya": avg("ya"), "ra": avg("ra"), "mh": avg("mh"),
                "sg": _pct(sum(x["sgh"] or 0 for x in g), sum(x["sga"] or 0 for x in g)),
                "lg": _pct(sum(x["lgh"] or 0 for x in g), sum(x["lga"] or 0 for x in g)),
                "rl": _pct(sum(x["rlh"] or 0 for x in g), sum(x["rla"] or 0 for x in g)),
                "quad": avg("q"),
            })
    out.sort(key=lambda x: -(x.get("eff") or 0))
    return {"players": out}


@app.post("/api/ladder/{ladder_id}/challenge")
def ladder_challenge(ladder_id: int, authorization: str | None = Header(default=None),
                     challenger_id: int = Body(..., embed=True),
                     challenged_id: int = Body(..., embed=True),
                     slots: list = Body(default=[], embed=True),
                     agreed_at: str | None = Body(default=None, embed=True)):
    """A captain (or admin) issues a challenge 1–2 rungs up.
    2026-09-29: `agreed_at` (ISO) issues the challenge ALREADY SCHEDULED at that time — for
    pairs who settled it over DM first. Gets the full window; the other side can still
    reschedule through the normal flow if something changes. As of 2026-07-15 a
    challenge must include the challenger's availability (≥1 future slot) — the
    challenge and its opening proposal are one atomic action, and the combined
    Discord announcement fires immediately. Offering ≥2 distinct evenings gets
    the full forfeit window (rules.forfeit_days, default 7d); a 1-evening offer
    gets a short window (rules.short_window_days, default 3d) after which the
    challenge expires with NO ladder movement — you can't fish for a forfeit
    with one take-it-or-leave-it time. Captains must be a member of the
    challenger team (matched by their linked canonical_id)."""
    import ladder as _ladder
    user = _current_user(authorization, required=True)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        _notify_route(cur, ladder_id=ladder_id)
        cur.execute("SELECT rules FROM ladders WHERE id=%s AND status='active'", (ladder_id,))
        lad = cur.fetchone()
        if not lad:
            raise HTTPException(404, "ladder not found")
        chr_t = _team_row(cur, ladder_id, challenger_id)
        chd_t = _team_row(cur, ladder_id, challenged_id)
        if not chr_t or not chd_t:
            raise HTTPException(404, "team not found")
        # Pre-launch gate: challenging is off for players until the ladder is
        # opened (rules.open). Admins can still challenge (for testing).
        if not (lad.get("rules") or {}).get("open") and not user.get("is_admin"):
            raise HTTPException(403, "the ladder isn't open yet")
        # Authorize: admin, or a member of the challenging team.
        members = chr_t.get("members") or []
        cid = user.get("canonical_id")
        if not user.get("is_admin") and (not cid or cid not in members):
            raise HTTPException(403, "you can only issue a challenge as yourself" if _duel() else "you must be a member of the challenging team")
        cr, hr = chr_t["rung"], chd_t["rung"]
        if cr is None or hr is None:
            raise HTTPException(409, f"both {_unit(True)} must be placed on the ladder")
        gap = cr - hr  # challenger is below (larger rung) by this many
        max_jump = int((lad.get("rules") or {}).get("rung_jump") or 2)   # 2 on the 2v2 ladder, 3 on 1v1 (2026-09-28)
        if not (1 <= gap <= max_jump):
            raise HTTPException(409, f"you can only challenge 1 to {max_jump} rungs up" if max_jump > 1 else "you can only challenge 1 rung up")
        # One open challenge per team at a time (either side).
        cur.execute("""SELECT 1 FROM ladder_challenges
                       WHERE ladder_id=%s AND status IN ('open','scheduled')
                         AND (challenger_id IN (%s,%s) OR challenged_id IN (%s,%s))
                       LIMIT 1""",
                    (ladder_id, challenger_id, challenged_id, challenger_id, challenged_id))
        if cur.fetchone():
            raise HTTPException(409, f"one of these {_unit(True)} already has an open challenge")
        # Loss cooldown: after losing ANY match, a team can't ISSUE challenges for
        # a week (it can still BE challenged). The sting of a loss. Winners stay
        # free to challenge until they lose or get tied up in a challenge.
        # BUT a win clears it early: a team in cooldown can only play as the
        # CHALLENGED side, so if they then WIN that defense their most recent
        # decisive match is a win → cooldown lifts immediately. So cooldown is
        # active only when the team's latest decisive result is a loss.
        cooldown_days = (lad.get("rules") or {}).get("loss_cooldown_days", 3)
        cur.execute("""SELECT max(played_at) FILTER (WHERE winner_id <> %s AND NOT cooldown_waived) AS last_loss,
                              max(played_at) FILTER (WHERE winner_id = %s)  AS last_win
                       FROM ladder_matches
                       WHERE ladder_id=%s AND winner_id IS NOT NULL
                         AND (team_a_id=%s OR team_b_id=%s)""",
                    (challenger_id, challenger_id, ladder_id, challenger_id, challenger_id))
        lr = cur.fetchone()
        if lr and lr["last_loss"] and not (lr["last_win"] and lr["last_win"] > lr["last_loss"]):
            until = lr["last_loss"] + timedelta(days=cooldown_days)
            now = datetime.now(timezone.utc)
            if until > now:
                rem = until - now
                raise HTTPException(409, f"{'you' if _duel() else 'your team'} lost recently — you can't issue challenges for "
                                         f"{rem.days}d {rem.seconds // 3600}h. (You can still be challenged, "
                                         f"and winning a defense lifts the cooldown.)")
        # Availability is part of the challenge itself (2026-07-15 rule).
        agreed_dt = None
        if agreed_at:
            try:
                agreed_dt = datetime.fromisoformat(str(agreed_at).replace("Z", "+00:00"))
                if agreed_dt.tzinfo is None:
                    agreed_dt = agreed_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                raise HTTPException(400, "agreed_at must be an ISO-8601 time")
            if agreed_dt <= datetime.now(timezone.utc):
                raise HTTPException(400, "the agreed time has to be in the future")
            slots = list(slots or []) + [agreed_dt.isoformat()]
        # 2026-10-13: only an admin may issue a challenge already scheduled. For a player, "the time we
        # agreed on" is the opening offer (one slot); the other side confirms it with a pick. A time is
        # agreed only when the side that did not offer it picks it (bogojoker vs aardappel, 2026-10-09).
        plays_in_it = bool(cid) and (cid in members or cid in (chd_t.get("members") or []))
        agreed_offer = agreed_dt is not None and (plays_in_it or not user.get("is_admin"))
        if agreed_offer:
            agreed_dt = None
        clean = sorted({str(s) for s in (slots or []) if s and _is_future_slot(s)})[:200]
        if not clean:
            raise HTTPException(400, "post at least one future availability time to issue a challenge")
        evenings = _distinct_evenings(clean)
        if agreed_dt is not None or agreed_offer or evenings >= 2:
            window_days = (lad.get("rules") or {}).get("forfeit_days", 7)
        else:
            window_days = (lad.get("rules") or {}).get("short_window_days", 3)
        deadline = datetime.now(timezone.utc) + timedelta(days=window_days)
        if agreed_dt is not None and agreed_dt > deadline:
            raise HTTPException(400, f"the agreed time is outside the {window_days}-day window — ask an admin for an extension after issuing")
        # The match must be PLAYED inside the window, so times after the deadline are dropped (2026-09-28 rule).
        clean = [t for t in clean if datetime.fromisoformat(t.replace("Z", "+00:00")) <= deadline]
        if not clean:
            raise HTTPException(400, f"all the times you offered fall after the {window_days}-day window — offer times within {window_days} days")
        cur.execute("""INSERT INTO ladder_challenges
                       (ladder_id, challenger_id, challenged_id, rungs_up, deadline, proposed, proposed_by,
                        proposed_at, proposal_log, status, agreed_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s, now(), %s::jsonb, %s, %s) RETURNING id""",
                    (ladder_id, challenger_id, challenged_id, gap, deadline,
                     json.dumps(clean), challenger_id,
                     json.dumps([{"at": datetime.now(timezone.utc).isoformat(), "by": challenger_id,
                                  "slots": clean, "agreed": bool(agreed_dt)}]),
                     "scheduled" if agreed_dt is not None else "open", agreed_dt))
        chid = cur.fetchone()["id"]
        cl_lbl = _team_label(cur, challenger_id)
        cd_lbl = _team_label(cur, challenged_id)
        conn.commit()
    # Combined announcement (challenge + times) fires right away now that the
    # opening proposal is part of creation.
    try:
        import notify
        if agreed_dt is not None:
            notify.challenge_prescheduled(cl_lbl, cd_lbl, gap, agreed_dt.isoformat(), deadline.isoformat(), challenge_id=chid)
        else:
            notify.match_proposal(cl_lbl, cd_lbl, clean, initial=True,
                                  challenger=cl_lbl, challenged=cd_lbl,
                                  rungs_up=gap, deadline_iso=deadline.isoformat(), challenge_id=chid)
    except Exception:
        pass
    return {"challenge_id": chid, "deadline": deadline.isoformat(), "rungs_up": gap,
            "evenings": evenings, "window_days": window_days,
            "agreed_at": agreed_dt.isoformat() if agreed_dt is not None else None,
            "status": "scheduled" if agreed_dt is not None else "open"}


@app.get("/api/ladder/challenge/{challenge_id}/server-suggestion")
def ladder_server_suggestion(challenge_id: int, response: Response):
    """Recommend the fairest NA server for a challenge, from both teams' players'
    real ping history (fallback: self-reported state distance). Public."""
    import ladder as _ladder
    import ping_suggest as PS
    import auth as A
    response.headers["Cache-Control"] = "public, max-age=20"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT ca.members AS a, cd.members AS b
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id
                       WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        if not ch:
            raise HTTPException(404, "challenge not found")
        team_a, team_b = list(ch["a"] or []), list(ch["b"] or [])
        player_ids = list({*team_a, *team_b})
        # self-reported location for the fallback + Brazil-vs-Brazil detection
        states, locs = {}, {}
        if player_ids:
            A.ensure_users(cur)
            cur.execute("SELECT canonical_id, state, country FROM users WHERE canonical_id = ANY(%s)", (player_ids,))
            for r in cur.fetchall():
                if r["state"]:
                    states[r["canonical_id"]] = r["state"]
                locs[r["canonical_id"]] = (r["state"], r["country"])
        # A team is "Brazilian" if it has located players and ALL of them are BR
        # (country=BR or state=INTL). BR-vs-BR matches may use a BR server.
        def _team_is_br(ids):
            located = [locs[i] for i in ids if i in locs and (locs[i][0] or locs[i][1])]
            return bool(located) and all((st == "INTL" or co == "BR") for st, co in located)
        allow_sa = _team_is_br(team_a) and _team_is_br(team_b)
        suggestions = PS.suggest_servers(cur, player_ids, states=states, top=3, allow_sa=allow_sa)
        # display names for the ping matrix
        names = {}
        if player_ids:
            cur.execute("SELECT canonical_id, display_name FROM players_canonical WHERE canonical_id = ANY(%s)", (player_ids,))
            names = {r["canonical_id"]: r["display_name"] for r in cur.fetchall()}
    for s in suggestions:
        for p in s["pings"]:
            p["name"] = names.get(p["player"], p["player"])
    return {"suggestions": suggestions}


@app.get("/api/ladder/challenge/{challenge_id}/availability")
def ladder_challenge_availability(challenge_id: int, response: Response):
    """Both teams' players' general weekly availability, for overlaying 'who's
    usually free' onto the scheduler's slots. The client converts each slot into
    each player's tz and checks their free hours. Public (low-sensitivity)."""
    import ladder as _ladder
    import auth as A
    response.headers["Cache-Control"] = "no-store"
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT ca.id AS a_id, ca.name AS a_name, ca.members AS a,
                              cd.id AS b_id, cd.name AS b_name, cd.members AS b
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id
                       WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        team_a, team_b = list(ch["a"] or []), list(ch["b"] or [])
        player_ids = list({*team_a, *team_b})
        avail, names = {}, {}
        if player_ids:
            A.ensure_users(cur)
            cur.execute("""SELECT canonical_id, availability, timezone
                           FROM users WHERE canonical_id = ANY(%s) AND availability IS NOT NULL""",
                        (player_ids,))
            for r in cur.fetchall():
                avail[r["canonical_id"]] = {"av": r["availability"], "tz": r["timezone"]}
            cur.execute("SELECT canonical_id, display_name FROM players_canonical WHERE canonical_id = ANY(%s)", (player_ids,))
            names = {r["canonical_id"]: r["display_name"] for r in cur.fetchall()}

    def _players(ids):
        out = []
        for cid in ids:
            a = avail.get(cid)
            if not a or not a["av"]:
                continue
            blob = a["av"]
            out.append({"id": cid, "name": names.get(cid, cid),
                        "tz": (blob.get("tz") or a["tz"]),
                        "slots": blob.get("slots") or {}})
        return out

    total_players = len(player_ids)
    listed = _players(team_a) + _players(team_b)
    return {
        "teams": [
            {"id": ch["a_id"], "name": ch["a_name"], "players": _players(team_a)},
            {"id": ch["b_id"], "name": ch["b_name"], "players": _players(team_b)},
        ],
        "players": listed,
        "total_players": total_players,
        "with_availability": len(listed),
    }


def _user_on_team(cur, user, team_id):
    """True if the user (or admin) is on the given team's roster."""
    if user.get("is_admin"):
        return True
    cid = user.get("canonical_id")
    if not cid:
        return False
    cur.execute("SELECT members FROM ladder_teams WHERE id=%s", (team_id,))
    row = cur.fetchone()
    return bool(row and cid in (row["members"] or []))


def _player_side(cur, user, ch):
    """The challenge side (challenger_id or challenged_id) the user PLAYS on, else None."""
    cid = (user or {}).get("canonical_id")
    if not cid:
        return None
    cur.execute("SELECT id, members FROM ladder_teams WHERE id = ANY(%s)",
                ([ch["challenger_id"], ch["challenged_id"]],))
    for r in cur.fetchall():
        if cid in (r["members"] or []):
            return r["id"]
    return None


def _acts_for(cur, user, team_id, ch):
    """May this user act as `team_id` in challenge `ch`? A player in the match acts only as
    their own side, admin or not (2026-11-11: an admin playing the match posted times in
    the opponent's turn, under the opponent's name). The admin override is for admins
    who are not playing in it."""
    side = _player_side(cur, user, ch)
    if side is not None:
        return side == team_id
    return bool((user or {}).get("is_admin"))


def _mentions(cur, *team_ids):
    """Build a Discord @-mention string for the linked players on the given
    team(s). Members are canonical_ids → users.discord_id. Empty if none linked."""
    ids = [t for t in team_ids if t]
    if not ids:
        return ""
    cur.execute("SELECT members FROM ladder_teams WHERE id = ANY(%s)", (ids,))
    cids = []
    for r in cur.fetchall():
        cids.extend(r["members"] or [])
    if not cids:
        return ""
    cur.execute("SELECT discord_id FROM users WHERE canonical_id = ANY(%s) AND discord_id IS NOT NULL",
                (list(set(cids)),))
    return " ".join(f"<@{r['discord_id']}>" for r in cur.fetchall())


def _team_mentions(cur, team_id):
    """@-mentions for ONE team's linked players, in roster order (so reports can
    group players by team)."""
    if not team_id:
        return ""
    cur.execute("SELECT members FROM ladder_teams WHERE id=%s", (team_id,))
    r = cur.fetchone()
    cids = list((r and r["members"]) or [])
    if not cids:
        return ""
    cur.execute("SELECT canonical_id, discord_id FROM users WHERE canonical_id = ANY(%s) AND discord_id IS NOT NULL",
                (cids,))
    by = {row["canonical_id"]: row["discord_id"] for row in cur.fetchall()}
    return " ".join(f"<@{by[c]}>" for c in cids if c in by)


def _team_label(cur, team_id):
    """'**Team Name** (@p1 @p2)' — name + its players @-mentioned in parens. The
    unified Discord building block (pings only fire from message content)."""
    if not team_id:
        return "?"
    cur.execute("SELECT name FROM ladder_teams WHERE id=%s", (team_id,))
    r = cur.fetchone()
    name = (r and r["name"]) or f"#{team_id}"
    ping = _team_mentions(cur, team_id)
    return f"**{name}**" + (f" ({ping})" if ping else "")


def _notify_result(cur, challenger_id, challenged_id, winner_id, maps, aw, bw, moves, match_id=None, preview=False, walkover=False):
    """Post a WINNER-first game report with players grouped + pinged by team.
    aw/bw are challenger/challenged scores; we orient everything to winner/loser."""
    import notify
    loser_id = challenged_id if winner_id == challenger_id else challenger_id
    win_is_challenger = (winner_id == challenger_id)
    wscore, lscore = (aw, bw) if win_is_challenger else (bw, aw)
    cur.execute("SELECT id, name FROM ladder_teams WHERE id = ANY(%s)",
                (list({winner_id, loser_id, *moves.keys()}),))
    names = {r["id"]: r["name"] for r in cur.fetchall()}

    def ms(m):
        a, b = m.get("a_frags"), m.get("b_frags")
        if a is None or b is None:
            return m.get("map", "?")
        wf, lf = (a, b) if win_is_challenger else (b, a)   # winner's frags first
        return f"{m.get('map', '?')} {wf}-{lf}"
    maps_line = " · ".join(ms(m) for m in maps) if maps else None

    # Movement: ladder_movements has from->to rungs, so we can say "moved up N
    # rungs to #X" / "dropped to #Y" with team names. Always show the resulting
    # ranks (incl. "stays at #N" when nothing moved).
    mv = []
    if match_id:
        cur.execute("SELECT team_id, from_rung, to_rung FROM ladder_movements WHERE match_id=%s", (match_id,))
        mv = cur.fetchall()
    if mv:
        mids = [r["team_id"] for r in mv]
        cur.execute("SELECT id, name FROM ladder_teams WHERE id = ANY(%s)", (mids,))
        for r in cur.fetchall():
            names[r["id"]] = r["name"]
        # winner first, then by resulting rank
        mv = sorted(mv, key=lambda r: (r["team_id"] != winner_id, r["to_rung"] if r["to_rung"] is not None else 99))
        lines = []
        for r in mv:
            nm = names.get(r["team_id"], f"#{r['team_id']}")
            fr, to = r["from_rung"], r["to_rung"]
            if fr is not None and to is not None and fr != to:
                d = fr - to
                if d > 0:
                    lines.append(f"📈 **{nm}** moved up {d} rung{'s' if d != 1 else ''} to #{to}")
                else:
                    lines.append(f"⬇️ **{nm}** dropped {-d} rung{'s' if -d != 1 else ''} to #{to}")
            elif to is not None:
                lines.append(f"**{nm}** → #{to}")
        movement = "\n".join(lines)
    else:
        # nothing moved (e.g. challenged team held) — show both teams holding rank
        cur.execute("SELECT id, rung FROM ladder_teams WHERE id = ANY(%s)", ([winner_id, loser_id],))
        rk = {r["id"]: r["rung"] for r in cur.fetchall()}
        movement = (f"Ranks unchanged — **{names.get(winner_id, '?')}** stays #{rk.get(winner_id, '?')}, "
                    f"**{names.get(loser_id, '?')}** stays #{rk.get(loser_id, '?')}")

    try:
        notify.result_grouped(names.get(winner_id, f"#{winner_id}"), _team_mentions(cur, winner_id),
                              names.get(loser_id, f"#{loser_id}"), _team_mentions(cur, loser_id),
                              score=("walkover" if walkover else f"{wscore}-{lscore}"), maps_line=maps_line, movement=movement, preview=preview)
        new_koth = next((tid for tid, r in moves.items() if r == 1), None)
        if new_koth and not preview:
            notify.koth_changed(_team_label(cur, new_koth))
    except Exception:
        pass


def _turn_team(ch):
    """Whose turn it is to act. No slots on the table → EITHER team may open
    (returns None; was challenger-only until 2026-07-15 — that hard-locked the
    challenged team out of scheduling while the forfeit clock ran against THEM,
    letting a stalling challenger trap them). Otherwise the team that did NOT
    post the current slots picks (or counter-proposes)."""
    if not (ch.get("proposed") or []):
        return None
    pb = ch.get("proposed_by")
    return ch["challenged_id"] if pb == ch["challenger_id"] else ch["challenger_id"]


@app.post("/api/ladder/challenge/{challenge_id}/availability")
def ladder_challenge_availability(challenge_id: int, authorization: str | None = Header(default=None),
                                  slots: list = Body(..., embed=True)):
    """Propose (or counter-propose) availability slots. Whoever's turn it is may
    post slots; this records them under that team and flips the turn to the other
    team to pick or counter. Member of the turn team (or admin) only."""
    import ladder as _ladder
    user = _current_user(authorization, required=True)
    clean = [str(s) for s in (slots or []) if s][:200]
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        _notify_route(cur, challenge_id=challenge_id)   # 1v1 posts go to the 1v1 channel, never the 2v2 one
        cur.execute("""SELECT c.challenger_id, c.challenged_id, c.proposed, c.proposed_by, c.status,
                              c.rungs_up, c.deadline, c.proposal_log,
                              ca.name AS challenger, cd.name AS challenged
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] not in ("open",):
            raise HTTPException(409, "challenge is already scheduled or resolved")
        # First time anyone posts slots = the challenger's opening proposal. That's
        # when we fire the (held) challenge announcement, bundled with the times.
        # A re-pick after a reschedule (slots cleared, but the log has history) is NOT a
        # new challenge — it must not re-announce "X challenged Y" (2026-09-30).
        is_initial = not (ch.get("proposed") or []) and not (ch.get("proposal_log") or [])
        turn = _turn_team(ch)
        if turn is None:
            # Opening proposal: either team may post. proposed_by = the poster's
            # actual team (real membership beats the admin flag, so an admin who
            # plays on one of the teams posts as their own team; pure-admin
            # fallback: challenger, the pre-2026-07-15 behavior).
            turn = _player_side(cur, user, ch)
            if turn is None:
                if not user.get("is_admin"):
                    raise HTTPException(403, "only the two players in this match may suggest times" if _duel() else "only players on one of the two teams may suggest times")
                turn = ch["challenger_id"]
        elif not _acts_for(cur, user, turn, ch):
            raise HTTPException(403, "it's not your turn to suggest times" if _duel() else "it's not your team's turn to suggest times")
        # Only future times, once each, in order (chronological in the Discord message + pick
        # list). 2026-11-11 (Cronus vs BLooD): the scheduler re-sent the old offer's slots,
        # three days past, and they went out to Discord as "new times".
        clean = sorted({t for t in clean if _is_future_slot(t)})
        if not clean:
            raise HTTPException(400, "all those times are already in the past — pick times still ahead")
        if ch.get("deadline"):   # the match must be played inside the window (2026-09-28 rule)
            dl = ch["deadline"]
            late = [t for t in clean if datetime.fromisoformat(t.replace("Z", "+00:00")) > dl]
            if late:
                # Refuse rather than quietly drop them: a dropped time the poster thinks they
                # offered is how BLooD's Friday 11pm vanished (2026-11-11).
                import notify
                raise HTTPException(400, f"{len(late)} of those times {'is' if len(late) == 1 else 'are'} after this "
                                         f"challenge's play-by deadline ({notify.fmt_et(dl.isoformat())}) — pick earlier times, "
                                         "or ask an admin for an extension")
        if ch.get("proposed") and clean == sorted(ch["proposed"]):
            raise HTTPException(400, "those are the times already offered to you — pick one of them instead")
        cur.execute("""UPDATE ladder_challenges
                       SET proposed=%s, proposed_by=%s, proposed_at=now(),
                           proposal_log = COALESCE(proposal_log, '[]'::jsonb) || %s::jsonb
                       WHERE id=%s""",
                    (json.dumps(clean), turn,
                     json.dumps([{"at": datetime.now(timezone.utc).isoformat(), "by": turn, "slots": clean}]),
                     challenge_id))
        cl_lbl = _team_label(cur, ch["challenger_id"])
        cd_lbl = _team_label(cur, ch["challenged_id"])
        conn.commit()
    proposer = cl_lbl if turn == ch["challenger_id"] else cd_lbl
    other = cd_lbl if turn == ch["challenger_id"] else cl_lbl
    try:
        import notify
        if clean:
            notify.match_proposal(
                proposer, other, clean, initial=is_initial,
                challenger=cl_lbl, challenged=cd_lbl,
                rungs_up=ch.get("rungs_up"),
                deadline_iso=(ch["deadline"].isoformat() if ch.get("deadline") else None),
                challenge_id=challenge_id)
    except Exception:
        pass
    return {"challenge_id": challenge_id, "slots": clean, "proposed_by": turn}


@app.post("/api/ladder/challenge/{challenge_id}/schedule")
def ladder_challenge_schedule(challenge_id: int, authorization: str | None = Header(default=None),
                              slot: str = Body(..., embed=True),
                              server: str | None = Body(default=None, embed=True)):
    """Pick one of the proposed slots (+ server) → match scheduled. Only the team
    whose turn it is (i.e. NOT the team that posted the current slots) may pick."""
    import ladder as _ladder
    user = _current_user(authorization, required=True)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT c.challenger_id, c.challenged_id, c.proposed, c.proposed_by, c.status,
                              ca.name AS challenger, cd.name AS challenged
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id
                       WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] not in ("open",):
            raise HTTPException(409, "challenge is already scheduled or resolved")
        if not (ch["proposed"] or []):
            raise HTTPException(400, "no times have been proposed yet")
        # 2026-08-04 (Peter): whoever POSTED the current slots is assumed
        # available at all of them (offering = agreeing). So the OTHER side —
        # the turn team — just needs ONE player to pick one slot and the match
        # is scheduled immediately (no per-player overlap). In the normal flow
        # the challenger offers and the challenged team is the turn team, so the
        # onus lands on the challenged team as intended. An admin not playing in it may
        # always pick; one who is playing picks only in their own turn (never their own offer).
        turn = _turn_team(ch)
        side = _player_side(cur, user, ch)
        allowed = (side == turn) if side is not None else bool(user.get("is_admin"))
        if not (turn is not None and allowed):
            raise HTTPException(403, f"it's the other {_unit()}'s turn to pick one of the offered times")
        if slot not in (ch["proposed"] or []):
            raise HTTPException(400, "pick one of the proposed slots")
        # 2026-10-14 (BD vs gt): an offered time can go by before the other side gets to pick it.
        if not _is_future_slot(slot):
            raise HTTPException(400, "that time has already passed — pick a later one of the offered times, or offer new times")
        cur.execute("""UPDATE ladder_challenges
                       SET agreed_at=%s, server=%s, status='scheduled' WHERE id=%s""",
                    (slot, (server or "").strip() or None, challenge_id))
        cn, cp = _team_np(cur, ch["challenger_id"])
        dn, dp = _team_np(cur, ch["challenged_id"])
        conn.commit()
    try:
        import notify
        notify.game_scheduled(cn, cp, dn, dp, slot, (server or "").strip() or None, challenge_id=challenge_id)
    except Exception:
        pass
    return {"challenge_id": challenge_id, "agreed_at": slot, "server": server, "status": "scheduled"}


@app.post("/api/ladder/challenge/{challenge_id}/my-picks")
def ladder_challenge_my_picks(challenge_id: int, authorization: str | None = Header(default=None),
                              slots: list[str] = Body(..., embed=True)):
    """Per-individual scheduling: a CHALLENGED-team player submits the offered slots
    THEY can play. When BOTH challenged players have submitted, the match
    auto-schedules at the earliest slot common to both (within the challenger's
    proposed times). The challenger still proposes the slots (team-level)."""
    import ladder as _ladder
    user = _current_user(authorization, required=True)
    me = (user or {}).get("canonical_id")
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT c.challenger_id, c.challenged_id, c.proposed, c.proposed_by, c.status, c.picks,
                              ca.name AS challenger, cd.name AS challenged, cd.members AS members
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] != "open":
            raise HTTPException(409, "challenge is already scheduled or resolved")
        proposed = ch["proposed"] or []
        if not proposed:
            raise HTTPException(400, "no times have been proposed yet")
        if not _acts_for(cur, user, ch["challenged_id"], ch):
            raise HTTPException(403, "only the challenged team's players pick their times here")
        # A time is agreed only when the side that did NOT offer it picks it. If the slots on the
        # table are the challenged team's own counter-offer, picking them here would schedule the
        # match with no word from the challenger (sn vs x1bot, 2026-10-06): the challenger picks.
        if ch.get("proposed_by") == ch["challenged_id"]:
            raise HTTPException(409, f"these are the times you offered — {ch['challenger']} picks one of them, or offers others")
        if not me:
            raise HTTPException(400, "no player identity on your account")
        mine = [s for s in (slots or []) if s in proposed and _is_future_slot(s)]
        if not mine:
            raise HTTPException(400, "pick at least one of the offered times that has not passed yet")
        picks = dict(ch["picks"] or {})
        picks[me] = mine
        members = list(ch["members"] or [])
        both = bool(members) and all(picks.get(m) for m in members)
        agreed = None
        if both:
            common = set(picks[members[0]])
            for m in members[1:]:
                common &= set(picks.get(m) or [])
            common = sorted(s for s in common if _is_future_slot(s))   # earliest FUTURE slot
            agreed = common[0] if common else None
        if agreed:
            cur.execute("""UPDATE ladder_challenges SET picks=%s, agreed_at=%s, status='scheduled' WHERE id=%s""",
                        (json.dumps(picks), agreed, challenge_id))
        else:
            cur.execute("UPDATE ladder_challenges SET picks=%s WHERE id=%s", (json.dumps(picks), challenge_id))
        cn, cp = _team_np(cur, ch["challenger_id"])
        dn, dp = _team_np(cur, ch["challenged_id"])
        a_lbl = f"**{cn}**" + (f" ({cp})" if cp else "")
        b_lbl = f"**{dn}**" + (f" ({dp})" if dp else "")
        no_common = both and not agreed
        waiting = [m for m in members if not picks.get(m)]
        conn.commit()
    try:
        import notify
        if agreed:
            notify.game_scheduled(cn, cp, dn, dp, agreed, None, challenge_id=challenge_id)
        elif no_common:
            notify.send(content=f"⚠️ {b_lbl}'s two players have no overlapping time among the offered slots — coordinate, or have {a_lbl} suggest different times.")
    except Exception:
        pass
    return {"challenge_id": challenge_id, "scheduled": bool(agreed), "agreed_at": agreed,
            "no_common": no_common, "waiting_on": waiting, "picks": picks}


@app.post("/api/ladder/challenge/{challenge_id}/withdraw")
def ladder_challenge_withdraw(challenge_id: int, authorization: str | None = Header(default=None)):
    """The CHALLENGER may withdraw their own challenge while it's still `open`
    (no time agreed yet). Frees both teams. The challenged team cannot withdraw —
    only the side that issued it. Once `scheduled`, it's locked (ask an admin to
    cancel). Admins may withdraw on a team's behalf."""
    import ladder as _ladder
    user = _current_user(authorization, required=True)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT c.challenger_id, c.challenged_id, c.status,
                              ca.name AS challenger, cd.name AS challenged
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id
                       WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] != "open":
            raise HTTPException(409, "this challenge is already scheduled or resolved — "
                                     "ask an admin to cancel it")
        # Only the challenger's roster (or an admin) may withdraw. The challenged
        # team is never allowed to — they can only play it or let it expire.
        if not _acts_for(cur, user, ch["challenger_id"], ch):
            if _player_side(cur, user, ch) == ch["challenged_id"]:
                raise HTTPException(403, f"only the challenging {_unit()} can withdraw a challenge")
            raise HTTPException(403, "only the challenger can withdraw this" if _duel() else "you must be on the challenging team to withdraw this")
        cur.execute("""UPDATE ladder_challenges SET status='cancelled', resolved_at=now()
                       WHERE id=%s AND status='open' RETURNING id""", (challenge_id,))
        row = cur.fetchone()
        cl_lbl = _team_label(cur, ch["challenger_id"])
        cd_lbl = _team_label(cur, ch["challenged_id"])
        conn.commit()
    if not row:
        raise HTTPException(409, "challenge is no longer open")
    try:
        import notify
        notify.challenge_withdrawn(cl_lbl, cd_lbl)
    except Exception:
        pass
    return {"challenge_id": challenge_id, "status": "cancelled"}


@app.post("/api/ladder/challenge/{challenge_id}/reschedule")
def ladder_challenge_reschedule(challenge_id: int, authorization: str | None = Header(default=None),
                                agreed_at: str | None = Body(default=None, embed=True),
                                server: str | None = Body(default=None, embed=True)):
    """Either side in the match (or an admin) changes when it's played.

    - With `agreed_at` (2026-09-30): the two sides have ALREADY agreed on a time, so
      set it directly — the match is scheduled on the spot, no propose/pick round.
      Works on a scheduled match (it moves) and on an open challenge (it locks in).
      The time must be in the future and inside the play-by deadline.
    - Without it: reopen a scheduled match for re-negotiation — clears the agreed
      time + offered slots and returns the challenge to the propose/pick flow.

    Posts a Discord notice (pinging both sides) either way."""
    import ladder as _ladder
    import notify
    user = _current_user(authorization, required=True)
    new_dt = None
    if agreed_at:
        try:
            new_dt = datetime.fromisoformat(str(agreed_at).replace("Z", "+00:00"))
            if new_dt.tzinfo is None:
                new_dt = new_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(400, "agreed_at must be an ISO-8601 time")
        if new_dt <= datetime.now(timezone.utc):
            raise HTTPException(400, "the agreed time has to be in the future")
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT c.status, c.challenger_id, c.challenged_id, c.deadline, c.server, c.agreed_at,
                              ca.name AS a, cd.name AS b, ca.members AS a_members, cd.members AS b_members
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if new_dt is None and ch["status"] != "scheduled":
            raise HTTPException(409, "only a scheduled match can be rescheduled")
        if new_dt is not None and ch["status"] not in ("scheduled", "open"):
            raise HTTPException(409, "this match is already resolved")
        on_team = _user_on_team(cur, user, ch["challenger_id"]) or _user_on_team(cur, user, ch["challenged_id"])
        if not on_team and not (user or {}).get("is_admin"):
            raise HTTPException(403, f"only a {notify.unit()} in this match can reschedule it")
        if new_dt is not None:
            dl = ch.get("deadline")
            if dl and new_dt > dl:
                raise HTTPException(400, "that time is after this match's play-by deadline "
                                         f"({dl.astimezone(timezone.utc).strftime('%b %d %H:%M')} UTC) — ask an admin for an extension first")
            was_scheduled = ch["status"] == "scheduled"
            new_server = (server or "").strip() or ch["server"]
            me = (user or {}).get("canonical_id")
            mover_id = (ch["challenger_id"] if me and me in (ch["a_members"] or []) else
                        ch["challenged_id"] if me and me in (ch["b_members"] or []) else None)
            mover = ch["a"] if mover_id == ch["challenger_id"] else ch["b"] if mover_id == ch["challenged_id"] else "an admin"
            if mover_id is not None or not (user or {}).get("is_admin"):
                # 2026-10-13: a player cannot set the time alone (x1bot vs sn). The new time goes on the
                # table as that side's offer, the old agreed time is off, and the other side picks it
                # (or offers another). Only an admin who is not playing in it sets a time directly
                # (2026-11-11: being an admin doesn't let a player skip the other side's pick).
                other_id = ch["challenged_id"] if mover_id == ch["challenger_id"] else ch["challenger_id"]
                cur.execute("""UPDATE ladder_challenges
                               SET agreed_at=NULL, server=%s, status='open', proposed=%s::jsonb, proposed_by=%s, proposed_at=now(),
                                   reminded_soon=FALSE, reminded_10m=FALSE, reminded_24h=FALSE,
                                   proposal_log = COALESCE(proposal_log, '[]'::jsonb) || %s::jsonb
                               WHERE id=%s""",
                            (new_server, json.dumps([new_dt.isoformat()]), mover_id,
                             json.dumps([{"at": datetime.now(timezone.utc).isoformat(), "by": mover_id,
                                          "slots": [new_dt.isoformat()], "agreed": False}]),
                             challenge_id))
                mv_lbl = _team_label(cur, mover_id) if mover_id else "an admin"
                ot_lbl = _team_label(cur, other_id)
                conn.commit()
                try:
                    old = f" {notify.ts(ch['agreed_at'].isoformat())} is off." if was_scheduled and ch.get("agreed_at") else ""
                    notify.send(content=f"🔄 {mv_lbl} proposes **{notify.when(new_dt.isoformat())}** — {ot_lbl}, accept it or offer another time.{old}"
                                        + notify.challenge_link(challenge_id, "Accept or counter"))
                except Exception:
                    pass
                return {"challenge_id": challenge_id, "status": "open", "offered": new_dt.isoformat(), "server": new_server,
                        "note": "offered to the other side; the match is scheduled once they pick it"}
            cur.execute("""UPDATE ladder_challenges
                           SET agreed_at=%s, server=%s, status='scheduled',
                               reminded_soon=FALSE, reminded_10m=FALSE, reminded_24h=FALSE,
                               proposal_log = COALESCE(proposal_log, '[]'::jsonb) || %s::jsonb
                           WHERE id=%s""",
                        (new_dt, new_server,
                         json.dumps([{"at": datetime.now(timezone.utc).isoformat(), "by": mover_id,
                                      "slots": [new_dt.isoformat()], "agreed": True}]),
                         challenge_id))
            cl_lbl = _team_label(cur, ch["challenger_id"])
            cd_lbl = _team_label(cur, ch["challenged_id"])
            cn, cp = _team_np(cur, ch["challenger_id"])
            dn, dp = _team_np(cur, ch["challenged_id"])
            conn.commit()
            try:
                if was_scheduled:
                    notify.match_rescheduled(cl_lbl, cd_lbl, new_dt.isoformat(), new_server,
                                             was=(ch["agreed_at"].isoformat() if ch.get("agreed_at") else None),
                                             challenge_id=challenge_id)
                else:
                    notify.game_scheduled(cn, cp, dn, dp, new_dt.isoformat(), new_server, challenge_id=challenge_id)
            except Exception:
                pass
            return {"challenge_id": challenge_id, "status": "scheduled",
                    "agreed_at": new_dt.isoformat(), "server": new_server}
        cur.execute("""UPDATE ladder_challenges
                       SET agreed_at=NULL, server=NULL, proposed='[]'::jsonb, proposed_by=NULL,
                           status='open', reminded_soon=FALSE, reminded_10m=FALSE, reminded_24h=FALSE
                       WHERE id=%s""", (challenge_id,))
        cl_lbl = _team_label(cur, ch["challenger_id"])
        cd_lbl = _team_label(cur, ch["challenged_id"])
        conn.commit()
    try:
        old = f"{notify.ts(ch['agreed_at'].isoformat())} is off" if ch.get("agreed_at") else "time cleared"
        notify.send(content=f"🔄 {cl_lbl} vs {cd_lbl} — {old}, new time coming." + notify.challenge_link(challenge_id, "Offer times"))
    except Exception:
        pass
    return {"challenge_id": challenge_id, "status": "open"}


def _detect_bo3(cur, a_roster, b_roster, agreed_at, deadline=None, created_at=None, ladder_id=None, challenge_id=None):
    """Find candidate hub games (in the ladder's match_mode — 2on2 for the 2v2
    ladder, 1on1 for the duel ladder) involving BOTH rosters around the
    scheduled time, then walk them in time order into the decisive set (first to
    wins_needed, 2 for a Bo3). Shared by the admin candidate-games view AND the
    cron auto-resolver so they always agree. Returns candidates (all, each
    tagged .suggested), the decisive set, the score, whether it's complete, and
    the last decisive game's time. `ladder_id` picks the shape; None = 2v2."""
    import ladder as _ladder
    shp = _ladder.shape(cur, ladder_id)
    mode, size, wins = shp["mode"], shp["team_size"], shp["wins_needed"]
    if not a_roster or not b_roster:
        return {"candidates": [], "decisive": [], "aw": 0, "bw": 0, "complete": False, "full_match": False,
                "last_played": None, "team_size": size, "wins_needed": wins}
    # Window: issued → 7 days after the scheduled slot (or the deadline), see
    # ladder.search_window. History: +30h tail (2026-07-30 Zero Day/Tardy Party
    # played 48h late), creation→deadline for never-scheduled challenges
    # (2026-08-02 Tardy Party/FIWN), and from creation for scheduled ones too
    # (2026-09-18 WoD/Habs played 3 days EARLY). The chronological walk still
    # takes the FIRST decisive games, so widening can't displace an earlier set.
    lo_dt, hi_dt = _ladder.search_window(agreed_at, deadline, created_at)
    lo, hi = lo_dt.isoformat(), hi_dt.isoformat()
    # Never count a game twice (already recorded for ANY match on this ladder), and never count
    # games an admin voided for this challenge (casual games, 2026-09-29 Bance/eValCat).
    exclude = set()
    cur.execute("SELECT hub_game_ids FROM ladder_matches WHERE (%s::bigint IS NULL OR ladder_id=%s)", (ladder_id, ladder_id))
    for r in cur.fetchall():
        exclude |= {int(g) for g in (r["hub_game_ids"] or [])}
    if challenge_id is not None:
        cur.execute("SELECT ignored_games FROM ladder_challenges WHERE id=%s", (challenge_id,))
        r = cur.fetchone()
        exclude |= {int(g) for g in ((r or {}).get("ignored_games") or [])}
    cur.execute("""SELECT mt.hub_game_id, mt.match_map, mt.match_date,
                          SUM(CASE WHEN p.canonical_id = ANY(%(a)s) THEN p.player_frags ELSE 0 END) AS a_frags,
                          SUM(CASE WHEN p.canonical_id = ANY(%(b)s) THEN p.player_frags ELSE 0 END) AS b_frags,
                          COUNT(DISTINCT p.canonical_id) FILTER (WHERE p.canonical_id = ANY(%(a)s)) AS a_n,
                          COUNT(DISTINCT p.canonical_id) FILTER (WHERE p.canonical_id = ANY(%(b)s)) AS b_n
                   FROM matches mt JOIN players p ON p.match_id = mt.match_id
                   WHERE mt.match_mode=%(mode)s AND mt.hub_game_id IS NOT NULL
                     AND mt.match_date > %(lo)s AND mt.match_date < %(hi)s
                   GROUP BY mt.hub_game_id, mt.match_map, mt.match_date
                   HAVING COUNT(*) FILTER (WHERE p.canonical_id = ANY(%(a)s)) >= 1
                      AND COUNT(*) FILTER (WHERE p.canonical_id = ANY(%(b)s)) >= 1
                   ORDER BY mt.match_date""",
                {"a": a_roster, "b": b_roster, "lo": lo, "hi": hi, "mode": mode})
    cands = []
    for r in cur.fetchall():
        if int(r["hub_game_id"]) in exclude:
            continue
        a, b = r["a_frags"] or 0, r["b_frags"] or 0
        an, bn = r["a_n"] or 0, r["b_n"] or 0
        # full = BOTH players of BOTH rosters matched in this game. If a roster
        # player's in-game name didn't canonicalize to their roster id, an/bn < 2
        # → that team's frags are undercounted → unsafe to auto-resolve (the
        # WoD/SD bug: wd.char→wdchar ≠ roster 'char', so char's frags vanished).
        cands.append({"hub_game_id": r["hub_game_id"], "map": r["match_map"],
                      "played_at": str(r["match_date"]), "a_frags": a, "b_frags": b,
                      "a_n": an, "b_n": bn, "full": an >= size and bn >= size,
                      "winner": "a" if a > b else "b" if b > a else "tie"})
    aw = bw = 0
    decisive = []
    done = False
    for c in cands:
        if done or c["winner"] == "tie":
            c["suggested"] = False
            continue
        c["suggested"] = True
        decisive.append(c)
        if c["winner"] == "a":
            aw += 1
        else:
            bw += 1
        if aw == wins or bw == wins:
            done = True
    # full_match = every decisive game had all 4 rostered players matched. Only
    # then is the frag count trustworthy enough to AUTO-resolve unattended.
    full_match = bool(decisive) and all(c["full"] for c in decisive)
    return {"candidates": cands, "decisive": decisive, "aw": aw, "bw": bw,
            "complete": done, "full_match": full_match,
            "last_played": decisive[-1]["played_at"] if decisive else None,
            "team_size": size, "wins_needed": wins}


@app.get("/api/admin/ladder/challenge/{challenge_id}/candidate-games")
def admin_ladder_candidate_games(challenge_id: int, authorization: str | None = Header(default=None)):
    """Ingested 2on2 hub games involving BOTH teams' rostered players, around the
    scheduled time — candidates for the admin to mark as the official Bo3 maps.
    There may be MORE than 3 (warmups, re-dos); the admin picks the decisive set
    and only those count toward results + stats."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT c.ladder_id, c.challenger_id, c.challenged_id, c.agreed_at, c.deadline, c.created_at,
                              ca.name AS a_name, cd.name AS b_name,
                              ca.members AS a_members, cd.members AS b_members
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        if not ch:
            raise HTTPException(404, "challenge not found")
        a_roster = list(ch["a_members"] or [])
        b_roster = list(ch["b_members"] or [])
        if not a_roster or not b_roster:
            return {"challenge_id": challenge_id, "candidates": [], "note": "rosters not fully linked yet"}
        det = _detect_bo3(cur, a_roster, b_roster, ch.get("agreed_at"), ch.get("deadline"), ch.get("created_at"), challenge_id=challenge_id, ladder_id=ch.get("ladder_id"))
    return {"challenge_id": challenge_id, "a_name": ch["a_name"], "b_name": ch["b_name"],
            "challenger_id": ch["challenger_id"], "challenged_id": ch["challenged_id"],
            "candidates": det["candidates"],
            "suggested_score": {"a": det["aw"], "b": det["bw"]},
            "suggested_complete": det["complete"],
            "full_match": det["full_match"]}


def _report_load_challenge(cur, challenge_id):
    cur.execute("""SELECT c.id, c.ladder_id, c.challenger_id, c.challenged_id, c.status,
                          c.agreed_at, c.deadline, c.created_at, c.flagged_review,
                          ca.members AS a_members, cd.members AS b_members
                   FROM ladder_challenges c
                   JOIN ladder_teams ca ON ca.id=c.challenger_id
                   JOIN ladder_teams cd ON cd.id=c.challenged_id WHERE c.id=%s""", (challenge_id,))
    return cur.fetchone()


def _report_user_side(cur, user, ch):
    """The reporter's team id (real membership beats admin), or None for a pure
    admin, or raises 403 for everyone else."""
    cid = user.get("canonical_id")
    if cid:
        if cid in (ch["a_members"] or []):
            return ch["challenger_id"]
        if cid in (ch["b_members"] or []):
            return ch["challenged_id"]
    if user.get("is_admin"):
        return None
    raise HTTPException(403, "only the two players in this match may report it" if _duel() else "only players on one of the two teams may report this match")


def _ingest_hub_games(game_ids=None, lo=None, hi=None, mode=None, names=None):
    """Pull hub games into DeepFrag right now instead of waiting for the 2-hourly sync
    (Peter, 2026-11-18: a reported match must record straight away). Either exact
    `game_ids`, or every `mode` game between `lo` and `hi` that has one of `names`
    (raw in-game names, lowercased) or a name DeepFrag has never seen. Skips games
    already ingested, then links canonical ids for any new names. Returns the ids pulled."""
    import sync as sync_mod
    params = {"select": "id,timestamp,mode,map,matchtag,server_hostname,demo_sha256,demo_source_url,players",
              "order": "timestamp.asc", "limit": 500}
    if game_ids:
        params["id"] = "in.(" + ",".join(str(int(g)) for g in game_ids) + ")"
    else:
        params["and"] = f"(timestamp.gt.{lo.isoformat()},timestamp.lt.{hi.isoformat()})"
        if mode:
            params["mode"] = f"eq.{mode}"
    try:
        r = sync_mod.SESSION.get(sync_mod.HUB_URL, params=params, headers=sync_mod.HUB_HEADERS, timeout=20)
        r.raise_for_status()
        games = [g for g in r.json() if g.get("demo_sha256")]
    except Exception:
        return []
    with pg() as conn:
        cur = conn.cursor()
        ids = [g["id"] for g in games]
        cur.execute("SELECT match_id FROM matches WHERE COALESCE(ktx_fetched::int, 0) <> 0 AND match_id = ANY(%s)", (ids,))
        have = {r["match_id"] for r in cur.fetchall()}
        games = [g for g in games if g["id"] not in have]
        if not game_ids and names is not None:
            import name_canon as NC
            cur.execute("SELECT raw_name FROM player_name_map")
            known = {NC.normalize(r["raw_name"]) for r in cur.fetchall()}
            want = {NC.normalize(n) for n in names}
            games = [g for g in games if any(NC.normalize(p.get("name") or "") in want
                                             or NC.normalize(p.get("name") or "") not in known
                                             for p in g.get("players") or [])]
        pulled = []
        for g in games[:40]:
            try:
                sync_mod.insert_match(conn, g, sync_mod.fetch_ktx(g["demo_sha256"]))
                conn.commit()
                pulled.append(g["id"])
            except Exception:
                conn.rollback()
        if pulled:
            try:
                _canonicalize_incremental(conn)
            except Exception:
                conn.rollback()
    return pulled


def _roster_raw_names(cur, rosters):
    cur.execute("SELECT raw_name FROM player_name_map WHERE canonical_id = ANY(%s)", (list(rosters),))
    return [r["raw_name"] for r in cur.fetchall()]


def _try_report_games(cur, ch, game_ids, reporter):
    """Validate reporter-submitted hub games through the SAME gates as
    auto-resolve and record the match if they pass. Never trusts the reporter:
    winner comes from frags, rosters must fully match, games must sit inside
    the challenge's life. Returns (outcome, payload):
      recorded — match written, movement applied, Discord posted
      flagged  — complete series but rosters didn't fully match → admin review
      pending  — some games not ingested yet (retry from the tick)
    Raises HTTPException for reporter-fixable input problems."""
    import ladder as _ladder
    shp = _ladder.shape(cur, ch.get("ladder_id"))
    _notify_route(cur, ladder_id=ch.get("ladder_id"))
    mode, size, wins = shp["mode"], shp["team_size"], shp["wins_needed"]
    a_roster = list(ch["a_members"] or [])
    b_roster = list(ch["b_members"] or [])
    if not a_roster or not b_roster:
        raise HTTPException(409, "both rosters must be linked before reporting")
    cur.execute("""SELECT mt.hub_game_id, mt.match_map, mt.match_date,
                          SUM(CASE WHEN p.canonical_id = ANY(%(a)s) THEN p.player_frags ELSE 0 END) AS a_frags,
                          SUM(CASE WHEN p.canonical_id = ANY(%(b)s) THEN p.player_frags ELSE 0 END) AS b_frags,
                          COUNT(DISTINCT p.canonical_id) FILTER (WHERE p.canonical_id = ANY(%(a)s)) AS a_n,
                          COUNT(DISTINCT p.canonical_id) FILTER (WHERE p.canonical_id = ANY(%(b)s)) AS b_n
                   FROM matches mt JOIN players p ON p.match_id = mt.match_id
                   WHERE mt.match_mode=%(mode)s AND mt.hub_game_id = ANY(%(ids)s)
                   GROUP BY mt.hub_game_id, mt.match_map, mt.match_date""",
                {"a": a_roster, "b": b_roster, "ids": list(game_ids), "mode": mode})
    rows = {int(r["hub_game_id"]): r for r in cur.fetchall()}
    missing = [g for g in game_ids if int(g) not in rows]
    if missing:
        return "pending", {"missing": missing}
    # Reuse guard: a hub game can only ever count toward ONE recorded ladder
    # match. This (plus full-roster matching) is the real integrity anchor, so
    # the time window below can stay generous.
    cur.execute("SELECT hub_game_ids FROM ladder_matches WHERE ladder_id=%s", (ch["ladder_id"],))
    used = {int(g) for r2 in cur.fetchall() for g in (r2["hub_game_ids"] or [])}
    dup = sorted(int(g) for g in game_ids if int(g) in used)
    if dup:
        raise HTTPException(400, f"game(s) {dup} already count toward a recorded ladder match")
    # Window: generous by design — manual reporting exists precisely for
    # matches played off-schedule (before the challenge was filed, or past the
    # deadline). 14 days of slack each way; identity comes from the reuse
    # guard + exact game ids + full rosters, not the clock. (2026-08-26:
    # Tardy Party vs $$$ played first and filed the challenge after — the old
    # created_at-6h floor rejected legit games.)
    lo = ch["created_at"] - timedelta(days=14) if ch.get("created_at") else None
    hi = (ch["deadline"] + timedelta(days=14)) if ch.get("deadline") else None
    ordered = sorted(rows.values(), key=lambda r: str(r["match_date"]))
    for r in ordered:
        try:
            d = datetime.fromisoformat(str(r["match_date"]).replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if (lo and d < lo) or (hi and d > hi):
            raise HTTPException(400, f"game {r['hub_game_id']} ({r['match_map']}) was played more than "
                                     f"two weeks outside this challenge's window — check the game IDs")
    # Chronological first-to-2 walk over ONLY the submitted games.
    aw = bw = 0
    decisive = []
    for r in ordered:
        a, b = r["a_frags"] or 0, r["b_frags"] or 0
        if aw == wins or bw == wins or a == b:
            continue
        decisive.append(r)
        if a > b:
            aw += 1
        else:
            bw += 1
    if aw < wins and bw < wins:
        raise HTTPException(400, f"these games only score {aw}-{bw} — a best-of needs a winner with {wins}. "
                                 f"Add the missing game ID.")
    full = all((r["a_n"] or 0) >= size and (r["b_n"] or 0) >= size for r in decisive)
    if not full:
        bad = [f"{r['match_map']} (matched {r['a_n']}v{r['b_n']})" for r in decisive
               if (r["a_n"] or 0) < size or (r["b_n"] or 0) < size]
        if not ch.get("flagged_review"):
            try:
                import notify
                notify.send(content=(f"🚩 **Match report needs review** — {_team_label(cur, ch['challenger_id'])} vs "
                                     f"{_team_label(cur, ch['challenged_id'])}: {reporter or 'a player'} reported games "
                                     f"{[int(g) for g in game_ids]}, but not all {2*size} rostered players matched in: "
                                     f"{', '.join(bad)} (name not linked, or a stand-in played). Nothing recorded — "
                                     f"admins please review."))
            except Exception:
                pass
            cur.execute("UPDATE ladder_challenges SET flagged_review=TRUE WHERE id=%s", (ch["id"],))
        return "flagged", {"bad": bad}
    # All gates passed — record exactly like auto-resolve.
    import ladder as _ladder
    maps = [{"map": r["match_map"], "a_frags": r["a_frags"], "b_frags": r["b_frags"],
             "hub_game_id": int(r["hub_game_id"])} for r in decisive]
    winner_id = ch["challenger_id"] if aw > bw else ch["challenged_id"]
    hub_ids = [m["hub_game_id"] for m in maps]
    cur.execute("SELECT max(match_date) AS m FROM matches WHERE hub_game_id = ANY(%s)", (hub_ids,))
    mm = cur.fetchone()
    pa = mm["m"] if mm and mm["m"] else None
    cur.execute("""INSERT INTO ladder_matches
                   (ladder_id, challenge_id, team_a_id, team_b_id, maps, score_a, score_b, winner_id, hub_game_ids, played_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, COALESCE(%s::timestamptz, now())) RETURNING id""",
                (ch["ladder_id"], ch["id"], ch["challenger_id"], ch["challenged_id"],
                 json.dumps(maps), aw, bw, winner_id, json.dumps(hub_ids), pa))
    match_id = cur.fetchone()["id"]
    moves = {}
    if winner_id == ch["challenger_id"]:
        moves = _ladder.apply_win(cur, ch["ladder_id"], ch["challenger_id"], ch["challenged_id"], match_id)
    cur.execute("UPDATE ladder_challenges SET status='played', resolved_at=now(), flagged_review=FALSE WHERE id=%s",
                (ch["id"],))
    _notify_result(cur, ch["challenger_id"], ch["challenged_id"], winner_id, maps, aw, bw, moves, match_id=match_id)
    return "recorded", {"match_id": match_id, "winner_id": winner_id, "score": f"{aw}-{bw}", "moves": moves}


@app.post("/api/admin/hub/ingest")
def admin_hub_ingest(authorization: str | None = Header(default=None),
                     game_ids: list = Body(..., embed=True)):
    """Pull specific hub games into DeepFrag now (no waiting for the 2-hourly sync). Ladder-admin."""
    _check_ladder_admin(authorization)
    ids = [int(g) for g in game_ids][:40]
    pulled = _ingest_hub_games(game_ids=ids)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT match_id FROM matches WHERE match_id = ANY(%s)", (ids,))
        have = {r["match_id"] for r in cur.fetchall()}
    return {"pulled": pulled, "in_deepfrag": sorted(have), "not_on_hub_yet": [g for g in ids if g not in have]}


@app.post("/api/ladder/challenge/{challenge_id}/report")
def ladder_challenge_report(challenge_id: int, authorization: str | None = Header(default=None),
                            game_ids: list = Body(..., embed=True)):
    """Player self-service 'Report match' (2026-08-02): submit the hub game IDs
    of a played bo3 (2 required, 3rd for a full series). Validated through the
    same gates as auto-resolve — recorded if clean, flagged to admins if the
    rosters don't fully match, queued if the games aren't ingested yet."""
    import ladder as _ladder
    user = _current_user(authorization, required=True)
    try:
        ids = []
        for g in (game_ids or []):
            gi = int(g)
            if gi not in ids:
                ids.append(gi)
    except (TypeError, ValueError):
        raise HTTPException(400, "game_ids must be numbers (the gameId from the hub URL)")
    if not (2 <= len(ids) <= 3):
        raise HTTPException(400, "submit 2 game IDs (or 3 for a full series)")
    # Pull any of these games DeepFrag doesn't have yet straight from the hub, so the
    # report records now instead of waiting for the next sync.
    _ingest_hub_games(game_ids=ids)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        ch = _report_load_challenge(cur, challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] not in ("open", "scheduled"):
            raise HTTPException(409, "challenge is already resolved")
        _report_user_side(cur, user, ch)
        reporter = user.get("canonical_id") or user.get("username") or "admin"
        outcome, payload = _try_report_games(cur, ch, ids, reporter)
        # One live report row per challenge: replace any prior pending row.
        cur.execute("UPDATE ladder_match_reports SET status='cancelled', resolved_at=now() "
                    "WHERE challenge_id=%s AND status='pending'", (challenge_id,))
        cur.execute("""INSERT INTO ladder_match_reports (challenge_id, reporter, game_ids, status, resolved_at)
                       VALUES (%s,%s,%s,%s, CASE WHEN %s='pending' THEN NULL ELSE now() END)""",
                    (challenge_id, reporter, json.dumps(ids), outcome, outcome))
        conn.commit()
    return {"challenge_id": challenge_id, "outcome": outcome, **payload}


@app.post("/api/ladder/challenge/{challenge_id}/report-search")
def ladder_challenge_report_search(challenge_id: int, authorization: str | None = Header(default=None),
                                   start_time: str = Body(..., embed=True)):
    """Find-by-time helper for the Report modal: given a rough match start, look
    for candidate games ±(2h back / 8h forward) between the two rosters. The
    player confirms in the UI; submission still goes through /report."""
    import ladder as _ladder
    user = _current_user(authorization, required=True)
    try:
        anchor = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)
    except Exception:
        raise HTTPException(400, "start_time must be an ISO timestamp")
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        ch = _report_load_challenge(cur, challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] not in ("open", "scheduled"):
            raise HTTPException(409, "challenge is already resolved")
        _report_user_side(cur, user, ch)
        names = _roster_raw_names(cur, list(ch["a_members"] or []) + list(ch["b_members"] or []))
        mode = _ladder.shape(cur, ch.get("ladder_id"))["mode"]
    # Games from the last couple of hours may not be synced yet: pull the window from the hub first.
    _ingest_hub_games(lo=anchor - timedelta(hours=2), hi=anchor + timedelta(hours=8), mode=mode, names=names)
    with pg() as conn:
        cur = conn.cursor()
        # Reuse the open-challenge window branch: created_at→deadline become our
        # explicit search bounds.
        det = _detect_bo3(cur, list(ch["a_members"] or []), list(ch["b_members"] or []),
                          None, anchor + timedelta(hours=8), anchor - timedelta(hours=2), challenge_id=ch["id"], ladder_id=ch.get("ladder_id"))
    return {"challenge_id": challenge_id,
            "candidates": det["candidates"],
            "suggested_score": {"a": det["aw"], "b": det["bw"]},
            "suggested_complete": det["complete"],
            "full_match": det["full_match"]}


@app.post("/api/admin/ladder/challenge/{challenge_id}/result")
def admin_ladder_result(challenge_id: int, authorization: str | None = Header(default=None),
                        winner_id: int = Body(..., embed=True),
                        maps: list = Body(default=[], embed=True),
                        score_a: int = Body(default=None, embed=True),
                        score_b: int = Body(default=None, embed=True),
                        walkover: bool = Body(default=False, embed=True)):
    """Admin records a played challenge: writes the match, applies ladder
    movement (challenger win → climb; challenged win → no movement), and
    resolves the challenge. hub_game_ids are pulled from the maps payload.
    walkover=true (2026-10-09): the other side could not or would not play. Same
    movement as a result, but the match carries no score or maps, counts as a
    walkover rather than a win/loss in records, and is announced as one."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        _notify_route(cur, challenge_id=challenge_id)   # result post goes to this ladder's channel
        cur.execute("SELECT * FROM ladder_challenges WHERE id=%s", (challenge_id,))
        ch = cur.fetchone()
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] in ("played", "forfeited"):
            raise HTTPException(409, "challenge already resolved")
        if winner_id not in (ch["challenger_id"], ch["challenged_id"]):
            raise HTTPException(400, "winner must be one of the two teams")
        if walkover:
            maps, score_a, score_b = [], None, None
        hub_ids = [m.get("hub_game_id") for m in maps if m.get("hub_game_id")]
        # played_at = when the LAST counted game actually ended (drives the loss
        # cooldown), not when the admin got around to reporting it. Falls back to
        # now() if no hub games are linked.
        played_at = None
        if hub_ids:
            cur.execute("SELECT max(match_date) AS m FROM matches WHERE hub_game_id = ANY(%s)", (hub_ids,))
            mr = cur.fetchone()
            played_at = mr["m"] if mr and mr["m"] else None
        cur.execute("""INSERT INTO ladder_matches
                       (ladder_id, challenge_id, team_a_id, team_b_id, maps, score_a, score_b, winner_id, hub_game_ids, played_at, walkover)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, COALESCE(%s::timestamptz, now()), %s) RETURNING id""",
                    (ch["ladder_id"], challenge_id, ch["challenger_id"], ch["challenged_id"],
                     json.dumps(maps), score_a, score_b, winner_id, json.dumps(hub_ids), played_at, bool(walkover)))
        match_id = cur.fetchone()["id"]
        moves = {}
        if winner_id == ch["challenger_id"]:
            moves = _ladder.apply_win(cur, ch["ladder_id"], ch["challenger_id"], ch["challenged_id"], match_id)
        # challenged win → ranks unchanged (challenger simply failed to climb)
        cur.execute("UPDATE ladder_challenges SET status='played', resolved_at=now() WHERE id=%s", (challenge_id,))
        _notify_result(cur, ch["challenger_id"], ch["challenged_id"], winner_id, maps, score_a, score_b, moves, match_id=match_id,
                       walkover=bool(walkover))
        conn.commit()
    return {"match_id": match_id, "winner_id": winner_id, "moves": moves, "walkover": bool(walkover)}


@app.post("/api/admin/ladder/challenge/{challenge_id}/reresolve")
def admin_ladder_reresolve(challenge_id: int, authorization: str | None = Header(default=None)):
    """Fix a mis-resolved challenge in place. Reverses the existing match's ladder
    movement (restoring each touched team's pre-match rung), deletes the old match,
    re-detects the decisive Bo3 with the CURRENT rosters, and re-records + re-applies
    movement. Use after correcting a roster (e.g. the WoD/SD wd.char→wdchar fix).
    Refuses if the corrected detection isn't a complete, fully-matched Bo3."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT c.id, c.ladder_id, c.challenger_id, c.challenged_id, c.agreed_at,
                              c.deadline, c.created_at,
                              ca.members AS a_members, cd.members AS b_members
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        det = _detect_bo3(cur, list(ch["a_members"] or []), list(ch["b_members"] or []), ch.get("agreed_at"), ch.get("deadline"), ch.get("created_at"),
                          challenge_id=ch["id"], ladder_id=ch.get("ladder_id"))
        if not det["complete"]:
            raise HTTPException(409, "corrected detection is not a complete Bo3 — fix rosters first")
        if not det.get("full_match"):
            bad = [f"{d['map']} ({d['a_n']}v{d['b_n']})" for d in det["decisive"] if not d["full"]]
            raise HTTPException(409, f"not all {2*det.get('team_size', 2)} players match in: {', '.join(bad)} — fix the roster id, then re-resolve")
        # Reverse the old match's standings: restore each moved team's pre-match rung.
        cur.execute("SELECT id FROM ladder_matches WHERE challenge_id=%s ORDER BY id DESC LIMIT 1", (challenge_id,))
        old = cur.fetchone()
        if old:
            cur.execute("""SELECT team_id, from_rung FROM ladder_movements
                           WHERE match_id=%s AND from_rung IS NOT NULL ORDER BY id DESC""", (old["id"],))
            for mv in cur.fetchall():
                cur.execute("UPDATE ladder_teams SET rung=%s WHERE id=%s", (mv["from_rung"], mv["team_id"]))
            cur.execute("DELETE FROM ladder_movements WHERE match_id=%s", (old["id"],))
            cur.execute("DELETE FROM ladder_matches WHERE id=%s", (old["id"],))
        # Re-record from the corrected decisive set.
        maps = [{"map": d["map"], "a_frags": d["a_frags"], "b_frags": d["b_frags"],
                 "hub_game_id": d["hub_game_id"]} for d in det["decisive"]]
        aw, bw = det["aw"], det["bw"]
        winner_id = ch["challenger_id"] if aw > bw else ch["challenged_id"]
        loser_id = ch["challenged_id"] if winner_id == ch["challenger_id"] else ch["challenger_id"]
        hub_ids = [m["hub_game_id"] for m in maps if m.get("hub_game_id")]
        pa = None
        if hub_ids:
            cur.execute("SELECT max(match_date) AS m FROM matches WHERE hub_game_id = ANY(%s)",
                        ([int(x) for x in hub_ids],))
            mm = cur.fetchone(); pa = mm["m"] if mm and mm["m"] else None
        cur.execute("""INSERT INTO ladder_matches
                       (ladder_id, challenge_id, team_a_id, team_b_id, maps, score_a, score_b, winner_id, hub_game_ids, played_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, COALESCE(%s::timestamptz, now())) RETURNING id""",
                    (ch["ladder_id"], challenge_id, ch["challenger_id"], ch["challenged_id"],
                     json.dumps(maps), aw, bw, winner_id, json.dumps(hub_ids), pa))
        match_id = cur.fetchone()["id"]
        moves = {}
        if winner_id == ch["challenger_id"]:
            moves = _ladder.apply_win(cur, ch["ladder_id"], ch["challenger_id"], ch["challenged_id"], match_id)
        cur.execute("UPDATE ladder_challenges SET status='played', resolved_at=now(), flagged_review=FALSE WHERE id=%s", (challenge_id,))
        try:
            import notify
            notify.send(content="🛠️ **Result corrected** (re-resolved after a roster fix).")
        except Exception:
            pass
        _notify_result(cur, ch["challenger_id"], ch["challenged_id"], winner_id, maps, aw, bw, moves, match_id=match_id)
        conn.commit()
    return {"match_id": match_id, "winner_id": winner_id, "score": f"{aw}-{bw}", "moves": moves}


@app.post("/api/admin/ladder/match/{match_id}/repost-report")
def admin_ladder_repost_report(match_id: int, authorization: str | None = Header(default=None)):
    """Re-post a match's Discord result in the winner-first, team-grouped format
    (a preview / re-send; changes no data). Ladder-admin."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT team_a_id, team_b_id, winner_id, maps, score_a, score_b, ladder_id FROM ladder_matches WHERE id=%s", (match_id,))
        m = cur.fetchone()
        if not m:
            raise HTTPException(404, "match not found")
        _notify_route(cur, ladder_id=m["ladder_id"])   # re-post lands in this ladder's channel
        _notify_result(cur, m["team_a_id"], m["team_b_id"], m["winner_id"],
                       list(m["maps"] or []), m["score_a"], m["score_b"], {}, match_id=match_id, preview=True)
    return {"reposted": match_id, "winner_id": m["winner_id"]}


@app.post("/api/admin/ladder/match/{match_id}/recompute")
def admin_ladder_match_recompute(match_id: int, authorization: str | None = Header(default=None)):
    """Re-derive a stored match's per-map frags from its hub_game_ids using the two
    teams' current rosters (canonical_id match) — fixes results where a player's
    frags were dropped because an alias was missing at submit time (e.g. Venator
    not yet linked to Nico). Updates maps a_frags/b_frags + Bo3 score; winner_id
    is NOT changed (Bo3 game-wins are unaffected by a missing teammate's frags,
    and we don't want to silently flip a recorded outcome)."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, team_a_id, team_b_id, maps, winner_id FROM ladder_matches WHERE id=%s", (match_id,))
        m = cur.fetchone()
        if not m:
            raise HTTPException(404, "match not found")
        cur.execute("SELECT id, members FROM ladder_teams WHERE id = ANY(%s)", ([m["team_a_id"], m["team_b_id"]],))
        rost = {r["id"]: list(r["members"] or []) for r in cur.fetchall()}
        a_ros, b_ros = rost.get(m["team_a_id"], []), rost.get(m["team_b_id"], [])
        maps = m["maps"] if isinstance(m["maps"], list) else json.loads(m["maps"])
        new_maps, aw, bw, changed = [], 0, 0, []
        for mp in maps:
            gid = mp.get("hub_game_id")
            af, bf = mp.get("a_frags"), mp.get("b_frags")
            if gid and a_ros and b_ros:
                cur.execute("""SELECT
                        SUM(CASE WHEN p.canonical_id = ANY(%(a)s) THEN p.player_frags ELSE 0 END) AS a,
                        SUM(CASE WHEN p.canonical_id = ANY(%(b)s) THEN p.player_frags ELSE 0 END) AS b
                    FROM matches mt JOIN players p ON p.match_id = mt.match_id
                    WHERE mt.hub_game_id = %(g)s""", {"a": a_ros, "b": b_ros, "g": gid})
                r = cur.fetchone()
                naf, nbf = int(r["a"] or 0), int(r["b"] or 0)
                if (naf, nbf) != (af, bf):
                    changed.append({"map": mp.get("map"), "from": [af, bf], "to": [naf, nbf]})
                af, bf = naf, nbf
            mp2 = dict(mp); mp2["a_frags"], mp2["b_frags"] = af, bf
            new_maps.append(mp2)
            if af is not None and bf is not None:
                if af > bf: aw += 1
                elif bf > af: bw += 1
        cur.execute("UPDATE ladder_matches SET maps=%s, score_a=%s, score_b=%s WHERE id=%s",
                    (json.dumps(new_maps), aw, bw, match_id))
        conn.commit()
    return {"match_id": match_id, "score": [aw, bw], "winner_id": m["winner_id"],
            "changed": changed, "maps": new_maps}


@app.post("/api/admin/ladder/match/{match_id}/void")
def admin_ladder_match_void(match_id: int, authorization: str | None = Header(default=None),
                            reason: str | None = Body(default=None, embed=True),
                            notify_discord: bool = Body(default=True, embed=True)):
    """Void a recorded result that was NOT the ladder match (casual games the resolver picked
    up — Bance/eValCat 2026-09-29): restore both sides' pre-match rungs, delete the match and
    its movements, put the challenge back on the board (scheduled if its agreed time is still
    ahead, else open), and remember the games so the resolver never counts them again for that
    challenge. The loss cooldown clears with the match. Ladder-admin."""
    import ladder as _ladder
    import notify
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT id, ladder_id, challenge_id, team_a_id, team_b_id, hub_game_ids, played_at
                       FROM ladder_matches WHERE id=%s""", (match_id,))
        m = cur.fetchone()
        if not m:
            raise HTTPException(404, "match not found")
        _notify_route(cur, ladder_id=m["ladder_id"])
        cur.execute("SELECT team_id, from_rung FROM ladder_movements WHERE match_id=%s AND from_rung IS NOT NULL", (match_id,))
        reverted = [dict(r) for r in cur.fetchall()]
        for r in reverted:
            cur.execute("UPDATE ladder_teams SET rung=%s WHERE id=%s", (r["from_rung"], r["team_id"]))
        cur.execute("DELETE FROM ladder_movements WHERE match_id=%s", (match_id,))
        cur.execute("DELETE FROM ladder_matches WHERE id=%s", (match_id,))
        games = [int(g) for g in (m["hub_game_ids"] or [])]
        status = None
        if m["challenge_id"]:
            cur.execute("""UPDATE ladder_challenges
                           SET status = CASE WHEN agreed_at IS NOT NULL AND agreed_at > now() THEN 'scheduled' ELSE 'open' END,
                               resolved_at = NULL, flagged_review = FALSE,
                               ignored_games = COALESCE(ignored_games, '[]'::jsonb) || %s::jsonb
                           WHERE id=%s RETURNING status""", (json.dumps(games), m["challenge_id"]))
            row = cur.fetchone(); status = row and row["status"]
        a_lbl, b_lbl = _team_label(cur, m["team_a_id"]), _team_label(cur, m["team_b_id"])
        conn.commit()
    if notify_discord:
        try:
            when = notify.ts(m["played_at"].isoformat(), "f") if m.get("played_at") else "recently"
            notify.send(content=(f"↩️ **Result voided** — the games between {a_lbl} and {b_lbl} ({when}) were casual, not the ladder match"
                                 + (f": {reason}" if reason else ".") + " Standings restored"
                                 + ("; the challenge is back on the board." if status else ".")))
        except Exception:
            pass
    return {"voided_match": match_id, "challenge_id": m["challenge_id"], "challenge_status": status,
            "ignored_games": games, "rungs_restored": reverted}


@app.post("/api/admin/ladder/match/{match_id}/delete")
def admin_ladder_match_delete(match_id: int, authorization: str | None = Header(default=None),
                              reverse_movement: bool = Body(False, embed=True)):
    """Delete a recorded ladder match (e.g. a duplicate left by a double-resolve).
    Removes the match row + its ladder_movements rows. Team W/L and map/player
    stats are derived from ladder_matches, so they de-duplicate automatically;
    enhanced stats are keyed by hub_game_id (shared/deduped) so they're untouched.
    reverse_movement=true also restores the two teams' pre-match rungs — default
    false, for removing a duplicate when the standings are already correct."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT id, winner_id, score_a, score_b FROM ladder_matches WHERE id=%s", (match_id,))
        m = cur.fetchone()
        if not m:
            raise HTTPException(404, "match not found")
        if reverse_movement:
            cur.execute("SELECT team_id, from_rung FROM ladder_movements WHERE match_id=%s AND from_rung IS NOT NULL", (match_id,))
            for r in cur.fetchall():
                cur.execute("UPDATE ladder_teams SET rung=%s WHERE id=%s", (r["from_rung"], r["team_id"]))
        cur.execute("DELETE FROM ladder_movements WHERE match_id=%s", (match_id,))
        cur.execute("DELETE FROM ladder_matches WHERE id=%s", (match_id,))
        conn.commit()
    return {"deleted_match": match_id, "reverted": reverse_movement,
            "winner_id": m["winner_id"], "score": [m["score_a"], m["score_b"]]}


@app.post("/api/admin/ladder/team/{team_id}/rename")
def admin_ladder_team_rename(team_id: int, authorization: str | None = Header(default=None),
                             name: str = Body(..., embed=True)):
    """Set a ladder team's display name — e.g. strip a stray 👑 baked into the name
    that collides with the KOTH-leader crown the UI draws on rung 1. Ladder-admin."""
    _check_ladder_admin(authorization)
    name = (name or "").strip()
    if not name:
        raise HTTPException(400, "name required")
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE ladder_teams SET name=%s WHERE id=%s RETURNING id, name", (name, team_id))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "team not found")
        conn.commit()
    return {"team_id": team_id, "name": row["name"]}


@app.post("/api/admin/notify")
def admin_notify(authorization: str | None = Header(default=None),
                 content: str = Body(..., embed=True),
                 ladder_id: int | None = Body(default=None, embed=True)):
    """Admin: post a plain message to a ladder's Discord channel. `ladder_id` picks the
    channel (1v1 → DISCORD_WEBHOOK_URL_1V1); omitted = the default channel. For
    corrections / announcements that aren't tied to an auto-fired event."""
    _check_ladder_admin(authorization)
    import notify
    if ladder_id is not None:
        with pg() as conn:
            _notify_route(conn.cursor(), ladder_id=ladder_id)
    else:
        notify.set_route(None)
    ok = notify.send(content=content)
    return {"sent": ok, "message_id": notify.last_message_id() or None}


@app.post("/api/admin/notify/edit")
def admin_notify_edit(authorization: str | None = Header(default=None),
                      message_id: str = Body(..., embed=True),
                      content: str = Body(..., embed=True),
                      ladder_id: int | None = Body(default=None, embed=True)):
    """Admin: edit an earlier webhook post (its message_id comes back from /api/admin/notify)."""
    _check_ladder_admin(authorization)
    import notify
    if ladder_id is not None:
        with pg() as conn:
            _notify_route(conn.cursor(), ladder_id=ladder_id)
    else:
        notify.set_route(None)
    return {"edited": notify.edit(str(message_id), content)}


@app.post("/api/admin/players/{canonical_id}/unrated")
def admin_set_unrated(canonical_id: str, authorization: str | None = Header(default=None),
                      enabled: bool = Body(..., embed=True)):
    """Admin: flag a player as UNRATED — they get no published OpenSkill rating/
    division/ranking, but their raw game stats + team stats are untouched, and
    their games still count toward opponents' ratings. Reversible: set enabled
    false + rerate. When enabling, also deletes any existing rating rows so they
    drop out immediately (rate.py keeps skipping them while flagged)."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("ALTER TABLE players_canonical ADD COLUMN IF NOT EXISTS unrated BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("SELECT canonical_id FROM players_canonical WHERE canonical_id=%s", (canonical_id,))
        if not cur.fetchone():
            raise HTTPException(404, "no such player")
        cur.execute("UPDATE players_canonical SET unrated=%s WHERE canonical_id=%s", (bool(enabled), canonical_id))
        deleted = {"ratings": 0, "rating_history": 0}
        if enabled:
            cur.execute("DELETE FROM ratings WHERE canonical_id=%s", (canonical_id,))
            deleted["ratings"] = cur.rowcount
            cur.execute("DELETE FROM rating_history WHERE canonical_id=%s", (canonical_id,))
            deleted["rating_history"] = cur.rowcount
        conn.commit()
    return {"canonical_id": canonical_id, "unrated": bool(enabled), "deleted": deleted}


@app.post("/api/admin/ladder/player/{canonical_id}/auto-schedule")
def admin_set_player_auto_schedule(canonical_id: str, authorization: str | None = Header(default=None),
                                   enabled: bool = Body(..., embed=True)):
    """Admin: toggle a player's ladder auto-schedule flag (stored on their weekly
    availability). The player must already have availability set — auto-schedule
    derives their match times from it."""
    _check_ladder_admin(authorization)
    import auth as A
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("SELECT discord_id, availability FROM users WHERE canonical_id=%s", (canonical_id,))
        u = cur.fetchone()
        if not u:
            raise HTTPException(404, "no linked user for that player")
        blob = dict(u["availability"] or {})
        if not blob.get("slots"):
            raise HTTPException(400, "player has no weekly availability set yet — they must set it first")
        blob["auto_schedule"] = bool(enabled)
        cur.execute("UPDATE users SET availability=%s WHERE discord_id=%s", (json.dumps(blob), u["discord_id"]))
        conn.commit()
    return {"canonical_id": canonical_id, "auto_schedule": bool(enabled)}


@app.post("/api/admin/ladder/challenge/{challenge_id}/cancel")
def admin_ladder_cancel(challenge_id: int, authorization: str | None = Header(default=None)):
    """Cancel a challenge (ladder-admin) — no ladder movement, just clears it so
    the teams are free again. For mistakes / restarting a matchup."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        _notify_route(cur, challenge_id=challenge_id)   # the post goes to this ladder's channel
        cur.execute("UPDATE ladder_challenges SET status='cancelled', resolved_at=now() "
                    "WHERE id=%s AND status IN ('open','scheduled') RETURNING id, challenger_id, challenged_id", (challenge_id,))
        row = cur.fetchone()
        if row:
            cl_lbl = _team_label(cur, row["challenger_id"])
            cd_lbl = _team_label(cur, row["challenged_id"])
        conn.commit()
    if not row:
        raise HTTPException(404, "no open challenge with that id")
    # 2026-10-30 (Peter): cancels were silent, so the two sides never heard they were free
    try:
        import notify
        notify.challenge_cancelled(cl_lbl, cd_lbl)
    except Exception:
        pass
    return {"challenge_id": challenge_id, "status": "cancelled"}


@app.post("/api/admin/ladder/challenge/{challenge_id}/reschedule")
def admin_ladder_reschedule(challenge_id: int, authorization: str | None = Header(default=None),
                            slot: str = Body(..., embed=True),
                            server: str | None = Body(default=None, embed=True)):
    """Move an already-scheduled match to a new time (and optionally change the
    server). Resets the reminder flags so the 1h/10m pings re-fire for the new
    time, and posts an updated message to Discord."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    try:
        dt = datetime.fromisoformat(slot.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        raise HTTPException(400, "bad time — expected an ISO-8601 instant")
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT c.status, c.server, c.agreed_at, c.challenger_id, c.challenged_id,
                              ca.name AS a, cd.name AS b
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        # 2026-12-17 (Cronus vs Nemesis): an open challenge can be given its time here too — the
        # admin's word that both sides agreed, for when the agreement was made outside the site.
        if ch["status"] not in ("open", "scheduled"):
            raise HTTPException(409, "only an open or scheduled match can be given a time")
        was_open = ch["status"] == "open"
        new_server = (server or "").strip() or ch["server"]
        cur.execute("""UPDATE ladder_challenges
                       SET agreed_at=%s, server=%s, status='scheduled',
                           reminded_soon=FALSE, reminded_10m=FALSE, reminded_24h=FALSE
                       WHERE id=%s""", (dt, new_server, challenge_id))
        cl_lbl = _team_label(cur, ch["challenger_id"])
        cd_lbl = _team_label(cur, ch["challenged_id"])
        cn, cp = _team_np(cur, ch["challenger_id"])
        dn, dp = _team_np(cur, ch["challenged_id"])
        conn.commit()
    if was_open:
        try:
            import notify
            notify.game_scheduled(cn, cp, dn, dp, dt.isoformat(), new_server, challenge_id=challenge_id)
        except Exception:
            pass
        return {"challenge_id": challenge_id, "agreed_at": dt.isoformat(), "server": new_server, "status": "scheduled"}
    try:
        import notify
        notify.match_rescheduled(cl_lbl, cd_lbl, dt.isoformat(), new_server,
                                 was=(ch["agreed_at"].isoformat() if ch.get("agreed_at") else None),
                                 challenge_id=challenge_id)
    except Exception:
        pass
    return {"challenge_id": challenge_id, "agreed_at": dt.isoformat(), "server": new_server}


@app.post("/api/admin/ladder/challenge/{challenge_id}/extend")
def admin_ladder_extend(challenge_id: int, authorization: str | None = Header(default=None),
                        days: int = Body(default=2, embed=True)):
    """Admin-approved extension of a challenge's play-by deadline (the rule: N days without
    an admin; longer needs one — 2026-09-28). Adds `days` (1-14) to the deadline of an open or
    scheduled challenge and tells the channel. Times offered after the new deadline still don't count."""
    import ladder as _ladder
    import notify
    _check_ladder_admin(authorization)
    days = max(1, min(int(days or 2), 14))
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT id, ladder_id, challenger_id, challenged_id, status, deadline FROM ladder_challenges WHERE id=%s", (challenge_id,))
        ch = cur.fetchone()
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] not in ("open", "scheduled"):
            raise HTTPException(409, "only open or scheduled challenges can be extended")
        _notify_route(cur, ladder_id=ch["ladder_id"])
        base = ch["deadline"] or datetime.now(timezone.utc)
        new_deadline = max(base, datetime.now(timezone.utc)) + timedelta(days=days)
        cur.execute("UPDATE ladder_challenges SET deadline=%s WHERE id=%s", (new_deadline, challenge_id))
        cl, cd = _team_label(cur, ch["challenger_id"]), _team_label(cur, ch["challenged_id"])
        conn.commit()
    try:
        notify.send(content=(f"⏳ **Extension approved** — {cl} vs {cd} now has until "
                             f"**{notify.ts(new_deadline.isoformat(), 'f')}** to get it played (+{days}d)."
                             + notify.challenge_link(challenge_id, "Schedule it")))
    except Exception:
        pass
    return {"challenge_id": challenge_id, "deadline": new_deadline.isoformat(), "added_days": days}


@app.post("/api/admin/ladder/challenge/{challenge_id}/forfeit")
def admin_ladder_forfeit(challenge_id: int, authorization: str | None = Header(default=None)):
    """Admin marks a challenge as forfeited (challenged team didn't play in
    time): the challenged team drops by the challenge span — 1 rung for a 1-rung
    challenge, 2 for a 2-rung one."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT * FROM ladder_challenges WHERE id=%s", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] in ("played", "forfeited"):
            raise HTTPException(409, "challenge already resolved")
        # the forfeit is a walkover for the challenger: a scoreless match row so records and results show it as W/O
        cur.execute("""INSERT INTO ladder_matches (ladder_id, challenge_id, team_a_id, team_b_id, maps, winner_id, hub_game_ids, played_at, walkover)
                       VALUES (%s,%s,%s,%s,'[]'::jsonb,%s,'[]'::jsonb, now(), TRUE) RETURNING id""",
                    (ch["ladder_id"], challenge_id, ch["challenger_id"], ch["challenged_id"], ch["challenger_id"]))
        match_id = cur.fetchone()["id"]
        moves = _ladder.apply_forfeit(cur, ch["ladder_id"], ch["challenged_id"], drop=(ch["rungs_up"] or 1), match_id=match_id)
        cur.execute("UPDATE ladder_challenges SET status='forfeited', resolved_at=now() WHERE id=%s", (challenge_id,))
        chd_lbl = _team_label(cur, ch["challenged_id"])
        chr_lbl = _team_label(cur, ch["challenger_id"])
        climber = next((tid for tid in moves if tid != ch["challenged_id"]), None)
        cur.execute("SELECT id, name FROM ladder_teams WHERE id = ANY(%s)", ([ch["challenged_id"], climber or 0],))
        names = {r["id"]: r["name"] for r in cur.fetchall()}
        # A forfeit can promote the team below into rung 1.
        new_koth = next((tid for tid, r in moves.items() if r == 1 and tid != ch["challenged_id"]), None)
        koth_lbl = _team_label(cur, new_koth) if new_koth else None
        conn.commit()
    try:
        import notify
        notify.forfeit_posted(chd_lbl, chr_lbl, drop=(ch["rungs_up"] or 1),
                              challenged_name=names.get(ch["challenged_id"]), challenged_rung=moves.get(ch["challenged_id"]),
                              climber_name=names.get(climber), climber_rung=moves.get(climber))
        if koth_lbl:
            notify.koth_changed(koth_lbl)
    except Exception:
        pass
    return {"forfeited": True, "moves": moves}


@app.get("/api/admin/ladder/challenge/{challenge_id}")
def admin_ladder_challenge_detail(challenge_id: int, authorization: str | None = Header(default=None)):
    """Full challenge row for disputes: who posted the offer on the table and
    when, the whole proposal history, picks, deadline, resolution. Ladder-admin."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""SELECT c.*, ca.name AS challenger, cd.name AS challenged
                       FROM ladder_challenges c
                       JOIN ladder_teams ca ON ca.id=c.challenger_id
                       JOIN ladder_teams cd ON cd.id=c.challenged_id WHERE c.id=%s""", (challenge_id,))
        ch = cur.fetchone()
        if not ch:
            raise HTTPException(404, "challenge not found")
        cur.execute("""SELECT m.at, m.team_id, t.name, m.from_rung, m.to_rung, m.reason
                       FROM ladder_movements m JOIN ladder_teams t ON t.id=m.team_id
                       WHERE m.team_id IN (%s,%s) AND m.at >= %s
                       ORDER BY m.at, m.id""", (ch["challenger_id"], ch["challenged_id"], ch["created_at"]))
        moves = [dict(r) for r in cur.fetchall()]
    out = dict(ch)
    for k, v in list(out.items()):
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
    for m in moves:
        m["at"] = m["at"].isoformat()
    out["movements_since_created"] = moves
    return out


@app.post("/api/admin/ladder/match/{match_id}/walkover")
def admin_ladder_match_walkover(match_id: int, authorization: str | None = Header(default=None)):
    """Turn a recorded match into a walkover: the result and movement stand, the score
    and maps go, and the records count it as a walkover instead of a win/loss. For
    matches that were entered as 2-0 before walkovers existed (Peter, 2026-10-09)."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("""UPDATE ladder_matches SET walkover=TRUE, score_a=NULL, score_b=NULL, maps='[]'::jsonb, hub_game_ids='[]'::jsonb
                       WHERE id=%s RETURNING id, winner_id, team_a_id, team_b_id""", (match_id,))
        m = cur.fetchone()
        if not m:
            raise HTTPException(404, "match not found")
        conn.commit()
    return {"match_id": m["id"], "walkover": True, "winner_id": m["winner_id"]}


@app.post("/api/admin/ladder/challenge/{challenge_id}/walkover")
def admin_ladder_challenge_walkover(challenge_id: int, authorization: str | None = Header(default=None),
                                    winner_id: int = Body(..., embed=True)):
    """Record a walkover on a challenge. Open or scheduled: the same as /result with
    walkover=true (movement applies, no score). Already forfeited without a match row
    (forfeits before 2026-10-09 wrote none): add the scoreless match so it shows as a
    walkover, and close the challenge as played."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT * FROM ladder_challenges WHERE id=%s", (challenge_id,))
        ch = cur.fetchone()
        if not ch:
            raise HTTPException(404, "challenge not found")
        if winner_id not in (ch["challenger_id"], ch["challenged_id"]):
            raise HTTPException(400, "winner must be one of the two teams")
        if ch["status"] in ("open", "scheduled"):
            pass   # handled by /result below, outside this connection
        elif ch["status"] == "forfeited":
            cur.execute("SELECT id FROM ladder_matches WHERE challenge_id=%s", (challenge_id,))
            if cur.fetchone():
                raise HTTPException(409, "this forfeit already has its match row")
            cur.execute("""INSERT INTO ladder_matches (ladder_id, challenge_id, team_a_id, team_b_id, maps, winner_id, hub_game_ids, played_at, walkover)
                           VALUES (%s,%s,%s,%s,'[]'::jsonb,%s,'[]'::jsonb, COALESCE(%s, now()), TRUE) RETURNING id""",
                        (ch["ladder_id"], challenge_id, ch["challenger_id"], ch["challenged_id"], winner_id, ch["resolved_at"]))
            match_id = cur.fetchone()["id"]
            cur.execute("""UPDATE ladder_movements SET match_id=%s WHERE match_id IS NULL AND team_id IN (%s, %s)
                           AND at BETWEEN %s - interval '2 seconds' AND %s + interval '2 seconds'""",
                        (match_id, ch["challenger_id"], ch["challenged_id"], ch["resolved_at"], ch["resolved_at"]))
            cur.execute("UPDATE ladder_challenges SET status='played' WHERE id=%s", (challenge_id,))
            conn.commit()
            return {"match_id": match_id, "winner_id": winner_id, "walkover": True, "was": "forfeited"}
        else:
            raise HTTPException(409, "challenge already resolved")
    return admin_ladder_result(challenge_id, authorization, winner_id=winner_id, maps=[], score_a=None, score_b=None, walkover=True)


@app.post("/api/admin/ladder/{ladder_id}/walkover")
def admin_ladder_direct_walkover(ladder_id: int, authorization: str | None = Header(default=None),
                                 challenger_id: int = Body(..., embed=True),
                                 challenged_id: int = Body(..., embed=True),
                                 winner_id: int | None = Body(default=None, embed=True),
                                 maps: list = Body(default=[], embed=True),
                                 waive_cooldown: bool = Body(default=False, embed=True)):
    """A result with no challenge on file. Without maps it is a walkover for the
    challenger: the defender conceded in chat (Peter, 2026-11-15: Bread waved blaze
    through). With maps ([{map, a_frags, b_frags, hub_game_id}], a = challenger) it is
    a played match nobody could file (2026-11-16: blaze beat Awup while Awup was tied
    up in another challenge). Writes the challenge as already agreed, without the
    challenge announcement, then records it through /result, which applies the
    movement and posts the result. waive_cooldown leaves the loser free to issue
    challenges straight away. Ladder-admin."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        chr_t, chd_t = _team_row(cur, ladder_id, challenger_id), _team_row(cur, ladder_id, challenged_id)
        if not chr_t or not chd_t or chr_t["rung"] is None or chd_t["rung"] is None:
            raise HTTPException(404, "both must be placed on this ladder")
        gap = chr_t["rung"] - chd_t["rung"]
        if gap < 1:
            raise HTTPException(409, "the challenger must be below the defender")
        cur.execute("""SELECT 1 FROM ladder_challenges WHERE ladder_id=%s AND status IN ('open','scheduled')
                       AND (challenger_id IN (%s,%s) OR challenged_id IN (%s,%s))""",
                    (ladder_id, challenger_id, challenged_id, challenger_id, challenged_id))
        if cur.fetchone():
            raise HTTPException(409, "one of them already has an open challenge")
        now = datetime.now(timezone.utc)
        cur.execute("""INSERT INTO ladder_challenges (ladder_id, challenger_id, challenged_id, rungs_up, deadline,
                                                      proposed, proposed_by, proposed_at, proposal_log, status, agreed_at)
                       VALUES (%s,%s,%s,%s,%s,'[]'::jsonb,%s, now(), '[]'::jsonb, 'scheduled', %s) RETURNING id""",
                    (ladder_id, challenger_id, challenged_id, gap, now, challenger_id, now))
        chid = cur.fetchone()["id"]
        conn.commit()
    winner = winner_id or challenger_id
    if maps:
        aw = sum(1 for m in maps if (m.get("a_frags") or 0) > (m.get("b_frags") or 0))
        res = admin_ladder_result(chid, authorization, winner_id=winner, maps=maps,
                                  score_a=aw, score_b=len(maps) - aw, walkover=False)
    else:
        res = admin_ladder_result(chid, authorization, winner_id=winner, maps=[], score_a=None, score_b=None, walkover=True)
    if waive_cooldown:
        with pg() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE ladder_matches SET cooldown_waived=TRUE WHERE id=%s", (res["match_id"],))
            conn.commit()
    return {**res, "challenge_id": chid, "cooldown_waived": waive_cooldown}


@app.post("/api/admin/ladder/challenge/{challenge_id}/unschedule")
def admin_ladder_challenge_unschedule(challenge_id: int, authorization: str | None = Header(default=None),
                                      reason: str | None = Body(default=None, embed=True)):
    """Admin takes the agreed time off a scheduled match but keeps the offered times that are
    still ahead, so the same side picks again without the other re-offering. For a match that
    got scheduled at a time that had already passed (BD vs gt, 2026-10-14). Posts to Discord."""
    import ladder as _ladder
    import notify
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT * FROM ladder_challenges WHERE id=%s", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] != "scheduled":
            raise HTTPException(409, "only a scheduled match can be unscheduled")
        keep = [t for t in (ch["proposed"] or []) if _is_future_slot(t)]
        cur.execute("""UPDATE ladder_challenges
                       SET agreed_at=NULL, status='open', proposed=%s::jsonb, proposed_by=%s,
                           reminded_soon=FALSE, reminded_10m=FALSE, reminded_24h=FALSE
                       WHERE id=%s""", (json.dumps(keep), ch["proposed_by"] if keep else None, challenge_id))
        picker = _turn_team({"proposed": keep, "proposed_by": ch["proposed_by"], "challenger_id": ch["challenger_id"], "challenged_id": ch["challenged_id"]}) if keep else None
        cl_lbl = _team_label(cur, ch["challenger_id"])
        cd_lbl = _team_label(cur, ch["challenged_id"])
        pk_lbl = _team_label(cur, picker) if picker else None
        conn.commit()
    try:
        was = notify.ts(ch["agreed_at"].isoformat()) if ch.get("agreed_at") else "the agreed time"
        why = f" ({reason})" if reason else ""
        if keep and pk_lbl:
            notify.send(content=f"🔄 {cl_lbl} vs {cd_lbl} — {was} is off{why}. {len(keep)} offered time{'s' if len(keep) != 1 else ''} still stand — {pk_lbl}, pick one." + notify.challenge_link(challenge_id, "Pick a time"))
        else:
            notify.send(content=f"🔄 {cl_lbl} vs {cd_lbl} — {was} is off{why}. No offered times are left — new times needed."
                                + notify.challenge_link(challenge_id, "Offer times"))
    except Exception:
        pass
    return {"challenge_id": challenge_id, "status": "open", "offers_kept": keep, "picker": picker}


@app.post("/api/admin/ladder/challenge/{challenge_id}/unforfeit")
def admin_ladder_unforfeit(challenge_id: int, authorization: str | None = Header(default=None),
                           notify_discord: bool = Body(default=False, embed=True)):
    """Reverse a forfeit: put both teams back on the rungs they held before the
    forfeit swap and mark the challenge cancelled (no movement). Only valid when
    the two teams still sit exactly where the forfeit left them — if anything
    moved since, refuse and let the admin use /reorder. Ladder-admin."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT * FROM ladder_challenges WHERE id=%s", (challenge_id,))
        ch = cur.fetchone()
        _notify_route(cur, challenge_id=challenge_id)
        if not ch:
            raise HTTPException(404, "challenge not found")
        if ch["status"] != "forfeited":
            raise HTTPException(409, f"challenge is {ch['status']}, not forfeited")
        # The forfeit's movement rows share the challenge's resolved_at (same
        # transaction => same now()).
        cur.execute("""SELECT team_id, from_rung, to_rung FROM ladder_movements
                       WHERE ladder_id=%s AND at=%s AND team_id IN (%s,%s)""",
                    (ch["ladder_id"], ch["resolved_at"], ch["challenger_id"], ch["challenged_id"]))
        rows = cur.fetchall()
        if len(rows) != 2:
            raise HTTPException(409, f"expected 2 forfeit movement rows at {ch['resolved_at']}, found {len(rows)}")
        cur.execute("SELECT id, rung FROM ladder_teams WHERE id IN (%s,%s)", (ch["challenger_id"], ch["challenged_id"]))
        cur_rung = {r["id"]: r["rung"] for r in cur.fetchall()}
        for r in rows:
            if cur_rung.get(r["team_id"]) != r["to_rung"]:
                raise HTTPException(409, f"team {r['team_id']} is at rung {cur_rung.get(r['team_id'])}, "
                                         f"not {r['to_rung']} where the forfeit left it — use /reorder")
        moves = {}
        for r in rows:
            _ladder._set_rung(cur, r["team_id"], r["from_rung"], ch["ladder_id"], "unforfeit",
                              from_rung=r["to_rung"])
            moves[r["team_id"]] = r["from_rung"]
        cur.execute("UPDATE ladder_challenges SET status='cancelled', resolved_at=now() WHERE id=%s", (challenge_id,))
        cl_lbl = _team_label(cur, ch["challenger_id"])
        cd_lbl = _team_label(cur, ch["challenged_id"])
        conn.commit()
    if notify_discord:
        try:
            import notify
            notify.send(content=(f"↩️ Correction: the auto-forfeit of {cl_lbl} vs {cd_lbl} has been reversed — "
                                 f"both teams are back on their previous rungs and the challenge is cancelled "
                                 f"with **no ladder movement**."))
        except Exception:
            pass
    return {"challenge_id": challenge_id, "status": "cancelled", "restored": moves}


@app.post("/api/admin/ladder/team/{team_id}/archive")
def admin_ladder_team_archive(team_id: int, authorization: str | None = Header(default=None),
                              notify_discord: bool = Body(default=False, embed=True)):
    """Retire a team (it is stepping away, not being removed for cause): off the
    board, rungs compacted, open challenges cancelled, stats + team page kept
    and listed under 'Retired'. Ladder-admin."""
    import ladder as _ladder
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ladder.ensure_schema(cur)
        cur.execute("SELECT name FROM ladder_teams WHERE id=%s", (team_id,))
        t = cur.fetchone()
        _notify_route(cur, team_id=team_id)
        if not t:
            raise HTTPException(404, "team not found")
        res = _ladder.archive_team(cur, team_id)
        conn.commit()
    if res is None:
        raise HTTPException(409, "team is already archived")
    if notify_discord:
        try:
            import notify
            notify.send(content=(f"🪦 **{t['name']}** has retired from the KOTH ladder — {notify.unit(True)} below shift up one rung. "
                                 f"Their stats and match history stay on their ladder page."))
        except Exception:
            pass
    return {"archived": team_id, "name": t["name"], **res}


@app.get("/api/admin/ladder/movements")
def admin_ladder_movements(authorization: str | None = Header(default=None),
                           ladder_id: int = 1, limit: int = Query(40, le=200)):
    """Read-only diagnostic: recent rung movements (with team labels) + recently
    resolved challenges (with their rung span). For standings disputes — e.g.
    'did team X drop the right number of rungs on that forfeit?'"""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT m.at, m.team_id, t.tag, t.name, m.from_rung, m.to_rung, m.reason, m.match_id
                       FROM ladder_movements m JOIN ladder_teams t ON t.id=m.team_id
                       WHERE m.ladder_id=%s ORDER BY m.at DESC, m.id DESC LIMIT %s""",
                    (ladder_id, limit))
        moves = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT c.id, c.challenger_id, ct.tag AS challenger, c.challenged_id,
                              dt.tag AS challenged, c.rungs_up, c.status, c.resolved_at
                       FROM ladder_challenges c
                       JOIN ladder_teams ct ON ct.id=c.challenger_id
                       JOIN ladder_teams dt ON dt.id=c.challenged_id
                       WHERE c.ladder_id=%s AND c.status IN ('forfeited','played','cancelled')
                       ORDER BY c.resolved_at DESC NULLS LAST LIMIT 15""", (ladder_id,))
        challenges = [dict(r) for r in cur.fetchall()]
    return {"movements": moves, "recent_challenges": challenges}


@app.get("/api/admin/oauth/status")
def admin_oauth_status(authorization: str | None = Header(default=None)):
    """OAuth/federation config snapshot for the admin panel (admin token).
    Secrets are reported only as configured-or-not + a masked tail, never raw."""
    _check_admin_auth(authorization)

    def _mask(v):
        if not v:
            return None
        return f"…{v[-4:]}" if len(v) > 4 else "set"

    cid = os.environ.get("DISCORD_CLIENT_ID")
    counts = {}
    with pg() as conn:
        cur = conn.cursor()
        import auth as A
        A.ensure_users(cur)
        cur.execute("SELECT COUNT(*) n FROM users")
        counts["users"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) n FROM users WHERE canonical_id IS NOT NULL")
        counts["linked"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) n FROM users WHERE is_admin")
        counts["admins"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) n FROM user_claims WHERE status='pending'")
        counts["pending_claims"] = cur.fetchone()["n"]
    return {
        "discord": {
            "provider": "Discord",
            "configured": bool(cid and os.environ.get("DISCORD_CLIENT_SECRET")),
            "client_id": cid,
            "client_secret": _mask(os.environ.get("DISCORD_CLIENT_SECRET")),
            "redirect_uri": os.environ.get("DISCORD_REDIRECT_URI"),
            "frontend_url": os.environ.get("FRONTEND_URL"),
            "scopes": ["identify"],
            "jwt_secret": "set" if os.environ.get("JWT_SECRET") else "fallback(SYNC_SECRET)",
            "webhook_configured": bool(os.environ.get("DISCORD_WEBHOOK_URL")),
        },
        "counts": counts,
    }


@app.get("/api/admin/users")
def admin_users(authorization: str | None = Header(default=None)):
    """List Discord-authed users (admin token). Used to grant admin + link players."""
    import auth as A
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("""SELECT u.discord_id, u.username, u.global_name, u.avatar,
                              u.canonical_id, u.is_admin, u.verified, u.created_at, u.last_login,
                              u.timezone, u.state, (u.availability->>'tz') AS availability_tz,
                              pc.display_name AS profile_display
                       FROM users u
                       LEFT JOIN players_canonical pc ON pc.canonical_id = u.canonical_id
                       ORDER BY u.verified ASC, u.created_at DESC""")
        return {"users": [dict(r,
                               created_at=r["created_at"].isoformat() if r["created_at"] else None,
                               last_login=r["last_login"].isoformat() if r["last_login"] else None)
                          for r in cur.fetchall()]}


@app.post("/api/admin/users/{discord_id}/admin")
def admin_set_admin(discord_id: str, authorization: str | None = Header(default=None),
                    is_admin: bool = Body(True, embed=True)):
    """Grant/revoke admin on a user (admin token)."""
    import auth as A
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("UPDATE users SET is_admin=%s WHERE discord_id=%s RETURNING discord_id, username, is_admin",
                    (is_admin, discord_id))
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(404, "user not found")
    return row


@app.post("/api/admin/users/{discord_id}/link")
def admin_link_player(discord_id: str, authorization: str | None = Header(default=None),
                      canonical_id: str = Body(..., embed=True)):
    """Link a Discord user to a canonical player (admin token). This is what lets
    a captain act on behalf of a team they're a roster member of."""
    import auth as A
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("UPDATE users SET canonical_id=%s WHERE discord_id=%s RETURNING discord_id, canonical_id",
                    (canonical_id, discord_id))
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(404, "user not found")
    return row


@app.post("/api/admin/users/{discord_id}/verify")
def admin_verify_user(discord_id: str, authorization: str | None = Header(default=None),
                      verified: bool = Body(True, embed=True)):
    """Mark a self-linked account as verified (admin's background check). Linking
    is immediate at claim time; this just records that you've confirmed it."""
    import auth as A
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        A.ensure_users(cur)
        cur.execute("UPDATE users SET verified=%s WHERE discord_id=%s RETURNING discord_id, verified",
                    (verified, discord_id))
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(404, "user not found")
    return row


# ── Search ─────────────────────────────────────────────────────────────────────

@app.get("/api/search")
def search(q: str = Query(..., min_length=1, max_length=64), limit: int = Query(20, ge=1, le=100)):
    pattern = f"%{q.lower()}%"
    with pg() as conn:
        cur = conn.cursor()
        # Match on display name, canonical id, OR any KNOWN ALIAS (raw in-game
        # name) of the profile — so a clan-tagged name like "wd.char" still
        # resolves to its merged profile ("char") even though that tag's own
        # profile was merged away.
        cur.execute("""
            SELECT pc.canonical_id, pc.display_name AS display,
                   (SELECT COUNT(*) FROM players p WHERE p.canonical_id = pc.canonical_id) AS matches
            FROM players_canonical pc
            WHERE (LOWER(pc.display_name) LIKE %(q)s OR pc.canonical_id LIKE %(q)s
                   OR pc.canonical_id IN (SELECT canonical_id FROM player_name_map
                                          WHERE LOWER(raw_name) LIKE %(q)s))
              AND NOT COALESCE(pc.hidden, FALSE)
            ORDER BY matches DESC
            LIMIT %(limit)s
        """, {"q": pattern, "limit": limit})
        return {"q": q, "results": cur.fetchall()}


# ── Periodic sync (triggered by Cloud Scheduler every 2h) ─────────────────
# The endpoint is invoked over HTTP with a bearer token matching SYNC_SECRET
# env var. Runs the full sync pipeline inline; Cloud Run hard cap is 60min
# which is plenty (typical run = 30s sync + 30s rate.py + ~60s misc).

import subprocess


def _run_script(script: str, *args: str, timeout: int = 600) -> dict:
    """Run a python script inside the container, capturing return code + tail
    of stdout. Subprocess (not in-process import) because each existing script
    has its own DB connection + commit pattern; isolating them keeps the
    endpoint's request connection clean."""
    cmd = ["python", script, *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {
            "script": script,
            "args": list(args),
            "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-2000:],
            "stderr_tail": proc.stderr[-1000:],
        }
    except subprocess.TimeoutExpired:
        return {"script": script, "args": list(args), "returncode": -1, "error": "timeout"}


def _check_admin_auth(authorization: str | None):
    """Bearer auth shared by every /api/admin/* endpoint. Returns 503 if no
    SYNC_SECRET configured, 401 if the token doesn't match."""
    expected = os.environ.get("SYNC_SECRET")
    if not expected:
        raise HTTPException(503, "SYNC_SECRET not configured on the server")
    if authorization != f"Bearer {expected}":
        raise HTTPException(401, "missing or invalid bearer token")


def _check_ladder_admin(authorization: str | None):
    """Ladder management auth: EITHER Peter's SYNC_SECRET (god key, used by the
    /admin panel) OR any Discord-authed user with is_admin (Nin/Bance/Cronus via
    plain login on /ladder/admin). Lets co-admins run the ladder without the god
    key, while the rest of /admin stays SYNC_SECRET-only."""
    expected = os.environ.get("SYNC_SECRET")
    if expected and authorization == f"Bearer {expected}":
        return {"via": "sync_secret", "is_admin": True, "discord_id": None}
    u = _current_user(authorization, required=False)
    if u and u.get("is_admin"):
        return u
    raise HTTPException(403, "ladder admin access required")


def _parse_logo_data_uri(s: str):
    """Decode a 'data:image/...;base64,...' string to (bytes, mime). Capped so a
    team logo can't bloat the DB. Returns (None, None) for empty input."""
    if not s:
        return None, None
    if not s.startswith("data:") or "," not in s:
        raise HTTPException(400, "logo must be a data URI")
    head, b64 = s.split(",", 1)
    mime = head[5:].split(";")[0] or "image/png"
    if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        raise HTTPException(400, "logo must be PNG/JPEG/WebP/GIF")
    try:
        raw = base64.b64decode(b64)
    except Exception:
        raise HTTPException(400, "invalid logo encoding")
    if len(raw) > 600_000:
        raise HTTPException(413, "logo too large (max ~500KB — resize first)")
    return raw, mime


# ── Player Rating Cards — Phase 1 (Decision & Skill Framework) ───────────────
# The EASY tier: single-number skills already stored per match (no reparse), each
# a direct frogbot cvar so a player rating transmutes straight into a bot dial.
# Scored 0-99 as a sample-shrunk percentile vs the established population.
# Phase 2/3 add movement, situational aim (yaw/pitch, under-fire), reaction.
# (key, label, pillar, higher_is_better) → bot dial:
#   lg_acc/sg_acc → accuracy · rl_acc → prediction_error · ra/mh_ctrl → item-desire
#   weights · aggression → engage threshold. Weapon Preference (style) → lg/rl_pref.
_CARD_ATTRS = [
    ("lg_acc",     "LG Accuracy", "Aim",         True),
    ("rl_acc",     "RL Accuracy", "Aim",         True),   # virtual (directs + splash) / attacks
    ("ra_ctrl",    "RA Control",  "Game Sense",  True),   # RA share vs opponent (map-independent)
    ("mh_ctrl",    "MH Control",  "Game Sense",  True),   # Mega share vs opponent
]
# Aggression dropped from Phase 1: damage-output is map-paced (DM2 lower) and
# conflates output with fight-seeking. Rebuilt in Phase 2 as map-normalized
# engagement → bot engage-readiness.
# SG accuracy dropped for 1on1/2on2 (weaponstay ON → SG is just the discarded
# spawn weapon). It returns as a real signal for 4on4 (weaponstay OFF).


@app.get("/api/debug/movement")
def debug_movement(names: str = "sane,Blood_Dog", games: int = 18):
    """TEMP proof (no auth): for each named player, frame-walk recent 1on1 games
    and compute EVERY bucket-derivable rating — Movement (bunnyhop %, ceiling),
    plus the stack/economy/timing suite via coaching.match_metrics. Angle-only
    ratings (coupling, situational aim, reaction) are NOT here — buckets lack view
    angles. Remove after."""
    import coaching as C
    import math
    WIN = 50
    dt = WIN / 1000.0
    out = []

    def _mean(xs):
        xs = [x for x in xs if x is not None]
        return round(sum(xs) / len(xs), 1) if xs else None

    def _angdiff(a, b):  # shortest signed degrees b->a
        return (a - b + 180) % 360 - 180

    def _pearson(xs, ys):
        n = len(xs)
        if n < 30:
            return None
        mx, my = sum(xs) / n, sum(ys) / n
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        sxx = sum((x - mx) ** 2 for x in xs)
        syy = sum((y - my) ** 2 for y in ys)
        if sxx <= 0 or syy <= 0:
            return None
        return sxy / (sxx ** 0.5 * syy ** 0.5)

    with pg() as conn:
        cur = conn.cursor()
        for name in [n.strip() for n in names.split(",") if n.strip()]:
            norm = "".join(c for c in name.lower() if c.isalnum())
            # Rank candidates by: exact normalized match first, then by games
            # played (a real established player dwarfs fan/impostor accounts),
            # then shortest name. Length alone wrongly picked "BloodDogFan"
            # (11 chars) over "BLooD_DoG(D_P)" (14) for query "blood_dog".
            cur.execute("""SELECT pc.canonical_id, pc.display_name,
                                  (regexp_replace(lower(pc.display_name), '[^a-z0-9]', '', 'g') = %s
                                   OR regexp_replace(lower(pc.canonical_id), '[^a-z0-9]', '', 'g') = %s) AS exact,
                                  count(p.match_id) AS games
                           FROM players_canonical pc
                           LEFT JOIN players p ON p.canonical_id = pc.canonical_id
                           WHERE (regexp_replace(lower(pc.display_name), '[^a-z0-9]', '', 'g') LIKE %s
                                  OR regexp_replace(lower(pc.canonical_id), '[^a-z0-9]', '', 'g') LIKE %s)
                             AND NOT COALESCE(pc.hidden, FALSE)
                           GROUP BY pc.canonical_id, pc.display_name
                           ORDER BY exact DESC, games DESC, length(pc.display_name) ASC
                           LIMIT 1""",
                        (norm, norm, norm + "%", norm + "%"))
            row = cur.fetchone()
            if not row:
                out.append({"name": name, "error": "player not found"})
                continue
            cid, display = row["canonical_id"], row["display_name"]
            cur.execute("""SELECT m.hub_game_id AS gid, p.player_name AS pname, m.match_map AS map
                           FROM players p JOIN matches m ON m.match_id = p.match_id
                           WHERE p.canonical_id = %s AND m.match_mode = '1on1'
                             AND m.hub_game_id IS NOT NULL
                           ORDER BY m.match_date DESC LIMIT %s""", (cid, games))
            rows = cur.fetchall()
            speeds, games_ok, mm_list = [], 0, []
            cpl_h, cpl_v = [], []  # heading-rate & view-yaw-rate during air-strafe → Coupling
            for gr in rows:
                b = C._get(f"/v1/demos/gameId:{gr['gid']}/buckets?windowMs={WIN}&layout=column&fields=pos,view")
                if b and "players" in b:
                    key = C._resolve_player_key(gr["pname"], list(b["players"].keys()))
                    if key:
                        me = b["players"][key]
                        X, Y, alive = me.get("x") or [], me.get("y") or [], me.get("alive") or []
                        vya = me.get("vya") or []
                        if X:
                            games_ok += 1
                            ph = pv = None  # prev heading / prev view-yaw (deg)
                            for i in range(len(X) - 1):
                                if not (i + 1 < len(alive) and alive[i] and alive[i + 1]
                                        and X[i] is not None and X[i + 1] is not None):
                                    ph = pv = None
                                    continue
                                dx, dy = X[i + 1] - X[i], Y[i + 1] - Y[i]
                                spd = math.hypot(dx, dy) / dt
                                if spd < 2500:
                                    speeds.append(spd)
                                # Coupling: during air-strafe, does the view yaw turn WITH the
                                # movement heading? (human) or independently? (joystick/bot)
                                if spd > 320 and i < len(vya):
                                    head = math.degrees(math.atan2(dy, dx))
                                    vy = vya[i] * 360.0 / 65536.0
                                    if ph is not None:
                                        cpl_h.append(_angdiff(head, ph))
                                        cpl_v.append(_angdiff(vy, pv))
                                    ph, pv = head, vy
                                else:
                                    ph = pv = None
                mm = C.match_metrics(gr["gid"], gr["pname"])  # stack/economy/timing
                if mm:
                    mm_list.append(mm)

            card = {"name": display, "games_processed": games_ok}
            if speeds:
                speeds.sort()
                nn = len(speeds)
                pct = lambda p: round(speeds[min(nn - 1, int(p * nn))], 1)
                card["MOVEMENT"] = {
                    "bunnyhop_pct": round(100.0 * sum(1 for s in speeds if s > 320) / nn, 1),
                    "pct_over_400": round(100.0 * sum(1 for s in speeds if s > 400) / nn, 1),
                    "speed_p50": pct(0.50), "speed_p95": pct(0.95), "speed_p99": pct(0.99),
                    "speed_avg_ignore": round(sum(speeds) / nn, 1),
                }
            if mm_list:
                def ra_share(kind):
                    mine = sum((m.get("item_control", {}).get(kind, {}) or {}).get("mine", 0) for m in mm_list)
                    tot = sum((m.get("item_control", {}).get(kind, {}) or {}).get("total", 0) for m in mm_list)
                    return round(mine / tot, 3) if tot else None
                sk, ek = _mean([m["stack_at_kill"] for m in mm_list]), _mean([m["enemy_stack_at_my_kill"] for m in mm_list])
                card["ECONOMY_STACK"] = {
                    "avg_stack": _mean([m["avg_stack"] for m in mm_list]),
                    "pct_stacked": _mean([m["pct_stacked"] for m in mm_list]),
                    "ra_control_held": ra_share("ra"), "mh_control_held": ra_share("mh"),
                    "mega_latency_sec": _mean([m["mh_latency"] for m in mm_list]),
                    "restack_sec": _mean([m["restack_avg_sec"] for m in mm_list]),
                    "stack_at_kill": sk, "stack_at_death": _mean([m["stack_at_death"] for m in mm_list]),
                    "stack_discipline_lead": (round(sk - ek, 1) if sk is not None and ek is not None else None),
                    "enemy_stack_at_my_death": _mean([m["enemy_stack_at_my_death"] for m in mm_list]),
                }
            coup = _pearson(cpl_h, cpl_v)
            if coup is not None:
                card["COUPLING"] = {
                    "view_move_corr": round(coup, 3), "airstrafe_samples": len(cpl_h),
                    "read": "1.0 = view yaw turns WITH the strafe (human air-strafe); ~0 = view independent of movement (joystick/bot)",
                }
            out.append(card)
    return {"window_ms": WIN, "schema": "v31 (view angles live)",
            "still_todo": ["Reaction", "Aim-under-fire", "Aim-vs-airborne (now possible via Damage v20 + H/airborne; needs BSPs)"],
            "players": out}


def _metric_card_for_games(C, rows, display, win=13, cid=None, strafe_speed=450, fov=100, mode="1on1"):
    """Full metric bucket for one player across a list of {gid,pname} games:
    MOVEMENT (bunnyhop/percentiles), AIR (airborne % from BSP height), COUPLING
    (view-yaw vs heading during air-strafe), ECONOMY_STACK (via match_metrics).
    Native 13ms window so coupling is frame-level and speeds are true per-frame."""
    import math
    dt = win / 1000.0
    def _mean(xs):
        xs = [x for x in xs if x is not None]
        return round(sum(xs) / len(xs), 1) if xs else None
    def _angdiff(a, b):
        return (a - b + 180) % 360 - 180
    def _pearson(xs, ys):
        n = len(xs)
        if n < 30:
            return None
        mx, my = sum(xs) / n, sum(ys) / n
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        sxx = sum((x - mx) ** 2 for x in xs)
        syy = sum((y - my) ** 2 for y in ys)
        if sxx <= 0 or syy <= 0:
            return None
        return sxy / (sxx ** 0.5 * syy ** 0.5)

    speeds, games_ok, mm_list = [], 0, []
    air_frames = alive_frames = 0
    bw = {"lg": 0, "rl": 0}     # per-weapon damage output
    airshot = {"rl_air": 0, "rl_tot": 0, "gl_air": 0, "gl_tot": 0}  # RL/GL hits on airborne enemies
    sa = {"fast": 0, "total": 0, "b1": 0, "b2": 0, "b3": 0, "b4": 0}  # strafe-aim + speed bands
    react = []          # reaction v1: ms from taking a hit to returning fire on that attacker
    react_v2_raw = []   # reaction v2 raw: target-acquisition ms (enemy enters FOV -> crosshair)
    react_v2_adj = []   # reaction v2 ping-adjusted: raw - ping(RTT) - tick, per game
    pings = []          # per-game player ping (RTT, ms)
    rj_total = 0          # rocket jumps (self-RL hit followed by a real liftoff)
    total_secs = 0.0      # total alive demo time (for rocket-jumps-per-minute)
    mc_vals = []          # per-game map-control % of key zones (region-control)
    dmg_acc = {k: 0 for k in ("given", "taken", "ewep",
                              "enemyVsSg", "enemyVsMid", "enemyVsLg", "enemyVsRl", "enemyVsBoth")}
    Kbase = max(1, round(50.0 / win))
    cpl = {1: ([], []), Kbase: ([], [])}  # stride(frames) -> (heading_rates, view_rates)
    for gr in rows:
        try:
            VX = VY = hgt = []  # velocity + my height tracks for this game
            pos_me = pos_en = None  # (x,y,z) tracks for me / the 1on1 opponent
            en_name, en_hgt, acqs = None, [], []  # opponent name/height + reaction acquisition candidates
            # per-game ping (RTT) for reaction correction — varies by game (e.g. yeti
            # AUS->NA ~140ms vs local ~50ms). From /demoinfo players[].ping.
            ping_g = None
            di = C._get(f"/v1/demos/gameId:{gr['gid']}/demoinfo")
            if di and di.get("players"):
                dnames = [p.get("name", "") for p in di["players"]]
                pk = (C._resolve_player_key(gr["pname"], dnames)
                      or (C._resolve_player_key(cid, dnames) if cid else None))
                for p in di["players"]:
                    if p.get("name") == pk:
                        ping_g = p.get("ping")
                        break
                if isinstance(ping_g, (int, float)):
                    pings.append(ping_g)
            b = C._get(f"/v1/demos/gameId:{gr['gid']}/buckets?windowMs={win}&layout=column&fields=pos,view,vel,hgt")
            if b and "players" in b:
                key = (C._resolve_player_key(gr["pname"], list(b["players"].keys()))
                       or (C._resolve_player_key(cid, list(b["players"].keys())) if cid else None))
                if key:
                    me = b["players"][key]
                    alive = me.get("alive") or []
                    vya, hgt = me.get("vya") or [], me.get("hgt") or []
                    VX, VY = me.get("vx") or [], me.get("vy") or []  # Nexus's velocity vector (central diff, float32 v33)
                    # position tracks for weapon-IQ distance (me + the single 1on1 opponent)
                    pos_me = (me.get("x") or [], me.get("y") or [], me.get("z") or [])
                    _oth = [k for k in b["players"] if k != key]
                    if len(_oth) == 1:
                        _en = b["players"][_oth[0]]
                        pos_en = (_en.get("x") or [], _en.get("y") or [], _en.get("z") or [])
                        en_hgt = _en.get("hgt") or []
                        en_name = _oth[0]
                    if VX:
                        games_ok += 1
                        # SPEED: magnitude of the velocity vector (vel field). Central
                        # difference, respawn/teleport-aware — cleaner than position-delta.
                        for i in range(len(VX)):
                            if i < len(alive) and alive[i] and VX[i] is not None and VY[i] is not None:
                                spd = math.hypot(VX[i], VY[i])
                                if spd < 2500:
                                    speeds.append(spd)
                        # COUPLING: heading from the velocity vector (atan2(vy,vx)) — the
                        # canonical movement direction — correlated against view-yaw.
                        # Reported at K=1 (frame-to-frame turn rate) and K=Kbase (~52ms
                        # turn rate), both on native 13ms data. Air-strafe gate: |v|>320.
                        for K, (hh, vv) in cpl.items():
                            for i in range(K, len(VX)):
                                if i >= len(vya):
                                    break
                                if not all(j < len(alive) and alive[j] for j in range(i - K, i + 1)):
                                    continue
                                if None in (VX[i], VY[i], VX[i - K], VY[i - K]):
                                    continue
                                if math.hypot(VX[i], VY[i]) <= 320:
                                    continue
                                hh.append(_angdiff(math.degrees(math.atan2(VY[i], VX[i])),
                                                   math.degrees(math.atan2(VY[i - K], VX[i - K]))))
                                vv.append(_angdiff(vya[i] * 360.0 / 65536.0,
                                                   vya[i - K] * 360.0 / 65536.0))
                        # airborne fraction from BSP floor-height (native 13ms)
                        for i in range(len(alive)):
                            if i < len(alive) and alive[i] and i < len(hgt) and hgt[i] is not None:
                                alive_frames += 1
                                if hgt[i] > 20:  # clearly off the floor (jump/airborne)
                                    air_frames += 1
                        # REACTION v2: target acquisition. Time from the enemy entering
                        # your FOV (in range) to your crosshair landing on them (<5deg).
                        # Correlates view-yaw (vya) with the enemy's position. FOV-gated
                        # (LOS approximated by FOV+range; true BSP line-of-sight is the
                        # refinement). 1on1: enemy = the single other player.
                        # FOV is a client cvar NOT in the MVD, so we can't know each
                        # player's exact FOV. We gate at fov=100 (half=50deg) — the floor
                        # of the player base (nobody runs below 100). At 50deg off-axis
                        # EVERY real FOV (100-130) already has the enemy on screen, so no
                        # one is charged "dead time" for an enemy they couldn't see yet.
                        # (BD's concern: a fixed 120/60deg cone charged sub-120-FOV players
                        # for unseen frames; the 100-floor removes that asymmetry.)
                        MX, MY = me.get("x") or [], me.get("y") or []
                        others = [k for k in b["players"] if k != key]
                        if len(others) == 1 and MX:
                            en = b["players"][others[0]]
                            EX, EY, ea = en.get("x") or [], en.get("y") or [], en.get("alive") or []
                            half = fov / 2.0
                            acq, prev_in = None, False
                            nn = min(len(MX), len(EX), len(vya), len(alive), len(ea))
                            for i in range(nn):
                                if not (alive[i] and ea[i] and MX[i] is not None and EX[i] is not None):
                                    prev_in, acq = False, None
                                    continue
                                dxe, dye = EX[i] - MX[i], EY[i] - MY[i]
                                dist = math.hypot(dxe, dye)
                                off = abs(_angdiff(math.degrees(math.atan2(dye, dxe)),
                                                   vya[i] * 360.0 / 65536.0))
                                in_eng = dist < 1500 and off < half
                                if in_eng and not prev_in and off > 5:
                                    acq = i  # enemy just appeared on-screen, not yet aimed
                                if acq is not None:
                                    if off < 5:
                                        acqs.append(((i - acq) * win, i * win))  # (raw_ms, complete_ms) — confirmed later
                                        acq = None
                                    elif (i - acq) * win > 1000:
                                        acq = None  # gave up / enemy left
                                prev_in = in_eng
            mm = C.match_metrics(gr["gid"], gr["pname"]) or (C.match_metrics(gr["gid"], cid) if cid else None)
            if mm:
                mm_list.append(mm)
            # DAMAGE (gap #1): per-hit damage + EWep victim-weapon buckets.
            # ewep = damage dealt to enemies HOLDING rl/lg = aim-under-fire vs
            # dangerous opponents (not farming unarmed). given/taken = trade efficiency.
            dmg = C._get(f"/v1/demos/gameId:{gr['gid']}/damage")
            if dmg and "byPlayer" in dmg:
                dk = (C._resolve_player_key(gr["pname"], list(dmg["byPlayer"].keys()))
                      or (C._resolve_player_key(cid, list(dmg["byPlayer"].keys())) if cid else None))
                if dk:
                    pdmg = dmg["byPlayer"][dk]
                    for kk in dmg_acc:
                        dmg_acc[kk] += pdmg.get(kk, 0) or 0
                    bwd = pdmg.get("byWeapon") or {}
                    bw["lg"] += bwd.get("lg", 0) or 0
                    bw["rl"] += bwd.get("rl", 0) or 0
                    evs = dmg.get("events") or []
                    # STRAFE-AIM (+ speed bands): of damage this player DEALT, how much
                    # landed in each speed band (to set the gate empirically) and the
                    # share above the tunable strafe_speed gate. The "fly in & frag at
                    # speed" skill. Joins damage events (ms) to per-frame velocity.
                    for ev in evs:
                        if ev.get("attacker") != dk or ev.get("isSelf"):
                            continue
                        dd = ev.get("damage", 0) or 0
                        if dd <= 0:
                            continue
                        j = int(round((ev.get("time", 0) or 0) / win))
                        if not (0 <= j < len(VX) and VX[j] is not None and VY[j] is not None):
                            continue
                        spd = math.hypot(VX[j], VY[j])
                        sa["total"] += dd
                        if spd > strafe_speed:
                            sa["fast"] += dd
                        if spd < 320:
                            sa["b1"] += dd
                        elif spd < 450:
                            sa["b2"] += dd
                        elif spd < 600:
                            sa["b3"] += dd
                        else:
                            sa["b4"] += dd
                    # REACTION: ms from taking an enemy hit to landing a return hit on
                    # that same attacker within 2s (counter-strike responsiveness).
                    for idx, ev in enumerate(evs):
                        if ev.get("victim") != dk or ev.get("attacker") == dk or ev.get("isSelf"):
                            continue
                        atk, t0 = ev.get("attacker"), ev.get("time", 0) or 0
                        for ev2 in evs[idx + 1:]:
                            t2 = ev2.get("time", 0) or 0
                            if t2 - t0 > 2000:
                                break
                            if ev2.get("attacker") == dk and ev2.get("victim") == atk:
                                react.append(t2 - t0)
                                break
                    # ROCKET-JUMP usage: a self-RL hit followed by a real LIFTOFF — the
                    # player's height rises to a launch peak (>60) and stays airborne
                    # (>20) for >=6 ticks in the ~200ms after. Filters mere splash-knockback
                    # (which bumps height for ~1 tick then lands). Thresholds tunable.
                    if hgt:
                        total_secs += len(hgt) * win / 1000.0
                        for ev in evs:
                            if not (ev.get("isSelf") and ev.get("weapon") == "rl" and ev.get("attacker") == dk):
                                continue
                            j = int(round((ev.get("time", 0) or 0) / win))
                            window = [h for h in hgt[j:j + 15] if h is not None and -100 < h < 5000]
                            if window and max(window) > 60 and sum(1 for h in window if h > 20) >= 6:
                                rj_total += 1
                    # AIRSHOTS: RL/GL hits while the VICTIM is airborne (their hgt high at
                    # hit time — the spectacular mid-air frag). Excludes the NoFloor
                    # sentinel (large negative). GL airshots tracked but noisy/luck-ish.
                    for ev in evs:
                        if ev.get("attacker") != dk or ev.get("isSelf") or ev.get("victim") != en_name:
                            continue
                        w = ev.get("weapon")
                        if w not in ("rl", "gl"):
                            continue
                        airshot[w + "_tot"] += 1
                        j = int(round((ev.get("time", 0) or 0) / win))
                        if 0 <= j < len(en_hgt) and en_hgt[j] is not None and 45 < en_hgt[j] < 5000:
                            airshot[w + "_air"] += 1
                    # REACTION (engagement-confirmed): keep only acquisitions that led to
                    # the player landing a hit on the enemy within 1s — filters through-wall
                    # "ghost" acquisitions that have no true line of sight. (True geometric
                    # BSP-LOS would need an mvd-api visibility primitive, not yet exposed.)
                    import bisect as _bi
                    hit_times = sorted(ev.get("time", 0) or 0 for ev in evs
                                       if ev.get("attacker") == dk and ev.get("victim") == en_name and not ev.get("isSelf"))
                    for raw, comp in acqs:
                        k = _bi.bisect_left(hit_times, comp)
                        if k < len(hit_times) and hit_times[k] <= comp + 1000:
                            react_v2_raw.append(raw)
                            if isinstance(ping_g, (int, float)):
                                react_v2_adj.append(max(0, raw - ping_g - win))
            # MAP/ZONE CONTROL — a 4on4 concept (hold space). NOT a duel thing: in
            # 1on1, "control" = ITEM control (RA → +MH → elite cycle RA/YA+MH), which
            # the ECONOMY_STACK dials already capture. So only compute for team modes.
            if mode != "1on1":
                rc = C._get(f"/v1/demos/gameId:{gr['gid']}/region-control?windowMs=10000")
                if rc and rc.get("stats"):
                    stats, tA, tB = rc["stats"], rc.get("teamA"), rc.get("teamB")
                    myteam = None
                    for reg in stats.values():
                        bp = reg.get("byPlayer", {})
                        pk = (C._resolve_player_key(gr["pname"], list(bp.keys()))
                              or (C._resolve_player_key(cid, list(bp.keys())) if cid else None))
                        if pk and pk in bp:
                            myteam = bp[pk].get("team")
                            break
                    side = "teamA" if myteam == tA else "teamB" if myteam == tB else None
                    if side:
                        ctrls = [(stats[r].get(side + "Control", 0) or 0) + 0.5 * (stats[r].get(side + "WeakControl", 0) or 0)
                                 for r in ("RA", "RL", "LG", "QUAD", "MH") if r in stats]
                        if ctrls:
                            mc_vals.append(sum(ctrls) / len(ctrls))
        except Exception:
            continue

    card = {"games": games_ok}
    if speeds:
        speeds.sort()
        nn = len(speeds)
        pct = lambda p: round(speeds[min(nn - 1, int(p * nn))], 1)
        card["MOVEMENT"] = {
            "bunnyhop_pct": round(100.0 * sum(1 for s in speeds if s > 320) / nn, 1),
            "pct_over_400": round(100.0 * sum(1 for s in speeds if s > 400) / nn, 1),
            "speed_p50": pct(0.50), "speed_p95": pct(0.95), "speed_p99": pct(0.99),
        }
    if alive_frames:
        card["AIR"] = {"airborne_pct": round(100.0 * air_frames / alive_frames, 1), "alive_frames": alive_frames}
    if airshot["rl_tot"] or airshot["gl_tot"]:
        card["AIRSHOT"] = {
            "rl_airshots": airshot["rl_air"], "rl_hits": airshot["rl_tot"],
            "rl_airshot_pct": round(100.0 * airshot["rl_air"] / airshot["rl_tot"], 1) if airshot["rl_tot"] else None,
            "gl_airshots": airshot["gl_air"], "gl_hits": airshot["gl_tot"],  # GL = noisy/luck-ish
        }
    if mm_list:
        def ra_share(kind):
            mine = sum((m.get("item_control", {}).get(kind, {}) or {}).get("mine", 0) for m in mm_list)
            tot = sum((m.get("item_control", {}).get(kind, {}) or {}).get("total", 0) for m in mm_list)
            return round(mine / tot, 3) if tot else None
        sk, ek = _mean([m["stack_at_kill"] for m in mm_list]), _mean([m["enemy_stack_at_my_kill"] for m in mm_list])
        card["ECONOMY_STACK"] = {
            "avg_stack": _mean([m["avg_stack"] for m in mm_list]),
            "ra_control_held": ra_share("ra"), "mh_control_held": ra_share("mh"),
            "mega_latency_sec": _mean([m["mh_latency"] for m in mm_list]),
            "stack_at_kill": sk, "stack_at_death": _mean([m["stack_at_death"] for m in mm_list]),
            "stack_discipline_lead": (round(sk - ek, 1) if sk is not None and ek is not None else None),
        }
    if dmg_acc["given"] > 0:
        g_, t_ = dmg_acc["given"], dmg_acc["taken"]
        # NOTE: aim_under_fire / EWep / vs-SG are 4on4-ONLY dials (weaponstay off) —
        # in 1on1 everyone's always armed so they saturate/invert. Not emitted here.
        card["DAMAGE"] = {
            "given": g_, "taken": t_,
            "efficiency": round(g_ / t_, 2) if t_ else None,    # >1 = winning trades
            "lg_dmg": bw["lg"], "rl_dmg": bw["rl"],
            "rl_lg_ratio": round(bw["rl"] / bw["lg"], 2) if bw["lg"] else None,  # weapon preference proxy
        }
    if total_secs > 0:
        card["ROCKET_JUMP"] = {
            "count": rj_total,
            "per_min": round(rj_total / (total_secs / 60.0), 2),  # rocket jumps per minute
        }
    if mc_vals:
        card["MAP_CONTROL"] = {"key_zone_control_pct": round(sum(mc_vals) / len(mc_vals), 1)}
    if sa["total"] > 0:
        tot = sa["total"]
        card["STRAFE_AIM"] = {
            "gate_speed": strafe_speed,
            "pct_dmg_at_speed": round(100.0 * sa["fast"] / tot, 1),  # % of dealt dmg above the gate
            "speed_bands_pct": {  # where damage lands by speed — to set the gate empirically
                "<320": round(100.0 * sa["b1"] / tot, 1),
                "320-450": round(100.0 * sa["b2"] / tot, 1),
                "450-600": round(100.0 * sa["b3"] / tot, 1),
                "600+": round(100.0 * sa["b4"] / tot, 1),
            },
        }
    if react:
        react.sort()
        card["REACTION"] = {"median_ms": int(react[len(react) // 2]), "samples": len(react)}  # v1 counter-fire
    if react_v2_raw:
        react_v2_raw.sort()
        rv = {"acq_median_ms_raw": int(react_v2_raw[len(react_v2_raw) // 2]),
              "samples": len(react_v2_raw), "fov": fov}
        if pings:
            rv["avg_ping_ms"] = round(sum(pings) / len(pings))
        if react_v2_adj:
            react_v2_adj.sort()
            rv["acq_median_ms_ping_adj"] = int(react_v2_adj[len(react_v2_adj) // 2])  # raw - RTT - tick
        card["REACTION_V2"] = rv
    coup_out = {}
    for K, (hh, vv) in cpl.items():
        c = _pearson(hh, vv)
        if c is not None:
            label = "vel_frame_to_frame_13ms" if K == 1 else f"vel_{K}frame_~{int(K * win)}ms_rate"
            coup_out[label] = {"view_move_corr": round(c, 3), "airstrafe_samples": len(hh)}
    if coup_out:
        coup_out["read"] = "1.0 = view yaw turns WITH the strafe (human air-strafe); ~0 = view independent (joystick/bot)"
        card["COUPLING"] = coup_out
    return card


@app.get("/api/debug/movement-bymap")
def debug_movement_bymap(names: str = "sane,blood_dog,yeti,bogojoker",
                         maps: str = "aerowalk,ztndm3,bravado,metron,dm2,dm4,skull,dm6,pocket",
                         per_map: int = 5, win: int = 13, strafe_speed: int = 450, fov: int = 100,
                         mode: str = "1on1"):
    """TEMP (no auth): full metric bucket per player PER MAP for a given match mode
    (1on1 / 2on2 / 4on4). Players differ hugely by mode (duel specialist vs 4on4
    main), so cards should be built per-mode. NOTE: reaction/airshots assume a
    single opponent (1on1) and skip when the demo has >2 players; coupling/speed/
    movement/economy work in any mode. 4on4-only dials (SG%, EWep, packs, powerups)
    are separate builds. Native 13ms; call one name at a time."""
    import coaching as C
    map_list = [m.strip().lower() for m in maps.split(",") if m.strip()]
    out = {}
    with pg() as conn:
        cur = conn.cursor()
        for name in [n.strip() for n in names.split(",") if n.strip()]:
            norm = "".join(c for c in name.lower() if c.isalnum())
            cur.execute("""SELECT pc.canonical_id, pc.display_name,
                                  (regexp_replace(lower(pc.display_name), '[^a-z0-9]', '', 'g') = %s
                                   OR regexp_replace(lower(pc.canonical_id), '[^a-z0-9]', '', 'g') = %s) AS exact,
                                  count(p.match_id) AS games
                           FROM players_canonical pc
                           LEFT JOIN players p ON p.canonical_id = pc.canonical_id
                           WHERE (regexp_replace(lower(pc.display_name), '[^a-z0-9]', '', 'g') LIKE %s
                                  OR regexp_replace(lower(pc.canonical_id), '[^a-z0-9]', '', 'g') LIKE %s)
                             AND NOT COALESCE(pc.hidden, FALSE)
                           GROUP BY pc.canonical_id, pc.display_name
                           ORDER BY exact DESC, games DESC, length(pc.display_name) ASC
                           LIMIT 1""", (norm, norm, norm + "%", norm + "%"))
            row = cur.fetchone()
            if not row:
                out[name] = {"error": "player not found"}
                continue
            cid, display = row["canonical_id"], row["display_name"]
            per_map_cards = {}
            for mp in map_list:
                cur.execute("""SELECT m.hub_game_id AS gid, p.player_name AS pname
                               FROM players p JOIN matches m ON m.match_id = p.match_id
                               WHERE p.canonical_id = %s AND m.match_mode = %s
                                 AND lower(m.match_map) = %s AND m.hub_game_id IS NOT NULL
                               ORDER BY m.match_date DESC LIMIT %s""", (cid, mode, mp, per_map))
                rows = cur.fetchall()
                if not rows:
                    per_map_cards[mp] = {"games": 0, "note": "no games in corpus"}
                    continue
                per_map_cards[mp] = _metric_card_for_games(C, rows, display, win=win, cid=cid,
                                                           strafe_speed=strafe_speed, fov=fov, mode=mode)
            out[display] = {"canonical_id": cid, "maps": per_map_cards}
    return {"mode": mode, "window_ms": win, "per_map": per_map, "maps_requested": map_list, "players": out}


@app.get("/api/debug/hub-coverage")
def debug_hub_coverage():
    """Audit (no auth): hub_game_id coverage across ALL matches by year + mode.
    hub_game_id is required to fetch a demo for frame-level analysis. Rows with
    NULL hub_game_id (old spreadsheet-imported, negative match_id) are invisible
    to all demo-parsing features until backfill_hub_game_id.py correlates them by
    demo filename. This quantifies the gap 2022->2026."""
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT left(match_date, 4) AS yr, match_mode AS mode,
                   count(*) AS total,
                   count(*) FILTER (WHERE hub_game_id IS NOT NULL) AS with_hub,
                   count(*) FILTER (WHERE match_id < 0) AS negative_id,
                   count(*) FILTER (WHERE demo_source_url IS NOT NULL AND demo_source_url <> '') AS has_filename
            FROM matches
            GROUP BY left(match_date, 4), match_mode
            ORDER BY yr, mode
        """)
        by = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT count(*) AS total,
                              count(*) FILTER (WHERE hub_game_id IS NOT NULL) AS with_hub,
                              count(*) FILTER (WHERE hub_game_id IS NULL) AS without_hub,
                              count(*) FILTER (WHERE match_id < 0) AS negative_id,
                              count(*) FILTER (WHERE hub_game_id IS NULL
                                  AND demo_source_url IS NOT NULL AND demo_source_url <> '') AS recoverable
                       FROM matches""")
        tot = dict(cur.fetchone())
    return {"totals": tot, "by_year_mode": by}


@app.get("/api/debug/bot-games")
def debug_bot_games(limit: int = Query(80, ge=1, le=400), mode: str = "", server: str = "",
                    q: str = "bot"):
    """Find likely BOT games for baseline calibration. Matches search term `q`
    (default 'bot'; KTX frogbot demos on Denver are tagged 'bro') in EITHER the
    demo filename/URL OR any player name. Also flags ping-0 players. Returns
    gid/map/mode/players(+ping)/source-server so we can pick frogbot duels.
    Optional: mode (1on1/2on2/4on4), server substring (e.g. an IP)."""
    srvlike = f"%{server}%" if server else "%"
    qlike = f"%{q}%"
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT m.hub_game_id AS gid, m.match_map AS map, m.match_mode AS mode,
                   left(m.match_date, 16) AS dt, m.demo_source_url AS demo,
                   bool_or(p.player_ping = 0) AS has_ping0,
                   bool_or(m.demo_source_url ILIKE %(q)s) AS demo_match,
                   bool_or(p.player_name ILIKE %(q)s) AS name_match,
                   json_agg(json_build_object('name', p.player_name, 'ping', p.player_ping)) AS players
            FROM matches m JOIN players p ON p.match_id = m.match_id
            WHERE m.hub_game_id IS NOT NULL
              AND (%(mode)s = '' OR m.match_mode = %(mode)s)
              AND m.demo_source_url ILIKE %(srv)s
            GROUP BY m.hub_game_id, m.match_map, m.match_mode, m.match_date, m.demo_source_url
            HAVING bool_or(m.demo_source_url ILIKE %(q)s) OR bool_or(p.player_name ILIKE %(q)s)
            ORDER BY m.match_date DESC
            LIMIT %(lim)s
        """, {"mode": mode, "srv": srvlike, "lim": limit, "q": qlike})
        rows = [dict(r) for r in cur.fetchall()]
    return {"count": len(rows), "q": q, "games": rows}


@app.get("/api/debug/top-of-scoreboard")
def debug_top_of_scoreboard(canonical_id: str, mode: str = "4on4", min_ping: int = 0,
                            authorization: str | None = Header(default=None)):
    """Games where the player had the most frags of everyone in the game, with their ping and
    the other players' pings. Also the player's ping spread over all games in the mode. Admin key."""
    expected = os.environ.get("SYNC_SECRET")
    if not expected or (authorization or "").removeprefix("Bearer ") != expected:
        raise HTTPException(401, "admin only")
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        cur.execute("""
            WITH g AS (
              SELECT p.match_id, p.player_name, p.player_team, p.player_frags, p.player_deaths, p.player_ping
              FROM players p JOIN matches m ON m.match_id = p.match_id
              WHERE p.canonical_id = %(cid)s AND m.match_mode = %(mode)s AND COALESCE(m.has_bots, 0) = 0)
            SELECT g.*, m.match_date, m.match_map, m.server_hostname, m.hub_game_id,
                   x.n, x.top_other, x.others
            FROM g JOIN matches m ON m.match_id = g.match_id
            JOIN LATERAL (
              SELECT count(*) + 1 AS n, max(o.player_frags) AS top_other,
                     json_agg(json_build_object('name', o.player_name, 'team', o.player_team,
                                                'frags', o.player_frags, 'ping', o.player_ping)
                              ORDER BY o.player_frags DESC) AS others
              FROM players o WHERE o.match_id = g.match_id AND o.canonical_id IS DISTINCT FROM %(cid)s) x ON TRUE
            WHERE g.player_frags >= x.top_other AND g.player_ping >= %(mp)s
            ORDER BY m.match_date DESC""", {"cid": cid, "mode": mode, "mp": min_ping})
        top = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT width_bucket(p.player_ping, 0, 200, 10) AS b, count(*) AS games
                       FROM players p JOIN matches m ON m.match_id = p.match_id
                       WHERE p.canonical_id = %s AND m.match_mode = %s AND COALESCE(m.has_bots, 0) = 0
                       GROUP BY 1 ORDER BY 1""", (cid, mode))
        spread = [{"ping_from": (r["b"] - 1) * 20, "games": r["games"]} for r in cur.fetchall()]
    return {"canonical_id": cid, "mode": mode, "min_ping": min_ping, "count": len(top), "ping_spread": spread, "games": top}


@app.get("/api/debug/player-game-list")
def debug_player_game_list(name: str,
                           maps: str = "aerowalk,ztndm3,bravado,metron,dm2,dm4,skull,dm6,pocket",
                           per_map: int = 5):
    """The exact games the movement-bymap run samples for a player: per map, the N
    most-recent 1on1 games with hub_game_id, incl mode (to confirm 1on1), ping, and
    demo/hub links."""
    map_list = [m.strip().lower() for m in maps.split(",") if m.strip()]
    norm = "".join(c for c in name.lower() if c.isalnum())
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT pc.canonical_id, pc.display_name
                       FROM players_canonical pc LEFT JOIN players p ON p.canonical_id=pc.canonical_id
                       WHERE (regexp_replace(lower(pc.display_name),'[^a-z0-9]','','g') LIKE %s
                              OR regexp_replace(lower(pc.canonical_id),'[^a-z0-9]','','g') LIKE %s)
                         AND NOT COALESCE(pc.hidden,FALSE)
                       GROUP BY pc.canonical_id, pc.display_name
                       ORDER BY (regexp_replace(lower(pc.display_name),'[^a-z0-9]','','g')=%s) DESC,
                                count(p.match_id) DESC LIMIT 1""", (norm + "%", norm + "%", norm))
        row = cur.fetchone()
        if not row:
            return {"error": "player not found"}
        cid = row["canonical_id"]
        out = {}
        for mp in map_list:
            cur.execute("""SELECT m.hub_game_id AS gid, m.match_map AS map, m.match_date AS dt,
                                  m.match_mode AS mode, p.player_ping AS ping, m.demo_source_url AS demo
                           FROM players p JOIN matches m ON m.match_id=p.match_id
                           WHERE p.canonical_id=%s AND m.match_mode='1on1' AND lower(m.match_map)=%s
                             AND m.hub_game_id IS NOT NULL
                           ORDER BY m.match_date DESC LIMIT %s""", (cid, mp, per_map))
            out[mp] = [{**dict(r), "hub": f"https://hub.quakeworld.nu/games/?gameId={r['gid']}"} for r in cur.fetchall()]
    return {"canonical_id": cid, "display": row["display_name"], "maps": out}


@app.get("/api/debug/player-games")
def debug_player_games(name: str = "cronus"):
    """Diagnose where a player's games drop out of the movement query: shows the
    resolver candidates + a staged row count through each filter."""
    norm = "".join(c for c in name.lower() if c.isalnum())
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT pc.canonical_id, pc.display_name, count(p.match_id) AS games,
                              (regexp_replace(lower(pc.display_name),'[^a-z0-9]','','g')=%s) AS exact
                       FROM players_canonical pc LEFT JOIN players p ON p.canonical_id=pc.canonical_id
                       WHERE (regexp_replace(lower(pc.display_name),'[^a-z0-9]','','g') LIKE %s
                              OR regexp_replace(lower(pc.canonical_id),'[^a-z0-9]','','g') LIKE %s)
                         AND NOT COALESCE(pc.hidden,FALSE)
                       GROUP BY pc.canonical_id, pc.display_name
                       ORDER BY exact DESC, count(p.match_id) DESC LIMIT 6""",
                    (norm, norm + "%", norm + "%"))
        cands = [dict(r) for r in cur.fetchall()]
        cid = cands[0]["canonical_id"] if cands else None
        stages, recent = {}, []
        if cid:
            def c1(sql, *a):
                cur.execute(sql, a); return cur.fetchone()["n"]
            stages["player_rows"] = c1("SELECT count(*) n FROM players WHERE canonical_id=%s", cid)
            stages["joined_matches"] = c1("SELECT count(*) n FROM players p JOIN matches m ON m.match_id=p.match_id WHERE p.canonical_id=%s", cid)
            stages["mode_1on1"] = c1("SELECT count(*) n FROM players p JOIN matches m ON m.match_id=p.match_id WHERE p.canonical_id=%s AND m.match_mode='1on1'", cid)
            stages["with_hub"] = c1("SELECT count(*) n FROM players p JOIN matches m ON m.match_id=p.match_id WHERE p.canonical_id=%s AND m.match_mode='1on1' AND m.hub_game_id IS NOT NULL", cid)
            cur.execute("""SELECT m.hub_game_id AS gid, m.match_map AS mp, m.match_mode AS mode,
                                  m.match_date AS dt, p.player_name AS pname
                           FROM players p JOIN matches m ON m.match_id=p.match_id
                           WHERE p.canonical_id=%s ORDER BY m.match_date DESC LIMIT 6""", (cid,))
            recent = [dict(r) for r in cur.fetchall()]
    return {"name": name, "resolved": cid, "candidates": cands, "stages": stages, "recent6": recent}


@app.get("/api/admin/player-cards")
def admin_player_cards(authorization: str | None = Header(default=None),
                       mode: str = "1on1"):
    """R1 Player Rating Cards: top-20 overall + top-10 of Div 1/2/3, each scored
    on the 8 Tier-A attributes as a 0-99 percentile within the rated population."""
    import bisect
    _check_admin_auth(authorization)
    MIN_ANCHOR_MATCHES = 50
    SHRINK_K = 150  # ~150 games to fully "earn" a rating
    try:
        with pg() as conn:
            cur = conn.cursor()
            # A) Ranked players + tier cutoffs (fast, indexed on the ratings table).
            cutoffs = _get_tier_cutoffs(cur, mode)
            cur.execute("""SELECT r.canonical_id, COALESCE(pc.display_name, r.canonical_id) AS display,
                                  pc.region, r.conservative, r.matches_rated
                           FROM ratings r LEFT JOIN players_canonical pc ON pc.canonical_id = r.canonical_id
                           WHERE r.mode=%s AND r.map='' AND r.matches_rated >= 10
                             AND NOT COALESCE(pc.hidden, FALSE)
                           ORDER BY r.conservative DESC""", (mode,))
            ranked = cur.fetchall()
            rated_cids = [r["canonical_id"] for r in ranked]

            # B) Aggregate Phase-1 columns ONLY for rated players — index-bounded by
            #    canonical_id, not a full-history scan (that timed out the uncached
            #    admin call). Self-join to the opponent gives map-independent RA/MH
            #    share; HAVING>=50 = the established floor we card/anchor on.
            sig = {}
            if rated_cids:
                cur.execute("""
                    SELECT p.canonical_id, COUNT(*) AS n,
                           SUM(p.player_lg_hits) AS lg_h, SUM(p.player_lg_attacks) AS lg_a,
                           SUM(p.player_rl_virtual) AS rl_v, SUM(p.player_rl_attacks) AS rl_a,
                           SUM(p.player_lg_damage_enemy) AS lg_dmg, SUM(p.player_rl_damage_enemy) AS rl_dmg,
                           SUM(p.player_ra_taken) AS ra_mine, SUM(p.player_health100_taken) AS mh_mine,
                           SUM(COALESCE(opp.player_ra_taken,0)) AS ra_opp,
                           SUM(COALESCE(opp.player_health100_taken,0)) AS mh_opp
                    FROM players p
                    JOIN matches m ON m.match_id = p.match_id
                    JOIN players opp ON opp.match_id = p.match_id AND opp.player_name <> p.player_name
                    WHERE m.match_mode = %s AND p.canonical_id = ANY(%s)
                    GROUP BY p.canonical_id
                    HAVING COUNT(*) >= 50
                """, (mode, rated_cids))

                def _ratio(a, b):
                    return (a / b) if (a is not None and b) else None

                for r in cur.fetchall():
                    n = r["n"] or 0
                    ra_m, ra_o = r["ra_mine"] or 0, r["ra_opp"] or 0
                    mh_m, mh_o = r["mh_mine"] or 0, r["mh_opp"] or 0
                    lg_dmg, rl_dmg = r["lg_dmg"] or 0, r["rl_dmg"] or 0
                    sig[r["canonical_id"]] = {
                        "matches": n,
                        "lg_acc":     _ratio(r["lg_h"], r["lg_a"]),
                        "rl_acc":     _ratio(r["rl_v"], r["rl_a"]),
                        "ra_ctrl":    _ratio(ra_m, ra_m + ra_o),
                        "mh_ctrl":    _ratio(mh_m, mh_m + mh_o),
                        "weapon_pref": _ratio(lg_dmg, lg_dmg + rl_dmg),  # LG share (style)
                    }
    except Exception as e:
        raise HTTPException(500, f"player-cards aggregation failed: {type(e).__name__}: {e}")

    # Percentile anchor = the aggregated established players; shrink each stat toward
    # the population mean by sample size before percentile-ranking.
    pop, mean = {}, {}
    for k, *_ in _CARD_ATTRS:
        vals = sorted(v[k] for v in sig.values() if v.get(k) is not None)
        pop[k] = vals
        mean[k] = (sum(vals) / len(vals)) if vals else None

    def rate(cid, key, higher):
        raw = sig[cid].get(key)
        vals = pop[key]
        mu = mean[key]
        n = sig[cid].get("matches") or 0
        if raw is None or mu is None or len(vals) < 2:
            return None
        shrunk = (n * raw + SHRINK_K * mu) / (n + SHRINK_K)
        pct = bisect.bisect_left(vals, shrunk) / (len(vals) - 1)
        if not higher:
            pct = 1 - pct
        return max(0, min(99, round(pct * 99)))

    def card_for(cid):
        n = sig[cid].get("matches") or 0
        attrs = [{"key": k, "label": lbl, "pillar": pil, "value": rate(cid, k, hb),
                  "raw": sig[cid].get(k)} for k, lbl, pil, hb in _CARD_ATTRS]
        vals = [a["value"] for a in attrs if a["value"] is not None]
        conf = "established" if n >= MIN_ANCHOR_MATCHES else ("provisional" if n >= 15 else "low")
        return {"ovr": round(sum(vals) / len(vals)) if vals else None, "attrs": attrs,
                "stat_matches": n, "confidence": conf, "weapon_pref": sig[cid].get("weapon_pref")}

    enriched = []
    for i, r in enumerate(ranked):
        p = {"canonical_id": r["canonical_id"], "display": r["display"], "region": r["region"],
             "rank": i + 1, "conservative": round(r["conservative"], 1),
             "matches": r["matches_rated"], "tier": tier_for(r["conservative"], cutoffs)}
        c = (card_for(r["canonical_id"]) if r["canonical_id"] in sig
             else {"ovr": None, "attrs": None, "stat_matches": 0, "confidence": "none"})
        p.update(c)
        enriched.append(p)

    # Only card ESTABLISHED players (>= 50 games) — the same floor as the percentile
    # anchor, so every carded player has a stable, sample-backed rating.
    MIN_CARD_MATCHES = 50

    def take(pred, n):
        out = []
        for p in enriched:
            if (p.get("stat_matches") or 0) >= MIN_CARD_MATCHES and pred(p):
                out.append(p)
                if len(out) >= n:
                    break
        return out

    def in_div(slug):
        return lambda p: bool(p["tier"]) and p["tier"]["slug"] == slug

    sections = [
        {"key": "overall", "label": "Top 20 — Overall", "players": take(lambda p: True, 20)},
        {"key": "div1", "label": "Top 10 — Div 1 (50+ games)", "players": take(in_div("div1"), 10)},
        {"key": "div2", "label": "Top 10 — Div 2 (50+ games)", "players": take(in_div("div2"), 10)},
        {"key": "div3", "label": "Top 10 — Div 3 (50+ games)", "players": take(in_div("div3"), 10)},
    ]
    return {"mode": mode, "population": len(sig),
            "attributes": [{"key": k, "label": lbl, "pillar": pil} for k, lbl, pil, *_ in _CARD_ATTRS],
            "sections": sections}


@app.get("/api/admin/status")
def admin_status(authorization: str | None = Header(default=None)):
    """One-stop admin dashboard payload: scheduler state, last sync time,
    DB row counts. Cheap (a handful of COUNT queries + one gcloud subprocess
    for the scheduler state)."""
    _check_admin_auth(authorization)

    # Scheduler state via Google Cloud Scheduler client. Cloud Run's default
    # service account needs roles/cloudscheduler.viewer (admin for pause/resume).
    sched_state = "unknown"
    sched_next = None
    try:
        from google.cloud import scheduler_v1
        client = scheduler_v1.CloudSchedulerClient()
        name = "projects/deepfrag-prod/locations/us-central1/jobs/deepfrag-periodic-sync"
        job = client.get_job(name=name)
        sched_state = scheduler_v1.Job.State(job.state).name.lower()  # ENABLED / PAUSED / DISABLED
        if job.schedule_time:
            sched_next = job.schedule_time.isoformat()
    except Exception as e:
        sched_state = f"unknown ({type(e).__name__}: {str(e)[:80]})"

    with pg() as conn:
        cur = conn.cursor()
        stats = {}
        cur.execute("SELECT COUNT(*) AS n FROM matches")
        stats["matches"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM ratings WHERE mode='1on1' AND map=''")
        stats["rated_1on1"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM servers")
        stats["servers"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM servers WHERE is_live = TRUE")
        stats["servers_live"] = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM players_canonical")
        stats["canonical_players"] = cur.fetchone()["n"]
        cur.execute("SELECT MAX(match_date) AS last FROM matches")
        stats["last_match_date"] = cur.fetchone()["last"]

    return {
        "scheduler": {"state": sched_state, "next_run": sched_next},
        "stats": stats,
        "api_revision": os.environ.get("K_REVISION", "unknown"),
        "now": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/admin/players/{canonical_id}")
def admin_player_detail(canonical_id: str,
                        authorization: str | None = Header(default=None)):
    """Admin-only deep profile. Returns ratings row + career + aliases + recent
    activity for a single canonical_id. Populates the Players-tab inspector."""
    _check_admin_auth(authorization)
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT canonical_id, display_name, login, created_at, updated_at,
                   region, region_confidence, region_distribution
            FROM players_canonical WHERE canonical_id = %s
        """, (canonical_id,))
        canon = cur.fetchone()
        if not canon:
            raise HTTPException(404, "player not found")

        cur.execute("""
            SELECT COUNT(DISTINCT m.match_id) AS matches,
                   MIN(m.match_date) AS first_match,
                   MAX(m.match_date) AS last_match,
                   COUNT(DISTINCT CASE WHEN m.match_mode='1on1' THEN m.match_id END) AS matches_1on1,
                   COUNT(DISTINCT CASE WHEN m.match_mode='2on2' THEN m.match_id END) AS matches_2on2,
                   COUNT(DISTINCT CASE WHEN m.match_mode='4on4' THEN m.match_id END) AS matches_4on4,
                   COUNT(DISTINCT CASE WHEN m.match_date::timestamptz >= NOW() - INTERVAL '90 days' THEN m.match_id END) AS matches_90d
            FROM matches m JOIN players p ON p.match_id = m.match_id
            WHERE p.canonical_id = %s
        """, (canonical_id,))
        career = dict(cur.fetchone() or {})

        cur.execute("""
            SELECT player_name, COUNT(*) AS uses
            FROM players WHERE canonical_id = %s
            GROUP BY player_name ORDER BY uses DESC LIMIT 200
        """, (canonical_id,))
        aliases = [{"name": r["player_name"], "uses": r["uses"]} for r in cur.fetchall()]

        cur.execute("""
            SELECT mode, mu, sigma, conservative, matches_rated, wins, losses, draws,
                   unique_opponents, avg_ddr, avg_frag_diff, updated_at
            FROM ratings WHERE canonical_id = %s AND map = ''
        """, (canonical_id,))
        ratings = {r["mode"]: dict(r) for r in cur.fetchall()}

        cutoffs = _get_tier_cutoffs(cur, "1on1")
        if "1on1" in ratings:
            ratings["1on1"]["tier"] = tier_for(ratings["1on1"]["conservative"], cutoffs)

    return {
        "canonical_id": canon["canonical_id"],
        "display": canon["display_name"],
        "login": canon["login"],
        "created_at": canon["created_at"],
        "updated_at": canon["updated_at"],
        "region": canon["region"],
        "region_confidence": canon["region_confidence"],
        "region_distribution": canon["region_distribution"],
        "career": career,
        "aliases": aliases,
        "ratings": ratings,
    }


def _fetch_cloudflare_pages_deploys(limit: int = 30):
    """Pull recent Cloudflare Pages deploys for the deepfrag project. Returns
    [] silently if the CF env vars aren't set so the Cloud Run feed still
    works even without Cloudflare credentials configured."""
    import requests
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    project = os.environ.get("CLOUDFLARE_PAGES_PROJECT", "deepfrag")
    if not (token and account):
        return []
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/pages/projects/{project}/deployments"
    r = requests.get(url, headers={"Authorization": f"Bearer {token}"},
                     params={"per_page": min(limit, 25)}, timeout=15)
    r.raise_for_status()
    body = r.json()
    if not body.get("success"):
        return []
    out = []
    for d in body.get("result", []):
        stage = (d.get("latest_stage") or {})
        out.append({
            "source": "pages",
            "name": d.get("short_id") or d.get("id", "")[:8],
            "create_time": d.get("created_on"),
            "image": None,
            "image_sha": (d.get("deployment_trigger") or {}).get("metadata", {}).get("commit_hash", "")[:7] or None,
            "status": stage.get("status") or "unknown",  # success / failure / active / etc
            "traffic_percent": 100 if (d.get("aliases") or [None])[0] == f"https://{project}.pages.dev" else 0,
            "active": d.get("environment") == "production" and stage.get("status") == "success" and (d.get("aliases") or [None])[0] == f"https://{project}.pages.dev",
            "url": d.get("url"),
            "environment": d.get("environment"),
        })
    return out


@app.get("/api/admin/deploys")
def admin_deploys(authorization: str | None = Header(default=None),
                  limit: int = Query(30, ge=1, le=100)):
    """Recent deploys for the Deploy log tab + dashboard latest-deploys card.
    Merges Cloud Run revisions (backend API) and Cloudflare Pages deployments
    (frontend) into one chronological list with a 'source' badge per row.
    Requires roles/run.viewer on the Cloud Run SA; CF Pages requires
    CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID env vars."""
    _check_admin_auth(authorization)
    try:
        import google.auth, google.auth.transport.requests
        import requests
        creds, _ = google.auth.default()
        creds.refresh(google.auth.transport.requests.Request())
        # Fetch revisions + active service traffic config in parallel-ish.
        svc_base = "https://run.googleapis.com/v2/projects/deepfrag-prod/locations/us-central1/services/deepfrag-api"
        headers = {"Authorization": f"Bearer {creds.token}"}
        revs_r = requests.get(f"{svc_base}/revisions?pageSize={limit}", headers=headers, timeout=15)
        svc_r = requests.get(svc_base, headers=headers, timeout=15)
        revs_r.raise_for_status()
        svc_r.raise_for_status()

        # Build a {revision_name: traffic_percent} map from the Service's
        # current traffic split — usually a single revision at 100%.
        traffic_map = {}
        for t in (svc_r.json().get("trafficStatuses") or svc_r.json().get("traffic") or []):
            rev = (t.get("revision") or "").split("/")[-1]
            if rev:
                traffic_map[rev] = t.get("percent", 0)

        out = []
        for rev in (revs_r.json().get("revisions") or []):
            name = (rev.get("name") or "").split("/")[-1]
            # Conditions[0] is usually "Ready" — surface its status + reason.
            ready_status = "unknown"
            for c in (rev.get("conditions") or []):
                if c.get("type") == "Ready":
                    ready_status = c.get("state", "unknown")
                    break
            image = ""
            containers = rev.get("containers") or []
            if containers:
                image = containers[0].get("image", "")
            out.append({
                "source": "api",
                "name": name,
                "create_time": rev.get("createTime"),
                "image": image,
                "image_sha": image.split("@sha256:")[1][:12] if "@sha256:" in image else None,
                "status": ready_status,
                "traffic_percent": traffic_map.get(name, 0),
                "active": traffic_map.get(name, 0) > 0,
            })
        # Merge in Cloudflare Pages deploys (frontend). Fails silently if env
        # vars missing — backend feed still works.
        try:
            out.extend(_fetch_cloudflare_pages_deploys(limit=limit))
        except Exception:
            pass
        # Newest first across both sources
        out.sort(key=lambda r: r["create_time"] or "", reverse=True)
        return {
            "deploys": out[:limit],
            "active_revision": next((r["name"] for r in out if r["source"] == "api" and r["active"]), None),
            "active_pages": next((r["name"] for r in out if r["source"] == "pages" and r["active"]), None),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Cloud Run API error: {type(e).__name__}: {str(e)[:200]}")


@app.get("/api/admin/activity")
def admin_activity(authorization: str | None = Header(default=None),
                   limit: int = Query(40, ge=1, le=200)):
    """Live activity feed for the admin dashboard. Returns recent system events
    composed from: matches added in last 24h, last scheduler run summary,
    invariant check status. Each event has {ts, level, tag, msg}."""
    _check_admin_auth(authorization)
    events = []
    with pg() as conn:
        cur = conn.cursor()
        # Recent matches — one event per match added (most recent first)
        cur.execute("""
            SELECT m.match_id, m.match_date, m.match_mode, m.match_map,
                   m.server_hostname,
                   string_agg(DISTINCT p.canonical_id, ', ' ORDER BY p.canonical_id) AS players
            FROM matches m
            LEFT JOIN players p ON p.match_id = m.match_id AND p.canonical_id IS NOT NULL
            WHERE m.match_date::timestamptz > NOW() - INTERVAL '24 hours'
            GROUP BY m.match_id, m.match_date, m.match_mode, m.match_map, m.server_hostname
            ORDER BY m.match_date DESC
            LIMIT %s
        """, (limit,))
        for r in cur.fetchall():
            host = (r["server_hostname"] or "").split(":")[0]
            events.append({
                "ts": r["match_date"],
                "level": "ok",
                "tag": r["match_mode"].upper(),
                "msg": f"{r['match_map']} · {r['players'] or '?'} @ {host}",
                "match_id": r["match_id"],
            })
        # Latest re-rate marker (max updated_at on ratings table)
        cur.execute("SELECT MAX(updated_at) AS last FROM ratings WHERE mode='1on1' AND map=''")
        last_rate = cur.fetchone()["last"]
        if last_rate:
            events.append({
                "ts": last_rate,
                "level": "info",
                "tag": "RATE",
                "msg": "last 1on1 rating-run completed",
            })
        # Latest server sync — max last_seen_live on servers
        cur.execute("SELECT MAX(last_seen_live) AS last, COUNT(*) FILTER (WHERE is_live) AS live FROM servers")
        srv = cur.fetchone()
        if srv["last"]:
            events.append({
                "ts": srv["last"],
                "level": "info",
                "tag": "SRV",
                "msg": f"hub sync · {srv['live']} live servers",
            })
    events.sort(key=lambda e: e["ts"] or "", reverse=True)
    return {"events": events[:limit]}


@app.post("/api/admin/scheduler/{action}")
def admin_scheduler(action: str, authorization: str | None = Header(default=None)):
    """Pause or resume the deepfrag-periodic-sync Cloud Scheduler job.
    `action` must be 'pause' or 'resume'."""
    _check_admin_auth(authorization)
    if action not in ("pause", "resume"):
        raise HTTPException(400, "action must be 'pause' or 'resume'")
    try:
        from google.cloud import scheduler_v1
        client = scheduler_v1.CloudSchedulerClient()
        name = "projects/deepfrag-prod/locations/us-central1/jobs/deepfrag-periodic-sync"
        if action == "pause":
            job = client.pause_job(name=name)
        else:
            job = client.resume_job(name=name)
        return {
            "action": action,
            "state": scheduler_v1.Job.State(job.state).name.lower(),
        }
    except Exception as e:
        raise HTTPException(500, f"scheduler {action} failed: {type(e).__name__}: {e}")


@app.post("/api/admin/rerate")
def admin_rerate(authorization: str | None = Header(default=None),
                 confirm: str = Query(...,
                     description="must equal 'I-understand-this-wipes-ratings'"),
                 mode: str = Query("1on1", pattern="^(1on1|4on4)$")):
    """Full re-rate of every 1on1 rating row. Wipes the ratings table for
    mode=1on1 (across all map buckets) and rebuilds from scratch. Takes ~3-8
    minutes; the request blocks until done.

    Use cases: algorithm change (tier breakpoints, perf weights), bug fix in
    rate.py, schema change. NOT for daily ops — that's what /api/admin/sync
    + the every-2h scheduler is for.

    Requires confirm param to prevent accidental clicks."""
    _check_admin_auth(authorization)
    if confirm != "I-understand-this-wipes-ratings":
        raise HTTPException(400, "missing confirm token")
    result = _run_script("rate.py", "--mode", mode, timeout=1200)
    # Also run invariants right after — re-rate is exactly the moment to verify.
    invariants = _run_script("tests/test_invariants.py", timeout=60)
    return {"rerate": result, "invariants": invariants}


# Postgres TZ names for the per-region heatmap. Picked to match where most
# players in each region actually live — heatmap reads naturally that way.
REGION_TIMEZONES = {
    "EU":    {"tz": "Europe/Berlin",      "label": "CET/CEST"},
    "NA":    {"tz": "America/New_York",   "label": "ET"},
    "SA":    {"tz": "America/Sao_Paulo",  "label": "BRT"},
    "OC":    {"tz": "Australia/Sydney",   "label": "AEST"},
    "AS-AF": {"tz": "Asia/Tokyo",         "label": "JST"},
    "OTHER": {"tz": "UTC",                "label": "UTC"},
    "all":   {"tz": "UTC",                "label": "UTC"},
}
REGION_LABELS = {
    "EU":    {"flag": "🇪🇺", "name": "Europe"},
    "NA":    {"flag": "🇺🇸", "name": "N. America"},
    "SA":    {"flag": "🇧🇷", "name": "S. America"},
    "OC":    {"flag": "🇦🇺", "name": "Oceania"},
    "AS-AF": {"flag": "🇯🇵", "name": "Asia/Africa"},
    "OTHER": {"flag": "🌐", "name": "Other"},
    "all":   {"flag": "🌐", "name": "All regions"},
}

@app.get("/api/admin/matches/by-region")
def admin_matches_by_region(
    authorization: str | None = Header(default=None),
    region: str = Query("all", description="all|EU|NA|SA|OC|AS-AF|OTHER"),
    window: str = Query("30", description="7|30|90|365|all"),
    mode: str = Query("all", description="all|1on1|2on2|4on4"),
):
    """Powers the admin Matches tab (Region Switcher design). Returns:
      - region_totals: per-region match count for the tab row + live indicator
      - region_summary: matches/players/servers/peak-hour for the selected region
      - top_maps / top_servers / top_players: ranked lists scoped to region+mode+window
      - heatmap: 7d × 24h grid in the region's local timezone (so the activity
        pattern reads correctly — EU evenings are EU evenings, not UTC times)
      - mode_breakdown: counts per mode for the sub-tab pills
    """
    _check_admin_auth(authorization)

    # Window → date filter (None means 'all time')
    days = None if window == "all" else int(window)
    date_filter = "" if days is None else "AND m.match_date::timestamptz >= NOW() - INTERVAL %(days)s"
    date_params = {} if days is None else {"days": f"{days} days"}
    mode_filter = "" if mode == "all" else "AND m.match_mode = %(mode)s"
    mode_params = {} if mode == "all" else {"mode": mode}
    region_filter = "" if region == "all" else "AND s.region = %(region)s"
    region_params = {} if region == "all" else {"region": region}

    tz_info = REGION_TIMEZONES.get(region, REGION_TIMEZONES["all"])
    base_params = {**date_params, **mode_params, **region_params}

    with pg() as conn:
        cur = conn.cursor()

        # Region totals — ALWAYS spans all regions so the tabs work regardless
        # of which region is currently selected. Window+mode filters DO apply
        # so the tab numbers match the window/mode picker.
        cur.execute(f"""
            SELECT COALESCE(s.region, 'OTHER') AS region,
                   COUNT(*) AS matches,
                   COUNT(*) FILTER (WHERE s.is_live) AS matches_on_live_servers,
                   COUNT(DISTINCT split_part(m.server_hostname, ':', 1)) AS servers,
                   COUNT(DISTINCT split_part(m.server_hostname, ':', 1)) FILTER (WHERE s.is_live) AS servers_live
            FROM matches m
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, region, is_live
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL {date_filter} {mode_filter}
            GROUP BY COALESCE(s.region, 'OTHER')
        """, {**date_params, **mode_params})
        region_totals = []
        total_all_regions = 0
        for r in cur.fetchall():
            region_totals.append({
                "region": r["region"],
                "flag": REGION_LABELS.get(r["region"], {}).get("flag", "🌐"),
                "name": REGION_LABELS.get(r["region"], {}).get("name", r["region"]),
                "matches": r["matches"],
                "servers": r["servers"],
                "servers_live": r["servers_live"],
            })
            total_all_regions += r["matches"]
        # Synthetic "all" row
        cur.execute(f"""
            SELECT COUNT(DISTINCT split_part(m.server_hostname, ':', 1)) FILTER (WHERE s.is_live) AS live
            FROM matches m
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, is_live
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL {date_filter} {mode_filter}
        """, {**date_params, **mode_params})
        all_live = cur.fetchone()["live"] or 0
        region_totals.insert(0, {
            "region": "all", "flag": "🌐", "name": "All regions",
            "matches": total_all_regions, "servers": None, "servers_live": all_live,
        })

        # Mode breakdown for sub-tabs (always region-scoped, never mode-filtered)
        cur.execute(f"""
            SELECT m.match_mode AS mode, COUNT(*) AS n
            FROM matches m
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, region
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL {date_filter} {region_filter}
            GROUP BY m.match_mode
        """, {**date_params, **region_params})
        mode_breakdown = {r["mode"]: r["n"] for r in cur.fetchall()}
        mode_breakdown["all"] = sum(mode_breakdown.values())

        # Region summary (selected region only, all filters applied)
        cur.execute(f"""
            SELECT COUNT(*) AS matches,
                   COUNT(DISTINCT split_part(m.server_hostname, ':', 1)) AS servers,
                   COUNT(DISTINCT split_part(m.server_hostname, ':', 1))
                     FILTER (WHERE s.is_live) AS servers_live,
                   COUNT(DISTINCT p.canonical_id) AS unique_players
            FROM matches m
            LEFT JOIN players p ON p.match_id = m.match_id
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, region, is_live
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL {date_filter} {mode_filter} {region_filter}
        """, base_params)
        summary_row = dict(cur.fetchone())

        # Peak hour — hour-of-day with the most matches, in the region's local TZ.
        cur.execute(f"""
            SELECT EXTRACT(HOUR FROM m.match_date::timestamptz AT TIME ZONE %(tz)s)::int AS hour,
                   COUNT(*) AS n
            FROM matches m
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, region
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL {date_filter} {mode_filter} {region_filter}
            GROUP BY hour ORDER BY n DESC LIMIT 1
        """, {**base_params, "tz": tz_info["tz"]})
        peak = cur.fetchone()
        summary = {
            **summary_row,
            "peak_hour": peak["hour"] if peak else None,
            "peak_hour_matches": peak["n"] if peak else 0,
            "timezone_label": tz_info["label"],
        }

        # Top maps in this scope
        cur.execute(f"""
            SELECT m.match_map AS map, COUNT(*) AS n
            FROM matches m
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, region
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL AND m.match_map IS NOT NULL
              {date_filter} {mode_filter} {region_filter}
            GROUP BY m.match_map ORDER BY n DESC LIMIT 12
        """, base_params)
        top_maps = [dict(r) for r in cur.fetchall()]

        # Top servers in this scope
        cur.execute(f"""
            SELECT split_part(m.server_hostname, ':', 1) AS host_root,
                   COUNT(*) AS n,
                   MAX(s.country) AS country,
                   BOOL_OR(s.is_live) AS is_live
            FROM matches m
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, region, country, is_live
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL
              {date_filter} {mode_filter} {region_filter}
            GROUP BY split_part(m.server_hostname, ':', 1)
            ORDER BY n DESC LIMIT 12
        """, base_params)
        top_servers = [dict(r) for r in cur.fetchall()]

        # Top players in this scope
        cur.execute(f"""
            SELECT p.canonical_id, COUNT(DISTINCT m.match_id) AS n
            FROM matches m
            JOIN players p ON p.match_id = m.match_id
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, region
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL AND p.canonical_id IS NOT NULL
              {date_filter} {mode_filter} {region_filter}
            GROUP BY p.canonical_id ORDER BY n DESC LIMIT 12
        """, base_params)
        top_players = [dict(r) for r in cur.fetchall()]

        # Hourly heatmap — 7 days × 24 hours, in region TZ. Day 0 = today,
        # day 6 = 6 days ago. Hour 0-23 in local time. NULL filled = 0.
        cur.execute(f"""
            SELECT EXTRACT(DOW FROM m.match_date::timestamptz AT TIME ZONE %(tz)s)::int AS dow,
                   EXTRACT(HOUR FROM m.match_date::timestamptz AT TIME ZONE %(tz)s)::int AS hour,
                   COUNT(*) AS n
            FROM matches m
            LEFT JOIN (
                SELECT DISTINCT ON (split_part(hostname, ':', 1))
                       split_part(hostname, ':', 1) AS host_root, region
                FROM servers ORDER BY split_part(hostname, ':', 1), is_live DESC NULLS LAST
            ) s ON s.host_root = split_part(m.server_hostname, ':', 1)
            WHERE m.server_hostname IS NOT NULL
              AND m.match_date::timestamptz >= NOW() - INTERVAL '7 days'
              {mode_filter} {region_filter}
            GROUP BY dow, hour
        """, {**mode_params, **region_params, "tz": tz_info["tz"]})
        heat_raw = {(r["dow"], r["hour"]): r["n"] for r in cur.fetchall()}
        # Build 7×24 grid: dow 1=Mon ... 0=Sun. We render Mon-Sun.
        dow_order = [1, 2, 3, 4, 5, 6, 0]  # Mon, Tue, Wed, Thu, Fri, Sat, Sun
        dow_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        heatmap_max = max(heat_raw.values()) if heat_raw else 1
        heatmap = []
        for i, dow in enumerate(dow_order):
            row = {"day": dow_labels[i], "hours": []}
            for h in range(24):
                n = heat_raw.get((dow, h), 0)
                row["hours"].append({"hour": h, "n": n, "level": min(5, int(5 * n / heatmap_max)) if heatmap_max else 0})
            heatmap.append(row)

    return {
        "region": region,
        "window": window,
        "mode": mode,
        "timezone_label": tz_info["label"],
        "timezone": tz_info["tz"],
        "region_totals": region_totals,
        "summary": summary,
        "mode_breakdown": mode_breakdown,
        "top_maps": top_maps,
        "top_servers": top_servers,
        "top_players": top_players,
        "heatmap": heatmap,
        "heatmap_max": heatmap_max,
    }


@app.post("/api/admin/sync-live")
def admin_sync_live(authorization: str | None = Header(default=None)):
    """Lightweight live-server snapshot refresh. Only runs sync_live_servers.py
    (~5-10s) — no match pull, no canonicalize, no rate. Designed to be hit
    every 60s by a dedicated Cloud Scheduler so the 'live' indicators on the
    Servers page + admin Matches tab stay fresh without piling up the heavy
    /api/admin/sync pipeline (which still runs every 2h)."""
    expected = os.environ.get("SYNC_SECRET")
    if not expected:
        raise HTTPException(503, "SYNC_SECRET not configured")
    if authorization != f"Bearer {expected}":
        raise HTTPException(401, "missing or invalid bearer token")
    return {
        "step": "sync_live_servers",
        **_run_script("sync_live_servers.py", timeout=60),
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/admin/sync")
def admin_sync(authorization: str | None = Header(default=None),
               skip_servers: bool = False,
               skip_rate: bool = False):
    """Periodic full-pull sync. Pipeline:
      1. sync_all_recent — pull every new hub match since the latest match_date
      2. canonicalize.py — assign canonical_ids for any new player names
      3. assign_player_regions.py — update player → primary region mapping
      4. sync_live_servers.py — refresh current live server snapshot (skip via ?skip_servers=true)
      5. rate.py --incremental --mode 1on1 — rate the new matches (skip via ?skip_rate=true)

    Auth: Bearer token must match SYNC_SECRET env var.
    """
    expected = os.environ.get("SYNC_SECRET")
    if not expected:
        raise HTTPException(503, "SYNC_SECRET not configured on the server")
    if authorization != f"Bearer {expected}":
        raise HTTPException(401, "missing or invalid bearer token")

    # Import here so cold-start of the public-facing endpoints doesn't pay for
    # the requests/bs4/yaml imports that only the sync path uses.
    import sync as sync_mod

    summary = {"started_at": datetime.now(timezone.utc).isoformat(), "steps": []}

    # Step 1 — fetch new matches from hub
    with pg() as conn:
        try:
            step = sync_mod.sync_all_recent(conn, workers=8)
            summary["steps"].append({"step": "sync_all_recent", **step})
        except Exception as e:
            summary["steps"].append({"step": "sync_all_recent", "error": str(e)})
            summary["ended_at"] = datetime.now(timezone.utc).isoformat()
            return summary

    # Step 2 — INCREMENTAL canonicalize (resolve only NEW names + link all NULL
    # rows). Replaces the old full-pass canonicalize.py, which re-resolved and
    # re-upserted every distinct name each run (16k+ round trips) and silently
    # timed out as the DB grew — the root of the 2026-06 stall.
    try:
        with pg() as conn:
            summary["steps"].append({"step": "canonicalize", **_canonicalize_incremental(conn)})
    except Exception as e:
        summary["steps"].append({"step": "canonicalize", "error": str(e)})

    # Step 3 — re-assign player regions (idempotent, fast)
    summary["steps"].append({"step": "assign_regions", **_run_script("assign_player_regions.py", timeout=300)})

    # Step 4 — refresh live servers snapshot (network-bound, ~10s)
    if not skip_servers:
        summary["steps"].append({"step": "sync_live_servers", **_run_script("sync_live_servers.py", timeout=120)})

    # Step 5 — incremental rate (only new matches)
    if not skip_rate:
        summary["steps"].append({"step": "rate", **_run_script("rate.py", "--mode", "1on1", "--incremental", timeout=600)})
        summary["steps"].append({"step": "rate_4on4", **_run_script("rate.py", "--mode", "4on4", "--incremental", timeout=300)})

    # Step 5b — trigger the CF Pages rebuild so the prerendered homepage re-bakes
    # with the fresh standings (proactive global cache refresh after recompute).
    # Hook URL is a Cloud Run env secret (CF_DEPLOY_HOOK), never committed.
    if not skip_rate:
        import urllib.request as _u
        hook = os.environ.get("CF_DEPLOY_HOOK")
        if hook:
            try:
                with _u.urlopen(_u.Request(hook, method="POST", data=b"{}",
                                           headers={"content-type": "application/json"}), timeout=20) as r:
                    summary["steps"].append({"step": "cf_rebuild", "status": r.status})
            except Exception as e:
                summary["steps"].append({"step": "cf_rebuild", "error": str(e)[:200]})
        else:
            summary["steps"].append({"step": "cf_rebuild", "skipped": "CF_DEPLOY_HOOK not set"})

    # Step 6 — DB invariants. Catches regressions like the matches_rated
    # inflation bug (2026-05-27) before users see them. Non-blocking: a
    # failure here doesn't roll back the sync, just surfaces in the response
    # so admin/observability tools can alert on it.
    summary["steps"].append({"step": "invariants", **_run_script("tests/test_invariants.py", timeout=60)})

    # Step 7 — freshness watchdog: right after a sync, if the pipeline is STILL
    # stale/behind, that's a real problem → alert (throttled). This is the alarm
    # the 2026-06 silent stall lacked.
    try:
        with pg() as conn:
            summary["steps"].append({"step": "freshness", **_evaluate_freshness(conn)})
    except Exception as e:
        summary["steps"].append({"step": "freshness", "error": str(e)})

    summary["ended_at"] = datetime.now(timezone.utc).isoformat()
    return summary


def _ensure_canon_review_schema(cur):
    """Soft-delete + review flags on profiles, and a persistent merge table that
    canonicalize.py honors so manual links survive re-runs."""
    cur.execute("ALTER TABLE players_canonical ADD COLUMN IF NOT EXISTS hidden BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("ALTER TABLE players_canonical ADD COLUMN IF NOT EXISTS reviewed BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("""CREATE TABLE IF NOT EXISTS canon_merges (
        source_canonical_id TEXT PRIMARY KEY,
        target_canonical_id TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT now()
    )""")


@app.get("/api/admin/canon/review")
def admin_canon_review(authorization: str | None = Header(default=None),
                       min_matches: int = Query(20, ge=0),
                       max_matches: int = Query(100, ge=1),
                       only_isolated: bool = Query(True)):
    """Profiles in the [min,max] match range for cleanup review (ladder-admin).
    `only_isolated` = just those with a single name-variant (don't connect to any
    other profile) — the alts/junk most likely to need delete/link."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        cur = conn.cursor()
        _ensure_canon_review_schema(cur)
        cur.execute("""
            WITH mc AS (
                SELECT canonical_id, COUNT(*) AS matches
                FROM players GROUP BY canonical_id
            ),
            vc AS (
                SELECT canonical_id, COUNT(*) AS variants
                FROM player_name_map GROUP BY canonical_id
            )
            SELECT pc.canonical_id, pc.display_name AS display, pc.region,
                   mc.matches, COALESCE(vc.variants, 0) AS variants,
                   (SELECT MAX(m.match_date) FROM players p JOIN matches m ON m.id = p.match_id
                      WHERE p.canonical_id = pc.canonical_id) AS last_seen
            FROM players_canonical pc
            JOIN mc ON mc.canonical_id = pc.canonical_id
            LEFT JOIN vc ON vc.canonical_id = pc.canonical_id
            WHERE NOT pc.hidden AND NOT pc.reviewed
              AND mc.matches BETWEEN %s AND %s
              AND (%s = FALSE OR COALESCE(vc.variants,0) <= 1)
            ORDER BY mc.matches DESC, pc.display_name
        """, (min_matches, max_matches, only_isolated))
        rows = cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        ls = d.get("last_seen")
        d["last_seen"] = ls.isoformat() if hasattr(ls, "isoformat") else ls
        out.append(d)
    return {"profiles": out, "count": len(out)}


@app.post("/api/admin/canon/{canonical_id}/review")
def admin_canon_review_action(canonical_id: str, authorization: str | None = Header(default=None),
                             action: str = Body(..., embed=True),
                             target: str | None = Body(default=None, embed=True)):
    """Resolve one profile from the cleanup queue (ladder-admin):
      action='keep'   → mark reviewed, leave as-is
      action='delete' → hide everywhere (soft; match data untouched, reversible)
      action='merge'  → re-point this profile's matches+names into `target`,
                        hide the source, and record it so canonicalize keeps it."""
    _check_ladder_admin(authorization)
    if action not in ("keep", "delete", "merge"):
        raise HTTPException(400, "action must be keep|delete|merge")
    with pg() as conn:
        cur = conn.cursor()
        _ensure_canon_review_schema(cur)
        cur.execute("SELECT 1 FROM players_canonical WHERE canonical_id=%s", (canonical_id,))
        if not cur.fetchone():
            raise HTTPException(404, "profile not found")
        if action == "keep":
            cur.execute("UPDATE players_canonical SET reviewed=TRUE WHERE canonical_id=%s", (canonical_id,))
        elif action == "delete":
            cur.execute("UPDATE players_canonical SET hidden=TRUE, reviewed=TRUE WHERE canonical_id=%s", (canonical_id,))
        else:  # merge
            if not target or target == canonical_id:
                raise HTTPException(400, "merge needs a different target profile")
            cur.execute("SELECT 1 FROM players_canonical WHERE canonical_id=%s", (target,))
            if not cur.fetchone():
                raise HTTPException(404, "target profile not found")
            cur.execute("UPDATE players SET canonical_id=%s WHERE canonical_id=%s", (target, canonical_id))
            cur.execute("UPDATE player_name_map SET canonical_id=%s WHERE canonical_id=%s", (target, canonical_id))
            cur.execute("""INSERT INTO canon_merges (source_canonical_id, target_canonical_id)
                           VALUES (%s,%s) ON CONFLICT (source_canonical_id)
                           DO UPDATE SET target_canonical_id=EXCLUDED.target_canonical_id""",
                        (canonical_id, target))
            cur.execute("UPDATE players_canonical SET hidden=TRUE, reviewed=TRUE WHERE canonical_id=%s", (canonical_id,))
        conn.commit()
    return {"canonical_id": canonical_id, "action": action, "target": target}


@app.post("/api/admin/canon/hide-bulk")
def admin_canon_hide_bulk(authorization: str | None = Header(default=None),
                          canonical_ids: list[str] = Body(..., embed=True),
                          hidden: bool = Body(True, embed=True)):
    """Bulk soft-delete (or restore) profiles — for clearing impostor / fan / alt
    accounts out of search in one shot (ladder-admin). Reversible: pass
    hidden=false to restore. Match data is never touched, only the flag."""
    _check_ladder_admin(authorization)
    ids = [c.strip() for c in canonical_ids if c and c.strip()]
    if not ids:
        raise HTTPException(400, "canonical_ids required")
    with pg() as conn:
        cur = conn.cursor()
        _ensure_canon_review_schema(cur)
        cur.execute("""UPDATE players_canonical SET hidden=%s, reviewed=TRUE
                       WHERE canonical_id = ANY(%s)
                       RETURNING canonical_id, display_name""", (hidden, ids))
        changed = cur.fetchall()
        conn.commit()
    return {"hidden": hidden, "requested": len(ids), "updated": len(changed),
            "profiles": [dict(r) for r in changed]}


def _assign_canonical_from_map(conn):
    """Link every player row that has no canonical_id to the canonical it maps to
    in player_name_map. O(rows), no fuzzy."""
    cur = conn.cursor()
    cur.execute("""UPDATE players p SET canonical_id = nm.canonical_id
                   FROM player_name_map nm
                   WHERE p.canonical_id IS NULL AND p.player_name = nm.raw_name""")
    assigned = cur.rowcount
    conn.commit()
    return assigned


def _apply_alias_drift(conn, var2cid: dict, login2cid: dict, displays: dict) -> dict:
    """aliases.yaml is authoritative, but until 2026-09-15 only the manual
    /api/admin/apply-aliases click ever re-pointed names that were ALREADY in
    player_name_map when an alias was added — a committed `war/george -> war`
    sat unapplied until someone remembered, leaving a stray `war_george`
    profile with its own 17 matches and a phantom rating. This runs the same
    repoint inside every 2h sync: for each mapped raw name whose normalized
    form (or hub login) is an explicit alias variant but whose canonical
    differs, re-point players + name_map, make sure the target profile row
    exists, hide the profile it emptied, and drop that profile's now-orphaned
    rating rows (its matches rate under the target on the next full re-rate).
    O(name_map) in Python + a few bulk UPDATEs — no fuzzy pass, no full scan
    of players by name."""
    import name_canon
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.cursor()
    cur.execute("SELECT raw_name, canonical_id FROM player_name_map")
    rows = cur.fetchall()
    login_by_name = {}
    if login2cid:
        cur.execute("""SELECT DISTINCT player_name, player_login FROM players
                       WHERE player_login = ANY(%s)""", (list(login2cid),))
        login_by_name = {r["player_name"]: r["player_login"] for r in cur.fetchall()}
    repoint, emptied = [], set()
    for r in rows:
        raw, current = r["raw_name"], r["canonical_id"]
        target = login2cid.get(login_by_name.get(raw)) or var2cid.get(name_canon.normalize(raw))
        if target and target != current:
            repoint.append((target, raw))
            emptied.add(current)
    if not repoint:
        return {"alias_repointed": 0, "alias_orphans_hidden": 0}
    _ensure_canon_review_schema(cur)
    targets = sorted({t for t, _ in repoint})
    psycopg2.extras.execute_values(cur,
        "INSERT INTO players_canonical (canonical_id, display_name, login, created_at, updated_at) "
        "VALUES %s ON CONFLICT (canonical_id) DO NOTHING",
        [(t, displays.get(t, t), "", now, now) for t in targets], page_size=500)
    psycopg2.extras.execute_values(cur,
        "UPDATE players SET canonical_id=data.cid FROM (VALUES %s) AS data(cid, raw) "
        "WHERE players.player_name = data.raw", repoint, page_size=2000)
    psycopg2.extras.execute_values(cur,
        "UPDATE player_name_map SET canonical_id=data.cid, source='manual' "
        "FROM (VALUES %s) AS data(cid, raw) WHERE player_name_map.raw_name = data.raw",
        repoint, page_size=2000)
    cur.execute("""UPDATE players_canonical SET hidden=TRUE
                   WHERE canonical_id = ANY(%s)
                     AND NOT EXISTS (SELECT 1 FROM players p
                                     WHERE p.canonical_id = players_canonical.canonical_id)
                   RETURNING canonical_id""", (sorted(emptied),))
    hidden = [r["canonical_id"] for r in cur.fetchall()]
    if hidden:
        cur.execute("DELETE FROM ratings WHERE canonical_id = ANY(%s)", (hidden,))
        cur.execute("SELECT to_regclass('map_residuals') IS NOT NULL AS ok")
        if cur.fetchone()["ok"]:
            cur.execute("DELETE FROM map_residuals WHERE canonical_id = ANY(%s)", (hidden,))
    conn.commit()
    print(f"[canonicalize] alias drift: re-pointed {len(repoint)} name(s) -> {targets[:10]}; "
          f"hid emptied profile(s) {hidden[:10]}", flush=True)
    return {"alias_repointed": len(repoint), "alias_targets": targets[:20],
            "alias_orphans_hidden": len(hidden), "alias_orphans": hidden[:20]}


def _canonicalize_incremental(conn):
    """INCREMENTAL canonicalize — replaces the O(n) full pass that re-resolved and
    re-upserted EVERY distinct name (16k+ per-row round trips) on every run and
    timed out as the DB grew.

    Only NEW names (not yet in player_name_map) are resolved + batch-upserted,
    then every NULL-canonical row is linked from the (now-complete) map. Cost is
    O(new names), not O(all names). Returns a small summary."""
    import name_canon
    c = name_canon.Canonicalizer.load()
    # Snapshot the EXPLICIT aliases.yaml index before resolve() starts minting
    # new canonicals / recording fuzzy variants into c.records — the drift pass
    # below must only enforce what a human wrote in the file.
    alias_var2cid = {v: cid for cid, rec in c.records.items() for v in rec.variants}
    alias_login2cid = dict(c.login_index)
    alias_display = {cid: rec.display for cid, rec in c.records.items()}
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.cursor()
    # Distinct player names with no map entry yet — most common first so each new
    # canonical gets its busiest variant as the display name.
    cur.execute("""SELECT p.player_name, COALESCE(NULLIF(p.player_login,''),NULL) AS login, count(*) AS n
                   FROM players p
                   LEFT JOIN player_name_map nm ON nm.raw_name = p.player_name
                   WHERE nm.raw_name IS NULL AND p.player_name IS NOT NULL
                   GROUP BY p.player_name, p.player_login
                   ORDER BY n DESC""")
    rows = cur.fetchall()
    canon_by_cid = {}      # cid -> (cid, display, login, now, now)  (dedup per batch)
    map_rows = []          # (raw_name, cid, source, confidence, now)
    seen_names = set()     # player_name_map is keyed by raw_name, but the query groups
                           # by (player_name, player_login) — so one in-game name used
                           # under two logins yields two rows with the SAME raw_name.
                           # Feeding both to "INSERT ... ON CONFLICT (raw_name)" trips
                           # Postgres' CardinalityViolation ("cannot affect row a second
                           # time") and kills the whole batch. Keep only the busiest
                           # variant (rows are ORDER BY n DESC → first-seen wins).
    for r in rows:
        name, login = r["player_name"], r["login"]
        if name in seen_names:
            continue
        seen_names.add(name)
        cid, decision = c.resolve(name, login)
        if cid not in canon_by_cid:
            display = name_canon.clean_for_display(name) or name
            canon_by_cid[cid] = (cid, display, login or "", now, now)
        map_rows.append((name, cid, decision, 1.0, now))
    if map_rows:
        psycopg2.extras.execute_values(cur,
            "INSERT INTO players_canonical (canonical_id, display_name, login, created_at, updated_at) "
            "VALUES %s ON CONFLICT (canonical_id) DO UPDATE SET updated_at=EXCLUDED.updated_at",
            list(canon_by_cid.values()), page_size=1000)
        psycopg2.extras.execute_values(cur,
            "INSERT INTO player_name_map (raw_name, canonical_id, source, confidence, created_at) "
            "VALUES %s ON CONFLICT (raw_name) DO UPDATE SET canonical_id=EXCLUDED.canonical_id, source=EXCLUDED.source",
            map_rows, page_size=1000)
        conn.commit()
    # Existing names whose mapping disagrees with aliases.yaml (alias added
    # after the name was first seen) — re-point before linking NULL rows.
    drift = _apply_alias_drift(conn, alias_var2cid, alias_login2cid, alias_display)
    assigned = _assign_canonical_from_map(conn)
    cur.execute("SELECT count(*) AS n FROM players WHERE canonical_id IS NULL")
    still = cur.fetchone()["n"]
    return {"new_names_resolved": len(map_rows), "rows_assigned": assigned,
            "still_unassigned": still, **drift}


@app.post("/api/admin/canon/backfill-unassigned")
def admin_canon_backfill(authorization: str | None = Header(default=None)):
    """One-click fix for orphaned (canonical_id NULL) rows: resolve any brand-new
    names (incremental, batched) then link everything from player_name_map.
    Ladder-admin or god key."""
    _check_ladder_admin(authorization)
    with pg() as conn:
        res = _canonicalize_incremental(conn)
    return res


@app.post("/api/admin/apply-aliases")
def admin_apply_aliases(authorization: str | None = Header(default=None)):
    """FAST path: apply ONLY the explicit aliases.yaml entries (display name +
    re-point each variant/login to its canonical) — no fuzzy matching, so it
    finishes in seconds even at 159k matches (the full canonicalize.py O(n²)
    fuzzy pass times out at 600s). Use this to apply manual name fixes/merges.
    Ladder-admin."""
    _check_ladder_admin(authorization)
    import name_canon as NC
    import yaml as _yaml
    aliases = _yaml.safe_load(open(NC.ALIASES_PATH)) or {}
    var2cid, login2cid, displays = {}, {}, {}
    for cid, payload in aliases.items():
        payload = payload or {}
        displays[cid] = (payload.get("display") or cid, payload.get("login") or "")
        var2cid[cid.lower()] = cid
        for v in payload.get("variants", []):
            var2cid[str(v).lower()] = cid
        if payload.get("login"):
            login2cid[payload["login"]] = cid
    now = datetime.now(timezone.utc).isoformat()
    with pg() as conn:
        cur = conn.cursor()
        _ensure_canon_review_schema(cur)
        # 1. upsert display/login for each aliased canonical
        for cid, (disp, login) in displays.items():
            cur.execute("""INSERT INTO players_canonical (canonical_id, display_name, login, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,%s)
                           ON CONFLICT(canonical_id) DO UPDATE SET
                             display_name=EXCLUDED.display_name,
                             login=COALESCE(NULLIF(EXCLUDED.login,''), players_canonical.login),
                             updated_at=EXCLUDED.updated_at""",
                        (cid, disp, login, now, now))
        # 2. find raw names that map to an aliased canonical (login first, else normalized variant)
        cur.execute("SELECT DISTINCT player_name, COALESCE(NULLIF(player_login,''),NULL) AS login FROM players")
        repoint = []
        for r in cur.fetchall():
            raw, login = r["player_name"], r["login"]
            target = login2cid.get(login) if login else None
            if not target:
                target = var2cid.get(NC.normalize(raw))
            if target:
                repoint.append((target, raw))
        # 3. re-point players + name_map (bulk)
        if repoint:
            psycopg2.extras.execute_values(
                cur, "UPDATE players SET canonical_id=data.cid FROM (VALUES %s) AS data(cid, raw) "
                     "WHERE players.player_name = data.raw", repoint, page_size=2000)
            psycopg2.extras.execute_values(
                cur, "UPDATE player_name_map SET canonical_id=data.cid FROM (VALUES %s) AS data(cid, raw) "
                     "WHERE player_name_map.raw_name = data.raw", repoint, page_size=2000)
        # 4. hide canonicals orphaned by merges (0 player rows now)
        cur.execute("""UPDATE players_canonical SET hidden=TRUE
                       WHERE canonical_id NOT IN (SELECT DISTINCT canonical_id FROM players WHERE canonical_id IS NOT NULL)""")
        orphaned = cur.rowcount
        conn.commit()
    return {"aliased_canonicals": len(displays), "rows_repointed": len(repoint), "orphans_hidden": orphaned}


@app.post("/api/admin/recanonicalize")
def admin_recanonicalize(authorization: str | None = Header(default=None)):
    """Run ONLY the name-canonicalization pass (apply aliases.yaml + name fixes)
    without the heavy match-pull/rating. Fast way to apply display/merge fixes.
    Returns canonicalize.py's full output so errors are visible. Ladder-admin."""
    _check_ladder_admin(authorization)
    r = _run_script("canonicalize.py", timeout=1500)
    # Also log to Cloud Run stdout so the error is greppable server-side.
    print(f"[recanon] rc={r.get('returncode')}\nSTDOUT_TAIL:\n{r.get('stdout_tail','')}\n"
          f"STDERR_TAIL:\n{r.get('stderr_tail','')}", flush=True)
    return r


@app.post("/api/admin/maps/seed-geometry")
def admin_seed_map_geometry(authorization: str | None = Header(default=None)):
    """One-shot (re-runnable) setup for the map annotator:
      1. CREATE TABLE map_annotations IF NOT EXISTS (idempotent migration).
      2. Run seed_map_geometry.py to fetch + cache loc/triangle geometry for
         all known maps into map_annotations.geometry.
    Runs inside Cloud Run, which is the only place with both the Cloud SQL
    socket and outbound internet to reach the geometry source. Safe to re-run:
    geometry is refreshed, user-authored spawns/teles are preserved."""
    _check_admin_auth(authorization)
    # 1. Idempotent table create (mirrors schema.sql).
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS map_annotations (
                map         TEXT PRIMARY KEY,
                spawns      JSONB NOT NULL DEFAULT '[]'::jsonb,
                teles       JSONB NOT NULL DEFAULT '[]'::jsonb,
                geometry    JSONB,
                locked      BOOLEAN NOT NULL DEFAULT FALSE,
                updated_by  TEXT,
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.commit()
    # 2. Seed geometry (subprocess; passes prod PG_URL through the env). The
    #    legacy-spawns import is a no-op in prod (the sandbox file isn't there).
    return {
        "step": "seed_map_geometry",
        **_run_script("seed_map_geometry.py", timeout=600),
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }


# ── Sage data connector (read-only, key-authenticated) — see connector.py ─────
from connector import router as _connector_router  # noqa: E402
app.include_router(_connector_router)


# ── Community polls (standalone vote pages) — see vote.py ─────────────────────
from vote import router as _vote_router  # noqa: E402
app.include_router(_vote_router)


# ── Server join log (owner only: IPs and nicks of everyone joining our servers) — see player_log.py
from player_log import router as _player_log_router  # noqa: E402
app.include_router(_player_log_router)


# ── Live fleet status for the cockpit page and the Stream Deck plugin — see cockpit.py
from cockpit import router as _cockpit_router  # noqa: E402
app.include_router(_cockpit_router)
from training import router as _training_router  # noqa: E402
app.include_router(_training_router)


# ── Bot lab dashboard (open to read: results the private bot lab on the iMac posts here) — see bot_lab.py
from bot_lab import router as _bot_lab_router  # noqa: E402
app.include_router(_bot_lab_router)


# ── Game Report (2026-10-17, Peter) ──────────────────────────────────────────
# A player's last games on the coaching page, each with a "Game Report": the game's
# key moments for that player (highlights, lowlights, 2-minute blocks), hub deep links
# at those timestamps, and 2-3 "rewinds" — locked spawns where a better first move or
# an item on time was available — shown with the team's MM2 in the 20 s before, the
# answer, and the MM2 line to send. Built from the mvd-api on first request and cached
# in game_reports (one row per game × player × VERSION). 4on4 only for now.
import game_report as GRPT
from pydantic import BaseModel  # noqa: E402


def _game_report_ensure(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS game_reports (
        hub_game_id BIGINT NOT NULL, canonical_id TEXT NOT NULL, version INT NOT NULL,
        mode TEXT, map TEXT, played_at TIMESTAMPTZ, report JSONB NOT NULL,
        built_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (hub_game_id, canonical_id))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS game_report_answers (
        id BIGSERIAL PRIMARY KEY, hub_game_id BIGINT NOT NULL, canonical_id TEXT NOT NULL,
        rewind_idx INT NOT NULL, answer TEXT NOT NULL, discord_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
    cur.execute("CREATE INDEX IF NOT EXISTS gra_key ON game_report_answers (hub_game_id, canonical_id, rewind_idx)")


def _resolve_cid(cur, canonical_id: str) -> str:
    """/coach/player/Schotty and /coach/player/schotty are the same player; a merged id
    follows the merge (same rule as the fours coach)."""
    cur.execute("""SELECT canonical_id FROM players_canonical WHERE canonical_id=%s OR LOWER(canonical_id)=LOWER(%s)
                   ORDER BY (canonical_id=%s) DESC LIMIT 1""", (canonical_id, canonical_id, canonical_id))
    hit = cur.fetchone()
    if hit:
        canonical_id = hit["canonical_id"]
    return _resolve_merged_canonical(cur, canonical_id)


@app.get("/api/players/{canonical_id}/recent-games")
def api_recent_games(canonical_id: str, response: Response, mode: str = "4on4", limit: int = 10, offset: int = 0):
    """The player's last N games in one mode with the team score and W/L (the /full list
    has no 4on4 outcome), teammates and opponents, and whether a Game Report exists.
    `offset` pages back (the full games table); a game with a current report carries a
    short `report_summary` (the compare line and the player's row of the all-eight table)."""
    mode = mode if mode in ("4on4", "1on1", "2on2") else "4on4"
    limit = max(1, min(int(limit or 10), 100))
    offset = max(0, int(offset or 0))
    response.headers["Cache-Control"] = "public, max-age=300"
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        _game_report_ensure(cur)
        if mode == "1on1":
            cur.execute("""
                WITH me AS (
                    SELECT m.match_id, m.match_date, m.match_mode, m.match_map, m.server_hostname, m.has_bots,
                           p.player_name, p.player_frags, p.player_deaths
                    FROM matches m JOIN players p ON p.match_id = m.match_id
                    WHERE p.canonical_id = %(cid)s AND m.match_mode = '1on1'
                    ORDER BY m.match_date DESC LIMIT %(lim)s OFFSET %(off)s)
                SELECT me.*, me.player_frags AS my_total,
                       (SELECT p2.player_frags FROM players p2 WHERE p2.match_id = me.match_id AND p2.canonical_id IS DISTINCT FROM %(cid)s LIMIT 1) AS opp_total,
                       (SELECT COALESCE(pc.display_name, p2.canonical_id, p2.player_name) FROM players p2
                          LEFT JOIN players_canonical pc ON pc.canonical_id = p2.canonical_id
                          WHERE p2.match_id = me.match_id AND p2.canonical_id IS DISTINCT FROM %(cid)s LIMIT 1) AS opp_names,
                       NULL AS my_names, NULL AS player_team, NULL AS opp_team,
                       (SELECT jsonb_build_object('compare', g.report->'compare', 'me', (SELECT t FROM jsonb_array_elements(g.report->'table') WITH ORDINALITY x(t, i) WHERE (t->>'me')::boolean LIMIT 1),
                                                   'rank', (SELECT i FROM jsonb_array_elements(g.report->'table') WITH ORDINALITY x(t, i) WHERE (t->>'me')::boolean LIMIT 1),
                                                   'of', jsonb_array_length(COALESCE(g.report->'table', '[]'::jsonb)))
                        FROM game_reports g WHERE g.hub_game_id = me.match_id AND g.canonical_id = %(cid)s AND g.version = %(ver)s) AS rsum
                FROM me ORDER BY me.match_date DESC""", {"cid": cid, "lim": limit, "off": offset, "ver": GRPT.VERSION})
        else:
            cur.execute("""
                WITH me AS (
                    SELECT m.match_id, m.match_date, m.match_mode, m.match_map, m.server_hostname, m.has_bots,
                           p.player_team, p.player_name, p.player_frags, p.player_deaths
                    FROM matches m JOIN players p ON p.match_id = m.match_id
                    WHERE p.canonical_id = %(cid)s AND m.match_mode = %(mode)s
                    ORDER BY m.match_date DESC LIMIT %(lim)s OFFSET %(off)s),
                side AS (
                    SELECT p.match_id, p.player_team, SUM(p.player_frags) AS total, COUNT(*) AS n,
                           STRING_AGG(COALESCE(pc.display_name, p.canonical_id, p.player_name), ', ' ORDER BY p.player_frags DESC) AS names
                    FROM players p LEFT JOIN players_canonical pc ON pc.canonical_id = p.canonical_id
                    WHERE p.match_id IN (SELECT match_id FROM me)
                    GROUP BY p.match_id, p.player_team)
                SELECT me.*, mine.total AS my_total, mine.names AS my_names,
                       theirs.total AS opp_total, theirs.names AS opp_names, theirs.player_team AS opp_team,
                       (SELECT jsonb_build_object('compare', g.report->'compare', 'me', (SELECT t FROM jsonb_array_elements(g.report->'table') WITH ORDINALITY x(t, i) WHERE (t->>'me')::boolean LIMIT 1),
                                                   'rank', (SELECT i FROM jsonb_array_elements(g.report->'table') WITH ORDINALITY x(t, i) WHERE (t->>'me')::boolean LIMIT 1),
                                                   'of', jsonb_array_length(COALESCE(g.report->'table', '[]'::jsonb)))
                        FROM game_reports g WHERE g.hub_game_id = me.match_id AND g.canonical_id = %(cid)s AND g.version = %(ver)s) AS rsum
                FROM me
                LEFT JOIN side mine ON mine.match_id = me.match_id AND mine.player_team IS NOT DISTINCT FROM me.player_team
                LEFT JOIN LATERAL (SELECT * FROM side s WHERE s.match_id = me.match_id AND s.player_team IS DISTINCT FROM me.player_team
                                   ORDER BY s.total DESC LIMIT 1) theirs ON true
                ORDER BY me.match_date DESC""", {"cid": cid, "mode": mode, "lim": limit, "off": offset, "ver": GRPT.VERSION})
        rows = [dict(r) for r in cur.fetchall()]
    out = []
    for r in rows:
        mt, ot = r.get("my_total"), r.get("opp_total")
        win = None if mt is None or ot is None or mt == ot else (mt > ot)
        out.append({"hub_game_id": r["match_id"], "date": str(r["match_date"]), "map": r["match_map"], "mode": r["match_mode"],
                    "server": r.get("server_hostname"), "has_bots": bool(r.get("has_bots")), "team": r.get("player_team"),
                    "my_score": mt, "opp_score": ot, "win": win, "frags": r.get("player_frags"), "deaths": r.get("player_deaths"),
                    "teammates": r.get("my_names"), "opponents": r.get("opp_names"), "has_report": r.get("rsum") is not None,
                    "report_summary": _report_summary(r.get("rsum")), "report_available": r["match_mode"] == "4on4"})
    return {"canonical_id": cid, "mode": mode, "offset": offset, "games": out}


def _report_summary(rs):
    """The games-table line for a game with a current report: the compare sentence, the
    player's impact rank of the eight and the numbers of their row."""
    if not rs:
        return None
    me = rs.get("me") or {}
    keep = ("impact", "adj", "dmg_pm", "sddr", "deaths", "quads", "pents", "ra", "mm2")
    return {"compare": rs.get("compare"), "rank": rs.get("rank"), "of": rs.get("of"),
            **{k: me.get(k) for k in keep if k in me}}


@app.get("/api/players/{canonical_id}/games/{game_id}/report")
def api_game_report(canonical_id: str, game_id: int, response: Response, fresh: str | None = None):
    """Build (first call, ~20-40 s: the parser reads the demo) or return the cached Game
    Report for this player in this game. `fresh=<anything>` rebuilds."""
    response.headers["Cache-Control"] = "public, max-age=600"
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        _game_report_ensure(cur)
        if not fresh:
            cur.execute("SELECT report, built_at FROM game_reports WHERE hub_game_id=%s AND canonical_id=%s AND version=%s",
                        (game_id, cid, GRPT.VERSION))
            row = cur.fetchone()
            if row:
                return {"cached": True, "built_at": str(row["built_at"]), **row["report"]}
        cur.execute("""SELECT m.match_mode, m.match_map, m.match_date, p.player_name, p.player_team
                       FROM matches m JOIN players p ON p.match_id = m.match_id
                       WHERE m.match_id = %s AND p.canonical_id = %s LIMIT 1""", (game_id, cid))
        mrow = cur.fetchone()
        if not mrow:
            raise HTTPException(404, "match not found for player")
        if mrow["match_mode"] != "4on4":
            raise HTTPException(422, "game reports are 4on4 only for now")
        cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id=%s", (cid,))
        pr = cur.fetchone()
        display = (pr and pr["display_name"]) or cid

    # Demo parsing is slow — everything below runs OUTSIDE the pooled connection (see pg()).
    def get(path):
        try:
            return _mvd_get(path)[0]
        except Exception:
            return None
    ov = GRPT.fetch_overview(game_id, get)
    if not ov:
        raise HTTPException(502, "the demo parser could not load this game")
    key = None
    want = _enh_norm(mrow["player_name"])
    for p in ov.get("players") or []:
        if want and _enh_norm(p.get("name")) == want:
            key = p["name"]; break
    key = key or GRPT.resolve_me(ov, [mrow["player_name"], display, cid])
    if not key:
        raise HTTPException(422, "player not found in the demo")
    data = GRPT.fetch_rest(game_id, get, key)
    report = GRPT.compute(ov, data, key, game_id, mrow["match_map"])
    if not report:
        raise HTTPException(422, "demo not analyzable")
    report["display"] = display; report["canonical_id"] = cid; report["played_at"] = str(mrow["match_date"])
    try:
        with pg() as conn:
            cur = conn.cursor()
            cur.execute("""INSERT INTO game_reports (hub_game_id, canonical_id, version, mode, map, played_at, report)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (hub_game_id, canonical_id) DO UPDATE SET
                               version=EXCLUDED.version, report=EXCLUDED.report, built_at=now()""",
                        (game_id, cid, GRPT.VERSION, mrow["match_mode"], mrow["match_map"], mrow["match_date"], json.dumps(report)))
            conn.commit()
    except Exception:
        pass
    return {"cached": False, **report}


class _RewindAnswer(BaseModel):
    idx: int
    answer: str


@app.post("/api/players/{canonical_id}/games/{game_id}/report/answers")
def api_game_report_answer(canonical_id: str, game_id: int, body: _RewindAnswer, authorization: str | None = Header(None)):
    """What the player typed for a rewind. Kept per Discord user when signed in (the page
    also keeps it in the browser), so the coach can grade answers later."""
    u = _current_user(authorization, required=False)
    ans = (body.answer or "").strip()[:2000]
    if not ans:
        raise HTTPException(400, "empty answer")
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        _game_report_ensure(cur)
        cur.execute("INSERT INTO game_report_answers (hub_game_id, canonical_id, rewind_idx, answer, discord_id) VALUES (%s,%s,%s,%s,%s)",
                    (game_id, cid, int(body.idx), ans, (u or {}).get("discord_id") if u else None))
        conn.commit()
    return {"ok": True}


@app.get("/api/players/{canonical_id}/games/{game_id}/report/answers")
def api_game_report_answers(canonical_id: str, game_id: int, authorization: str | None = Header(None)):
    u = _current_user(authorization, required=False)
    if not u:
        return {"answers": []}
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        _game_report_ensure(cur)
        cur.execute("""SELECT rewind_idx, answer, created_at FROM game_report_answers
                       WHERE hub_game_id=%s AND canonical_id=%s AND discord_id=%s ORDER BY created_at""",
                    (game_id, cid, u["discord_id"]))
        return {"answers": [{"idx": r["rewind_idx"], "answer": r["answer"], "at": str(r["created_at"])} for r in cur.fetchall()]}


# ── Twitch VOD for a game (2026-10-17, Peter: streamers can jump to a moment with voice comms) ──
# Needs TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET in the Cloud Run env (a Twitch app, client
# credentials flow). Without them the endpoint answers 503 and the page falls back to a
# manual "VOD URL + stream start time" box.
_TW = {"token": None, "exp": 0.0}


def _twitch_token():
    cid, sec = os.environ.get("TWITCH_CLIENT_ID"), os.environ.get("TWITCH_CLIENT_SECRET")
    if not cid or not sec:
        return None
    if _TW["token"] and _TW["exp"] > _time.time() + 60:
        return _TW["token"]
    import urllib.parse, urllib.request
    data = urllib.parse.urlencode({"client_id": cid, "client_secret": sec, "grant_type": "client_credentials"}).encode()
    with urllib.request.urlopen(urllib.request.Request("https://id.twitch.tv/oauth2/token", data=data, method="POST"), timeout=20) as r:
        j = json.loads(r.read())
    _TW["token"] = j["access_token"]; _TW["exp"] = _time.time() + int(j.get("expires_in", 3600))
    return _TW["token"]


def _twitch_get(path, params):
    import urllib.parse, urllib.request
    req = urllib.request.Request("https://api.twitch.tv/helix/" + path + "?" + urllib.parse.urlencode(params, doseq=True),
                                 headers={"Client-Id": os.environ["TWITCH_CLIENT_ID"], "Authorization": f"Bearer {_twitch_token()}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def _twitch_duration_s(d):
    """Helix durations look like '3h2m1s'."""
    import re
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", d or "")
    return (int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)) if m else 0


@app.get("/api/players/{canonical_id}/games/{game_id}/vod")
def api_game_vod(canonical_id: str, game_id: int, channel: str = ""):
    """The Twitch VOD on `channel` that covers this game, and where in it the match starts
    (offset_s). The page adds ?t= links per moment: offset_s + match seconds."""
    import re
    channel = re.sub(r"[^a-z0-9_]", "", (channel or "").lower())[:25]
    if not channel:
        raise HTTPException(400, "channel required")
    if not os.environ.get("TWITCH_CLIENT_ID") or not os.environ.get("TWITCH_CLIENT_SECRET"):
        raise HTTPException(503, "twitch lookup not configured")
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        _game_report_ensure(cur)
        cur.execute("SELECT report FROM game_reports WHERE hub_game_id=%s AND canonical_id=%s", (game_id, cid))
        row = cur.fetchone()
    start = (row["report"] or {}).get("match_start_wall_ms") if row else None
    if not start:
        raise HTTPException(404, "open the report first")
    try:
        users = _twitch_get("users", {"login": channel}).get("data") or []
        if not users:
            raise HTTPException(404, "twitch channel not found")
        vids = _twitch_get("videos", {"user_id": users[0]["id"], "type": "archive", "first": 50}).get("data") or []
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"twitch: {e}")
    from datetime import datetime
    for v in vids:
        c = datetime.fromisoformat(str(v.get("created_at", "")).replace("Z", "+00:00")).timestamp() * 1000
        dur = _twitch_duration_s(v.get("duration")) * 1000
        if c - 60000 <= start <= c + dur + 60000:
            return {"video_id": v["id"], "url": v["url"], "title": v.get("title"), "created_at": v["created_at"],
                    "offset_s": max(0, int((start - c) / 1000)), "channel": channel}
    raise HTTPException(404, "no VOD on that channel covers this game")


# ── Rewind answer coaching (2026-10-21, Peter: "when I type something into the box you don't analyze
# it… coach the narrative of how to achieve the stats, not the stats") ───────────────────────────
# One model call per submitted answer, only when a player submits one (that is a player trying to
# improve, so the tokens are earned); cached by (game, player, rewind, answer).
REWIND_COACH_SYSTEM = """You are a QuakeWorld 4on4 coach reading one moment from a player's own game. The player has typed
what they think they should have done. Coach the HOW, as a story the player can run next time: where to go
first and why, what the item clock means, where the enemies are from the team's MM2, what to do with the
item once taken, where to stand and when to fire, when to leave, and the one MM2 line to send. Never quote
win rates, percentages, sample sizes or "top players do". Use only the facts given; invent no cues (there are
no footstep sounds in QuakeWorld; cues are item pickups, weapon fire, jumps, pain, teleporters, doors, the
kill feed). Game facts: red armor +200 (80% absorb), yellow +150 (60%), green +100 (30%), mega +100 to 250;
armors respawn in 20 s, weapons 30 s, mega 20 s after the holder is back at 100, quad 60 s, pent 5 min.
The facts carry the player's stack as health/armor (stack_hp, e.g. 42/0 or 100/150y; "stack" is the same as
one effective number), whether they hold the RL and how many rockets (an RL with no rockets is a shotgun),
each teammate's health/armor (stk), gun, rockets and seconds to the item (mates_at), the enemies inside reach
of it (foes_at), the numbers for it (numbers: ours, theirs, who is ready, enemy guns), and which armors are
genuinely on the path (on_path). Read stacks as health/armor, never as one number. The stack floor (quad_min,
100 effective): with the RL and under it a player does not walk to the quad, they restack first and protect
the launcher; a teammate under it is restacking, not "taking it". Numbers take quads: one launcher does not
take and hold a quad against two launchers from two entrances, so go in together or do not go, and the second
gun owns the other entrance. Being in the room early is how you set up: say where to stand and which
entrance faces the enemies. Trust what the player says about their own ammo or state over the data when the data is
silent. Never call an item "on the way" unless it is in on_path or options. If a teammate is better placed
to take the item (closer, with rockets and stack), the player's job is the second entrance, the next item,
or the call, not the quad itself. "perfect" / "perfect_line" is the computed best pickup line to the next
powerup on real room-to-room times with enemies' rooms at each arrival: build the line you coach on it, and
say when a pickup on it is a fight because an enemy is in that room. Use QuakeWorld words: "the quad", "standing on quad", never "pad". A "pack" or
"backpack" is only what a dead player drops; ammo pickups are "rockets", "cells", "nails" or "ammo", never
"packs". On schloss rockets are scarce: rocket ammo sits in the trench, at the tower tele exit and at the top
of the Cat SSG stairs.
Write to the player as "you", in plain words, 60 to 110 words, two short paragraphs: (1) what your answer got
right and what it missed, one sentence each; (2) the line, step by step in the order it happens, ending with
the MM2 call. No filler, no restating the facts back, no headings, no lists, no numbers except seconds, stack
and item names."""


class _RewindGrade(BaseModel):
    idx: int
    answer: str


@app.post("/api/players/{canonical_id}/games/{game_id}/report/coach")
def api_rewind_coach(canonical_id: str, game_id: int, body: _RewindGrade, authorization: str | None = Header(None)):
    """The coach's read of a typed rewind answer. Stores the answer, returns {feedback, source}."""
    import hashlib
    import coaching_narrate as CN
    u = _current_user(authorization, required=False)
    ans = (body.answer or "").strip()[:2000]
    if not ans:
        raise HTTPException(400, "empty answer")
    h = hashlib.sha1(ans.encode()).hexdigest()[:16]
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        _game_report_ensure(cur)
        cur.execute("ALTER TABLE game_report_answers ADD COLUMN IF NOT EXISTS feedback TEXT")
        cur.execute("ALTER TABLE game_report_answers ADD COLUMN IF NOT EXISTS answer_hash TEXT")
        cur.execute("""SELECT feedback FROM game_report_answers WHERE hub_game_id=%s AND canonical_id=%s AND rewind_idx=%s
                       AND answer_hash=%s AND feedback IS NOT NULL ORDER BY created_at DESC LIMIT 1""", (game_id, cid, int(body.idx), h))
        row = cur.fetchone()
        if row:
            return {"ok": True, "feedback": row["feedback"], "source": "cached"}
        cur.execute("SELECT report FROM game_reports WHERE hub_game_id=%s AND canonical_id=%s", (game_id, cid))
        rep = cur.fetchone()
        cur.execute("INSERT INTO game_report_answers (hub_game_id, canonical_id, rewind_idx, answer, discord_id, answer_hash) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                    (game_id, cid, int(body.idx), ans, (u or {}).get("discord_id") if u else None, h))
        aid = cur.fetchone()["id"]
        conn.commit()
    report = (rep or {}).get("report") or {}
    w = next((x for x in report.get("rewinds") or [] if x.get("idx") == int(body.idx)), None)
    if not w:
        raise HTTPException(404, "rewind not found; open the report first")
    facts = {k: w.get(k) for k in ("kind", "question", "spawn", "margin", "stack", "stack_hp", "has_rl", "rockets", "mates_at", "foes_at", "numbers", "quad_min", "on_path", "items_at", "comms", "you_sent", "did", "options", "best_room", "your_room", "perfect", "perfect_line", "next_powerup")}
    facts["map"] = report.get("map"); facts["player"] = report.get("display") or report.get("player")
    facts["teammates"] = report.get("mates"); facts["enemies"] = report.get("foes")
    facts["what_the_data_suggests"] = w.get("answer")
    # the model call runs OUTSIDE the pooled connection
    text = None
    if CN.ANTHROPIC_KEY:
        # Claude 5 models think by default and would spend the whole budget on it (seen 2026-10-21 on
        # Sonnet 5.5: 600 thinking tokens, no text). A short factual read does not need it; the API's
        # own error names "between_tools" as the way to turn thinking off on these models.
        text = CN._post({"model": CN.MODEL, "max_tokens": 700, "thinking": {"type": "between_tools"}, "system": REWIND_COACH_SYSTEM,
                         "messages": [{"role": "user", "content": f"Moment (JSON):\n{json.dumps(facts, default=str)}\n\nThe player's answer:\n{ans}\n\nCoach it."}]})
    if text:
        try:
            with pg() as conn:
                cur = conn.cursor()
                cur.execute("UPDATE game_report_answers SET feedback=%s WHERE id=%s", (text, aid))
                conn.commit()
        except Exception:
            pass
        return {"ok": True, "feedback": text, "source": "llm"}
    return {"ok": True, "feedback": None, "source": "none"}
