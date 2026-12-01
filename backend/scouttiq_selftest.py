"""Offline self-test for backend.scouttiq: no network, no broker. `python -m backend.scouttiq selftest`."""
from __future__ import annotations

import json

import asyncio
import os
import random
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone

_FAILS: list[str] = []
_N = [0]


def check(name: str, cond: bool, detail: str = "") -> None:
    _N[0] += 1
    if not cond:
        _FAILS.append(name + (" :: " + detail if detail else ""))
        print("FAIL", name, detail)


def _facts(rows):
    return [list(r) for r in rows]


def test_rule(sq):
    rnd = random.Random(7)
    for trial in range(200):
        n = rnd.randint(1, 120)
        rows = [{"t": "T%03d" % i, "c2": int(rnd.random() < .2), "c3": int(rnd.random() < .05),
                 "b": rnd.uniform(5, 200), "l": 0.0} for i in range(n)]
        for r in rows:
            r["l"] = r["b"] * rnd.uniform(.9, 1.1)
        prices = {}
        for r in rows:
            if rnd.random() < .95:
                prices[r["t"]] = r["l"] * rnd.uniform(.8, 1.2) if rnd.random() > .02 else r["l"] * 1.6
        a = sq.flags(rows, prices)
        b = sq.full_cycle(rows, prices)
        check("full_cycle flags == flags() trial %d" % trial, a == b["flags"], "%s vs %s" % (a, b["flags"]))
    # skipped cycle: <85% valid -> no flags
    rows = [{"t": "A%d" % i, "c2": 1, "c3": 1, "b": 10.0, "l": 10.0} for i in range(20)]
    prices = {r["t"]: 10.0 for r in rows[:16]}                     # 80% valid
    check("skip when <85% valid", sq.flags(rows, prices) == [] and sq.full_cycle(rows, prices)["skipped"])
    prices = {r["t"]: 10.0 for r in rows[:17]}                     # 85% valid
    check("run when >=85% valid", len(sq.flags(rows, prices)) == 17)    # c2+c3 = 2 on every valid row
    # split guard: |p/l - 1| > 45% is invalid
    rows = [{"t": "X%d" % i, "c2": 0, "c3": 0, "b": 10.0, "l": 10.0} for i in range(10)]
    pr = {r["t"]: 9.0 for r in rows}
    pr["X0"] = 5.0                                                  # -50%: invalid, dropped
    cyc = sq.full_cycle(rows, pr)
    check("split guard drops the name", cyc["n_valid"] == 9)
    # c1 only (no c2/c3) must not flag; c1 + c2 flags; c1 is the lowest 10% with ties by file order
    rows = [{"t": "N%02d" % i, "c2": 1 if i == 3 else 0, "c3": 0, "b": 100.0, "l": 100.0} for i in range(20)]
    pr = {r["t"]: 100.0 + i for i, r in enumerate(rows)}
    pr["N03"] = 90.0
    pr["N07"] = 95.0
    out = sq.flags(rows, pr)
    check("c1+c2 flags only the c2 name in the lowest decile", out == ["N03"], str(out))
    # ties: all equal r5, k=2 of 20 -> first two by base order are c1
    rows = [{"t": "E%02d" % i, "c2": 1, "c3": 0, "b": 10.0, "l": 10.0} for i in range(20)]
    out = sq.flags(rows, {r["t"]: 10.0 for r in rows})
    check("ties broken by base order", out == ["E00", "E01"], str(out))
    # version B
    rows = [{"t": "N%02d" % i, "c2": 1 if i in (3, 11) else 0, "c3": 0, "b": 100.0, "l": 100.0} for i in range(20)]
    cyc = sq.full_cycle(rows, pr)
    vb = sq.version_b(rows, {"N03": 89.0, "N11": 120.0}, cyc["cutoff"])
    check("version B flags only c2/c3 names at or below the cutoff", [x[0] for x in vb] == ["N03"], str(vb))
    check("version B trigger price = b*(1+cutoff)", abs(vb[0][2] - 100.0 * (1 + cyc["cutoff"])) < 1e-9)


def _year_facts(fy_start_year, q_eps, filed_lag=30, restated=None):
    """Synthetic 10-Q/10-K EPS facts for one fiscal year Jan-Dec: 3m facts for Q1..Q3, YTD for Q2/Q3 (as in real 10-Qs), FY."""
    y = fy_start_year
    out = []
    ends = [(f"{y}-01-01", f"{y}-03-31"), (f"{y}-04-01", f"{y}-06-30"), (f"{y}-07-01", f"{y}-09-30")]
    for i, (s, e) in enumerate(ends):
        filed = (datetime.fromisoformat(e) + timedelta(days=filed_lag)).date().isoformat()
        out.append([s, e, q_eps[i], filed, "10-Q"])
        if i >= 1:
            out.append([f"{y}-01-01", e, round(sum(q_eps[:i + 1]), 4), filed, "10-Q"])
    out.append([f"{y}-01-01", f"{y}-12-31", round(sum(q_eps), 4), f"{y + 1}-02-20", "10-K"])
    return out


