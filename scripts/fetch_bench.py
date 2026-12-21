#!/usr/bin/env python3
"""Fetch each finished week's bench stats from Fantrax and work out "could have won".

Usage: python3 -I scripts/fetch_bench.py data/bench.json

Runs after fetch_weeks.py (it needs data/weekly_stats.json, schedule.json, gp_limits.json,
periods.json and teams.json next to OUT). For every finished regular-season week it reads,
day by day, which players were ACTIVE and on the BENCH and what each scored
(getLiveScoringStats, Day view), plus each player's free throws made/attempted that day
(getPlayerStats, BY_DATE, "Extra" categories), because Fantrax's live scoring only gives
FG% and FT% per game. From those: FGM = (PTS - 3PTM - FTM) / 2 and FGA = FGM / FG%.
A 0-for-n shooting game has no FG% to divide by, so the team's missing attempts that week
(from its official FG% in weekly_stats.json) are shared out over those games.

"Could have won": starting from the real lineup, a greedy search adds one move at a time,
each move either putting a bench player who played that day into a free active slot (an
active player with no game held it) or swapping him for an active player who played that
same day (the starter's whole game comes out). Lineups must fit Fantrax's 8 active slots by
position, a day counts only if the team was under the week's games max at the start of it,
and the lineup gets no more games than the max (or the team's real games, if more): Fantrax
lets a team overshoot on its last day, but that would make the comparison unfair. At most
MAX_MOVES moves. Each candidate lineup's 9 categories are recomputed against the opponent's real totals.
The row keeps the fewest moves that turn a loss or draw into a win (or a loss into a draw).

Finished weeks already in OUT are kept; the two latest finished weeks are always redone
(Fantrax corrects stats until Thursday). Exits non-zero on a login error.
"""
import json, math, os, sys, statistics
from collections import Counter, defaultdict
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fetch_weeks import CAT, fxpa, finished_weeks  # noqa: E402

# Wintris's active lineup: PG, PG, SG, SF, PF, C, F-ish flex (310) and Util (309), as Fantrax posIds.
SLOTS = ["300", "300", "301", "303", "304", "305", "310", "309"]
COUNT = ["PTS", "REB", "AST", "ST", "BLK", "TPM", "TO"]
CATS = COUNT + ["FGP", "FTP"]
MAX_MOVES = 3  # a "different lineup" is a few changes, not a perfect hindsight week
REDO_LAST = 2


def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def game_days(period):
    """A week's game days: its first day up to the day before it closes (a Monday)."""
    d, end = date.fromisoformat(period["startDate"][:10]), date.fromisoformat(period["endDate"][:10])
    while d < end:
        yield d.isoformat()
        d += timedelta(days=1)


def free_throws(day):
    """{scorerId: (FTM, FTA, 3PTA)} for every player who played on `day`."""
    d = fxpa("getPlayerStats", {"statusOrTeamFilter": "ALL", "maxResultsPerPage": "1000", "pageNumber": "1",
                                "timeframeTypeCode": "BY_DATE", "startDate": day, "endDate": day,
                                "view": "STATS", "scoringCategoryType": "2"})
    head = [h.get("shortName") for h in d["tableHeader"]["cells"]]
    out = {}
    for r in d["statsTable"]:
        c = dict(zip(head, (x.get("content") for x in r["cells"])))
        if c.get("GP") == "1":
            out[r["scorer"]["scorerId"]] = (int(float(c["FTM"])), int(float(c["FTA"])), int(float(c["3PTA"])))
    return out


