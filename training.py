"""Personal training page: one player's numbers by day, next to comparable players.

GET /api/players/{id}/training       movement, aim, strategy and tactics numbers for a window of
                                     days: the window, the window before it (trend), the last year,
                                     one value per day, and where the player stands against the 30
                                     players closest to their rating. Plus what they do well, what is
                                     below their group, one focus, and the daily session blocks.
GET/PUT /api/players/{id}/training/log   the owner's private check-off log (owner or admin only).

Every number is SUM(numerator) / SUM(denominator) over one of four sources (the scoreboard rows
in players+matches, duel_advanced_stats, fours_advanced_stats, movement_games), so the same spec
gives the player's days and the pool. Wording follows docs/coaching_doctrine.md: plain English,
every stat defined with its unit, a difference against comparable players and never a pool-wide
truth, no +/- in a duel, no chained-death or fights-from-behind lever in fours.
"""
import datetime
import json
import os
import time
import zoneinfo

from fastapi import APIRouter, Body, Header, HTTPException, Response

router = APIRouter()

YEAR_DAYS = 365
NEAR_N = 30            # comparison group: this many pool players closest in rating
MIN_GROUP = 8          # fewer than this and there is no percentile
POOL_TTL = 1800
MODES = ("1on1", "4on4")
PILLARS = [("movement", "Movement"), ("aim", "Aim"), ("strategy", "Strategy"), ("tactics", "Tactics")]
POOL_MIN_GAMES = {"match": 15, "duel": 10, "fours": 10, "move": 5}

_POOL: dict = {}       # (src, mode, map) -> (expires_at, {cid: row})
_LOG_READY = False


def _pct(num, den):
    return {"num": num, "den": den, "scale": 100.0, "unit": "%"}


def _mv(key, weight):
    ok = f"(d.metrics->>'{key}') IS NOT NULL"
    return {"num": f"SUM((d.metrics->>'{key}')::float * d.{weight}) FILTER (WHERE {ok})",
            "den": f"SUM(d.{weight}) FILTER (WHERE {ok})", "scale": 1.0}


_FRA = "FILTER (WHERE d.map <> 'e1m2' AND d.game_ra IS NOT NULL)"
_COACH = "den.qwsrv.com:29001"