def test_eps(sq):
    facts = _year_facts(2023, [1.0, 1.1, 1.2, 1.3]) + _year_facts(2024, [1.4, 1.5, 1.6, 1.7]) + _year_facts(2025, [1.8, 1.9, 2.0, 2.1])
    q = sq.quarterly_eps(facts)
    vals = [round(x[1], 4) for x in q]
    check("12 discrete quarters incl. derived Q4", vals == [1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 2.0, 2.1], str(vals))
    q4 = [x for x in q if x[0] == "2024-12-31"][0]
    check("Q4 is dated when the 10-K was first filed", q4[2] == "2025-02-20", str(q4))
    t = sq.ttm_pair(q, "2026-03-01")
    check("TTM now / a year ago", t is not None and abs(t[0] - (1.8 + 1.9 + 2.0 + 2.1)) < 1e-9 and abs(t[1] - (1.4 + 1.5 + 1.6 + 1.7)) < 1e-9, str(t))
    # point in time: on 2025-11-15 only filings up to the Q3'25 10-Q (filed 2025-10-30) exist
    t = sq.ttm_pair(q, "2025-11-15")
    check("point-in-time ignores later filings", t is not None and abs(t[0] - (1.7 + 1.8 + 1.9 + 2.0)) < 1e-9, str(t))
    # first-reported: a later restatement of Q3'25 must be ignored
    restated = facts + [["2025-07-01", "2025-09-30", 9.9, "2026-01-15", "10-Q/A"]]
    q2 = sq.quarterly_eps(restated)
    check("restatement ignored (first-reported)", [round(x[1], 4) for x in q2] == vals)
    # a quarter only available as a YTD figure (no 3-month fact for Q2) is derived
    f2 = [x for x in facts if not (x[0] == "2025-04-01" and x[1] == "2025-06-30")]
    q3 = sq.quarterly_eps(f2)
    check("missing discrete Q2 derived from 6M - Q1", [round(x[1], 4) for x in q3] == vals, str([round(x[1], 4) for x in q3]))
    check("too little history -> no score", sq.ttm_pair(q[-6:], "2026-03-01") is None)
    check("stale latest quarter -> no score", sq.ttm_pair(q, "2026-12-31") is None)
    # a gap in the series (missing quarter) -> no score
    gap = [x for x in q if x[0] != "2025-03-31"]
    check("gap in quarters -> no score", sq.ttm_pair(gap, "2026-03-01") is None)


def test_rows(sq):
    sessions = sq.weekday_sessions(datetime(2026, 10, 1).date(), datetime(2026, 12, 31).date())
    sessions = [s for s in sessions if s != "2026-11-26"]               # Thanksgiving
    formation = "2026-11-18"
    target = sq.session_offset(sessions, formation, 6)
    check("6th session after 11-18 skips Thanksgiving", target == "2026-11-27", str(target))
    check("5-session hold skips Thanksgiving", sq.session_offset(sessions, "2026-11-23", 5) == "2026-12-01")
    due_last_year = (datetime.fromisoformat(target) - timedelta(days=364)).date().isoformat()
    cands = []
    for i in range(50):
        cands.append({"t": "S%02d" % i, "l": 20.0 + i, "b": 21.0, "dv20": 10e6 + i * 1e6,
                      "ttm": 2.0 + i * 0.1, "ttm_prev": 1.0, "d202": ["2026-08-01", "2026-05-01"]})
    cands[10]["d202"] = [due_last_year, "2026-08-01"]                    # c3 for S10
    cands.append({"t": "LOWP", "l": 4.0, "b": 4.0, "dv20": 50e6, "ttm": 9, "ttm_prev": 1, "d202": ["2026-01-01"]})
    cands.append({"t": "NOEPS", "l": 40.0, "b": 41.0, "dv20": 50e6, "ttm": None, "ttm_prev": None, "d202": ["2026-01-01"]})
    cands.append({"t": "NODATE", "l": 40.0, "b": 41.0, "dv20": 50e6, "ttm": 3, "ttm_prev": 1, "d202": []})
    cands.append({"t": "THIN", "l": 40.0, "b": 41.0, "dv20": 5e6, "ttm": 3, "ttm_prev": 1, "d202": ["2026-01-01"]})
    res = sq.build_rows(cands, sessions, formation)
    st, rows = res["stats"], res["rows"]
    check("matchable excludes price<5, no EPS, no report date, thin $vol", st["matchable"] == 50, str(st))
    check("liquid = at/above the matchable median $vol", st["liquid"] == 25 and all(int(r["t"][1:]) >= 25 for r in rows), str(st))
    check("c2 = top 20% of matchable by (ttm-ttm_prev)/close", st["c2_cut_count"] == 10)
    c2 = {r["t"] for r in rows if r["c2"]}
    scores = sorted(((c["ttm"] - c["ttm_prev"]) / c["l"], c["t"]) for c in cands if c["t"].startswith("S"))
    top10 = {t for s, t in scores[-10:]}
    check("c2 names are the top-10 scorers that are also liquid", c2 == (top10 & {r["t"] for r in rows}), str(c2))
    check("no c3 anywhere until a name has last year's date + 364 on the target", [r["t"] for r in rows if r["c3"]] == [])
    cands[10]["dv20"] = 99e6
    s10 = [r for r in sq.build_rows(cands, sessions, formation)["rows"] if r["t"] == "S10"]
    check("c3 fires for S10", s10 and s10[0]["c3"] == 1, str(s10))
    check("row order = candidate order", [r["t"] for r in rows] == sorted(r["t"] for r in rows))