def week_games(week, period):
    """All player games of the week: one dict per player per day he played, ACTIVE or BENCH."""
    games, names, pos = [], {}, {}
    for day in game_days(period):
        d = fxpa("getLiveScoringStats", {"period": str(week), "date": day, "newView": True,
                                         "playerViewType": "2", "sppId": "-1", "viewType": "1"})
        if d.get("displayedSelections", {}).get("date") != day:
            continue  # no NBA games that day: Fantrax shows another day instead
        for lists in d["scorerMap"].values():
            for m in lists.values():
                for e in m.get("3010", []):
                    s = e["scorer"]
                    names[s["scorerId"]], pos[s["scorerId"]] = s["name"], s.get("posIds", [])
        ft = free_throws(day)
        for tid, t in d["statsPerTeam"]["statsMap"].items():
            for slot in ("ACTIVE", "BENCH"):
                for sid, v in t.get(slot, {}).get("statsMap", {}).items():
                    if sid.startswith("_"):
                        continue
                    s, shot = {}, False
                    for x in v["object2"]:
                        c = CAT.get(x["scipId"])
                        if c:
                            s[c] = x["av"]
                            shot |= c == "FGP" and "sv" in x  # no "sv" = no shots taken
                    g = {"day": day, "team": tid, "slot": slot, "sid": sid, **{c: int(s.get(c, 0)) for c in COUNT}}
                    ftm, fta, tpa = ft.get(sid, (0, 0, 0))
                    fgm = max(0, (g["PTS"] - g["TPM"] - ftm) // 2)
                    if not shot:
                        fga = 0
                    elif fgm and s.get("FGP"):
                        fga = round(fgm / s["FGP"])
                    else:
                        fga = max(tpa, 1)  # 0-for-n: corrected from the team's FG% below
                    g.update(FGM=fgm, FGA=fga, FTM=ftm, FTA=fta, zero=bool(shot and not fgm))
                    games.append(g)
    return games, names, pos


def totals(gs, corr=None):
    t = Counter(corr or {})
    for g in gs:
        for c in COUNT + ["FGM", "FGA", "FTM", "FTA"]:
            t[c] += g[c]
    t["FGP"] = t["FGM"] / t["FGA"] if t["FGA"] else 0.0
    t["FTP"] = t["FTM"] / t["FTA"] if t["FTA"] else 0.0
    return t


def outcomes(mine, theirs):
    """Per category +1/0/-1 for `mine`, rounded like fetch_weeks.check."""
    o = {}
    for c in CATS:
        x, y = round(mine[c] * 10000), round(theirs[c] * 10000)
        d = (y - x) if c == "TO" else (x - y)
        o[c] = (d > 0) - (d < 0)
    return o


def wlt(o):
    v = list(o.values())
    return [v.count(1), v.count(-1), v.count(0)]


def result(r):
    return "W" if r[0] > r[1] else "L" if r[0] < r[1] else "D"


def fits(players, pos):
    """Can these players all start on one day? Bipartite match into SLOTS."""
    if len(players) > len(SLOTS):
        return False
    match = {}

    def place(p, seen):
        for j, s in enumerate(SLOTS):
            if j not in seen and s in pos.get(p, ()):
                seen.add(j)
                if j not in match or place(match[j], seen):
                    match[j] = p
                    return True
        return False

    return all(place(p, set()) for p in players)


def legal(sel, pos, gmax, cap):
    by_day = defaultdict(list)
    for g in sel:
        by_day[g["day"]].append(g["sid"])
    played = 0
    for day in sorted(by_day):
        if gmax is not None and played >= gmax:
            return False
        if not fits(by_day[day], pos):
            return False
        played += len(by_day[day])
    # Fantrax would let a team overshoot the max on its last day, but a fair "different lineup"
    # gets no more games than the max (or than the team really played, if that was more)
    return cap is None or played <= cap


def best_lineup(active, bench, opp, pos, gmax, sd, corr):
    """Greedy moves from the real lineup; returns the list of (out, in) moves and their outcomes."""
    def score(o, t):
        soft = sum(math.tanh(2 * ((opp[c] - t[c]) if c == "TO" else (t[c] - opp[c])) / sd[c]) for c in CATS if sd[c])
        r = wlt(o)
        return (r[0] + 0.5 * r[2]) * 10 + soft

    sel = list(active)
    cap = None if gmax is None else max(gmax, len(active))
    t = totals(sel, corr)
    o = outcomes(t, opp)
    steps = [(None, None, o)]
    cur = score(o, t)
    for _ in range(MAX_MOVES):
        best = None
        ids = {id(g) for g in sel}
        for b in bench:
            if id(b) in ids:
                continue
            for a in [None] + [g for g in sel if g["day"] == b["day"]]:
                cand = [g for g in sel if g is not a] + [b]
                if not legal(cand, pos, gmax, cap):
                    continue
                ct = totals(cand, corr)
                co = outcomes(ct, opp)
                sc = score(co, ct)
                if best is None or sc > best[0]:
                    best = (sc, a, b, cand, co)
        if best is None or best[0] <= cur + 1e-9:
            break
        cur, sel = best[0], best[3]
        steps.append((best[1], best[2], best[4]))
    return steps


def compute_week(week, period, stats, schedule, gmax, sd):
    games, names, pos = week_games(week, period)
    by_team = defaultdict(list)
    for g in games:
        by_team[g["team"]].append(g)
    official = {r["teamId"]: r for r in stats if r["week"] == week}
    opp_of = {}
    for m in schedule:
        if m["week"] == week:
            opp_of[m["awayId"]], opp_of[m["homeId"]] = m["homeId"], m["awayId"]
    line = lambda g: {"name": names.get(g["sid"], g["sid"]), "day": g["day"], "PTS": g["PTS"], "REB": g["REB"], "AST": g["AST"]}
    rows = []
    for tid, off in official.items():
        gs = by_team.get(tid, [])
        active = [g for g in gs if g["slot"] == "ACTIVE"]
        bench = [g for g in gs if g["slot"] == "BENCH"]
        # share the team's missing FG attempts over its 0-for-n games, so FG% matches Fantrax
        if off.get("FGP"):
            fgm = sum(g["FGM"] for g in active)
            missing = round(fgm / off["FGP"]) - sum(g["FGA"] for g in active)
            zeros = [g for g in active if g["zero"]]
            for i, g in enumerate(zeros):
                g["FGA"] += max(0, missing) // len(zeros) + (i < max(0, missing) % len(zeros))
        mine, opp_id = totals(active), opp_of.get(tid)
        # a stat correction Fantrax made after the day can leave the daily sums a little off the
        # week's totals: carry the difference so the real lineup scores exactly what Fantrax says
        corr = {c: off[c] - mine[c] for c in COUNT if off[c] != mine[c]}
        if corr or abs(mine["FGP"] - off["FGP"]) > 0.0005 or abs(mine["FTP"] - off["FTP"]) > 0.0005:
            print(f"week {week} {tid}: daily sums differ from the week's totals: {corr}, "
                  f"FG% {mine['FGP']:.4f}/{off['FGP']:.4f}, FT% {mine['FTP']:.4f}/{off['FTP']:.4f}")
        bt = totals(bench)
        per = defaultdict(Counter)
        for g in bench:
            per[g["sid"]].update({"G": 1, "PTS": g["PTS"], "REB": g["REB"], "AST": g["AST"]})
        top = max(per.items(), key=lambda x: (x[1]["PTS"], x[1]["REB"]), default=None)
        row = {"week": week, "teamId": tid, "oppId": opp_id, "gp": len(active), "max": gmax,
               "benchG": len(bench), "bench": {c: bt[c] for c in COUNT + ["FGM", "FGA", "FTM", "FTA"]},
               "top": {"name": names.get(top[0], top[0]), **top[1]} if top else None, "flip": None}
        opp = official.get(opp_id)
        if opp:
            steps = best_lineup(active, bench, opp, pos, gmax, sd, corr)
            real = wlt(steps[0][2])
            row["best"] = wlt(steps[-1][2])
            row["cats"] = {c: [steps[0][2][c], steps[-1][2][c]] for c in CATS}  # real vs best lineup, +1/0/-1
            for want in ("W", "D"):
                if result(real) == "W" or (want == "D" and result(real) != "L"):
                    continue
                k = next((i for i, s in enumerate(steps) if result(wlt(s[2])) == want), None)
                if k is not None:
                    row["flip"] = {"to": want, "wlt": wlt(steps[k][2]),
                                   "cats": [[c, steps[0][2][c], steps[k][2][c]] for c in CATS if steps[0][2][c] != steps[k][2][c]],
                                   "moves": [{"in": line(b), "out": line(a) if a else None} for a, b, _ in steps[1:k + 1]]}
                    break
        rows.append(row)
    return rows


if __name__ == "__main__":
    out = sys.argv[1]
    data_dir = os.path.dirname(os.path.abspath(out))
    path = lambda n: os.path.join(data_dir, n)
    stats = load(path("weekly_stats.json"), [])
    schedule = load(path("schedule.json"), [])
    limits = {r["week"]: r.get("max") for r in load(path("gp_limits.json"), [])}
    periods = {p["number"]: p for p in load(path("periods.json"), [])}
    have = {r["week"] for r in stats}
    weeks = [w for w in finished_weeks(False) if w in have and w in periods]
    old = load(out, {}) or {}
    kept = {int(w): rows for w, rows in old.get("weeks", {}).items() if int(w) in weeks}
    redo = [w for w in weeks if w not in kept or w in weeks[-REDO_LAST:]]
    sd = {c: statistics.pstdev([r[c] for r in stats]) or 1.0 for c in CATS}
    for w in redo:
        kept[w] = compute_week(w, periods[w], stats, schedule, limits.get(w), sd)
        flips = sum(1 for r in kept[w] if r["flip"])
        print(f"week {w}: {len(kept[w])} teams, {flips} results a different lineup would have changed")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"weeks": {str(w): kept[w] for w in sorted(kept)}}, f, ensure_ascii=False, indent=0)
    print(f"bench weeks: {sorted(kept)} (fetched {redo})")