# key, pillar, mode, source, label, better, minimum denominator, spec, define, why, drill
METRICS = [
    # ── movement (duels with a demo) ──
    dict(key="gain_med", pillar="movement", mode="1on1", src="move", label="Speed gained per hop", unit="ups", better="high", min_den=200,
         **_mv("gain_med", "clean_hops"),
         define="How much speed one jump adds, in units per second. This is your middle hop: half add more, half add less.",
         why="Speed gets you to the armor before the other player. Armor first means you start the next fight ahead.",
         drill=f"Ten minutes on the strafe coach at {_COACH}. Hold one strafe key and turn the same way. Read the gain after every hop."),
    dict(key="gaining_pct", pillar="movement", mode="1on1", src="move", label="Hops that gain speed", unit="%", better="high", min_den=200,
         **_mv("gaining_pct", "clean_hops"),
         define="Out of 100 hops, how many made you faster.",
         why="A hop that loses speed is a hop you paid for and got nothing. Each one makes you later to the next item.",
         drill=f"On {_COACH}, do one lap where the only goal is no red numbers. Slow is fine. Turn a little on every hop."),
    dict(key="eff_mean", pillar="movement", mode="1on1", src="move", label="Share of the possible gain", unit="%", better="high", min_den=200,
         **_mv("eff_mean", "clean_hops"),
         define="A perfect turn adds the most speed a hop can give. This is the share of that speed you got, on average.",
         why="This is turning skill by itself. More of it means the same route takes less time, so you reach the item with seconds to spare.",
         drill=f"On {_COACH}, keep your view just behind the way you are moving and turn smoothly through the whole hop. Stop when the coach says 'turn more' less than once a lap."),
    dict(key="chain_p90", pillar="movement", mode="1on1", src="move", label="Long hop chains", unit="hops", better="high", min_den=30,
         **_mv("chain_p90", "minutes"),
         define="Hops in a row without stopping, for your long chains. Nine chains out of ten are shorter than this.",
         why="Speed only builds while the chain lasts. A chain that breaks at a corner sends you back to running speed.",
         drill=f"Pick one route between two items on your main map. Hop it on {_COACH} without touching a wall, ten times in a row."),
    dict(key="over_400_pct", pillar="movement", mode="1on1", src="move", label="Time above 400 speed", unit="%", better="high", min_den=30,
         **_mv("over_400_pct", "minutes"),
         define="Share of the game you spent moving faster than 400 units per second. Running without hopping is 320.",
         why="The faster player picks where the fight happens and gets to the items first.",
         drill="In your next games, hop every time you cross a room with no fight in it. Walking is for corners and fights."),
    dict(key="speed_p90", pillar="movement", mode="1on1", src="move", label="Cruising top speed", unit="ups", better="high", min_den=30,
         **_mv("speed_p90", "minutes"),
         define="The speed you reach when you are moving well, in units per second. You are slower than this nine tenths of the time.",
         why="This is how fast your best routes are. It sets how early you can be at an item.",
         drill=f"On {_COACH}, take your best route and try to beat your own top speed three times."),
    # ── aim: scoreboard rows, every game ──
    dict(key="lg_1on1", pillar="aim", mode="1on1", src="match", label="Lightning gun accuracy", better="high", min_den=300,
         **_pct("SUM(p.player_lg_hits)", "SUM(p.player_lg_attacks)"),
         define="Out of 100 lightning gun cells fired, how many hit.",
         why="The lightning gun is the gun that finishes a fight you started ahead. Each extra hit in 100 is about 30 more damage for the same cells.",
         drill="Tracking block, 15 minutes, three runs each: Close Long Strafes, Kindaclose Long Strafes, Close Mid Strafes Dodge Anti-Mirror. Turn with the target the moment it changes direction. Do not aim ahead of it."),
    dict(key="rl_1on1", pillar="aim", mode="1on1", src="match", label="Rockets that do damage", better="high", min_den=150,
         **_pct("SUM(p.player_rl_virtual)", "SUM(p.player_rl_attacks)"),
         define="Out of 100 rockets fired, how many hurt the other player, direct hits and splash together.",
         why="A rocket that hurts takes armor away before the fight is close. Then the close fight is one you start ahead.",
         drill="Rocket block, 10 minutes: 1wall 6targets small, Tile Frenzy 180 as the warm-up, 1wall5targets_pasu. In games, aim at the floor next to their feet."),
    dict(key="rld_1on1", pillar="aim", mode="1on1", src="match", label="Direct rocket hits", better="high", min_den=150,
         **_pct("SUM(p.player_rl_directs)", "SUM(p.player_rl_attacks)"),
         define="Out of 100 rockets fired, how many hit the other player's body.",
         why="A direct hit does about 110 damage. Two in a row ends most fights.",
         drill="In warm-up, shoot rockets only at a player who is in the air or coming through a door. Those are the times they cannot dodge."),
    dict(key="lg_4on4", pillar="aim", mode="4on4", src="match", label="Lightning gun accuracy", better="high", min_den=300,
         **_pct("SUM(p.player_lg_hits)", "SUM(p.player_lg_attacks)"),
         define="Out of 100 lightning gun cells fired, how many hit.",
         why="In fours the lightning gun wins the open rooms. Hits there take the stack off their carrier before your team pushes.",
         drill="Tracking block, 15 minutes, three runs each: Close Long Strafes, Kindaclose Long Strafes, Close Mid Strafes Dodge Anti-Mirror. Turn with the target the moment it changes direction."),
    dict(key="rldmg_4on4", pillar="aim", mode="4on4", src="fours", label="Damage per rocket", unit="dmg", better="high", min_den=300, scale=1.0,
         num="SUM(d.rl_dmg)", den="SUM(d.rockets_fired)",
         define="Damage to enemies divided by rockets fired.",
         why="This counts splash, which is most of what a rocket does in fours. More damage per rocket means less ammo and time for the same result.",
         drill="Aim at feet and door frames, not chests. Shoot where two enemies stand close together."),
    # ── strategy: items (duels with a demo) ──
    dict(key="ra_share", pillar="strategy", mode="1on1", src="duel", label="Share of the red armors", better="high", min_den=40,
         **_pct("SUM(d.ra) FILTER (WHERE d.ra_all IS NOT NULL)", "SUM(d.ra_all)"),
         define="Out of 100 red armors taken in your duels, how many you took. Even is 50.",
         why="Red armor is 200 armor, the biggest stack on the map. The player who takes more reds starts more fights ahead, and fights started ahead are mostly won.",
         drill="Each time anyone takes the red, say its return time out loud. Be at the red two seconds before that time, with a gun ready for the door."),
    dict(key="mh_share", pillar="strategy", mode="1on1", src="duel", label="Share of the megas", better="high", min_den=40,
         **_pct("SUM(d.mh) FILTER (WHERE d.mh_all IS NOT NULL)", "SUM(d.mh_all)"),
         define="Out of 100 mega healths taken in your duels, how many you took. Even is 50.",
         why="The mega is 100 extra health. With the red it makes a full stack, and a full stack lets you pick the fight instead of running from it.",
         drill="When you take the mega, say when it is due back. Plan your route so you end up next to it again before that time."),
    dict(key="ra_timer", pillar="strategy", mode="1on1", src="duel", label="Reds taken on time", better="high", min_den=20,
         **_pct("SUM(d.ra_on_timer)", "SUM(d.ra)"),
         define="Out of 100 red armors you took, how many you took within 3 seconds of the armor coming back.",
         why="A red taken on time means you knew the time and were already there. A late red is one the other player could have had.",
         drill="Pick one map. For a whole game, say the red's return time out loud every time it is taken, by you or by them."),
    dict(key="mh_held", pillar="strategy", mode="1on1", src="duel", label="Megas kept", better="high", min_den=20,
         **_pct("SUM(d.mh_kept)", "SUM(d.mh_kept) + SUM(d.mh_lost)"),
         define="After you took a mega, out of 100 times, how often you also took the next one.",
         why="Taking the next one means you kept the timer and were there. Losing it hands the other player the timer and the health.",
         drill="After each mega, do not chase. Take the nearest armor, then walk back toward the mega with time to spare."),
    dict(key="item_first", pillar="strategy", mode="1on1", src="duel", label="Armor before the next fight", better="high", min_den=60,
         **_pct("SUM(d.item_first)", "SUM(d.deaths)"),
         define="After you died, out of 100 times, how often you picked up an armor or the mega before anyone took damage again.",
         why="You spawn with 100 health and no armor. A fight right after a spawn is a fight you start behind, and those are mostly lost.",
         drill="After every death: gun first, then one armor, then look for the other player. Learn the nearest armor to each spawn on your main map."),
    dict(key="f_ra_share", pillar="strategy", mode="4on4", src="fours", label="Share of the red armors", better="high", min_den=100,
         **_pct(f"SUM(d.take_ra) {_FRA}", f"SUM(d.game_ra) {_FRA}"),
         define="Out of 100 red armors taken in your fours by all eight players, how many you took. An even split is 12.5. e1m2 has no red and is left out.",
         why="Red armor is 200 armor. The player holding it wins the doorway fights that decide who controls the room.",
         drill="Know the red's return time. Be moving toward it early. If a teammate has it, take the yellow and say so."),
    dict(key="f_quad_share", pillar="strategy", mode="4on4", src="fours", label="Share of the quads", better="high", min_den=60,
         **_pct("SUM(d.take_quad) FILTER (WHERE d.game_quad IS NOT NULL)", "SUM(d.game_quad)"),
         define="Out of 100 quads taken in your fours by all eight players, how many you took. An even split is 12.5.",
         why="Quad makes every shot do four times the damage for 30 seconds. The team that takes more quads takes more of the map.",
         drill="When anyone takes quad, say the time and add 60. Be at the way in five seconds early, with a yellow or better."),
    dict(key="f_ra_timer", pillar="strategy", mode="4on4", src="fours", label="Reds taken on time", better="high", min_den=20,
         **_pct("SUM(d.ra_on_timer) FILTER (WHERE d.map <> 'e1m2')", "SUM(d.take_ra) FILTER (WHERE d.map <> 'e1m2')"),
         define="Out of 100 red armors you took, how many you took within 3 seconds of the armor coming back.",
         why="A red taken on time means you were running the clock, not finding the armor by luck.",
         drill="Say the red's return time out loud when you take it. Arrive three seconds early with a rocket ready for the doorway."),
    dict(key="f_quad_frags", pillar="strategy", mode="4on4", src="fours", label="Frags per full quad run", unit="frags", better="high", min_den=5, scale=1.0,
         num="SUM(d.quad_frags_full)", den="SUM(d.quad_full_runs)",
         define="When you held quad for the full 30 seconds, how many frags you made with it, on average.",
         why="A quad that makes no frags is 30 seconds the other team got for free.",
         drill="Before you take quad, pick the two rooms with the most enemies and the order you will hit them."),
    # ── tactics: fights ──
    dict(key="sddr", pillar="tactics", mode="1on1", src="duel", label="Damage ratio when stacked", unit="x", better="high", min_den=3000, scale=1.0,
         num="SUM(d.stacked_given)", den="SUM(d.stacked_taken)",
         define="While you had 150 or more health and armor together: damage you gave divided by damage you took. 1.0 is even.",
         why="Stack is what you spent your time collecting. This shows whether you turn it into damage or give it back.",
         drill="When you are stacked, go to the other player and fight. When you drop under 150, leave, pick up armor, come back."),
    dict(key="even_win", pillar="tactics", mode="1on1", src="duel", label="Even fights won", better="high", min_den=30,
         **_pct("SUM(d.even_w)", "SUM(d.even_n)"),
         define="Fights where both players started within 60 health and armor of each other. Out of 100, how many you won.",
         why="Nobody starts ahead in an even fight, so aim and dodging decide it. This is the cleanest test of both.",
         drill="Fifteen minutes of dmm4 duels before your games. Everyone has full stack there, so every fight is an even one."),
    dict(key="ahead_win", pillar="tactics", mode="1on1", src="duel", label="Fights won from ahead", better="high", min_den=30,
         **_pct("SUM(d.ahead_w)", "SUM(d.ahead_n)"),
         define="Fights you started with 60 or more health and armor above the other player. Out of 100, how many you won.",
         why="These are the fights your item work paid for. Losing one throws away the armor and gives them your gun.",
         drill="When you are ahead, close the distance and keep shooting. Do not let a hurt player walk away to an armor."),
    dict(key="behind_win", pillar="tactics", mode="1on1", src="duel", label="Fights won from behind", better="high", min_den=30,
         **_pct("SUM(d.behind_w)", "SUM(d.behind_n)"),
         define="Fights you started with 60 or more health and armor below the other player. Out of 100, how many you won.",
         why="Everyone loses most of these. A higher number means you pick good spots and good shots when you are the weaker one.",
         drill="When you are behind, fight only from a corner or from above, and leave after two shots."),
    dict(key="started_behind", pillar="tactics", mode="1on1", src="duel", label="Fights you opened from behind", better="low", min_den=60,
         **_pct("SUM(d.started_behind)", "SUM(d.started)"),
         define="Out of 100 fights where you shot first, how many you opened while 60 or more health and armor below the other player.",
         why="You chose these fights, and most of them are lost before the first shot. Each one gives away a frag and your gun.",
         drill="Before you shoot first, check your own armor. If you have none, do not shoot. Go and get one."),
    dict(key="chained", pillar="tactics", mode="1on1", src="duel", label="Deaths in a row", better="low", min_den=60,
         **_pct("SUM(d.chained_real)", "SUM(d.deaths)"),
         define="Out of 100 deaths, how many came within 14 seconds of your last death, after you had time to pick something up.",
         why="Dying twice fast means you went back to the fight with nothing. The second death also gives the other player a clear run at every item.",
         drill="After a death, take one armor before you take any damage. Count it as a win each time you do."),
    dict(key="dmg_pm", pillar="tactics", mode="1on1", src="duel", label="Damage per minute", unit="dmg", better="high", min_den=60, scale=1.0,
         num="SUM(d.dmg)", den="SUM(d.minutes)",
         define="Damage you did to the other player for each minute of play.",
         why="Damage is how much you are in the game. Low damage means long stretches where the other player collects items in peace.",
         drill="Shoot whenever you see them, even from far away. A rocket at a doorway costs you nothing and costs them armor."),
    dict(key="f_sddr", pillar="tactics", mode="4on4", src="fours", label="Damage ratio when stacked", unit="x", better="high", min_den=3000, scale=1.0,
         num="SUM(d.stacked_given)", den="SUM(d.stacked_taken)",
         define="While you had 150 or more health and armor together: damage you gave divided by damage you took. 1.0 is even.",
         why="It finds the player who fights from stack. Stack spent on a coin-flip fight is stack your team does not have at the next quad.",
         drill="When you are stacked, finish the fight in front of you. When you drop under 150, leave, pick up armor, come back."),
    dict(key="f_even_win", pillar="tactics", mode="4on4", src="fours", label="Even fights won", better="high", min_den=60,
         **_pct("SUM(d.even_w)", "SUM(d.even_n)"),
         define="Fights where you and the enemy started within 60 health and armor of each other. Out of 100, how many you won.",
         why="This is the aim and dodging number in fours. Nothing else here measures it.",
         drill="Fifteen minutes a day of aim practice, and one night of duels a week. This number improves outside of fours."),
    dict(key="f_dmg_pm", pillar="tactics", mode="4on4", src="fours", label="Damage per minute", unit="dmg", better="high", min_den=100, scale=1.0,
         num="SUM(d.dmg)", den="SUM(d.minutes)",
         define="Damage you did to enemies for each minute of play.",
         why="Low damage means you are not in the fights. Your team is then fighting three against four.",
         drill="Fire rockets at range before you close in. Two rockets at the doorway beat one at point-blank."),
    dict(key="f_deaths_pm", pillar="tactics", mode="4on4", src="fours", label="Deaths per minute", unit="deaths", better="low", min_den=100, scale=1.0,
         num="SUM(d.deaths)", den="SUM(d.minutes)",
         define="How many times you died for each minute of play.",
         why="Every death gives the other team your gun and leaves your team a player short until you are back.",
         drill="After you lose a fight, count to three before you go back in: armor first, then the fight."),
]
for _m in METRICS:
    _m.setdefault("unit", "%")