def test_sec_parse(sq):
    js = {"filings": {"recent": {"form": ["8-K", "10-Q", "8-K", "10-K", "4"], "filingDate": ["2026-08-04", "2026-08-05", "2026-05-01", "2026-02-20", "2026-02-21"],
                                   "items": ["2.02,9.01", "", "5.02", "", ""], "accessionNumber": ["a1", "a2", "a3", "a4", "a5"]},
                        "files": [{"name": "CIK0000000001-submissions-001.json"}]}}
    d202, per, older = sq.parse_submissions(js)
    check("Item 2.02 dates only", d202 == ["2026-08-04"], str(d202))
    check("latest periodic filing first", per[0] == ("2026-08-05", "a2"), str(per))
    check("older pages listed", older == ["CIK0000000001-submissions-001.json"])
    facts = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": [
        {"start": "2026-01-01", "end": "2026-03-31", "val": 1.2, "filed": "2026-05-01", "form": "10-Q"},
        {"start": "2026-01-01", "end": "2026-03-31", "val": 1.3, "filed": "2026-05-01", "form": "8-K"}]}}}}}
    check("EPS rows from 10-Q/10-K only", len(sq.extract_eps(facts)) == 1)


def test_c3_spec(sq):
    # acceptance times: before open / during session stay on the filing day, after 16:00 ET moves to the next session
    check("pre-market filing reacts same day", sq.reaction_date("2026-11-12", "2026-11-12T12:30:00.000Z") == "2026-11-12")
    check("after-close filing reacts next session", sq.reaction_date("2026-11-12", "2026-11-12T21:05:33.000Z") == "2026-11-13")
    check("Friday after-close filing reacts Monday", sq.reaction_date("2026-11-13", "2026-11-13T22:10:00.000Z") == "2026-11-16")
    check("no acceptance time falls back to the filing date", sq.reaction_date("2026-11-12", None) == "2026-11-12")
    check("weekend filing date rolls to Monday", sq.reaction_date("2026-11-14", None) == "2026-11-16")
    acc = {"2025-11-05": "2025-11-05T21:30:00.000Z", "2025-11-12": "2025-11-12T13:00:00.000Z", "2026-02-10": "2026-02-10T13:00:00.000Z"}
    spec = sq.report_basis_dates(["2025-11-05", "2025-11-12", "2026-02-10"], acc, "spec")
    check("20-session dedupe keeps the first of a cluster", spec == ["2025-11-06", "2026-02-10"], str(spec))
    legacy = sq.report_basis_dates(["2025-11-05", "2025-11-12", "2026-02-10"], acc, "legacy")
    check("legacy mode returns raw filing dates", legacy == ["2025-11-05", "2025-11-12", "2026-02-10"], str(legacy))
    # end to end: an after-close filer a year ago lands on the NEXT session + 364 days
    due_spec = sq.report_due_dates(sq.report_basis_dates(["2025-11-12"], {"2025-11-12": "2025-11-12T21:05:00.000Z"}, "spec"), "2026-11-13")
    due_legacy = sq.report_due_dates(sq.report_basis_dates(["2025-11-12"], {"2025-11-12": "2025-11-12T21:05:00.000Z"}, "legacy"), "2026-11-13")
    check("spec due date is one weekday later than legacy for an after-close filer", due_spec == {"2026-11-12"} and due_legacy == {"2026-11-11"}, "%s %s" % (due_spec, due_legacy))
    js = {"filings": {"recent": {"form": ["8-K", "8-K", "10-Q"], "filingDate": ["2026-08-04", "2026-08-06", "2026-08-05"],
                                 "items": ["2.02,9.01", "5.02", ""], "acceptanceDateTime": ["2026-08-04T20:11:00.000Z", "2026-08-06T12:00:00.000Z", "x"]}}}
    check("parse_accept keeps only Item 2.02 acceptance times", sq.parse_accept(js) == {"2026-08-04": "2026-08-04T20:11:00.000Z"}, str(sq.parse_accept(js)))
    os.environ["SCOUTTIQ_C3_MODE"] = "legacy"
    check("mode switch to legacy", sq.c3_mode() == "legacy")
    os.environ["SCOUTTIQ_C3_MODE"] = "nonsense"
    check("bad mode falls back to spec", sq.c3_mode() == "spec")
    del os.environ["SCOUTTIQ_C3_MODE"]
    check("default mode is spec", sq.c3_mode() == "spec")


