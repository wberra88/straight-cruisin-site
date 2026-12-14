"""
Straight Cruisin' league updater
================================

Pulls ONE season (the current one) from ESPN, merges it into the league
history kept in the data folder, recalculates every stat on the dashboard,
and writes a fresh site/index.html. Optionally uploads it to Netlify for you.

First time:
    pip install espn-api pandas
    Fill in config.json (it's created for you on the first run).

Every time after:
    python update_league.py            (or double-click it on Windows)

Folder layout (keep these together):
    update_league.py
    config.json
    dashboard_template.html
    data/      <- league history CSVs; this script keeps them up to date
    site/      <- index.html is written here; this is what goes on Netlify
"""

import csv
import io
import json
import math
import os
import sys
import time

from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
SITE = os.path.join(HERE, "site")
CONFIG_PATH = os.path.join(HERE, "config.json")
TEMPLATE_PATH = os.path.join(HERE, "dashboard_template.html")

DEFAULT_CONFIG = {
    "league_id": 0,
    "season": datetime.now().year,
    "espn_s2": "PASTE_ESPN_S2_HERE",
    "swid": "{PASTE-SWID-HERE}",
    "league_name": "My League",
    "start_year": 2010,
    "name_fixes": {
        "Jesse Wright / Crystal Wright": "Jesse Wright",
        "zach edenfield": "Zach Edenfield",
        "Unknown (SCLSU Mud Dogs)": "Jason Overfield"
    },
    "netlify_token": "",
    "netlify_site_id": "",
    "hide_managers_under_seasons": None,
    "points_playoff_spots": None
}