# The daily session, from the plan of 2026-11-12. Checked off in the owner's log.
BLOCKS = [
    {"key": "lg", "pillar": "aim", "title": "Lightning gun block", "minutes": 15,
     "how": "KovaaK's, three runs each: Close Long Strafes, Kindaclose Long Strafes, Close Mid Strafes Dodge Anti-Mirror. "
            "First run standing still, then dodge the way you would in a fight, changing direction on your own timing. "
            "On the dodge scenario watch accuracy (time on target), not score."},
    {"key": "rl", "pillar": "aim", "title": "Rocket block", "minutes": 10,
     "how": "KovaaK's: Tile Frenzy 180 with More Targets as the warm-up, then 1wall 6targets small and 1wall5targets_pasu."},
    {"key": "strafe", "pillar": "movement", "title": "Strafe coach", "minutes": 10,
     "how": f"Join {_COACH}. The coach is on when you join. Hold one strafe key and turn the same way. scend closes the session."},
    {"key": "games", "pillar": "tactics", "title": "Games with one focus", "minutes": 30,
     "how": "Read today's focus out loud before the first game. Play for that one thing. The score is not the test today."},
    {"key": "review", "pillar": "strategy", "title": "Review one game", "minutes": 10,
     "how": "Open one game from today. Find one moment where the focus went right and one where it went wrong."},
]
DAYS_PER_WEEK = 5