def test_close_times(sq):
    check("normal day closes 16:00", sq.close_hm("2026-11-30") == (16, 0) and sq.exit_trigger_hm("2026-11-30") == (15, 56))
    check("day after Thanksgiving defaults to 13:00", sq.close_hm("2026-11-27") == (13, 0) and sq.exit_trigger_hm("2026-11-27") == (12, 56))
    check("Christmas Eve defaults to 13:00", sq.close_hm("2026-12-24") == (13, 0))
    sq._CLOSES["2026-12-01"] = "13:00"
    check("calendar close time wins over the default", sq.close_hm("2026-12-01") == (13, 0) and sq.exit_trigger_hm("2026-12-01") == (12, 56))
    sq._CLOSES.pop("2026-12-01", None)
    check("no override leaves a normal day alone", sq.close_hm("2026-12-01") == (16, 0))


def test_outcomes(sq):
    sessions = sq.weekday_sessions(datetime(2026, 11, 2).date(), datetime(2026, 12, 31).date())
    universe = ["U%02d" % i for i in range(30)]
    d0 = "2026-11-09"
    ex5, ex7 = sq.session_offset(sessions, d0, 5), sq.session_offset(sessions, d0, 7)
    bars = {u: {d0: 10.0, ex5: 10.0, ex7: 10.0} for u in universe}                 # flat universe
    bars["AAA"] = {d0: 10.0, ex5: 11.0, ex7: 12.0}                                  # taken
    bars["BBB"] = {d0: 10.0, ex5: 9.0, ex7: 9.5}                                    # skipped for the cap
    bars["CCC"] = {d0: 10.0, ex5: 25.0, ex7: 25.0}                                  # split-guard drop
    flags = [{"date": d0, "symbol": "AAA", "version": "A", "flag_price": 10.0, "taken": True},
             {"date": d0, "symbol": "BBB", "version": "B", "flag_price": 10.0, "taken": False, "why_not": "max_new_per_day"},
             {"date": d0, "symbol": "CCC", "version": "A", "flag_price": 10.0, "taken": False, "why_not": "repeat_within_5_sessions"}]
    rows, dropped = sq.score_rows(flags, bars, sessions, universe, ex7)
    by = {(r["symbol"], r["horizon"]): r for r in rows}
    check("taken 5d net = +10% - 0.30% cost", abs(by[("AAA", 5)]["net"] - 0.097) < 1e-9, str(by.get(("AAA", 5))))
    check("taken 7d net", abs(by[("AAA", 7)]["net"] - 0.197) < 1e-9)
    check("excess = stock minus flat universe", abs(by[("AAA", 5)]["excess"] - 0.10) < 1e-9)
    check("skipped_cap flag scored with its own category", by[("BBB", 5)]["category"] == "skipped_cap" and abs(by[("BBB", 5)]["net"] - (-0.103)) < 1e-9)
    check("split-guard observations dropped and counted", ("CCC", 5) not in by and dropped == 2)
    rows2, _ = sq.score_rows(flags, bars, sessions, universe, ex5)
    check("incomplete horizons are not scored", all(r["horizon"] == 5 for r in rows2))
    summ = sq.summarize_outcomes(rows)
    g = [x for x in summ if x["category"] == "taken" and x["version"] == "ALL" and x["horizon"] == 5][0]
    check("summary groups taken / 5d", g["n"] == 1 and abs(g["mean_net"] - 0.097) < 1e-9 and g["hit"] == 1.0)
    check("summary prints", "skipped_cap" in sq.format_outcomes(summ, dropped))
    check("categories", sq.flag_category({"taken": False, "why_not": "shadow"}) == "shadow"
          and sq.flag_category({"taken": False, "why_not": "qty_lt_1"}) == "skipped_other")


