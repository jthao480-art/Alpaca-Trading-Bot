"""Ares / scoutTiq SCREEN study (historical replay on daily bars): what does each screen add, and does price or market regime matter?

Read-only: places no orders and changes no bot files. Run it in a bot container (it needs the cached SEC file, Alpaca keys and
SEC_USER_AGENT, exactly like sqexit):

    nohup python -m backend.sqscreens > /tmp/sqscreens.out 2>&1 &
    tail -f /tmp/sqscreens.out            # Ctrl+C stops the tail only; the study keeps running

It reuses sqexit's data loader (and its bars cache at /tmp/sqexit_bars.npz when sqexit already ran), then rebuilds the nightly base for
every past formation date point-in-time and replays the live rule for the next session on that session's CLOSE (daily data cannot see
intraday prices). For every liquid name it records which screens it met (1 = lowest 10% of 5-session returns, 2 = top 20% EPS
change per share price, 3 = report due on the 6th session ahead) and what the stock then did.

What it prints
  1. Each screen combination, market-adjusted, at 5 and 7 sessions: the current rule (2 of 3) against "any 1 of 3", C1 alone, etc.
  2. Flag price buckets (under $10, $10-30, over $30) for the current rule, C1 alone and any-1-of-3.
  3. Market regime at flag time (median 5-session return of the liquid universe: stress / weak / calm) for the same groups.
  4. Older half against newer half of the history for the main comparisons.

Entry = the close of the flag session; exit = the close N sessions later; cost 0.30% round trip; a repeat flag of the same name within 5
sessions is not counted (per group). 'excess' = the stock's gross return minus the average of the liquid universe over the same closes.
Statistics are day-clustered: one average per flag-day, then a t-stat across days (only shown with at least 10 flag-days).
"""
import os
import sys
import math
import statistics as st
from collections import Counter, defaultdict
from datetime import date, timedelta

import numpy as np

COST = 0.0030
HORIZONS = (5, 7)
MAXH = max(HORIZONS)
START = os.environ.get("START", "2025-01-02")


def say(*a):
    print(*a)
    sys.stdout.flush()


def price_bucket(px) -> str:
    try:
        px = float(px)
    except Exception:
        return "unknown"
    return "under_10" if px < 10 else ("10_to_30" if px <= 30 else "over_30")


def regime_bucket(m5) -> str:
    try:
        m5 = float(m5)
    except Exception:
        return "untagged"
    return "stress" if m5 <= -0.05 else ("weak" if m5 <= -0.01 else "calm")


