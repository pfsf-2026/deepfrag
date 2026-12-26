"""Bot lab dashboard: what the private bot lab on Peter's iMac is doing and has found.

Peter, 2026-12-25: "a dashboard, to monitor all the games, judgements ... a total rating of the top
bot ... on deepfrag, so I can pull it up in a browser ... a bar graph showing imac used resources".

The lab itself is private and stays on the iMac. Only results come here: a feeder there posts two
JSON documents with the admin key, and the page (/botlab) reads them back. Nothing in this
module interprets the documents; the page draws what the lab sent.

  lab      the whole picture (top bot, search progress, league, findings), every half minute or so
  machine  the iMac's load (cores, memory, disk), every few seconds while someone is looking

Anyone with the link may read it (Peter, 2026-12-26); only the admin key may post. So the feeder must send nothing
private: no addresses, nothing from the server join log.
"""

import json
import os
import time

from fastapi import APIRouter, Body, Header, HTTPException, Query

router = APIRouter()

PARTS = ("lab", "machine")
MAX_BYTES = 1_500_000        # one document; the lab snapshot is a few hundred KB at most
WATCH_EVERY = 10.0           # seconds between notes that the page is open
_ready = False
_last_watch_note = 0.0
READ_CACHE = 2.0             # seconds an answer is reused, so that many readers cost the database no more than one
_cache = {}                  # part -> (when, answer)


def _pg():
    from api import pg       # lazy: api.py includes this router at module bottom
    return pg


def ensure(cur):
    global _ready
    if not _ready:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bot_lab_state (
              part       TEXT PRIMARY KEY,
              data       JSONB NOT NULL,
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""")
        _ready = True


# ── Push (the lab's feeder, admin key only) ───────────────────────────────────

@router.post("/api/admin/botlab/push")
def push(part: str = Body(..., embed=True), data: dict = Body(..., embed=True),
         authorization: str | None = Header(default=None)):
    """Replace one document. The answer says how long ago the page last read, so the feeder can
    send the machine's load every few seconds while someone is looking and rarely otherwise."""
    key = os.environ.get("SYNC_SECRET")
    if not key or authorization != f"Bearer {key}":
        raise HTTPException(403, "admin key required")
    if part not in PARTS:
        raise HTTPException(400, f"part must be one of {PARTS}")
    text = json.dumps(data, separators=(",", ":"))
    if len(text) > MAX_BYTES:
        raise HTTPException(413, f"document too large ({len(text)} bytes, at most {MAX_BYTES})")
    with _pg()() as conn:
        cur = conn.cursor()
        ensure(cur)
        cur.execute("""
            INSERT INTO bot_lab_state (part, data, updated_at) VALUES (%s, %s::jsonb, now())
            ON CONFLICT (part) DO UPDATE SET data = EXCLUDED.data, updated_at = now()""", (part, text))
        cur.execute("SELECT EXTRACT(EPOCH FROM now() - updated_at) AS age FROM bot_lab_state WHERE part = 'watch'")
        row = cur.fetchone()                    # rows are dicts here (the pool's cursors are RealDictCursor)
        conn.commit()
    return {"ok": True, "bytes": len(text), "watched_seconds_ago": round(float(row["age"]), 1) if row else None}


# ── Read (open) ───────────────────────────────────────────────────────────────

@router.get("/api/botlab")
@router.get("/api/admin/botlab", include_in_schema=False)      # the page's first address
def read(part: str = Query(default="all")):
    """The documents with their ages in seconds. `part=machine` is the small one the page polls."""
    global _last_watch_note
    if part != "all" and part not in PARTS:
        raise HTTPException(400, f"part must be all or one of {PARTS}")
    hit = _cache.get(part)
    if hit and time.monotonic() - hit[0] < READ_CACHE:
        return hit[1]
    wanted = PARTS if part == "all" else (part,)
    out = {p: None for p in wanted}
    with _pg()() as conn:
        cur = conn.cursor()
        ensure(cur)
        if time.monotonic() - _last_watch_note > WATCH_EVERY:      # tell the feeder the page is open
            _last_watch_note = time.monotonic()
            cur.execute("""
                INSERT INTO bot_lab_state (part, data, updated_at) VALUES ('watch', '{}'::jsonb, now())
                ON CONFLICT (part) DO UPDATE SET updated_at = now()""")
        cur.execute("""
            SELECT part, data, EXTRACT(EPOCH FROM now() - updated_at) AS age
            FROM bot_lab_state WHERE part = ANY(%s)""", (list(wanted),))
        for row in cur.fetchall():
            out[row["part"]] = {"data": row["data"], "age_seconds": round(float(row["age"]), 1)}
        conn.commit()
    _cache[part] = (time.monotonic(), out)
    return out