def _num(v):
    try:
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _source(src: str, mode: str, map_: str, since: str):
    """-> (FROM .. WHERE sql, params, timestamp expr, canonical id expr)."""
    if src == "match":
        sql = ("FROM players p JOIN matches m ON m.match_id = p.match_id "
               "WHERE m.match_mode = %s AND COALESCE(m.has_bots, 0) = 0 AND m.match_date >= %s AND p.canonical_id IS NOT NULL")
        params, ts, cid, mcol = [mode, since], "m.match_date::timestamptz", "p.canonical_id", "m.match_map"
    elif src == "duel":
        sql, params = "FROM duel_advanced_stats d WHERE d.played_at >= %s::timestamptz", [since]
        ts, cid, mcol = "d.played_at", "d.canonical_id", "d.map"
    elif src == "fours":
        sql, params = "FROM fours_advanced_stats d WHERE d.minutes > 5 AND d.played_at >= %s::timestamptz", [since]
        ts, cid, mcol = "d.played_at", "d.canonical_id", "d.map"
    else:
        sql, params = "FROM movement_games d WHERE d.mode = %s AND d.clean_hops >= 8 AND d.played_at >= %s::timestamptz", [mode, since]
        ts, cid, mcol = "d.played_at", "d.canonical_id", "d.map"
    if map_:
        sql += f" AND {mcol} = %s"
        params.append(map_)
    return sql, params, ts, cid


def _cols(specs):
    return ", ".join(f"{m['num']} AS {m['key']}_n, {m['den']} AS {m['key']}_d" for m in specs)


def _value(m, n, d):
    return (n / d * m["scale"]) if d and d >= m["min_den"] else None


def _pool(cur, src, mode, map_, specs, since):
    """Every player's own year totals for this source -> {cid: row}. Cached."""
    key = (src, mode, map_)
    hit = _POOL.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    sql, params, _ts, cid = _source(src, mode, map_, since)
    floor = 5 if map_ else POOL_MIN_GAMES[src]
    cur.execute(f"SELECT {cid} AS cid, COUNT(*) AS games, {_cols(specs)} {sql} GROUP BY 1 HAVING COUNT(*) >= %s", params + [floor])
    pool = {r["cid"]: r for r in cur.fetchall()}
    if len(_POOL) > 200:
        _POOL.clear()
    _POOL[key] = (time.time() + POOL_TTL, pool)
    return pool