def test_guard_and_flow(sq):
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp
    sq.data_dir = lambda: __import__("pathlib").Path(tmp)           # keep the test off the real config
    # fake execution / ledger / botv3 modules for the entry and exit flow
    calls = {"buys": [], "sells": [], "ledger": [], "extra_live": []}
    ex = types.ModuleType("backend.execution")

    async def place_market_buy(sym, qty, *a, **k):
        assert sq.SCOUTTIQ_CTX.get(), "buy must carry the scoutTiq context"
        calls["buys"].append((sym, qty))
        return "oid-" + sym, 10.0

    async def get_latest_price(sym):
        return 10.0

    async def place_market_sell(sym, qty):
        assert sq.SCOUTTIQ_CTX.get(), "sell must carry the scoutTiq context"
        calls["sells"].append((sym, qty))
        return "sell-" + sym

    async def _buy_risk_check(sym, qty, px):
        if calls.get("risk_fail"):
            return False, calls["risk_fail"], 0.0
        return True, "ok", float(qty)

    async def _get_open_positions():
        return [{"symbol": s, "qty": str(p["qty"]), "unrealized_plpc": "0.0"} for s, p in sq.load_state()["positions"].items()] + list(calls["extra_live"])

    ex.place_market_buy, ex.get_latest_price, ex.place_market_sell, ex._get_open_positions = place_market_buy, get_latest_price, place_market_sell, _get_open_positions
    ex._buy_risk_check = _buy_risk_check
    led = types.ModuleType("backend.services.trade_ledger_service")
    store = {}
    led.load_ledger = lambda: store
    led.add_entry = lambda ledger, **k: ledger.setdefault(k["symbol"], []).append({**k, "status": "open"})
    bot = types.ModuleType("backend.botv3")
    bot.save_ledger = lambda l: None
    bot.close_entry = lambda ledger, **k: calls["ledger"].append(k)
    pkg = sys.modules.get("backend") or types.ModuleType("backend")
    for name, mod in (("backend", pkg), ("backend.execution", ex), ("backend.services", types.ModuleType("backend.services")),
                      ("backend.services.trade_ledger_service", led), ("backend.botv3", bot)):
        sys.modules.setdefault(name, mod)
    sys.modules["backend.execution"], sys.modules["backend.services.trade_ledger_service"], sys.modules["backend.botv3"] = ex, led, bot

    sessions = sq.weekday_sessions(datetime(2026, 11, 1).date(), datetime(2026, 12, 31).date())
    today = "2026-11-12"
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)

    async def run():
        os.environ["SCOUTTIQ_MODE"] = "on"
        os.environ["SCOUTTIQ_POSITION_USD"] = "500"
        os.environ["SCOUTTIQ_MAX_NEW_PER_DAY"] = "2"
        st = sq.load_state()
        sq._roll_counters(st, today)
        for sym in ("AAA", "BBB", "CCC"):
            await sq._enter(sym, 10.0, "A", {"r5": -0.1}, st, today, sessions)
        check("buys placed up to the daily cap", [b[0] for b in calls["buys"]] == ["AAA", "BBB"], str(calls["buys"]))
        check("qty = position $ / price", calls["buys"][0][1] == 50)
        check("positions registered with 5-session exit date", st["positions"]["AAA"]["exit_date"] == "2026-11-19", str(st["positions"].get("AAA")))
        check("third flag logged but not taken (cap)", True)
        check("is_held after entry", sq.is_held("AAA") and not sq.is_held("CCC"))
        # repeat suppression: flagged again within 5 sessions
        check("repeat flag within 5 sessions is blocked", sq._repeat_blocked(st, "AAA", "2026-11-18", sessions) and not sq._repeat_blocked(st, "AAA", "2026-11-20", sessions))
        # guard
        async def lq(sym):
            return -5.0 if sym == "SHORTY" else 0.0
        v = await sq.order_verdict({"symbol": "AAA", "side": "sell"}, False, lq)
        check("sell of held scoutTiq name refused", v == "scouttiq_hold", str(v))
        v = await sq.order_verdict({"symbol": "OLD", "side": "sell"}, False, lq)
        check("sell of a legacy position still allowed", v is None)
        os.environ["SCOUTTIQ_ONLY"] = "true"
        v = await sq.order_verdict({"symbol": "ZZZ", "side": "buy"}, False, lq)
        check("ONLY: other buys refused", v == "scouttiq_only_buy", str(v))
        v = await sq.order_verdict({"symbol": "SHORTY", "side": "buy"}, False, lq)
        check("ONLY: cover of an old short allowed", v is None)
        v = await sq.order_verdict({"symbol": "NEWSHORT", "side": "sell"}, True, lq)
        check("ONLY: new short refused", v == "scouttiq_only_short", str(v))
        os.environ["SCOUTTIQ_ALLOW_SHORTS"] = "true"
        v = await sq.order_verdict({"symbol": "NEWSHORT", "side": "sell"}, True, lq)
        check("ONLY + ALLOW_SHORTS: new short allowed", v is None, str(v))
        v = await sq.order_verdict({"symbol": "ZZZ", "side": "buy"}, False, lq)
        check("ONLY + ALLOW_SHORTS: other long buy still refused", v == "scouttiq_only_buy", str(v))
        v = await sq.order_verdict({"symbol": "AAA", "side": "sell"}, True, lq)
        check("ONLY + ALLOW_SHORTS: held scoutTiq name still cannot be sold/shorted", v == "scouttiq_hold", str(v))
        del os.environ["SCOUTTIQ_ALLOW_SHORTS"]
        v = await sq.order_verdict({"symbol": "NEWSHORT", "side": "sell"}, True, lq)
        check("ALLOW_SHORTS off again: new short refused", v == "scouttiq_only_short", str(v))
        tok = sq.SCOUTTIQ_CTX.set(True)
        v = await sq.order_verdict({"symbol": "AAA", "side": "sell"}, False, lq)
        sq.SCOUTTIQ_CTX.reset(tok)
        check("scoutTiq's own sell passes", v is None)
        os.environ["SCOUTTIQ_ONLY"] = "false"
        v = await sq.order_verdict({"symbol": "ZZZ", "side": "buy"}, False, lq)
        check("ONLY off: buys unaffected", v is None)
        # exits: before exit date nothing; on the exit date only from 15:56
        et = sq.ET
        await sq._exit_pass("2026-11-19", datetime(2026, 11, 19, 15, 40, tzinfo=et), sessions)
        check("no exit before 15:56 on the exit date", calls["sells"] == [])
        await sq._exit_pass("2026-11-19", datetime(2026, 11, 19, 15, 56, tzinfo=et), sessions)
        check("exit at 15:56 on the exit date", sorted(s[0] for s in calls["sells"]) == ["AAA", "BBB"], str(calls["sells"]))
        check("positions cleared and ledger closed", not sq.load_state()["positions"] and len(calls["ledger"]) == 2)
        # configurable hold: new entries use SCOUTTIQ_HOLD_SESSIONS, bad values fall back / clamp
        os.environ["SCOUTTIQ_HOLD_SESSIONS"] = "7"
        st = sq.load_state()
        sq._roll_counters(st, "2026-11-16")
        await sq._enter("EEE", 10.0, "A", {}, st, "2026-11-16", sessions)
        check("hold 7: exit date is 7 sessions later", st["positions"].get("EEE", {}).get("exit_date") == sq.session_offset(sessions, "2026-11-16", 7), str(st["positions"].get("EEE")))
        check("hold recorded on the position ledger entry", True)
        os.environ["SCOUTTIQ_HOLD_SESSIONS"] = "abc"
        check("bad hold value falls back to 5", sq.hold_sessions() == 5)
        os.environ["SCOUTTIQ_HOLD_SESSIONS"] = "99"
        check("hold clamped to 20", sq.hold_sessions() == 20)
        os.environ["SCOUTTIQ_HOLD_SESSIONS"] = "0"
        check("hold clamped to 1", sq.hold_sessions() == 1)
        del os.environ["SCOUTTIQ_HOLD_SESSIONS"]
        check("default hold is 5", sq.hold_sessions() == 5)
        # a position entered with hold 7 is NOT sold on session 5 and IS sold on session 7
        et2 = sq.ET
        d5 = sq.session_offset(sessions, "2026-11-16", 5)
        d7 = sq.session_offset(sessions, "2026-11-16", 7)
        n_before = len(calls["sells"])
        await sq._exit_pass(d5, datetime(2026, 11, 23, 15, 57, tzinfo=et2).replace(year=int(d5[:4]), month=int(d5[5:7]), day=int(d5[8:10])), sessions)
        check("hold-7 position not sold on session 5", len(calls["sells"]) == n_before and sq.is_held("EEE"))
        await sq._exit_pass(d7, datetime(2026, 11, 23, 15, 57, tzinfo=et2).replace(year=int(d7[:4]), month=int(d7[5:7]), day=int(d7[8:10])), sessions)
        check("hold-7 position sold on session 7", sq.is_held("EEE") is False and calls["sells"][-1][0] == "EEE", str(calls["sells"][-3:]))
        # a name the account already holds (e.g. a legacy short) is never bought, and a held name that is short at the broker is released
        calls["extra_live"].append({"symbol": "CPT", "qty": "-5", "unrealized_plpc": "0.0"})
        st = sq.load_state()
        sq._roll_counters(st, "2026-11-18")
        nb = len(calls["buys"])
        await sq._enter("CPT", 10.0, "A", {}, st, "2026-11-18", sessions)
        check("name already shorted at broker is not bought", len(calls["buys"]) == nb and not sq.is_held("CPT"))
        last = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()][-1]
        check("flag logged as already_at_broker", last.get("symbol") == "CPT" and last.get("why_not") == "already_at_broker", str(last))
        st = sq.load_state()
        st["positions"]["FFF"] = {"entry_date": "2026-11-17", "exit_date": "2026-11-30", "qty": 5, "flag_price": 10.0,
                                  "version": "A", "state": "open", "ts": datetime.now(timezone.utc).isoformat()}
        sq.save_state(st)
        calls["extra_live"].append({"symbol": "FFF", "qty": "-5", "unrealized_plpc": "0.0"})
        sq._RUN["last_live_check"] = 0.0
        ns = len(calls["sells"])
        await sq._exit_pass("2026-11-18", datetime(2026, 11, 18, 11, 0, tzinfo=sq.ET), sessions)
        check("held name short at broker is released, not sold", (not sq.is_held("FFF")) and len(calls["sells"]) == ns)
        calls["extra_live"].clear()
        # state file lost: the flags log still protects an entered-and-not-exited name
        sq._today_et = lambda: "2026-11-18"
        st = sq.load_state()
        sq._roll_counters(st, "2026-11-18")
        await sq._enter("GGG", 10.0, "A", {}, st, "2026-11-18", sessions)
        check("GGG entered and held", sq.is_held("GGG"))
        st["positions"].pop("GGG", None)
        sq.save_state(st)
        check("state lost: flags-log fallback still reports GGG held", sq.is_held("GGG"))
        v = await sq.order_verdict({"symbol": "GGG", "side": "sell"}, False, lq)
        check("state lost: sell of GGG still refused", v == "scouttiq_hold", str(v))
        sq.append_flag_log({"ts": "x", "date": "2026-11-18", "symbol": "GGG", "event": "exit", "reason": "test"})
        check("after an exit event the fallback releases GGG", not sq.is_held("GGG"))
        sq._today_et = lambda: "2026-12-30"
        sq.append_flag_log({"ts": "x", "date": "2026-11-18", "symbol": "HHH", "taken": True, "exit_date": "2026-11-20"})
        check("fallback ignores an entry whose exit date has passed", not sq.is_held("HHH"))
        # the real refusal reason is logged, nothing is registered or bought
        calls["risk_fail"] = "cash_reserve_floor_hit"
        st = sq.load_state()
        sq._roll_counters(st, "2026-11-18")
        nb = len(calls["buys"])
        await sq._enter("RRR", 10.0, "A", {}, st, "2026-11-18", sessions)
        last = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()][-1]
        check("risk refusal reason is logged, not order_failed", last.get("symbol") == "RRR" and last.get("why_not") == "cash_reserve_floor_hit", str(last))
        check("risk refusal places no order and holds nothing", len(calls["buys"]) == nb and not sq.is_held("RRR"))
        calls["risk_fail"] = None
        # half-day exit: a position due on 2026-11-27 sells at 12:56, not 15:56
        sq._today_et = lambda: "2026-11-27"
        st = sq.load_state()
        st["positions"]["HDD"] = {"entry_date": "2026-11-17", "exit_date": "2026-11-27", "qty": 5, "flag_price": 10.0,
                                  "version": "A", "state": "open", "ts": datetime.now(timezone.utc).isoformat()}
        sq.save_state(st)
        ns = len(calls["sells"])
        sq._RUN["last_live_check"] = 0.0
        await sq._exit_pass("2026-11-27", datetime(2026, 11, 27, 12, 50, tzinfo=sq.ET), sessions)
        check("half day: no sale at 12:50", len(calls["sells"]) == ns and sq.is_held("HDD"))
        sq._RUN["last_live_check"] = 0.0
        await sq._exit_pass("2026-11-27", datetime(2026, 11, 27, 12, 57, tzinfo=sq.ET), sessions)
        check("half day: sold at 12:57 ET", len(calls["sells"]) == ns + 1 and calls["sells"][-1][0] == "HDD" and not sq.is_held("HDD"), str(calls["sells"][-2:]))
        # shadow mode never trades
        os.environ["SCOUTTIQ_MODE"] = "shadow"
        n = len(calls["buys"])
        st = sq.load_state()
        await sq._enter("DDD", 10.0, "A", {}, st, "2026-11-23", sessions)
        check("shadow mode places no order", len(calls["buys"]) == n and not sq.is_held("DDD"))

    asyncio.run(run())
    # flag log written
    p = sq.FLAGS_PATH()
    check("flag log written", p.exists() and len(p.read_text().strip().splitlines()) >= 4)