IN_CI = bool(os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"))

# Private values can come from environment variables (GitHub secrets) instead of config.json.
ENV_KEYS = {"ESPN_S2": "espn_s2", "ESPN_SWID": "swid", "NETLIFY_TOKEN": "netlify_token",
            "NETLIFY_SITE_ID": "netlify_site_id", "LEAGUE_ID": "league_id", "SEASON": "season"}


def finish(code=0):
    """Keep the window open when the script was double-clicked."""
    if not IN_CI:
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass
    sys.exit(code)


def load_config():
    if not os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        print("Created config.json next to this script.")
        print("Open it, fill in league_id, espn_s2 and swid, save, and run this again.")
        finish(1)
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    for env, key in ENV_KEYS.items():
        if os.environ.get(env, "").strip():
            cfg[key] = os.environ[env].strip()
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    straight_cruisin = str(cfg.get("league_id")) == "578805"
    if straight_cruisin:  # Straight Cruisin' name merges
        for k, v in DEFAULT_CONFIG["name_fixes"].items():
            cfg["name_fixes"].setdefault(k, v)
    # Straight Cruisin' rules: hide managers with under 3 seasons, and the last
    # playoff spot goes to the top scorer among teams not in on record.
    if cfg.get("hide_managers_under_seasons") is None:
        cfg["hide_managers_under_seasons"] = 3 if straight_cruisin else 0
    if cfg.get("points_playoff_spots") is None:
        cfg["points_playoff_spots"] = 1 if straight_cruisin else 0
    if not cfg["league_id"] or "PASTE" in cfg["espn_s2"] or "PASTE" in cfg["swid"]:
        print("config.json still has placeholder values. Fill in league_id, espn_s2 and swid.")
        finish(1)
    return cfg


# --------------------------------------------------------------------------
# 1. Pull one season from ESPN
# --------------------------------------------------------------------------

def owner_name(team):
    owners = getattr(team, "owners", None) or []
    names = []
    for o in owners:
        if isinstance(o, dict):
            n = f"{o.get('firstName', '')} {o.get('lastName', '')}".strip()
            names.append(n or o.get("displayName", ""))
        else:
            names.append(str(o))
    return " / ".join(n for n in names if n)


def team_label(team):
    return "" if team is None or isinstance(team, int) else getattr(team, "team_name", str(team))


def pull_season(cfg, year=None, with_transactions=True, live_only=False):
    """live_only: just standings, schedule and the current week's lineups (fast, for --live)."""
    from espn_api.football import League

    year = int(year or cfg["season"])
    if not live_only:
        print(f"Connecting to ESPN for the {year} season...")
    league = League(league_id=int(cfg["league_id"]), year=year,
                    espn_s2=cfg["espn_s2"], swid=cfg["swid"])
    out = {k: [] for k in ["settings", "teams", "rosters", "matchups", "draft", "transactions", "lineups", "live"]}

    row = {"year": year}
    for k, v in vars(league.settings).items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            row[k] = v
    out["settings"].append(row)

    for t in league.teams:
        out["teams"].append({
            "year": year, "team_id": t.team_id, "team_name": t.team_name, "owner": owner_name(t),
            "wins": t.wins, "losses": t.losses, "ties": getattr(t, "ties", 0),
            "points_for": round(t.points_for, 2), "points_against": round(t.points_against, 2),
            "regular_season_standing": getattr(t, "standing", ""),
            "final_standing": getattr(t, "final_standing", ""),
        })
        for p in getattr(t, "roster", []) or []:
            out["rosters"].append({
                "year": year, "team_name": t.team_name, "owner": owner_name(t), "player": p.name,
                "position": getattr(p, "position", ""), "pro_team": getattr(p, "proTeam", ""),
                "acquisition": getattr(p, "acquisitionType", ""),
                "season_points": getattr(p, "total_points", ""),
            })
        sched = getattr(t, "schedule", []) or []
        scores = getattr(t, "scores", []) or []
        outcomes = getattr(t, "outcomes", []) or []
        for i, opp in enumerate(sched):
            out["matchups"].append({
                "year": year, "week": i + 1, "team_name": t.team_name, "owner": owner_name(t),
                "opponent": team_label(opp), "opponent_owner": owner_name(opp) if opp else "",
                "score": scores[i] if i < len(scores) else "",
                "opponent_score": opp.scores[i] if opp and i < len(opp.scores) else "",
                "outcome": outcomes[i] if i < len(outcomes) else "",
            })
    if not live_only:
        print(f"  teams, rosters and schedule: {len(league.teams)} teams")
    else:
        out["rosters"] = []

    try:
        if live_only:
            raise RuntimeError("skipped in live mode")
        for pick in league.draft:
            out["draft"].append({
                "year": year, "round": pick.round_num, "pick_in_round": pick.round_pick,
                "player": pick.playerName, "team_name": team_label(pick.team),
                "owner": owner_name(pick.team) if pick.team else "",
                "keeper": getattr(pick, "keeper_status", ""), "bid_amount": getattr(pick, "bid_amount", ""),
            })
        print(f"  draft: {len(out['draft'])} picks")
    except Exception as e:
        if not live_only:
            print(f"  draft: skipped ({e})")

    offset = 0
    while with_transactions and not live_only:
        try:
            acts = league.recent_activity(size=100, offset=offset)
        except Exception as e:
            print(f"  transactions: stopped ({e})")
            break
        if not acts:
            break
        for a in acts:
            for action in a.actions:
                team, kind, player = action[0], action[1], action[2]
                out["transactions"].append({
                    "year": year, "date_ms": a.date,
                    "date": time.strftime("%Y-%m-%d %H:%M", time.localtime(a.date / 1000)),
                    "team_name": team_label(team), "action": kind,
                    "player": getattr(player, "name", str(player)),
                    "bid_amount": action[3] if len(action) > 3 else "",
                })
        if len(acts) < 100:
            break
        offset += 100
    if not live_only:
        print(f"  transactions: {len(out['transactions'])}")

    last = int(getattr(league, "current_week", 0) or 0) or 18
    is_current = year == int(cfg["season"])
    as_of = datetime.now().astimezone().isoformat(timespec="minutes")
    for week in ([last] if live_only else range(1, last + 1)):
        try:
            boxes = league.box_scores(week)
        except Exception as e:
            print(f"  lineups week {week}: stopped ({e})")
            break
        n = 0
        for b in boxes or []:
            for side in ("home", "away"):
                team = getattr(b, f"{side}_team", None)
                if not team or isinstance(team, int):
                    continue
                for p in getattr(b, f"{side}_lineup", None) or []:
                    slot = getattr(p, "slot_position", "")
                    row = {
                        "year": year, "week": week, "team_name": team.team_name, "owner": owner_name(team),
                        "player": p.name, "position": getattr(p, "position", ""), "slot": slot,
                        "starter": slot not in ("BE", "IR"),
                        "points": getattr(p, "points", ""), "projected": getattr(p, "projected_points", ""),
                    }
                    if not live_only:
                        out["lineups"].append(row)
                    if is_current and week == last:
                        gp = getattr(p, "game_played", "")
                        out["live"].append({**row, "game_played": gp, "on_bye": getattr(p, "on_bye_week", ""),
                                            "as_of": as_of})
                    n += 1
        if n == 0:
            break
    if not live_only:
        print(f"  weekly lineups: weeks 1-{last}")
    return year, out


def save_live(rows):
    """The current week's lineups with live points; replaced on every pull."""
    path = os.path.join(DATA, "live.csv")
    if not rows:
        if os.path.exists(path):
            os.remove(path)
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def merge_into_history(year, fresh, quiet=False):
    """Replace that season's rows in each data/*.csv with the fresh pull."""
    for name, rows in fresh.items():
        if name == "live":
            continue
        path = os.path.join(DATA, name + ".csv")
        old_rows, fields = [], []
        if os.path.exists(path):
            with open(path, newline="", encoding="utf-8") as f:
                r = csv.DictReader(f)
                fields = list(r.fieldnames or [])
                old_rows = [x for x in r if str(x.get("year")) != str(year)]
        if not rows:
            if not quiet:
                print(f"  {name}.csv: nothing new for {year}, kept as is")
            continue
        for k in rows[0]:
            if k not in fields:
                fields.append(k)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(old_rows)
            w.writerows(rows)
        if not quiet:
            print(f"  {name}.csv: {len(rows)} rows for {year}")


# --------------------------------------------------------------------------
# 2. Recalculate everything the dashboard uses
# --------------------------------------------------------------------------

def build_datasets(cfg):
    import pandas as pd

    fixes = {k.strip().lower(): v for k, v in cfg.get("name_fixes", {}).items()}

    def clean_team(t):
        return " ".join(str(t).split()) if isinstance(t, str) else ""

    def norm(owner, team=""):
        if not isinstance(owner, str) or not owner.strip():
            o = f"Unknown ({clean_team(team)})" if clean_team(team) else "Unknown"
        else:
            o = owner.strip()
        return fixes.get(o.lower(), o)

    def truthy(v):
        return str(v).strip().lower() in ("true", "1", "yes")

    read = lambda n: pd.read_csv(os.path.join(DATA, n + ".csv"))
    T, M, D, S, L = read("teams"), read("matchups"), read("draft"), read("settings"), read("lineups")
    S = S.drop_duplicates("year", keep="last").set_index("year")

    T["owner"] = [norm(o, t) for o, t in zip(T.owner, T.team_name)]
    M["owner"] = [norm(o, t) for o, t in zip(M.owner, M.team_name)]
    M["opponent_owner"] = [norm(o, t) for o, t in zip(M.opponent_owner, M.opponent)]
    D["owner"] = [norm(o, t) for o, t in zip(D.owner, D.team_name)]
    L["owner"] = [norm(o, t) for o, t in zip(L.owner, L.team_name)]
    L["starter"] = L.starter.map(truthy)
    L["points"] = pd.to_numeric(L.points, errors="coerce").fillna(0.0)
    L["projected"] = pd.to_numeric(L.projected, errors="coerce").fillna(0.0)
    reg_weeks = S.reg_season_count.to_dict()
    is_reg = lambda y, w: w <= reg_weeks.get(y, 14)

    seasons = []
    for r in T.itertuples():
        fs = pd.to_numeric(r.final_standing, errors="coerce")
        seasons.append(dict(year=int(r.year), owner=r.owner, team=clean_team(r.team_name),
                            wins=int(r.wins), losses=int(r.losses), pf=float(r.points_for),
                            pa=float(r.points_against), seed=int(r.regular_season_standing),
                            finish=None if pd.isna(fs) or fs == 0 else int(fs)))

    played = M[M.outcome.isin(["W", "L", "T"])]
    matchups = [dict(year=int(r.year), week=int(r.week), owner=r.owner, team=clean_team(r.team_name),
                     opp=r.opponent_owner, score=float(r.score), opp_score=float(r.opponent_score),
                     result=r.outcome, phase="Regular season" if is_reg(r.year, r.week) else "Playoffs")
                for r in played.itertuples()]

    team_count = S.team_count.to_dict()
    draft = []
    for r in D.itertuples():
        player = r.player if isinstance(r.player, str) and r.player.strip() else "(player missing in ESPN data)"
        draft.append(dict(year=int(r.year), round=int(r.round), pick=int(r.pick_in_round),
                          overall=int((r.round - 1) * team_count.get(r.year, 10) + r.pick_in_round),
                          player=player, owner=r.owner, team=clean_team(r.team_name),
                          keeper="Yes" if truthy(r.keeper) else ""))

    # Weekly lineups: drop repeated end-of-season weeks and unfinished weeks.
    keep = []
    for y, g in L.groupby("year"):
        undecided = M[(M.year == y) & (M.outcome == "U") & (M.week <= reg_weeks.get(y, 14))]
        stop = int(undecided.week.min()) if len(undecided) else 999
        prev = None
        for w in sorted(g.week.unique()):
            if w >= stop:
                continue
            cur = g[g.week == w]
            sig = frozenset(zip(cur.owner, cur.player, cur.points))
            if sig != prev:
                keep.append((y, w))
            prev = sig
    L = L[L.set_index(["year", "week"]).index.isin(keep)].copy()
    L["reg"] = [is_reg(y, w) for y, w in zip(L.year, L.week)]
    R = L[L.reg]
    st = R[R.starter]

    starters = [dict(year=int(x.year), week=int(x.week), owner=x.owner, player=x.player,
                     position=x.position, slot=x.slot, points=float(x.points), projected=float(x.projected))
                for x in st.itertuples()]

    # Best possible lineup each week, using the starting slots the league used that season.
    flex_slots = {"RB/WR/TE": ("RB", "WR", "TE"), "OP": ("QB", "RB", "WR", "TE")}
    slot_counts = {}
    for y, g in st.groupby("year"):
        per = g.groupby(["week", "owner"]).slot.value_counts().unstack().fillna(0)
        slot_counts[y] = {s: int(per[s].mode().iloc[0]) for s in per.columns}
    lineup_weeks = []
    for (y, w, o), g in R.groupby(["year", "week", "owner"]):
        pool = g[g.slot != "IR"].sort_values("points", ascending=False)
        used, opt = set(), 0.0
        counts = slot_counts.get(y, {})
        for slot, n in counts.items():
            if slot in flex_slots or n <= 0:
                continue
            c = pool[(pool.position == slot) & ~pool.player.isin(used)].head(n)
            used |= set(c.player); opt += c.points.sum()
        for slot in ("RB/WR/TE", "OP"):
            n = counts.get(slot, 0)
            if n:
                c = pool[pool.position.isin(flex_slots[slot]) & ~pool.player.isin(used)].head(n)
                used |= set(c.player); opt += c.points.sum()
        actual = g[g.starter].points.sum()
        lineup_weeks.append(dict(year=int(y), week=int(w), owner=o, actual=round(float(actual), 2),
                                 optimal=round(float(max(opt, actual)), 2),
                                 bench=round(float(g[g.slot == "BE"].points.sum()), 2)))

    # Pickups and trades, found by comparing rosters week to week.
    roster = {(y, w): dict(zip(g.player, g.owner)) for (y, w), g in L.groupby(["year", "week"])}
    drafted = {(r["year"], r["owner"], r["player"]) for r in draft}
    raw = []
    for y in sorted(L.year.unique()):
        weeks = sorted(w for (yy, w) in roster if yy == y)
        for i, w in enumerate(weeks):
            cur, prev = roster[(y, w)], (roster[(y, weeks[i - 1])] if i else {})
            for p, o in cur.items():
                if prev.get(p) == o:
                    continue
                if i == 0:
                    if (y, o, p) in drafted:
                        continue
                    raw.append([y, w, o, p, "Pickup", None])
                else:
                    frm = prev.get(p)
                    raw.append([y, w, o, p, "Trade" if frm and frm != o else "Pickup", frm])
    pairs = {(a[0], a[1], a[2], a[5]) for a in raw if a[4] == "Trade"}
    for a in raw:
        if a[4] == "Trade" and (a[0], a[1], a[5], a[2]) not in pairs:
            a[4], a[5] = "Pickup", None
        elif a[4] == "Pickup":
            a[5] = None

    repl = st.groupby(["year", "position"]).points.quantile(0.25).to_dict()
    L["par"] = [p - repl.get((y, pos), 0) for p, y, pos in zip(L.points, L.year, L.position)]
    first = {}
    for x in L.itertuples():
        first.setdefault((x.year, x.week, x.player), x)
    own = {(y, w, p): o for y, w, p, o in zip(L.year, L.week, L.player, L.owner)}
    med = played.groupby(["year", "week"]).score.median().to_dict()
    median_on = {y: truthy(v) for y, v in S.median_scoring.items()}
    res = {(r.year, r.week, r.owner): (r.outcome, r.score - r.opponent_score, r.score - med[(r.year, r.week)])
           for r in played[played.outcome.isin(["W", "L"])].itertuples()}
    lweeks = {y: sorted(g.week.unique()) for y, g in L.groupby("year")}
    acquisitions = []
    for y, wk, o, p, kind, frm in raw:
        pts = par = 0.0; starts = wins = n = 0
        for w in (w for w in lweeks[y] if w >= wk):
            if own.get((y, w, p)) != o:
                break
            n += 1
            r = first[(y, w, p)]
            if not r.starter or not r.reg:
                continue
            starts += 1; pts += r.points; par += r.par
            rr = res.get((y, w, o))
            if rr and r.par > 0:
                outcome, margin, vsmed = rr
                if outcome == "W" and margin < r.par:
                    wins += 1
                if median_on.get(y) and vsmed > 0 and vsmed < r.par:
                    wins += 1
        acquisitions.append(dict(year=int(y), week=int(wk), owner=o, player=p,
                                 position=first[(y, wk, p)].position, kind=kind, from_owner=frm,
                                 weeks_rostered=n, starts=starts, points=round(pts, 2),
                                 par=round(par, 2), wins_added=wins))

    ps = R.drop_duplicates(["year", "week", "player"]).groupby(["year", "player"]).agg(
        position=("position", "first"), points=("points", "sum"), weeks=("week", "count")).reset_index()
    player_seasons = [dict(year=int(x.year), player=x.player, position=x.position,
                           points=round(float(x.points), 2), weeks=int(x.weeks)) for x in ps.itertuples()]

    settings = [dict(year=int(y), reg_season_weeks=int(r.reg_season_count), playoff_teams=int(r.playoff_team_count),
                     keepers=int(r.keeper_count), median_scoring=truthy(r.median_scoring)) for y, r in S.iterrows()]

    # Live scores for the week in progress: current points, what's still to come, and how uncertain it is.
    live = []
    live_path = os.path.join(DATA, "live.csv")
    if os.path.exists(live_path):
        lv = pd.read_csv(live_path)
        if len(lv):
            ly, lw = int(lv.year.iloc[0]), int(lv.week.iloc[0])
            pending = M[(M.year == ly) & (M.week == lw) & (M.outcome == "U")]
            if len(pending) and is_reg(ly, lw):
                opp_of = {norm(o, t): norm(oo, ot) for o, t, oo, ot in
                          zip(pending.owner, pending.team_name, pending.opponent_owner, pending.opponent)}
                lv["owner"] = [norm(o, t) for o, t in zip(lv.owner, lv.team_name)]
                lv["starter"] = lv.starter.map(truthy)
                for c in ("points", "projected", "game_played"):
                    lv[c] = pd.to_numeric(lv[c], errors="coerce") if c in lv else float("nan")
                for o, g in lv[lv.starter].groupby("owner"):
                    rem, var, left = 0.0, 0.0, 0
                    for pts, proj, gp in zip(g.points.fillna(0), g.projected.fillna(0), g.game_played):
                        if pd.notna(gp):
                            r = max(proj, 0) * max(0.0, 1 - gp / 100)
                        else:  # no game status from ESPN: assume unplayed if no points yet
                            r = max(proj, 0) if pts == 0 else 0.0
                        if r > 0.05:
                            left += 1
                        rem += r
                        var += (0.55 * r) ** 2
                    live.append(dict(year=ly, week=lw, owner=o, opp=opp_of.get(o),
                                     current=round(float(g.points.fillna(0).sum()), 2),
                                     remaining=round(rem, 2), sd=round(var ** 0.5, 2), left=left,
                                     as_of=str(lv.as_of.iloc[0])))

    # Regular-season games not played yet (for playoff odds).
    upcoming = M[(M.outcome == "U") & (M.opponent_owner.notna())]
    schedule = [dict(year=int(r.year), week=int(r.week), owner=r.owner, opp=r.opponent_owner)
                for r in upcoming.itertuples() if is_reg(r.year, r.week)]

    rules = [dict(hide_under_seasons=int(cfg.get("hide_managers_under_seasons") or 0),
                  points_playoff_spots=int(cfg.get("points_playoff_spots") or 0))]

    return dict(seasons=seasons, matchups=matchups, draft=draft, starters=starters,
                acquisitions=acquisitions, lineup_weeks=lineup_weeks,
                player_seasons=player_seasons, settings=settings, schedule=schedule, rules=rules,
                live=live)


# --------------------------------------------------------------------------
# 3. Write the web page (and optionally upload it)
# --------------------------------------------------------------------------

def scrub(o):
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    if isinstance(o, dict):
        return {k: scrub(v) for k, v in o.items()}
    if isinstance(o, list):
        return [scrub(v) for v in o]
    if hasattr(o, "item"):
        return scrub(o.item())
    return o


def write_page(cfg, data):
    with open(TEMPLATE_PATH, encoding="utf-8") as f:
        html = f.read()
    years = sorted({s["year"] for s in data["seasons"]})
    done = sorted({s["year"] for s in data["seasons"] if s["finish"] is not None})
    season = max(years)
    in_progress = season not in done
    reg_done = [m["week"] for m in data["matchups"] if m["year"] == season and m["phase"] == "Regular season"]
    if in_progress:
        status = f"{season} is through week {max(reg_done)}" if reg_done else f"{season} hasn't started"
    else:
        status = f"{season} is complete"
    blob = json.dumps(scrub(data), separators=(",", ":"), allow_nan=False).replace("</", "<\\/")
    lfirst = min((r["year"] for r in data["starters"]), default=min(years))
    sets = sorted(data["settings"], key=lambda r: r["year"])
    spans = []
    for r in sets:
        if spans and spans[-1][0] == r["playoff_teams"]:
            spans[-1][2] = r["year"]
        else:
            spans.append([r["playoff_teams"], r["year"], r["year"]])
    if len(spans) <= 1:
        playoff_rule = f"a top-{spans[0][0] if spans else 6} seed"
    else:
        parts = []
        for i, (n, a, b) in enumerate(spans):
            when = f"{a} on" if i == len(spans) - 1 else (str(a) if a == b else f"{a}\u2013{b}")
            parts.append(f"a top-{n} seed ({when})")
        playoff_rule = ", ".join(parts[:-1]) + " or " + parts[-1]
    med_years = [r["year"] for r in sets if r["median_scoring"]]
    median_note = (f" From {min(med_years)} each week counts twice (head-to-head plus the league median)."
                   if med_years else "")
    fills = {
        "__DATA__": blob,
        "__LEAGUE__": cfg.get("league_name", "League"),
        "__FIRST__": str(min(years)),
        "__LASTDONE__": str(max(done)) if done else str(season),
        "__SEASON__": str(season),
        "__OPEN__": str(season if in_progress else season + 1),
        "__STATUS__": status,
        "__LFIRST__": str(lfirst),
        "__PLAYOFF_RULE__": playoff_rule,
        "__MEDIAN_NOTE__": median_note,
        "__EXPORTED__": datetime.now().strftime("%b %-d, %Y") if os.name != "nt" else datetime.now().strftime("%b %#d, %Y"),
    }
    for k, v in fills.items():
        html = html.replace(k, v)
    os.makedirs(SITE, exist_ok=True)
    path = os.path.join(SITE, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"  wrote {path} ({os.path.getsize(path) / 1e6:.1f} MB) - {status}")
    return path


def deploy_netlify(cfg, path):
    token = cfg.get("netlify_token", "").strip()
    site = cfg.get("netlify_site_id", "").strip()
    # Accept a pasted address: drop https://, www and any trailing slash.
    for prefix in ("https://", "http://"):
        if site.lower().startswith(prefix):
            site = site[len(prefix):]
    site = site.strip("/ ")
    if not token or not site:
        print("\nNetlify upload is off (no token in config.json). Drag the site folder onto your")
        print("site's Deploys page in Netlify to publish.")
        return
    import hashlib
    import requests
    api = "https://api.netlify.com/api/v1"
    auth = {"Authorization": f"Bearer {token}"}
    with open(path, "rb") as f:
        body = f.read()
    sha = hashlib.sha1(body).hexdigest()
    print(f"\nUploading to Netlify ({site})...")
    try:
        # Tell Netlify which files the new version has, then send the page.
        r = requests.post(f"{api}/sites/{site}/deploys", headers=auth,
                          json={"files": {"/index.html": sha}}, timeout=60)
        r.raise_for_status()
        deploy = r.json()
        if sha in (deploy.get("required") or []):
            u = requests.put(f"{api}/deploys/{deploy['id']}/files/index.html",
                             headers={**auth, "Content-Type": "application/octet-stream"},
                             data=body, timeout=180)
            u.raise_for_status()
        state = deploy.get("state")
        for _ in range(30):
            if state in ("ready", "error"):
                break
            time.sleep(2)
            state = requests.get(f"{api}/deploys/{deploy['id']}", headers=auth, timeout=30).json().get("state")
        url = deploy.get("ssl_url") or deploy.get("url") or f"https://{site}"
        if state == "ready":
            print(f"  done: {url}  (hard-refresh with Ctrl+Shift+R if you still see the old page)")
        else:
            print(f"  uploaded, Netlify status is '{state}'. Check your site's Deploys page in a minute.")
    except Exception as e:
        print(f"  Netlify upload failed: {e}")
        print("  Check netlify_token and netlify_site_id in config.json, or drag the site folder in by hand.")
        return False
    return True


def main():
    cfg = load_config()
    if "--live" in sys.argv:
        run_live(cfg)
        return
    skip_pull = "--no-pull" in sys.argv
    os.makedirs(DATA, exist_ok=True)
    full = "--full" in sys.argv or not os.path.exists(os.path.join(DATA, "teams.csv"))
    if not skip_pull:
        season = int(cfg["season"])
        years = range(int(cfg.get("start_year", 2010)), season + 1) if full else [season]
        if full:
            print(f"No league history yet, so pulling every season from {years[0]} to {season}.")
            print("This takes a few minutes. Years before the league existed are skipped.\n")
        pulled = 0
        for y in years:
            try:
                year, fresh = pull_season(cfg, y, with_transactions=(y == season))
            except Exception as e:
                if y == season:
                    print(f"\nCouldn't pull {y} from ESPN: {e}")
                    print("If it says 401 or 'not found', your espn_s2/swid cookies have probably expired,")
                    print("or league_id is wrong. Fix config.json and run this again.")
                    finish(1)
                print(f"  {y}: skipped ({e})")
                continue
            merge_into_history(year, fresh)
            if y == season:
                save_live(fresh.get("live"))
            pulled += 1
        print(f"\nSaved {pulled} season(s) to the data folder.")
    print("\nRecalculating stats...")
    data = build_datasets(cfg)
    print("\nBuilding the web page...")
    path = write_page(cfg, data)
    if os.environ.get("DEPLOY_TARGET", "").lower() == "pages":
        print("\nPage built; the workflow publishes it to GitHub Pages next.")
        print("\nAll done.")
        finish(0)
    ok = deploy_netlify(cfg, path)
    if IN_CI and not ok:
        print("\nThe page was built but not uploaded to Netlify.")
        finish(1)
    print("\nAll done.")
    finish(0)


def run_live(cfg):
    """Keep pulling the current week's scores and republishing until stopped (Ctrl+C)."""
    minutes = float(cfg.get("live_interval_minutes") or 5)
    if not cfg.get("netlify_token") or not cfg.get("netlify_site_id"):
        print("Live mode needs netlify_token and netlify_site_id in config.json so it can")
        print("upload each update by itself. Add them and run this again.")
        finish(1)
    season = int(cfg["season"])
    print(f"Live mode: updating every {minutes:g} minutes. Press Ctrl+C to stop.\n")
    first = True
    while True:
        try:
            year, fresh = pull_season(cfg, season, with_transactions=first, live_only=not first)
            merge_into_history(year, fresh, quiet=not first)
            save_live(fresh.get("live"))
            data = build_datasets(cfg)
            path = write_page(cfg, data)
            deploy_netlify(cfg, path)
            lv = data.get("live") or []
            if lv:
                board = sorted(lv, key=lambda r: -(r["current"]))
                print("  " + datetime.now().strftime("%I:%M %p").lstrip("0") + " - " +
                      ", ".join(f"{r['owner'].split()[0]} {r['current']:.1f}" for r in board))
            else:
                print("  No regular-season week in progress right now.")
            first = False
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"  update failed ({e}); trying again next round")
        try:
            print(f"  next update in {minutes:g} min (Ctrl+C to stop)")
            time.sleep(minutes * 60)
        except KeyboardInterrupt:
            break
    print("\nLive mode stopped.")
    finish(0)


if __name__ == "__main__":
    main()