def _standing(vals, v, better):
    """Share of the group this value beats, 0-100 (ties count half)."""
    if better == "high":
        below, ties = sum(1 for x in vals if x < v), sum(1 for x in vals if x == v)
    else:
        below, ties = sum(1 for x in vals if x > v), sum(1 for x in vals if x == v)
    return round(100.0 * (below + 0.5 * ties) / len(vals))


def _quantile(vals, q, better):
    s = sorted(vals, reverse=(better == "low"))       # worst first
    return s[min(len(s) - 1, int(len(s) * q))]


def _owner(cur, canonical_id, authorization):
    """Owner of the profile, a site admin or the admin key; anyone else is refused."""
    from api import _current_user, _resolve_cid
    cid = _resolve_cid(cur, canonical_id)
    expected = os.environ.get("SYNC_SECRET")
    if expected and authorization == f"Bearer {expected}":
        return cid
    u = _current_user(authorization, required=False)
    if not u:
        raise HTTPException(401, "sign in with Discord to see your training log")
    if not u.get("is_admin"):
        mine = u.get("canonical_id") or ""
        if not mine or _resolve_cid(cur, mine) != cid:
            raise HTTPException(403, "this training log belongs to another player")
    return cid


def _log_ensure(cur):
    global _LOG_READY
    if _LOG_READY:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS training_log (
                     canonical_id TEXT NOT NULL,
                     day          DATE NOT NULL,
                     done         JSONB NOT NULL DEFAULT '{}'::jsonb,
                     note         TEXT,
                     updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
                     PRIMARY KEY (canonical_id, day))""")
    _LOG_READY = True


@router.get("/api/players/{canonical_id}/training")
def player_training(canonical_id: str, response: Response, days: int = 30, tz: str = "UTC", map: str = ""):
    from api import pg, _resolve_cid, _duel_adv_ensure, _fours_adv_ensure, _movement_ensure
    days = max(7, min(int(days), 180))
    try:
        zoneinfo.ZoneInfo(tz)
    except Exception:
        tz = "UTC"
    map_ = (map or "").strip().lower()[:32]
    since = (datetime.datetime.utcnow() - datetime.timedelta(days=YEAR_DAYS + 2)).strftime("%Y-%m-%d")
    groups: dict = {}
    for m in METRICS:
        groups.setdefault((m["src"], m["mode"]), []).append(m)

    with pg() as conn:
        cur = conn.cursor()
        _duel_adv_ensure(cur)
        _fours_adv_ensure(cur)
        _movement_ensure(cur)
        conn.commit()
        cid = _resolve_cid(cur, canonical_id)
        cur.execute("SELECT display_name FROM players_canonical WHERE canonical_id = %s", (cid,))
        row = cur.fetchone()
        display = (row or {}).get("display_name") or cid
        cur.execute("SELECT (now() AT TIME ZONE %s)::date AS today", (tz,))
        today = cur.fetchone()["today"]

        # the player's own rows, one per local day, per source
        mine = {}
        for (src, mode), specs in groups.items():
            sql, params, ts, cidx = _source(src, mode, map_, since)
            cur.execute(f"SELECT ({ts} AT TIME ZONE %s)::date AS day, COUNT(*) AS games, {_cols(specs)} {sql} AND {cidx} = %s GROUP BY 1",
                        [tz] + params + [cid])
            mine[(src, mode)] = {r["day"]: r for r in cur.fetchall()}

        # games, wins and losses per local day, mode and map (every game, not only those with a demo)
        cur.execute("""
            WITH mine AS (
                SELECT p.match_id, p.player_name, p.player_team, m.match_mode, m.match_map,
                       (m.match_date::timestamptz AT TIME ZONE %s)::date AS day
                FROM players p JOIN matches m ON m.match_id = p.match_id
                WHERE p.canonical_id = %s AND m.match_date >= %s AND COALESCE(m.has_bots, 0) = 0
                  AND m.match_mode IN ('1on1', '2on2', '4on4')),
            sc AS (
                SELECT mine.match_id, mine.day, mine.match_mode, mine.match_map,
                       SUM(o.player_frags) FILTER (WHERE CASE WHEN mine.match_mode = '1on1' THEN o.player_name = mine.player_name
                                                              ELSE o.player_team = mine.player_team END) AS us,
                       SUM(o.player_frags) FILTER (WHERE NOT CASE WHEN mine.match_mode = '1on1' THEN o.player_name = mine.player_name
                                                                  ELSE o.player_team = mine.player_team END) AS them
                FROM mine JOIN players o ON o.match_id = mine.match_id
                GROUP BY 1, 2, 3, 4)
            SELECT day, match_mode AS mode, match_map AS map, COUNT(*) AS games,
                   SUM((us > them)::int) AS wins, SUM((us < them)::int) AS losses
            FROM sc GROUP BY 1, 2, 3""", (tz, cid, since))
        played = cur.fetchall()

        pools = {k: _pool(cur, k[0], k[1], map_, specs, since) for k, specs in groups.items()}
        ratings = {}
        for mode in MODES:
            cur.execute("SELECT canonical_id, mu FROM ratings WHERE mode = %s AND map = '' AND matches_rated >= 10", (mode,))
            ratings[mode] = {r["canonical_id"]: float(r["mu"]) for r in cur.fetchall()}

    win_days = [today - datetime.timedelta(days=i) for i in range(days - 1, -1, -1)]
    cur_from, prev_from = win_days[0], win_days[0] - datetime.timedelta(days=days)

    def total(rows, key, lo=None, hi=None):
        n = d = 0.0
        for day, r in rows.items():
            if (lo is None or day >= lo) and (hi is None or day < hi):
                n += _num(r[key + "_n"])
                d += _num(r[key + "_d"])
        return n, d

    out = []
    for m in METRICS:
        k, rows = m["key"], mine[(m["src"], m["mode"])]
        now_v = _value(m, *total(rows, k, cur_from))
        prev_v = _value(m, *total(rows, k, prev_from, cur_from))
        year_v = _value(m, *total(rows, k))
        you, basis = (now_v, "window") if now_v is not None else (year_v, "year")
        series = []
        for day in win_days:
            r = rows.get(day)
            d = _num(r[k + "_d"]) if r else 0.0
            series.append(round(_num(r[k + "_n"]) / d * m["scale"], 2) if d else None)

        pool = pools[(m["src"], m["mode"])]
        vals = {c: _value(m, _num(r[k + "_n"]), _num(r[k + "_d"])) for c, r in pool.items() if c != cid}
        vals = {c: v for c, v in vals.items() if v is not None}
        mu = ratings[m["mode"]].get(cid)
        near = []
        if mu is not None:
            rated = sorted((abs(ratings[m["mode"]][c] - mu), v) for c, v in vals.items() if c in ratings[m["mode"]])
            near = [v for _gap, v in rated[:NEAR_N]]
        group, who = (near, "near") if len(near) >= MIN_GROUP else (list(vals.values()), "all")
        item = {x: m[x] for x in ("key", "pillar", "mode", "label", "unit", "better", "define", "why", "drill")}
        item.update(you=None if you is None else round(you, 2), basis=basis,
                    now=None if now_v is None else round(now_v, 2), prev=None if prev_v is None else round(prev_v, 2),
                    year=None if year_v is None else round(year_v, 2), series=series,
                    group=who, group_size=len(group), median=None, top=None, pct=None, pool_median=None)
        if len(group) >= MIN_GROUP:
            item["median"] = round(_quantile(group, 0.5, m["better"]), 2)
            item["top"] = round(_quantile(group, 0.75, m["better"]), 2)
            if you is not None:
                item["pct"] = _standing(group, you, m["better"])
        if len(vals) >= MIN_GROUP:
            item["pool_median"] = round(_quantile(list(vals.values()), 0.5, m["better"]), 2)
        out.append(item)

    # daily record
    daily, maps, record = {}, {}, {mode: {"games": 0, "wins": 0, "losses": 0} for mode in ("1on1", "2on2", "4on4")}
    for r in played:
        if r["day"] >= cur_from:
            maps.setdefault(r["mode"], {}).setdefault(r["map"], 0)
            maps[r["mode"]][r["map"]] += int(r["games"])
        if map_ and r["map"] != map_:
            continue
        if r["day"] < cur_from:
            continue
        d = daily.setdefault(r["day"], {}).setdefault(r["mode"], {"games": 0, "wins": 0, "losses": 0, "maps": []})
        for f in ("games", "wins", "losses"):
            d[f] += int(r[f] or 0)
            record[r["mode"]][f] += int(r[f] or 0)
        d["maps"].append(r["map"])
    demo_days = {}
    for (src, mode), rows in mine.items():
        if src in ("duel", "fours"):
            for day, r in rows.items():
                if day >= cur_from:
                    demo_days.setdefault(day, {})[mode] = int(r["games"])

    ranked = [x for x in out if x["pct"] is not None]
    strengths = sorted((x for x in ranked if x["pct"] >= 65), key=lambda x: -x["pct"])[:6]
    weak = sorted((x for x in ranked if x["pct"] <= 35), key=lambda x: x["pct"])
    # One focus at a time. Doctrine order when two are equally low: movement, items, fights, weapons.
    order = {"movement": 0, "strategy": 1, "tactics": 2, "aim": 3}
    focus = min(weak, key=lambda x: (x["pct"] // 10, order[x["pillar"]], x["pct"]), default=None)
    nxt = []
    for pillar, _label in PILLARS:
        cand = [x for x in weak if x["pillar"] == pillar and (focus is None or x["key"] != focus["key"])]
        if cand:
            nxt.append(cand[0]["key"])

    response.headers["Cache-Control"] = "public, max-age=60"
    return {
        "canonical_id": cid, "display": display, "days": days, "tz": tz, "map": map_, "today": today.isoformat(),
        "window": [d.isoformat() for d in win_days],
        "record": record,
        "daily": [{"day": d.isoformat(), "modes": daily.get(d, {}), "demos": demo_days.get(d, {})} for d in reversed(win_days) if d in daily],
        "maps": {mode: sorted(({"map": k, "games": v} for k, v in mm.items()), key=lambda x: -x["games"]) for mode, mm in maps.items()},
        "pillars": [{"key": p, "label": label} for p, label in PILLARS],
        "metrics": out,
        "strengths": [x["key"] for x in strengths],
        "weaknesses": [x["key"] for x in weak[:6]],
        "focus": focus["key"] if focus else None,
        "next": nxt,
        "plan": {"blocks": BLOCKS, "days_per_week": DAYS_PER_WEEK, "coach_server": _COACH},
        "group_note": f"the {NEAR_N} players closest to your rating with enough games in the last year",
    }


@router.get("/api/players/{canonical_id}/training/log")
def training_log_get(canonical_id: str, days: int = 60, authorization: str | None = Header(default=None)):
    from api import pg
    days = max(1, min(int(days), 366))
    with pg() as conn:
        cur = conn.cursor()
        cid = _owner(cur, canonical_id, authorization)
        _log_ensure(cur)
        conn.commit()
        cur.execute("""SELECT day, done, note FROM training_log
                       WHERE canonical_id = %s AND day >= current_date - %s ORDER BY day DESC""", (cid, days + 1))
        rows = cur.fetchall()
    return {"canonical_id": cid, "log": [{"day": r["day"].isoformat(), "done": r["done"] or {}, "note": r["note"] or ""} for r in rows]}


@router.put("/api/players/{canonical_id}/training/log")
def training_log_put(canonical_id: str, day: str = Body(..., embed=True), done: dict = Body(default={}, embed=True),
                     note: str = Body(default="", embed=True), authorization: str | None = Header(default=None)):
    from api import pg
    try:
        d = datetime.date.fromisoformat(day)
    except ValueError:
        raise HTTPException(400, "day must be YYYY-MM-DD")
    if abs((d - datetime.date.today()).days) > 400:
        raise HTTPException(400, "day is out of range")
    keys = {b["key"] for b in BLOCKS}
    clean = {k: True for k, v in (done or {}).items() if k in keys and v}
    note = (note or "").strip()[:2000]
    with pg() as conn:
        cur = conn.cursor()
        cid = _owner(cur, canonical_id, authorization)
        _log_ensure(cur)
        cur.execute("""INSERT INTO training_log (canonical_id, day, done, note, updated_at) VALUES (%s, %s, %s::jsonb, %s, now())
                       ON CONFLICT (canonical_id, day) DO UPDATE SET done = EXCLUDED.done, note = EXCLUDED.note, updated_at = now()""",
                    (cid, d, json.dumps(clean), note))
        conn.commit()
    return {"ok": True, "day": d.isoformat(), "done": clean, "note": note}


# ── KovaaK's run history ──────────────────────────────────────────────────────────────────────
# KovaaK's public backend only gives the last 10 runs of a scenario, so the ladder tick copies
# them into kovaaks_runs (one player per tick, each player at most once an hour) and the history
# builds up here. Only runs at the player's game sensitivity count toward the trend.
KV_SYNC_SECONDS = 3600
# The session's scenarios, fetched by name on every sync: KovaaK's own per-user scenario list can
# trail a new scenario by hours, so it cannot be the only way a run is found.
KV_PLAN = {"lg": ["Close Long Strafes", "Kindaclose Long Strafes", "Close Mid Strafes Dodge Anti-Mirror"],
           "rl": ["Tile Frenzy 180 with More Targets", "1wall 6targets small", "1wall5targets_pasu"]}
KV_WATCH_DAYS = 30
_KV_READY = False


def _kv_ensure(cur):
    global _KV_READY
    if _KV_READY:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS kovaaks_runs (
                     kv_user  TEXT NOT NULL,
                     scenario TEXT NOT NULL,
                     epoch    BIGINT NOT NULL,
                     score    DOUBLE PRECISION,
                     cm360    REAL,
                     fov      REAL,
                     PRIMARY KEY (kv_user, scenario, epoch))""")
    cur.execute("ALTER TABLE kovaaks_runs ADD COLUMN IF NOT EXISTS acc REAL")   # percent of time on target
    # scenario '' is the marker row for "this user was synced at"
    cur.execute("""CREATE TABLE IF NOT EXISTS kovaaks_scenarios (
                     kv_user   TEXT NOT NULL,
                     scenario  TEXT NOT NULL,
                     plays     INT,
                     best      DOUBLE PRECISION,
                     synced_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                     PRIMARY KEY (kv_user, scenario))""")
    _KV_READY = True