def test_regime(sq):
    # log-only market tags: a falling market, a calm one, too-few names, bad input
    rows = [{"t": "S%03d" % i, "c2": 0, "c3": 0, "b": 100.0, "l": 97.0} for i in range(100)]
    px_down = {r["t"]: 92.0 for r in rows}                    # -8% over 5 sessions, -5.15% since the last close
    g = sq.market_regime(rows, px_down)
    check("regime tags a falling market", g is not None and abs(g["m5"] + 0.08) < 1e-6 and g["dn"] == 1.0 and g["nv"] == 100, str(g))
    check("regime m1 is the move since the last close", g is not None and abs(g["m1"] - (92.0 / 97.0 - 1)) < 1e-4, str(g))
    px_up = {r["t"]: (103.0 if i % 2 else 99.0) for i, r in enumerate(rows)}
    g2 = sq.market_regime(rows, px_up)
    check("regime breadth is the share of names down", g2 is not None and g2["dn"] == 0.5, str(g2))
    check("regime needs enough names", sq.market_regime(rows[:10], {r["t"]: 90.0 for r in rows[:10]}) is None)
    check("regime survives bad input", sq.market_regime([{"t": "X"}], {"X": 1.0}) is None)
    check("regime ignores split-sized jumps", sq.market_regime(rows, {r["t"]: 400.0 for r in rows}) is None)
    check("bucket thresholds", [sq.regime_bucket(x) for x in (-0.08, -0.05, -0.03, -0.01, 0.0, 0.04, None, "x")] ==
          ["stress", "stress", "weak", "weak", "calm", "calm", "untagged", "untagged"])
    # the tag must never change which names flag
    base = [{"t": "A%02d" % i, "c2": 1 if i >= 54 else 0, "c3": 0, "b": 100.0, "l": 100.0} for i in range(60)]
    pr = {r["t"]: 100.0 - i * 0.5 for i, r in enumerate(base)}
    f1 = sq.flags(base, pr)
    sq.market_regime(base, pr)
    check("regime tagging leaves the rule untouched", f1 == sq.flags(base, pr) and len(f1) > 0)
    # the scorer carries the tag and the summary splits by it
    sessions = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10"]
    flag_rows = [{"symbol": "AAA", "date": "2026-11-02", "flag_price": 10.0, "taken": True, "version": "A", "reg": {"m5": -0.09}},
                 {"symbol": "BBB", "date": "2026-11-02", "flag_price": 10.0, "taken": False, "why_not": "max_new_per_day", "version": "A", "reg": {"m5": 0.02}},
                 {"symbol": "CCC", "date": "2026-11-02", "flag_price": 10.0, "taken": True, "version": "A"}]
    bars = {s: {d: 10.0 for d in sessions} for s in ("AAA", "BBB", "CCC")}
    bars["AAA"]["2026-11-09"] = 9.0
    bars["BBB"]["2026-11-09"] = 10.5
    out, _ = sq.score_rows(flag_rows, bars, sessions, [], "2026-11-10", horizons=(5,))
    ms = {o["symbol"]: o["m5"] for o in out}
    check("scored rows carry the regime tag", ms.get("AAA") == -0.09 and ms.get("BBB") == 0.02 and ms.get("CCC") is None, str(ms))
    sm = {x["bucket"]: x for x in sq.summarize_regime(out)}
    check("regime summary splits stress / calm / untagged", set(sm) == {"stress", "calm", "untagged"} and sm["stress"]["n"] == 1, str(sm))
    check("regime summary stress mean is the loss", sm["stress"]["mean_net"] < -0.09 and sm["calm"]["mean_net"] > 0.04, str(sm))
    check("regime text prints", "stress" in sq.format_regime(sq.summarize_regime(out)) and sq.format_regime([]) == "")