# ───────────────────────── replay ─────────────────────────
def replay_screens(sq, sessions, syms, store, t2c, arrs, start=None):
    """Returns (records, stats). record = dict(sym, si, day, kind, price, m5, net5, net7, ex5, ex7)."""
    O, H, L, C, V = arrs
    start = start or START
    nd = len(sessions)
    CV = C * V
    Rr = np.full_like(C, np.nan)
    Rr[:, 1:] = C[:, 1:] / C[:, :-1]
    jump = np.zeros_like(C, dtype=bool)
    with np.errstate(invalid="ignore"):
        jump[:, 1:] = (Rr[:, 1:] <= 0.6) | (Rr[:, 1:] >= 1.7)
    jcs = np.cumsum(jump, axis=1)
    quarters, d202s = [], []
    for s in syms:
        rec = store[t2c[s]]
        quarters.append(sq.quarterly_eps(rec["eps"]))
        d202s.append(set(rec["d202"]))
    min202 = [min(x) for x in d202s]
    first = next(i for i, s in enumerate(sessions) if s >= start)
    recs, stats = [], Counter()
    for fi in range(max(first - 1, 25), nd - MAXH - 2):
        F, Sx = sessions[fi], fi + 1
        if fi + 6 >= nd:
            break
        tgt_s = (date.fromisoformat(sessions[fi + 6]) - timedelta(days=364)).isoformat()
        l = C[:, fi]
        b = C[:, fi - 4]
        with np.errstate(invalid="ignore"):
            dv = CV[:, fi - 19:fi + 1].mean(axis=1)
            nosplit = (jcs[:, fi] - jcs[:, fi - 20]) == 0
            ok = (l >= sq.MIN_PRICE) & (dv >= sq.MIN_DV20) & (b > 0) & nosplit
        M = []
        for i in np.nonzero(ok)[0]:
            if min202[i] > F:
                continue
            p = sq.ttm_pair(quarters[i], F)
            if not p:
                continue
            M.append((int(i), p[0], p[1], float(dv[i])))
        stats["formation_days"] += 1
        if len(M) < 50:
            stats["skip_small_universe"] += 1
            continue
        dvs = sorted(x[3] for x in M)
        n = len(dvs)
        med = dvs[n // 2] if n % 2 else 0.5 * (dvs[n // 2 - 1] + dvs[n // 2])
        score = {i: (a - bb) / float(l[i]) for i, a, bb, _ in M}
        top_n = max(1, math.ceil(sq.C2_TOP_FRAC * len(M)))
        c2set = {i for i, _ in sorted(score.items(), key=lambda kv: (-kv[1], syms[kv[0]]))[:top_n]}
        rows = [i for i, a, bb, d in M if d >= med]
        cS = C[:, Sx]
        valid = []
        for pos, i in enumerate(rows):
            p = cS[i]
            if not (p > 0) or abs(p / l[i] - 1) > sq.SPLIT_GUARD:
                continue
            valid.append((pos, i, float(p), float(p / b[i] - 1)))
        if len(valid) < sq.MIN_VALID_FRAC * len(rows):
            stats["skip_valid_fraction"] += 1
            continue
        k = round(sq.DECILE * len(valid))
        c1 = {v[1] for v in sorted(valid, key=lambda v: (v[3], v[0]))[:k]}
        r5s = sorted(v[3] for v in valid)
        m5 = r5s[len(r5s) // 2] if len(r5s) % 2 else 0.5 * (r5s[len(r5s) // 2 - 1] + r5s[len(r5s) // 2])
        # market reference: average of the liquid valid names over the same closes (split-guarded)
        uni = {}
        for h in HORIZONS:
            vals = []
            for pos, i, p, r5 in valid:
                e = C[i, Sx + h]
                if e > 0:
                    g = e / p - 1
                    if abs(g) <= sq.SPLIT_GUARD:
                        vals.append(g)
            uni[h] = (sum(vals) / len(vals)) if len(vals) >= 20 else None
        if any(uni[h] is None for h in HORIZONS):
            stats["skip_no_market_ref"] += 1
            continue
        stats["days_replayed"] += 1
        for pos, i, p, r5 in valid:
            n1, n2 = (1 if i in c1 else 0), (1 if i in c2set else 0)
            c3 = 1 if tgt_s in d202s[i] else 0
            if n1 + n2 + c3 == 0:
                continue
            nets, exs, bad = {}, {}, False
            for h in HORIZONS:
                e = C[i, Sx + h]
                if not (e > 0):
                    bad = True
                    break
                g = float(e / p - 1)
                if abs(g) > sq.SPLIT_GUARD:
                    bad = True
                    break
                nets[h], exs[h] = g - COST, g - uni[h]
            if bad:
                stats["dropped_missing_or_split"] += 1
                continue
            kind = "".join(t for t, f in (("1", n1), ("2", n2), ("3", c3)) if f)
            recs.append({"sym": syms[i], "si": Sx, "day": sessions[Sx], "kind": kind, "price": p, "m5": m5,
                         "net5": nets[5], "net7": nets[7], "ex5": exs[5], "ex7": exs[7]})
    return recs, stats


# ───────────────────────── groups + statistics (pure) ─────────────────────────
def in_group(group: str, kind: str) -> bool:
    if group == "current rule (2 of 3)":
        return len(kind) >= 2
    if group == "any 1 of 3":
        return len(kind) >= 1
    names = {"C1 only": "1", "C2 only": "2", "C3 only": "3", "C1+C2 only": "12", "C1+C3 only": "13", "C2+C3 only": "23", "all three": "123"}
    return kind == names.get(group, "?")


GROUPS = ["current rule (2 of 3)", "any 1 of 3", "C1 only", "C2 only", "C3 only", "C1+C2 only", "C1+C3 only", "C2+C3 only", "all three"]


def counted(recs, group: str, hold_sessions: int = 5):
    """Records of a group with the spec's repeat rule: a name flagged within the last `hold_sessions` sessions (in the same group) is not counted."""
    out, last = [], {}
    for r in sorted(recs, key=lambda x: (x["si"], x["sym"])):
        if not in_group(group, r["kind"]):
            continue
        prev = last.get(r["sym"])
        last[r["sym"]] = r["si"]
        if prev is not None and r["si"] - prev <= hold_sessions:
            continue
        out.append(r)
    return out


def summarize(rs, h: int) -> dict:
    """Stats for counted records at horizon h. Day-clustered t of the market-adjusted result."""
    if not rs:
        return {"n": 0}
    nets = [r["net%d" % h] for r in rs]
    exs = [r["ex%d" % h] for r in rs]
    byday = defaultdict(list)
    for r in rs:
        byday[r["day"]].append(r["ex%d" % h])
    dm = [sum(v) / len(v) for v in byday.values()]
    t = None
    if len(dm) >= 10:
        sd = st.pstdev(dm) * math.sqrt(len(dm) / (len(dm) - 1))
        t = (sum(dm) / len(dm)) / (sd / math.sqrt(len(dm))) if sd > 0 else None
    return {"n": len(rs), "days": len(byday), "per_day": len(rs) / len(byday), "net": sum(nets) / len(nets), "median": st.median(nets),
            "hit": sum(1 for v in nets if v > 0) / len(nets), "ex": sum(exs) / len(exs), "t": t}


def fmt_row(label: str, s5: dict, s7: dict) -> str:
    def one(s):
        if not s or not s.get("n"):
            return "       n/a" + " " * 33
        t = "   n/a" if s["t"] is None else "%+5.1f" % s["t"]
        return "%6d %5.1f %+6.2f%% %+6.2f%% %4.0f%% %s" % (s["n"], s["per_day"], 100 * s["net"], 100 * s["ex"], 100 * s["hit"], t)
    return "%-26s | %s | %s" % (label, one(s5), one(s7))


HEAD = "%-26s | %6s %5s %7s %7s %5s %5s | %6s %5s %7s %7s %5s %5s" % (
    "", "n(5d)", "/day", "net", "excess", "hit", "t", "n(7d)", "/day", "net", "excess", "hit", "t")


def build_report(recs, split_day=None) -> str:
    L = []
    L.append("net = after 0.30% cost; excess = minus the liquid-universe average over the same closes; t = day-clustered t-stat of excess")
    L.append("")
    L.append("1) SCREEN COMBINATIONS (entry = flag-session close, repeat flags within 5 sessions not counted)")
    L.append(HEAD)
    for g in GROUPS:
        rs = counted(recs, g)
        L.append(fmt_row(g, summarize(rs, 5), summarize(rs, 7)))
    L.append("")
    L.append("2) BY FLAG PRICE")
    for g in ("current rule (2 of 3)", "C1 only", "any 1 of 3"):
        L.append("-- " + g)
        L.append(HEAD)
        base = counted(recs, g)
        for b in ("under_10", "10_to_30", "over_30"):
            rs = [r for r in base if price_bucket(r["price"]) == b]
            L.append(fmt_row(b, summarize(rs, 5), summarize(rs, 7)))
    L.append("")
    L.append("3) BY MARKET REGIME AT FLAG TIME (stress: universe median 5-session return <= -5%; weak: -5%..-1%; calm: above -1%)")
    for g in ("current rule (2 of 3)", "C1 only"):
        L.append("-- " + g)
        L.append(HEAD)
        base = counted(recs, g)
        for b in ("stress", "weak", "calm"):
            rs = [r for r in base if regime_bucket(r["m5"]) == b]
            L.append(fmt_row(b, summarize(rs, 5), summarize(rs, 7)))
    if split_day:
        L.append("")
        L.append("4) OLDER HALF (before %s) AGAINST NEWER HALF" % split_day)
        for g in ("current rule (2 of 3)", "C1 only", "any 1 of 3"):
            base = counted(recs, g)
            for label, rs in (("older", [r for r in base if r["day"] < split_day]), ("newer", [r for r in base if r["day"] >= split_day])):
                L.append(fmt_row("%s: %s" % (g, label), summarize(rs, 5), summarize(rs, 7)))
    L.append("")
    L.append("CAVEATS: daily closes only (live entries are intraday); the symbol list is today's SEC-cached names, so delisted names are missing")
    L.append("(survivorship flatters every group); many overlapping windows and many comparisons, so a single t of 2 means little; a regime bucket")
    L.append("with few flag-days is noise. Use this to rule things OUT or to pick what to watch live, not to switch the rule.")
    return "\n".join(L)


def main() -> None:
    import logging
    from backend import scouttiq as sq
    from backend import sqexit as X
    logging.getLogger("httpx").setLevel(logging.WARNING)
    X.START = START
    sessions, syms, t2c, store, arrs = X.load_data(sq)
    say("replaying screens for every formation day since %s ..." % START)
    recs, stats = replay_screens(sq, sessions, syms, store, t2c, arrs)
    say("replay stats: %s" % dict(stats))
    if not recs:
        say("no records")
        return
    days = sorted({r["day"] for r in recs})
    split_day = days[len(days) // 2]
    say(build_report(recs, split_day))


if __name__ == "__main__":
    main()