def kovaaks_sync(user: str, budget_s: float = 20.0, extra=()) -> dict:
    """Copy the user's newest runs into kovaaks_runs. A scenario is fetched only when its play
    count changed. No DB connection is held while talking to KovaaK's."""
    import urllib.parse
    from api import pg
    from cockpit import _kv_get
    t0, key = time.time(), user.lower()
    q = urllib.parse.urlencode({"username": user, "page": 0, "max": 50, "sort_param[]": "count"})
    listed = _kv_get(f"/user/scenario/total-play?{q}").get("data") or []
    with pg() as conn:
        cur = conn.cursor()
        _kv_ensure(cur)
        conn.commit()
        cur.execute("SELECT scenario, plays FROM kovaaks_scenarios WHERE kv_user = %s", (key,))
        known = {r["scenario"]: r["plays"] for r in cur.fetchall()}
        cur.execute("SELECT DISTINCT scenario FROM kovaaks_runs WHERE kv_user = %s AND epoch > %s",
                    (key, int((time.time() - KV_WATCH_DAYS * 86400) * 1000)))
        watch = {r["scenario"] for r in cur.fetchall()} | {n for v in KV_PLAN.values() for n in v} | set(extra)
    got, seen = [], set()
    rows = [(r.get("scenarioName"), (r.get("counts") or {}).get("plays"), r.get("score")) for r in listed]
    for name, plays, best in rows + [(n, None, None) for n in sorted(watch)]:
        if not name or name in seen or time.time() - t0 > budget_s:
            continue
        if name not in watch and known.get(name) == plays:
            continue
        seen.add(name)
        q = urllib.parse.urlencode({"username": user, "scenarioName": name})
        try:
            runs = _kv_get(f"/user/scenario/last-scores/by-name?{q}")
        except Exception:  # noqa: BLE001
            continue
        got.append((name, plays, best, runs if isinstance(runs, list) else []))
    added = 0
    with pg() as conn:
        cur = conn.cursor()
        for name, plays, best, runs in got:
            for x in runs:
                a = x.get("attributes") or {}
                try:
                    epoch = int(a.get("epoch"))
                except (TypeError, ValueError):
                    continue
                cm, fov, acc = a.get("cm360"), a.get("fov"), a.get("accuracyDamage")
                cur.execute("""INSERT INTO kovaaks_runs (kv_user, scenario, epoch, score, cm360, fov, acc) VALUES (%s, %s, %s, %s, %s, %s, %s)
                               ON CONFLICT (kv_user, scenario, epoch) DO UPDATE SET acc = EXCLUDED.acc
                               WHERE kovaaks_runs.acc IS DISTINCT FROM EXCLUDED.acc""",
                            (key, name, epoch, x.get("score"), cm if isinstance(cm, (int, float)) else None,
                             fov if isinstance(fov, (int, float)) else None,
                             acc / 1000.0 if isinstance(acc, (int, float)) else None))
                added += cur.rowcount
        for name, plays, best in [(g[0], g[1], g[2]) for g in got] + [("", None, None)]:
            cur.execute("""INSERT INTO kovaaks_scenarios (kv_user, scenario, plays, best, synced_at) VALUES (%s, %s, %s, %s, now())
                           ON CONFLICT (kv_user, scenario) DO UPDATE SET plays = COALESCE(EXCLUDED.plays, kovaaks_scenarios.plays),
                             best = COALESCE(EXCLUDED.best, kovaaks_scenarios.best), synced_at = now()""",
                        (key, name, plays, best))
        conn.commit()
    return {"user": user, "scenarios": len(got), "runs_added": added}