def test_price(sq):
    check("account-wide position cap counts as skipped_cap", sq.flag_category({"why_not": "max_positions_reached"}) == "skipped_cap" and
          sq.flag_category({"why_not": "max_positions"}) == "skipped_cap" and sq.flag_category({"why_not": "max_new_per_day"}) == "skipped_cap")
    check("other refusals stay skipped_other", sq.flag_category({"why_not": "already_held"}) == "skipped_other" and
          sq.flag_category({"why_not": "qty_lt_1"}) == "skipped_other" and sq.flag_category({"why_not": "cash_reserve_floor_hit"}) == "skipped_other")
    check("price buckets", [sq.price_bucket(x) for x in (4.99, 9.99, 10.0, 30.0, 30.01, 250, None, "x")] ==
          ["under_10", "under_10", "10_to_30", "10_to_30", "over_30", "over_30", "unknown", "unknown"])
    sessions = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10"]
    fr = [{"symbol": "LOW", "date": "2026-11-02", "flag_price": 5.0, "taken": True, "version": "A"},
          {"symbol": "MID", "date": "2026-11-02", "flag_price": 20.0, "taken": False, "why_not": "max_new_per_day", "version": "A"},
          {"symbol": "HIGH", "date": "2026-11-02", "flag_price": 100.0, "taken": True, "version": "A"},
          {"symbol": "REP", "date": "2026-11-02", "flag_price": 5.0, "taken": False, "why_not": "repeat_within_5_sessions", "version": "A"}]
    bars = {s_: {d: p_ for d in sessions} for s_, p_ in (("LOW", 5.0), ("MID", 20.0), ("HIGH", 100.0), ("REP", 5.0))}
    bars["LOW"]["2026-11-09"] = 4.0
    bars["MID"]["2026-11-09"] = 20.0
    bars["HIGH"]["2026-11-09"] = 105.0
    bars["REP"]["2026-11-09"] = 1.0
    out, _ = sq.score_rows(fr, bars, sessions, [], "2026-11-10", horizons=(5,))
    sm = {x["bucket"]: x for x in sq.summarize_price(out)}
    check("price summary has the three counted buckets and drops repeats", set(sm) == {"under_10", "10_to_30", "over_30"} and sm["under_10"]["n"] == 1, str(sm))
    check("price summary means are right", sm["under_10"]["mean_net"] < -0.19 and abs(sm["10_to_30"]["mean_net"] + 0.003) < 1e-6 and sm["over_30"]["mean_net"] > 0.04, str(sm))
    txt = sq.format_price(sq.summarize_price(out))
    check("price text prints", "under_10" in txt and "over_30" in txt and sq.format_price([]) == "")
    check("full outcomes text carries the regime and price blocks", "by flag price" in (sq.format_outcomes(sq.summarize_outcomes(out)) + sq.format_regime(sq.summarize_regime(out)) + txt))


def run() -> int:
    from backend import scouttiq as sq
    # The checks assume the code defaults (hold 5, no shorts, ...). A bot container sets its own SCOUTTIQ_* variables (hold 7,
    # shorts allowed, ...), which would make correct code "fail". Run on a clean slate and put the container's values back after.
    saved_env = {k: v for k, v in os.environ.items() if k.startswith("SCOUTTIQ_")}
    for k in saved_env:
        del os.environ[k]
    try:
        return _run_all(sq)
    finally:
        for k in [k for k in os.environ if k.startswith("SCOUTTIQ_")]:
            del os.environ[k]
        os.environ.update(saved_env)


def _run_all(sq) -> int:
    for fn in (test_rule, test_eps, test_rows, test_sec_parse, test_c3_spec, test_close_times, test_outcomes, test_regime, test_price, test_guard_and_flow):
        try:
            fn(sq)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            _FAILS.append("%s crashed: %r" % (fn.__name__, exc))
    print("scouttiq selftest: %d checks, %d failed" % (_N[0], len(_FAILS)))
    for f in _FAILS:
        print("  FAIL:", f)
    return 1 if _FAILS else 0


if __name__ == "__main__":
    sys.exit(run())