def kovaaks_tick() -> dict:
    """Ladder tick: sync the one KovaaK's user who has waited longest, if over an hour. Never raises."""
    try:
        from api import pg
        with pg() as conn:
            cur = conn.cursor()
            _kv_ensure(cur)
            conn.commit()
            cur.execute("""SELECT u.kv, s.synced_at FROM
                             (SELECT DISTINCT btrim(config->>'kovaaks') AS kv FROM player_configs
                              WHERE COALESCE(btrim(config->>'kovaaks'), '') <> '') u
                           LEFT JOIN kovaaks_scenarios s ON s.kv_user = lower(u.kv) AND s.scenario = ''
                           WHERE s.synced_at IS NULL OR s.synced_at < now() - make_interval(secs => %s)
                           ORDER BY s.synced_at NULLS FIRST LIMIT 1""", (KV_SYNC_SECONDS,))
            row = cur.fetchone()
        return kovaaks_sync(row["kv"], budget_s=12.0) if row else {}
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__}


@router.get("/api/players/{canonical_id}/training/kovaaks")
def training_kovaaks(canonical_id: str, response: Response, tz: str = "UTC", scenario: str = ""):
    """Stored KovaaK's runs per scenario, by local day. The trend only counts runs at the player's
    game sensitivity (sens_cm360 in their config), since other settings train a different motion."""
    from api import pg, _resolve_cid
    from cockpit import _cm
    try:
        zone = zoneinfo.ZoneInfo(tz)
    except Exception:
        zone = zoneinfo.ZoneInfo("UTC")
    with pg() as conn:
        cur = conn.cursor()
        cid = _resolve_cid(cur, canonical_id)
        cur.execute("SELECT config FROM player_configs WHERE canonical_id = %s", (cid,))
        cfg = ((cur.fetchone() or {}).get("config")) or {}
        user = str(cfg.get("kovaaks") or "").strip()
        if not user:
            raise HTTPException(404, "no kovaaks username in this player's config")
        sens = _cm(cfg.get("sens_cm360"))
        _kv_ensure(cur)
        conn.commit()
        cur.execute("SELECT EXTRACT(EPOCH FROM now() - synced_at) AS age FROM kovaaks_scenarios WHERE kv_user = %s AND scenario = ''", (user.lower(),))
        row = cur.fetchone()
    if not row or float(row["age"]) > 600 or scenario.strip():
        try:
            kovaaks_sync(user, extra=[scenario.strip()[:120]] if scenario.strip() else ())
        except Exception:  # noqa: BLE001
            pass
    with pg() as conn:
        cur = conn.cursor()
        cur.execute("SELECT scenario, epoch, score, cm360, acc FROM kovaaks_runs WHERE kv_user = %s ORDER BY epoch", (user.lower(),))
        runs = cur.fetchall()
        cur.execute("SELECT scenario, plays, best, synced_at FROM kovaaks_scenarios WHERE kv_user = %s", (user.lower(),))
        meta = {r["scenario"]: r for r in cur.fetchall()}
    by: dict = {}
    for r in runs:
        s = by.setdefault(r["scenario"], {"days": {}, "other": 0, "last": 0})
        if r["score"] is None:
            continue
        if sens is not None and (r["cm360"] is None or abs(float(r["cm360"]) - sens) >= 0.1):
            s["other"] += 1
            continue
        day = datetime.datetime.fromtimestamp(r["epoch"] / 1000.0, zone).date().isoformat()
        s["days"].setdefault(day, []).append((float(r["score"]), r["acc"]))
        s["last"] = max(s["last"], int(r["epoch"]))
    out = []
    for name, s in by.items():
        days = []
        for d, v in sorted(s["days"].items()):
            sc, ac = [x[0] for x in v], [float(x[1]) for x in v if x[1] is not None]
            days.append({"day": d, "runs": len(v), "best": round(max(sc), 1), "avg": round(sum(sc) / len(sc), 1),
                         "acc": round(sum(ac) / len(ac), 1) if ac else None})
        m = meta.get(name) or {}
        out.append({"scenario": name, "plays": m.get("plays"), "best_ever": m.get("best"),
                    "block": next((k for k, v in KV_PLAN.items() if name in v), None),
                    "runs": sum(d["runs"] for d in days), "other_sens_runs": s["other"],
                    "best": max((d["best"] for d in days), default=None), "days": days, "last": s["last"] or None})
    out.sort(key=lambda x: (x["block"] is None or not x["runs"], -(x["last"] or 0)))
    synced = (meta.get("") or {}).get("synced_at")
    response.headers["Cache-Control"] = "public, max-age=120"
    return {"user": user, "sens_cm360": sens, "synced_at": synced.isoformat() if synced else None, "scenarios": out}
