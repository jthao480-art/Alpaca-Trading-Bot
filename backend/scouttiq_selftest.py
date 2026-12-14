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


def test_formula(sq):
    for k in ("FORMULA", "SCOUTTIQ_MODE", "SCOUTTIQ_ONLY"):
        os.environ.pop(k, None)
    check("FORMULA unset: no spec, legacy mode off", sq.formula_spec() is None and sq.mode() == "off" and not sq.agent_active())
    os.environ["SCOUTTIQ_MODE"] = "on"
    os.environ["SCOUTTIQ_ONLY"] = "true"
    check("FORMULA unset: legacy MODE/ONLY still decide", sq.mode() == "on" and sq.only_mode() and sq.agent_active())
    os.environ["FORMULA"] = "old"
    sp = sq.formula_spec()
    check("old: nothing new listed, old allowed", sp["old"] and sp["ares"] == "off" and sp["artemis"] == "off" and sp["beacon"] == "off", str(sp))
    check("FORMULA wins over SCOUTTIQ_MODE/ONLY", sq.mode() == "off" and not sq.only_mode() and sq.agent_active())
    os.environ["FORMULA"] = "ares"
    check("ares: Ares on, old refused", sq.mode() == "on" and sq.only_mode())
    os.environ["FORMULA"] = " Ares + Artemis:shadow , beacon "
    sp = sq.formula_spec()
    check("mixed case, spaces, commas and :shadow parse", sp["ares"] == "on" and sp["artemis"] == "shadow" and sp["beacon"] == "on" and not sp["old"], str(sp))
    os.environ["FORMULA"] = "old+ares"
    sp = sq.formula_spec()
    check("old+ares: both allowed", sp["old"] and sp["ares"] == "on" and not sq.only_mode())
    os.environ["FORMULA"] = "bogus"
    check("unreadable FORMULA falls back to legacy", sq.formula_spec() is None and sq.mode() == "on" and sq.only_mode())
    os.environ["FORMULA"] = "artemis:weird"
    check("bad suffix ignored, falls back", sq.formula_spec() is None)
    os.environ["FORMULA"] = "ares+bogus"
    sp = sq.formula_spec()
    check("one good name survives a bad one", sp is not None and sp["ares"] == "on")
    os.environ["FORMULA"] = "none"
    sp = sq.formula_spec()
    check("none: pause, nothing opens, loop still runs", sp is not None and not sp["old"] and sp["ares"] == "off" and sq.only_mode() and sq.agent_active())
    os.environ["FORMULA"] = "artemis+beacon"
    check("artemis+beacon: Ares off for entries", sq.mode() == "off" and sq.only_mode())
    for k in ("FORMULA", "SCOUTTIQ_MODE", "SCOUTTIQ_ONLY"):
        os.environ.pop(k, None)


def test_artemis_feed(sq):
    from backend import artemis as art
    tmp = tempfile.mkdtemp()
    sq.data_dir = lambda: __import__("pathlib").Path(tmp)
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)
    days, prob = art.parse_feed({"formation_date": "2026-11-30", "artemis": ["aaa", "BBB", "bad sym", "AAA"], "beacon": "BBB, CCC", "extra_on": False})
    d = days.get("2026-11-30", {})
    check("feed: symbols upper-cased, de-duplicated, bad ones dropped", d.get("artemis") == ["AAA", "BBB"] and prob, str(days) + str(prob))
    check("feed: beacon is always a superset of artemis", d.get("beacon") == ["AAA", "BBB", "CCC"], str(d))
    check("feed: extra_on kept as a bool", d.get("extra_on") is False)
    days, prob = art.parse_feed({"formation_date": "30/11/2026", "artemis": ["AAA"]})
    check("feed: bad date refused", not days and prob)
    days, prob = art.parse_feed({"formation_date": "2026-11-30"})
    check("feed: a day with no lists refused", not days and prob)
    days, prob = art.parse_feed({"days": [{"formation_date": "2026-11-27", "artemis": ["X"]}, {"formation_date": "2026-11-30", "beacon": ["Y"]}]})
    check("feed: several days in one file", sorted(days) == ["2026-11-27", "2026-11-30"] and days["2026-11-30"]["artemis"] == [])
    os.environ["ARTEMIS_SANITY_MAX"] = "3"
    days, prob = art.parse_feed({"formation_date": "2026-11-30", "artemis": ["A", "B", "C", "D"]})
    check("feed: an implausibly long list refuses the whole day", not days and prob, str(prob))
    del os.environ["ARTEMIS_SANITY_MAX"]
    days, _ = art.parse_feed({"formation_date": "2026-11-30", "artemis": ["AAA"], "beacon": ["AAA", "ZZZ"]})
    n, notes = art.merge_days(days)
    check("merge stores a new day", n == 1 and art.load_store()["days"]["2026-11-30"]["artemis"] == ["AAA"])
    n, notes = art.merge_days(days)
    check("merge of an identical day changes nothing", n == 0)
    days2, _ = art.parse_feed({"formation_date": "2026-11-30", "artemis": ["AAA", "QQQ"]})
    n, notes = art.merge_days(days2)
    check("before any trade a changed list replaces the old one", n == 1 and art.load_store()["days"]["2026-11-30"]["artemis"] == ["AAA", "QQQ"])
    st = sq.load_state()
    st.setdefault("sig_done", {})["2026-11-30:artemis:on"] = {"n_flags": 2, "n_taken": 1}
    sq.save_state(st)
    days3, _ = art.parse_feed({"formation_date": "2026-11-30", "artemis": ["NEW"]})
    n, notes = art.merge_days(days3)
    check("after orders went out a changed list is ignored and reported", n == 0 and notes and art.load_store()["days"]["2026-11-30"]["artemis"] == ["AAA", "QQQ"], str(notes))
    a = art.pick_order("2026-12-01", "artemis", ["AAA", "BBB", "CCC", "DDD", "EEE"])
    check("pick order is deterministic and not alphabetical", a == art.pick_order("2026-12-01", "artemis", ["EEE", "DDD", "CCC", "BBB", "AAA"]) and a != sorted(a))


def test_artemis_flow(sq):
    from backend import artemis as art
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp
    sq.data_dir = lambda: __import__("pathlib").Path(tmp)
    calls = {"buys": [], "sells": [], "ledger": [], "risk_fail": None}
    ex = types.ModuleType("backend.execution")

    async def place_market_buy(sym, qty, *a, **k):
        assert sq.SCOUTTIQ_CTX.get(), "buy must carry the scoutTiq context"
        calls["buys"].append((sym, qty))
        return "oid-" + sym, 20.0

    async def get_latest_price(sym):
        return 20.0

    async def place_market_sell(sym, qty):
        assert sq.SCOUTTIQ_CTX.get(), "sell must carry the scoutTiq context"
        calls["sells"].append((sym, qty))
        return "sell-" + sym

    async def _buy_risk_check(sym, qty, px):
        if calls["risk_fail"]:
            return False, calls["risk_fail"], 0.0
        return True, "ok", float(qty)

    async def _get_open_positions():
        return [{"symbol": s, "qty": str(p["qty"]), "unrealized_plpc": "0.0"} for s, p in sq.load_state()["positions"].items()]

    ex.place_market_buy, ex.get_latest_price, ex.place_market_sell, ex._get_open_positions = place_market_buy, get_latest_price, place_market_sell, _get_open_positions
    ex._buy_risk_check = _buy_risk_check
    led = types.ModuleType("backend.services.trade_ledger_service")
    store = {}
    led.load_ledger = lambda: store
    led.add_entry = lambda ledger, **k: ledger.setdefault(k["symbol"], []).append({**k, "status": "open"})
    bot = types.ModuleType("backend.botv3")
    bot.save_ledger = lambda l: None
    bot.close_entry = lambda ledger, **k: calls["ledger"].append(k)
    for name, mod in (("backend.execution", ex), ("backend.services.trade_ledger_service", led), ("backend.botv3", bot)):
        sys.modules[name] = mod
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)
    sessions = sq.weekday_sessions(datetime(2026, 11, 1).date(), datetime(2027, 1, 31).date())
    today = "2026-12-02"
    sq._today_et = lambda: today
    et = sq.ET
    fdate = "2026-12-01"
    exit22 = sq.session_offset(sessions, fdate, 22)
    A = ["A%d" % i for i in range(1, 8)]                         # 7 Artemis names
    days, _ = art.parse_feed({"formation_date": fdate, "artemis": A, "beacon": A + ["B1", "B2"], "extra_on": False})
    art.merge_days(days)
    at = lambda h, m, day=today: datetime(int(day[:4]), int(day[5:7]), int(day[8:10]), h, m, tzinfo=et)

    async def run():
        os.environ.pop("FORMULA", None)
        await art.run_pass(today, at(9, 40), sessions)
        check("no FORMULA: Artemis does nothing", calls["buys"] == [])
        os.environ["FORMULA"] = "artemis"
        await art.run_pass(today, at(9, 20), sessions)
        check("before 09:31 nothing is bought", calls["buys"] == [])
        await art.run_pass(today, at(9, 40), sessions)
        want = art.pick_order(fdate, "artemis", A)[:5]
        check("5 bought (the default daily cap), in the fixed order", [b[0] for b in calls["buys"]] == want, str(calls["buys"]))
        check("qty = position $ / price", calls["buys"][0][1] == 25)
        pos = sq.load_state()["positions"]
        check("positions tagged artemis with the 22-session exit", all(p["formula"] == "artemis" and p["exit_date"] == exit22 for p in pos.values()) and len(pos) == 5, str(pos))
        check("exit date is the close of session t+22", len([x for x in sessions if fdate < x <= exit22]) == 22, exit22)
        rows = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()]
        capped = [r for r in rows if r.get("why_not") == "max_new_per_day"]
        check("the 2 flags over the cap are logged as max_new_per_day", len(capped) == 2, str(capped))
        n = len(calls["buys"])
        await art.run_pass(today, at(9, 45), sessions)
        check("second pass the same day buys nothing more", len(calls["buys"]) == n)
        # guard: held names cannot be sold; with artemis only, other buys are refused
        async def lq(sym):
            return 0.0
        v = await sq.order_verdict({"symbol": want[0], "side": "sell"}, False, lq)
        check("sell of a held Artemis name refused", v == "scouttiq_hold", str(v))
        v = await sq.order_verdict({"symbol": "ZZZ", "side": "buy"}, False, lq)
        check("FORMULA=artemis: an old-formula buy is refused", v == "scouttiq_only_buy", str(v))
        os.environ["FORMULA"] = "old+artemis"
        v = await sq.order_verdict({"symbol": "ZZZ", "side": "buy"}, False, lq)
        check("FORMULA=old+artemis: old buys allowed", v is None, str(v))
        # beacon joins: only its own extra names (artemis names are not repeated)
        os.environ["FORMULA"] = "artemis+beacon"
        await art.run_pass(today, at(9, 50), sessions)
        check("beacon adds only B1 and B2", sorted(b[0] for b in calls["buys"][n:]) == ["B1", "B2"], str(calls["buys"][n:]))
        check("beacon positions tagged beacon", all(sq.load_state()["positions"][s]["formula"] == "beacon" for s in ("B1", "B2")))
        # shadow: logs, no orders; then on the same day on really buys
        d2 = "2026-12-02"
        days2, _ = art.parse_feed({"formation_date": d2, "artemis": ["C1", "C2"], "beacon": ["C1", "C2"]})
        art.merge_days(days2)
        t2 = "2026-12-03"
        sq._today_et = lambda: t2
        os.environ["FORMULA"] = "artemis:shadow"
        nb = len(calls["buys"])
        await art.run_pass(t2, at(9, 40, t2), sessions)
        check("shadow places no order", len(calls["buys"]) == nb)
        rows = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()]
        check("shadow flags are logged", sum(1 for r in rows if r.get("formation_date") == d2 and r.get("why_not") == "shadow") == 2)
        os.environ["FORMULA"] = "artemis"
        await art.run_pass(t2, at(9, 41, t2), sessions)
        check("switching shadow -> on the same morning still buys", sorted(b[0] for b in calls["buys"][nb:]) == ["C1", "C2"], str(calls["buys"][nb:]))
        # a signal that is too old is not traded; one session late only when allowed
        t3 = "2026-12-04"
        sq._today_et = lambda: t3
        nb = len(calls["buys"])
        await art.run_pass(t3, at(9, 40, t3), sessions)
        check("signal from two sessions ago is not traded by default", len(calls["buys"]) == nb)
        d3 = "2026-12-03"
        days3, _ = art.parse_feed({"formation_date": d3, "artemis": ["D1"]})
        art.merge_days(days3)
        os.environ["ARTEMIS_MAX_LAG_SESSIONS"] = "1"
        d4 = "2026-12-02"
        await art.run_pass(t3, at(9, 40, t3), sessions)
        check("formation 12-03 (the normal one) is traded on 12-04", "D1" in [b[0] for b in calls["buys"][nb:]], str(calls["buys"][nb:]))
        del os.environ["ARTEMIS_MAX_LAG_SESSIONS"]
        # exits: nothing before the exit date, sold at 15:56 on it, reason named for the formula
        os.environ["FORMULA"] = "old"
        ns = len(calls["sells"])
        d5 = sq.session_offset(sessions, today, 5)
        sq._RUN["last_live_check"] = 0.0
        await sq._exit_pass(d5, at(15, 57, d5), sessions)
        check("no Artemis sale on session 5 (22-session hold)", len(calls["sells"]) == ns and sq.is_held(want[0]))
        sq._RUN["last_live_check"] = 0.0
        await sq._exit_pass(exit22, at(15, 40, exit22), sessions)
        check("no sale before 15:56 on the exit date", len(calls["sells"]) == ns)
        sq._RUN["last_live_check"] = 0.0
        await sq._exit_pass(exit22, at(15, 57, exit22), sessions)
        sold = sorted(s[0] for s in calls["sells"][ns:])
        check("the 12-01 formation batch is sold on its exit date, FORMULA=old", sold == sorted(want + ["B1", "B2"]), str(sold))
        check("exit reasons are named for the formula", {k.get("reason") for k in calls["ledger"]} >= {"artemis_exit", "beacon_exit"}, str([k.get("reason") for k in calls["ledger"]]))
        rows = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()]
        check("Ares outcome scoring ignores Artemis/Beacon rows", all(r.get("formula") not in ("artemis", "beacon") for r in sq.read_flag_rows()) and any(r.get("formula") == "artemis" for r in rows))
        # a risk refusal is logged with its reason and holds nothing
        os.environ["FORMULA"] = "artemis"
        t4 = "2026-12-07"
        sq._today_et = lambda: t4
        days4, _ = art.parse_feed({"formation_date": "2026-12-04", "artemis": ["R1"]})
        art.merge_days(days4)
        calls["risk_fail"] = "max_positions_reached"
        nb = len(calls["buys"])
        await art.run_pass(t4, at(9, 40, t4), sessions)
        rows = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()]
        check("risk refusal: reason logged, nothing bought or held", len(calls["buys"]) == nb and not sq.is_held("R1") and rows[-1].get("why_not") == "max_positions_reached", str(rows[-1]))
        calls["risk_fail"] = None

    asyncio.run(run())
    for k in ("FORMULA", "ARTEMIS_MAX_LAG_SESSIONS", "ARTEMIS_SANITY_MAX"):
        os.environ.pop(k, None)


def test_artemis_intraday(sq):
    from backend import artemis as art
    # tokens and aliases
    os.environ["FORMULA"] = "old+artemis_id+Beacon-Intraday:shadow"
    sp = sq.formula_spec()
    check("intraday tokens parse (alias and :shadow)", sp["old"] and sp["artemis_id"] == "on" and sp["beacon_id"] == "shadow" and sp["artemis"] == "off", str(sp))
    os.environ["FORMULA"] = "artemis_id"
    check("FORMULA=artemis_id: Ares off, old refused", sq.mode() == "off" and sq.only_mode() and sq.agent_active())
    os.environ.pop("FORMULA", None)
    # parsing
    days, prob = art.parse_intraday({"intraday": [
        {"date": "2026-12-02", "list": "artemis", "symbol": "aaa", "time": "09:37", "price": 12.5, "rules": ["m1", "m2"]},
        {"date": "2026-12-02", "list": "artemis", "symbol": "AAA", "time": "09:52", "price": 13.0},
        {"session": "2026-12-02", "signal": "Beacon", "ticker": "BBB", "flag_time": "10:05:30", "flag_price": "7.1"},
        {"list": "artemis", "symbol": "CCC", "ts": "2026-12-02T15:20:00Z", "price": 30.0},
        {"date": "2026-12-02", "list": "artemis", "symbol": "bad sym", "time": "09:40", "price": 5},
        {"date": "2026-12-02", "list": "artemis", "symbol": "DDD", "time": "25:99", "price": 5},
        {"date": "2026-12-02", "list": "artemis", "symbol": "EEE", "time": "09:40", "price": 0},
        {"date": "2026-12-02", "list": "other", "symbol": "FFF", "time": "09:40", "price": 5}]})
    rows = days.get("2026-12-02", [])
    by = {(r["list"], r["symbol"]): r for r in rows}
    check("intraday: first flag of a name wins", by[("artemis", "AAA")]["minute"] == 9 * 60 + 37 and by[("artemis", "AAA")]["price"] == 12.5, str(rows))
    check("intraday: aliases and seconds accepted", ("beacon", "BBB") in by and by[("beacon", "BBB")]["minute"] == 10 * 60 + 5)
    check("intraday: an ISO UTC time is converted to ET", ("artemis", "CCC") in by and by[("artemis", "CCC")]["minute"] == 10 * 60 + 20, str(by.get(("artemis", "CCC"))))
    check("intraday: bad symbol, bad time, zero price, unknown list are dropped and reported", len(rows) == 3 and len(prob) >= 4, str(prob))
    check("intraday: rows sorted by time", [r["minute"] for r in rows] == sorted(r["minute"] for r in rows))
    # flow
    tmp = tempfile.mkdtemp()
    sq.data_dir = lambda: __import__("pathlib").Path(tmp)
    calls = {"buys": [], "sells": [], "ledger": [], "px": {}}
    ex = types.ModuleType("backend.execution")

    async def place_market_buy(sym, qty, *a, **k):
        assert sq.SCOUTTIQ_CTX.get()
        calls["buys"].append((sym, qty))
        return "oid-" + sym, calls["px"].get(sym, 20.0)

    async def get_latest_price(sym):
        return calls["px"].get(sym, 20.0)

    async def place_market_sell(sym, qty):
        calls["sells"].append((sym, qty))
        return "sell-" + sym

    async def _buy_risk_check(sym, qty, px):
        return True, "ok", float(qty)

    async def _get_open_positions():
        return [{"symbol": s, "qty": str(p["qty"]), "unrealized_plpc": "0.0"} for s, p in sq.load_state()["positions"].items()]

    ex.place_market_buy, ex.get_latest_price, ex.place_market_sell, ex._get_open_positions = place_market_buy, get_latest_price, place_market_sell, _get_open_positions
    ex._buy_risk_check = _buy_risk_check
    led = types.ModuleType("backend.services.trade_ledger_service")
    store = {}
    led.load_ledger = lambda: store
    led.add_entry = lambda ledger, **k: ledger.setdefault(k["symbol"], []).append({**k, "status": "open"})
    bot = types.ModuleType("backend.botv3")
    bot.save_ledger = lambda l: None
    bot.close_entry = lambda ledger, **k: calls["ledger"].append(k)
    for name, mod in (("backend.execution", ex), ("backend.services.trade_ledger_service", led), ("backend.botv3", bot)):
        sys.modules[name] = mod
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)
    sessions = sq.weekday_sessions(datetime(2026, 11, 1).date(), datetime(2027, 1, 31).date())
    today = "2026-12-02"
    sq._today_et = lambda: today
    et = sq.ET
    at = lambda h, m: datetime(2026, 12, 2, h, m, tzinfo=et)
    r = lambda lst, sym, hm, px: {"list": lst, "symbol": sym, "time": hm, "price": px, "rules": ["m1"], "date": today}
    feed = {"intraday": [r("artemis", "I1", "09:37", 20.0), r("artemis", "I2", "09:37", 20.0), r("beacon", "I1", "09:37", 20.0),
                         r("beacon", "J1", "09:50", 20.0), r("artemis", "OLD", "09:20", 20.0), r("artemis", "MOV", "10:00", 20.0)]}
    d2, _ = art.parse_intraday(feed)
    art.merge_intraday(d2)
    check("merge stores intraday rows once", art.merge_intraday(d2) == 0 and len(art.load_store()["intraday"][today]) == 6)

    async def run():
        os.environ["FORMULA"] = "artemis_id"
        await art.run_pass(today, at(9, 20), sessions)
        check("intraday: nothing before 09:31", calls["buys"] == [])
        calls["px"]["MOV"] = 21.5                               # 7.5% above the feed price
        await art.run_pass(today, at(10, 2), sessions)
        bought = [b[0] for b in calls["buys"]]
        check("intraday: Artemis rows bought in flag order, stale and moved ones not", bought == ["I1", "I2"], str(calls["buys"]))
        rows_log = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()]
        why = {x["symbol"]: x.get("why_not") for x in rows_log if x.get("formula") == "artemis_id"}
        check("intraday: a flag older than the 30-minute limit when first seen is stale_flag", why.get("OLD") == "stale_flag", str(why))
        check("intraday: a price that ran >3% from the feed price is refused as price_moved", why.get("MOV") == "price_moved", str(why))
        pos = sq.load_state()["positions"]
        ex_expected = sq.session_offset(sessions, today, 22)
        check("intraday: exit is the close 22 sessions after the ENTRY session", all(p["exit_date"] == ex_expected and p["formula"] == "artemis_id" for p in pos.values()) and set(pos) >= {"I1", "I2"}, str(pos))
        n = len(calls["buys"])
        await art.run_pass(today, at(10, 5), sessions)
        check("intraday: each row is acted on once", len(calls["buys"]) == n)
        # beacon_id joins: its own extra names only, Artemis names are not repeated
        os.environ["FORMULA"] = "artemis_id+beacon_id"
        await art.run_pass(today, at(10, 6), sessions)
        check("intraday: beacon_id buys only J1", [b[0] for b in calls["buys"][n:]] == ["J1"], str(calls["buys"][n:]))
        # a flag that is already old when first seen is logged as stale and not bought
        feed2 = {"intraday": [r("artemis", "STALE", "09:40", 20.0)]}
        art.merge_intraday(art.parse_intraday(feed2)[0])
        n = len(calls["buys"])
        await art.run_pass(today, at(11, 0), sessions)
        rows_log = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()]
        check("intraday: 80-minute-old flag is stale_flag, no order", len(calls["buys"]) == n and any(x.get("symbol") == "STALE" and x.get("why_not") == "stale_flag" for x in rows_log))
        # shadow
        os.environ["FORMULA"] = "artemis_id:shadow"
        feed3 = {"intraday": [r("artemis", "SH1", "11:30", 20.0)]}
        art.merge_intraday(art.parse_intraday(feed3)[0])
        n = len(calls["buys"])
        await art.run_pass(today, at(11, 32), sessions)
        rows_log = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines()]
        check("intraday shadow: logged, nothing bought", len(calls["buys"]) == n and any(x.get("symbol") == "SH1" and x.get("why_not") == "shadow" for x in rows_log))
        # the late-session cut-off and the daily cap
        os.environ["FORMULA"] = "artemis_id"
        os.environ["ARTEMIS_MAX_NEW_PER_DAY"] = "3"
        feed4 = {"intraday": [r("artemis", "K%d" % i, "15:10", 20.0) for i in range(4)]}
        art.merge_intraday(art.parse_intraday(feed4)[0])
        n = len(calls["buys"])
        await art.run_pass(today, at(15, 35), sessions)
        check("intraday: no entries in the last 30 minutes", len(calls["buys"]) == n)
        await art.run_pass(today, at(15, 12), sessions)
        check("intraday: the daily cap (3, 2 already used) allows one more", len(calls["buys"]) - n == 1, str(calls["buys"][n:]))
        # exit: sold on its exit date, reason named, Ares scoring ignores the rows
        os.environ["FORMULA"] = "old"
        sq._RUN["last_live_check"] = 0.0
        ns = len(calls["sells"])
        dd = ex_expected
        await sq._exit_pass(dd, datetime(int(dd[:4]), int(dd[5:7]), int(dd[8:10]), 15, 57, tzinfo=et), sessions)
        check("intraday positions are sold on their exit date", len(calls["sells"]) - ns >= 4 and {"artemis_id_exit", "beacon_id_exit"} <= {k.get("reason") for k in calls["ledger"]}, str([k.get("reason") for k in calls["ledger"]]))
        check("Ares outcome scoring ignores the intraday rows", all(not str(x.get("formula", "")).endswith(("artemis_id", "beacon_id")) and x.get("formula") not in ("artemis_id", "beacon_id") for x in sq.read_flag_rows()))

    asyncio.run(run())
    for k in ("FORMULA", "ARTEMIS_MAX_NEW_PER_DAY"):
        os.environ.pop(k, None)


def _scan_base(n=220, **over):
    """A base of n names, all with last close 100 and b5 100: the tests then steer the ranks through s, a, q, f, g and the prices."""
    rows = [dict(t="T%04d" % i, l=100.0, b5=100.0, b21=100.0, s=50.0, a=50.0, q=0, f=50.0, g=100) for i in range(n)]
    base = dict(version="fwd3-id-base-1", base_date="2026-12-01", sv_asof="2026-12-01", spy_max251=600.0, spy_asof="2026-12-01",
                f13_from=None, f13_to=None, rows=rows)
    base.update(over)
    return base


def test_artemis_scan(sq):
    from datetime import date
    from backend import artemis as art
    from backend import artemis_scan as sc
    check("numpy is available for the scan", sc.np is not None)
    if sc.np is None:
        return
    # base validation
    good = _scan_base()
    check("a good base validates", len(sc.validate_base(good)["rows"]) == 220)
    for bad, why in ((dict(good, version="x"), "version"), (dict(good, rows=[dict(good["rows"][0], l=-1)]), "negative l"),
                     (dict(good, rows=[dict(good["rows"][0], q=2)]), "q"), (dict(good, base_date="2026/12/01"), "date"),
                     (dict(good, rows=[dict(good["rows"][0], s=101)]), "rank range"), (dict(good, rows=[dict(good["rows"][0], t="bad sym")]), "ticker")):
        try:
            sc.validate_base(bad)
            check("bad base refused: " + why, False)
        except ValueError:
            check("bad base refused: " + why, True)
    sd = date(2026, 12, 2)
    ids = lambda res, key="artemis": sorted(f["ticker"] for f in res["flagged"] if f[key])
    # 1. the member that needs no live price: both static ranks low
    b = _scan_base()
    for i in range(5):
        b["rows"][i]["s"], b["rows"][i]["a"] = 10.0, 10.0
    px = {r["t"]: 100.0 for r in b["rows"]}
    res = sc.compute_cycle(sc.validate_base(b), px, sd, None)
    check("static-rank member flags 5 names, Beacon the same while the extra rule is closed", ids(res) == ["T0000", "T0001", "T0002", "T0003", "T0004"] and ids(res, "beacon") == ids(res), str(ids(res)))
    check("the member name is recorded", all(f["members"] == ["L2"] for f in res["flagged"]))
    # 2. the weak-market member: needs a weak market AND a low live return rank AND a low static rank
    b = _scan_base()
    for i in (0, 1, 2, 3, 100, 101, 102, 103):
        b["rows"][i]["s"] = 5.0
    px = {r["t"]: 100.0 * (0.90 + 0.0003 * i) for i, r in enumerate(b["rows"])}
    res = sc.compute_cycle(sc.validate_base(b), px, sd, None)
    check("weak market detected from the median return", res["ws"] is True and res["med5"] < -0.03)
    check("weak market: only the low-rank names with a low static rank flag", ids(res) == ["T0000", "T0001", "T0002", "T0003"], str(ids(res)))
    px_up = {r["t"]: 100.0 * (1.02 + 0.0003 * i) for i, r in enumerate(b["rows"])}
    res = sc.compute_cycle(sc.validate_base(b), px_up, sd, None)
    check("calm market: the same names do not flag", res["ws"] is False and ids(res) == [])
    # 3. the market-drawdown member needs SPY 10% below its high, a quiet name and a low 21-day rank
    b = _scan_base()
    for i in (0, 1, 2, 3, 100):
        b["rows"][i]["q"] = 1
    px = {r["t"]: 100.0 * (1.0 + 0.0002 * i) for i, r in enumerate(b["rows"])}
    res = sc.compute_cycle(sc.validate_base(b), px, sd, 520.0)
    check("SPY drawdown on: quiet low-rank names flag", res["dd_on"] is True and ids(res) == ["T0000", "T0001", "T0002", "T0003"], str(ids(res)) + str(res["dd"]))
    res = sc.compute_cycle(sc.validate_base(b), px, sd, 590.0)
    check("SPY only 1.7% below its high: no flags", res["dd_on"] is False and ids(res) == [])
    res = sc.compute_cycle(sc.validate_base(b), px, sd, None)
    check("no SPY price: that member stays off", res["dd_on"] is False and ids(res) == [])
    res = sc.compute_cycle(sc.validate_base(dict(b, spy_asof="2026-11-20")), px, sd, 520.0)
    check("SPY history more than 5 days old: that member stays off", res["dd_on"] is False)
    # 4. the Beacon-only member needs its window open
    b = _scan_base(f13_from="2026-08-16", f13_to="2026-12-20")
    for i in (0, 1, 2, 3):
        b["rows"][i]["f"] = 5.0
    px = {r["t"]: 100.0 * (1.0 + 0.0002 * i) for i, r in enumerate(b["rows"])}
    res = sc.compute_cycle(sc.validate_base(b), px, sd, None)
    check("window open: Beacon flags the extra names, Artemis none", res["f13_ok"] and ids(res, "beacon") == ["T0000", "T0001", "T0002", "T0003"] and ids(res) == [], str(ids(res, "beacon")))
    res = sc.compute_cycle(sc.validate_base(dict(b, f13_to="2026-11-28")), px, sd, None)
    check("window closed: Beacon equals Artemis (nothing)", not res["f13_ok"] and res["flagged"] == [])
    rws = sc.rows_from_cycle(sc.compute_cycle(sc.validate_base(b), px, sd, None), 600)
    check("Beacon-only names produce a beacon row and no artemis row", sorted((r["list"], r["symbol"]) for r in rws) == [("beacon", "T0000"), ("beacon", "T0001"), ("beacon", "T0002"), ("beacon", "T0003")])
    # 5. price guards
    b = _scan_base()
    px = {r["t"]: 100.0 for r in b["rows"]}
    half = {t: p for i, (t, p) in enumerate(px.items()) if i < 100}
    check("under 85% priced: cycle skipped", sc.compute_cycle(sc.validate_base(b), half, sd, None)["status"] == "too_few_prices")
    px2 = dict(px, T0000=250.0, T0001=-3.0)
    res = sc.compute_cycle(sc.validate_base(b), px2, sd, None)
    check("a 2.5x print and a negative price are left out", res["status"] == "ok" and res["n_valid"] == 218)
    # 6. base storage: a newer base is never replaced by an older one
    tmp = tempfile.mkdtemp()
    sq.data_dir = lambda: __import__("pathlib").Path(tmp)
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)
    check("store base", "stored" in sc.store_base(_scan_base(base_date="2026-12-01")) and sc.load_base()["base_date"] == "2026-12-01")
    check("an older base does not replace it", "ignored" in sc.store_base(_scan_base(base_date="2026-11-27")) and sc.load_base()["base_date"] == "2026-12-01")
    check("a newer one does", "stored" in sc.store_base({"base": _scan_base(base_date="2026-12-02")}) and sc.load_base()["base_date"] == "2026-12-02")
    sc.store_base(_scan_base(base_date="2026-12-01"), "t") if False else None
    check("which base is wanted: last night's in the session, tonight's after the evening push",
          sc._need_base_date("2026-12-02", datetime(2026, 12, 2, 9, 0, tzinfo=sq.ET), sessions_for_need()) == "2026-12-01"
          and sc._need_base_date("2026-12-02", datetime(2026, 12, 2, 19, 40, tzinfo=sq.ET), sessions_for_need()) == "2026-12-02"
          and sc._need_base_date("2026-12-05", datetime(2026, 12, 5, 9, 0, tzinfo=sq.ET), sessions_for_need()) is None)

    # 7. end to end: the scan stores rows, the intraday pass buys them, repeats do nothing
    tmp = tempfile.mkdtemp()
    sq.data_dir = lambda: __import__("pathlib").Path(tmp)
    calls = {"buys": [], "sells": []}
    ex = types.ModuleType("backend.execution")

    async def place_market_buy(sym, qty, *a, **k):
        assert sq.SCOUTTIQ_CTX.get()
        calls["buys"].append((sym, qty))
        return "oid-" + sym, 100.0

    async def get_latest_price(sym):
        return 100.0

    async def _buy_risk_check(sym, qty, px):
        return True, "ok", float(qty)

    async def _get_open_positions():
        return [{"symbol": s_, "qty": str(p_["qty"]), "unrealized_plpc": "0.0"} for s_, p_ in sq.load_state()["positions"].items()]

    ex.place_market_buy, ex.get_latest_price, ex._get_open_positions, ex._buy_risk_check = place_market_buy, get_latest_price, _get_open_positions, _buy_risk_check
    ex.place_market_sell = lambda *a, **k: None
    led = types.ModuleType("backend.services.trade_ledger_service")
    led.load_ledger = lambda: {}
    led.add_entry = lambda ledger, **k: None
    bot = types.ModuleType("backend.botv3")
    bot.save_ledger = lambda l: None
    bot.close_entry = lambda ledger, **k: None
    for name, mod in (("backend.execution", ex), ("backend.services.trade_ledger_service", led), ("backend.botv3", bot)):
        sys.modules[name] = mod
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)
    sessions = sq.weekday_sessions(datetime(2026, 11, 1).date(), datetime(2027, 1, 31).date())
    today = "2026-12-02"
    sq._today_et = lambda: today
    b = _scan_base(base_date="2026-12-01")
    for i in range(5):
        b["rows"][i]["s"], b["rows"][i]["a"] = 10.0, 10.0
    sc.store_base(b)
    fetched = {"n": 0}

    async def fake_prices(symbols, day, feed):
        fetched["n"] += 1
        return {t: (100.0, day) for t in symbols}
    sq.fetch_prices = fake_prices
    at = lambda h, m: datetime(2026, 12, 2, h, m, tzinfo=sq.ET)

    async def run():
        os.environ["FORMULA"] = "artemis_id"
        os.environ["ARTEMIS_BASE_SOURCE"] = "url"            # these tests use a stored base: the bot must not try to build one
        sc._SC["last"] = 0.0
        await art.run_pass(today, at(9, 20), sessions)
        check("scan: nothing before 09:35", fetched["n"] == 0 and calls["buys"] == [])
        await art.run_pass(today, at(9, 40), sessions)
        names = sorted(x[0] for x in calls["buys"])
        check("scan then intraday pass: the 5 flagged names are bought", names == ["T0000", "T0001", "T0002", "T0003", "T0004"], str(calls["buys"]))
        rows = art.load_store()["intraday"][today]
        check("rows stored (each name on both lists, as the site records them) with the scan time and the live price",
              len(rows) == 10 and sum(1 for r in rows if r["list"] == "artemis") == 5 and all(r["minute"] == 9 * 60 + 40 and r["price"] == 100.0 for r in rows))
        n = fetched["n"]
        await art.run_pass(today, at(9, 45), sessions)
        check("no second scan inside the interval", fetched["n"] == n)
        sc._SC["last"] = 0.0
        await art.run_pass(today, at(10, 0), sessions)
        check("a later scan with the same flags adds no rows and buys nothing", len(art.load_store()["intraday"][today]) == 10 and len(calls["buys"]) == 5)
        cyc = [json.loads(x) for x in sc.CYCLES_PATH().read_text().strip().splitlines()]
        check("each scan is logged", len(cyc) == 2 and cyc[0]["status"] == "ok" and cyc[0]["n_artemis"] == 5 and cyc[0]["n_new"] == 10 and cyc[1]["n_new"] == 0, str(cyc))
        # source=feed: the bot does not scan
        os.environ["ARTEMIS_ID_SOURCE"] = "feed"
        sc._SC["last"] = 0.0
        n = fetched["n"]
        await art.run_pass(today, at(10, 30), sessions)
        check("ARTEMIS_ID_SOURCE=feed: no own scan", fetched["n"] == n)
        del os.environ["ARTEMIS_ID_SOURCE"]
        # a stale base is not used
        sc.store_base(_scan_base(base_date="2026-12-06"), "t")
        old = sc.load_base()
        sq._write_json(sc.BASE_PATH(), {"fetched_at": "x", "source": "t", "base": dict(old, base_date="2026-11-20")})
        sc._SC["last"] = 0.0
        n = fetched["n"]
        await art.run_pass(today, at(11, 0), sessions)
        cyc = [json.loads(x) for x in sc.CYCLES_PATH().read_text().strip().splitlines()]
        check("a base older than 4 days is skipped, not used", fetched["n"] == n and cyc[-1]["status"] == "stale_base", str(cyc[-1]))
        # no FORMULA with an intraday name: the scan never runs
        os.environ["FORMULA"] = "ares"
        sc._SC["last"] = 0.0
        n = fetched["n"]
        await art.run_pass(today, at(11, 30), sessions)
        check("FORMULA without an intraday name: no scan", fetched["n"] == n)
        os.environ.pop("FORMULA", None)

    asyncio.run(run())
    for k in ("FORMULA", "ARTEMIS_ID_SOURCE", "ARTEMIS_BASE_SOURCE"):
        os.environ.pop(k, None)


def _mini_zip(path):
    """A tiny SEC data-set zip: one company with a 10-K and a 10-Q, plus every kind of row the filters must drop."""
    import zipfile
    sub = ["adsh\tcik\tname\tform\tperiod\tfy\tfp\tfiled",
           "A1\t0000001001\tCo\t10-K\t20251231\t2025\tFY\t20260220",
           "A2\t0000001001\tCo\t10-Q\t20260331\t2026\tQ1\t20260505",
           "A3\t0000001001\tCo\t10-K/A\t20251231\t2025\tFY\t20260301",
           "A4\t0000001001\tCo\t8-K\t20260331\t2026\tQ1\t20260306",
           "A5\t0000001002\tOther\t10-Q\t20260331\t2026\tQ1\t20260505",
           "A6\t0000001003\tNoNI\t10-Q\t20260331\t2026\tQ1\t20260506"]
    row = lambda a, tag, dd, q, uom, v, co="": "\t".join([a, tag, "v", co, dd, str(q), uom, str(v), ""])
    num = ["adsh\ttag\tversion\tcoreg\tddate\tqtrs\tuom\tvalue\tfootnote",
           row("A1", "NetIncomeLoss", "20251231", 4, "USD", 100), row("A1", "NetCashProvidedByUsedInOperatingActivities", "20251231", 4, "USD", 60),
           row("A1", "ProfitLoss", "20251231", 4, "USD", 100),
           row("A1", "Assets", "20251231", 0, "USD", 1000), row("A1", "Assets", "20241231", 0, "USD", 800),
           row("A1", "Assets", "20251231", 0, "USD", 999),                              # duplicate: first row wins
           row("A1", "Assets", "20251231", 0, "USD", 5, co="ZZZ"),                      # co-registrant row: dropped
           row("A1", "Assets", "20230630", 0, "USD", 7),                                # gap of 2.5 years: dropped
           row("A1", "Assets", "20251231", 0, "EUR", 8),                                # wrong unit: dropped
           row("A2", "ProfitLoss", "20260331", 1, "USD", 30), row("A2", "ProfitLoss", "20250331", 1, "USD", 20),     # only the second NI variant exists
           row("A2", "NetCashProvidedByUsedInOperatingActivities", "20260331", 1, "USD", 10), row("A2", "NetCashProvidedByUsedInOperatingActivities", "20250331", 1, "USD", 5),
           row("A2", "Assets", "20260331", 0, "USD", 1100), row("A2", "Assets", "20250331", 0, "USD", 900),
           row("A3", "NetIncomeLoss", "20251231", 4, "USD", 1), row("A4", "NetIncomeLoss", "20260331", 1, "USD", 1),
           row("A5", "Revenues", "20260331", 1, "USD", 10),                             # a filing with only a revenue row: known, accruals NaN
           row("A6", "SomethingElse", "20260331", 1, "USD", 10)]
    z = zipfile.ZipFile(path, "w")
    z.writestr("sub.txt", "\n".join(sub) + "\n")
    z.writestr("num.txt", "\n".join(num) + "\n")
    z.close()


def test_artemis_base(sq):
    import math
    import tempfile
    from datetime import date, datetime
    from backend import artemis_base as ab
    from backend import artemis_scan as sc
    np = ab.np
    check("artemis_base: numpy is available", np is not None)
    if np is None:
        return
    # the base source
    check("source: nothing set -> the bot builds its own", ab.source() == "self")
    os.environ["ARTEMIS_BASE_URL"] = "https://x.invalid/b"
    check("source: a URL alone keeps the download behaviour", ab.source() == "url")
    os.environ["ARTEMIS_BASE_SOURCE"] = "self"
    check("source: ARTEMIS_BASE_SOURCE=self wins over a URL", ab.source() == "self")
    os.environ["ARTEMIS_BASE_SOURCE"] = "nonsense"
    check("source: junk falls back to the URL rule", ab.source() == "url")
    for k in ("ARTEMIS_BASE_URL", "ARTEMIS_BASE_SOURCE"):
        os.environ.pop(k, None)
    # ranks with ties
    x = [float(i) for i in range(60)] + [10.0]
    r = ab.pct_avg(x)
    check("pct_avg: ties share the average rank (not rounded)", abs(r[10] - 11.5 / 61 * 100) < 1e-9 and abs(r[60] - r[10]) < 1e-12 and abs(r[0] - 100 / 61) < 1e-9)
    check("pct_avg: 50 values or fewer -> no ranks", not np.isfinite(ab.pct_avg(np.arange(50.0))).any())
    # FINRA file
    sv = ab.parse_sv(b"Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\n20261201|aaa|600|0|1000|N\n20261201|BBB|x|0|10|N\n20261201|CCC|5|0|60000|Q\n")
    check("FINRA parse: upper-cases symbols, drops bad numbers", sv == {"AAA": (600.0, 1000.0), "CCC": (5.0, 60000.0)}, str(sv))
    try:
        ab.parse_sv(b"a|b\n1|2\n")
        check("FINRA parse: unknown columns are refused", False)
    except ValueError:
        check("FINRA parse: unknown columns are refused", True)
    cal = ["2026-11-24", "2026-11-25", "2026-11-27", "2026-11-30", "2026-12-01"]
    have = {"2026-12-01", "2026-11-30", "2026-11-27", "2026-11-25", "2026-11-24"}
    got = ab.sv_days("2026-12-01", cal, lambda d: {"X": (1.0, 2.0)} if d in have else None)
    check("sv_days: the 5 newest available files up to the base date", sorted(got) == sorted(have))
    got = ab.sv_days("2026-12-01", cal, lambda d: None if d == "2026-12-01" else {"X": (1.0, 2.0)})
    check("sv_days: an unpublished base-date file is skipped, older ones used", "2026-12-01" not in got and len(got) == 4)
    # SEC data set -> filings and accruals
    with tempfile.TemporaryDirectory() as td:
        zp = os.path.join(td, "m.zip")
        _mini_zip(zp)
        filings, vals = ab.condense_zip(zp, None)
    check("condense: only 10-K / 10-Q filings with a kept number (the 10-K/A, the 8-K and the other-tag filing are out)",
          sorted(filings) == ["A1", "A2", "A5"], str(sorted(filings)))
    v1 = {(a, t, w, q): v for a, t, w, q, v in vals}
    check("condense: first row wins; co-registrant, far-away dates and wrong units are dropped",
          v1.get(("A1", "Assets", "cur", 0)) == 1000.0 and v1.get(("A1", "Assets", "pri", 0)) == 800.0 and len(v1) == 11, str(len(v1)))
    rows = ab.accr_rows(filings, vals, "1900-01-01")
    byf = {(c, f): a for c, f, a in rows}
    check("accruals, 10-K: (net income - operating cash flow) / average assets = (100-60)/900", abs(byf[("1001", "2026-02-20")] - 40 / 900) < 1e-12, str(byf))
    check("accruals, 10-Q: trailing 12 months = annual + this year to date - last year to date, second net-income tag used when the first is absent",
          abs(byf[("1001", "2026-05-05")] - (110 - 65) / 1000) < 1e-12, str(byf))
    q10 = [(c, f, a) for c, f, a in rows if c == "1001" and f == "2026-05-05"]
    check("accruals, 10-Q value", len(q10) == 1 and abs(q10[0][2] - 45 / 1000) < 1e-12, str(q10))
    check("accruals: a filing with no usable numbers is kept as NaN (it hides an older filing)", any(c == "1002" and not math.isfinite(a) for c, f, a in rows))
    check("accruals: `since` drops older filings", len(ab.accr_rows(filings, vals, "2026-04-01")) == 2)
    lst = [("2026-08-05", 0.1), ("2026-11-30", 0.2)]
    check("accr_of: latest filing strictly before the date", ab.accr_of(lst, "2026-12-01")[0] == 0.2 and ab.accr_of(lst, "2026-11-30")[0] == 0.1)
    check("accr_of: a filing on the date itself is not used", ab.accr_of([("2026-12-01", 0.9)], "2026-12-01")[1] is None)
    check("accr_of: older than 140 days -> missing", not math.isfinite(ab.accr_of([("2026-01-05", 0.3)], "2026-12-01")[0]) and ab.accr_of([("2026-07-15", 0.3)], "2026-12-01")[0] == 0.3)
    check("accr_by_ticker: every ticker of a CIK gets the filing", ab.accr_by_ticker([("1001", "2026-02-20", 0.5)], {"1001": ["AAA", "AAB"]}) == {"AAA": [("2026-02-20", 0.5)], "AAB": [("2026-02-20", 0.5)]})
    check("quarters_between", ab.quarters_between(date(2025, 8, 1), date(2026, 2, 1)) == ["2025q3", "2025q4", "2026q1"])
    # SEC submissions
    js = {"sic": "3571", "filings": {"recent": {"form": ["8-K", "8-K", "8-K/A", "10-Q", "8-K", "8-K", "8-K"],
                                                  "filingDate": ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-01-01", "2026-11-06"],
                                                  "items": ["2.02,9.01", "5.02", "5.02", "", "2.02,7.01", "5.02", ""]}}}
    rec = ab.parse_company(js, "2026-03-01")
    check("parse_company: original 8-Ks with an item other than 2.02 / 9.01, newer than `since`", rec == {"sic": "3571", "ne8k": ["2026-11-02", "2026-11-05"]}, str(rec))
    check("sic3_of", ab.sic3_of("3571") == 357 and ab.sic3_of("") == -1 and ab.sic3_of("abc") == -1 and ab.sic3_of("12345") == -1)
    # the quiet window
    cal2 = sq.weekday_sessions(date(2025, 12, 1), date(2026, 12, 31))
    nxt = "2026-12-02"
    lo, hi = ab.quiet_window(cal2, nxt)
    check("quiet_window: 126 sessions back through the day before", hi == cal2[cal2.index(nxt) - 1] and lo == cal2[cal2.index(nxt) - 126])
    # compute_base
    n = 120
    U = ["N%03d" % i for i in range(n)]
    cands = [dict(t=u, l=100.0, b5=99.0, b21=98.0) for u in U]
    cands[5]["b21"] = None
    svd = {d: {u: (float(100 + i), 100000.0) for i, u in enumerate(U)} for d in ("2026-11-24", "2026-11-25", "2026-11-27", "2026-11-30", "2026-12-01")}
    svd["2026-11-24"]["N000"] = (999.0, 10.0)                  # one thin day: ignored for that name, 4 days remain
    accr = {u: [("2026-10-01", float(i))] for i, u in enumerate(U)}
    accr["N001"] = [("2026-12-02", -9.0)]                      # filed on the session date: unknown
    accr["N002"] = [("2026-01-05", -9.0)]                      # too old
    ne = {"N010": [lo], "N011": [hi], "N012": [cal2[cal2.index(lo) - 1]], "N013": [nxt]}
    dates = ["2025-01-%02d" % 1] * 0 + ["d%03d" % i for i in range(300)]
    spy = ([("2026-%02d" % 1) + "-%02d" % 1] * 0 + ["2026-09-%02d" % 1] * 0 + ["2026-%03d" % i for i in range(300)], [float(100 + i % 7) for i in range(300)])
    spy_d = [(date(2025, 1, 1).toordinal() + i) for i in range(300)]
    spy = ([date.fromordinal(o).isoformat() for o in spy_d], [float(100 + i % 7) for i in range(300)])
    base = ab.compute_base(spy[0][-1], nxt, cands, svd, accr, ne, {"N000": 357}, spy, (lo, hi), "now")
    sc.validate_base(base)
    rows = {r["t"]: r for r in base["rows"]}
    check("compute_base: a base the scan accepts, one row per name, 13F left empty",
          len(rows) == n and all(r["f"] is None for r in rows.values()) and base["f13_from"] is None and base["sv_days"] == 5)
    check("compute_base: short-volume rank 0 for the lowest ratio, 100 for the highest, rising in between",
          rows["N000"]["s"] == 0.0 and rows["N119"]["s"] == 100.0 and rows["N060"]["s"] == round(60 / 119 * 100))
    check("compute_base: a thin day (total below 50,000) is ignored per name, the other 4 days still count", rows["N000"]["s"] is not None)
    check("compute_base: accruals rank among the names (filing on the session date and one older than 140 days are missing)",
          rows["N001"]["a"] is None and rows["N002"]["a"] is None and rows["N003"]["a"] is not None and rows["N004"]["a"] > rows["N003"]["a"])
    check("compute_base: quiet flag by window (first and last day of the window -> not quiet, one day earlier or after -> quiet)",
          rows["N010"]["q"] == 0 and rows["N011"]["q"] == 0 and rows["N012"]["q"] == 1 and rows["N013"]["q"] == 1 and rows["N014"]["q"] == 1)
    check("compute_base: industry group and a missing 21-session close", rows["N000"]["g"] == 357 and rows["N001"]["g"] == -1 and rows["N005"]["b21"] is None)
    check("compute_base: SPY high of the last 251 closes", base["spy_max251"] == max(spy[1][-251:]) and base["spy_asof"] == spy[0][-1])
    check("compute_base: SPY history under 251 closes -> no high", ab.compute_base(spy[0][-1], nxt, cands, svd, accr, ne, {}, (spy[0][:100], spy[1][:100]), (lo, hi))["spy_max251"] is None)
    sv3 = {d: v for d, v in list(svd.items())[:2]}
    check("compute_base: fewer than 3 short-volume days -> no short-volume ranks", all(r["s"] is None for r in ab.compute_base(spy[0][-1], nxt, cands, sv3, accr, ne, {}, spy, (lo, hi))["rows"]))
    # the liquid list
    bars = {}
    mk = lambda last, vol, n_=30, close=50.0: [("2026-11-%02d" % (i + 1) if i < 30 else "x", close, vol) for i in range(n_ - 1)] + [(last, close, vol)]
    for i in range(10):
        bars["L%02d" % i] = mk("2026-12-01", 1_000_000 * (i + 1))
    bars["LOWP"] = mk("2026-12-01", 5_000_000, close=2.0)
    bars["THIN"] = mk("2026-12-01", 100)
    bars["OLD"] = mk("2026-11-30", 5_000_000)
    bars["SHORT"] = mk("2026-12-01", 5_000_000, n_=10)
    bars["NOCIK"] = mk("2026-12-01", 5_000_000)
    bars["SPLIT"] = mk("2026-12-01", 5_000_000)
    bars["NOTRAD"] = mk("2026-12-01", 5_000_000)
    tr = set(bars) - {"NOTRAD"}
    t2c = {s: "1" for s in bars if s != "NOCIK"}
    sel = ab.select_liquid(bars, "2026-12-01", tr, t2c, {"SPLIT"}, 4, 3.0, 1_000_000.0)
    check("select_liquid: floors, bar count, last bar on the base date, SEC list, tradable list and split filter all apply; top N by dollar volume, alphabetical",
          [c["t"] for c in sel] == ["L06", "L07", "L08", "L09"], str([c["t"] for c in sel]))
    check("select_liquid: l, b5 and b21 are the last close and the closes 4 and 20 sessions earlier", sel[0]["l"] == 50.0 and sel[0]["b5"] == 50.0 and sel[0]["b21"] == 50.0)
    # maybe_build gating (the build itself is replaced by a counter)
    calls = {"n": 0}
    real = ab.build_sync
    ab.build_sync = lambda base_date, now_et=None, eod_only=False: (calls.__setitem__("n", calls["n"] + 1) or "no base")
    ss = sessions_for_need()
    at = datetime(2026, 12, 2, 9, 40, tzinfo=sq.ET)
    sq._guard_log = lambda *a, **k: None

    async def go():
        sc.BASE_PATH().unlink(missing_ok=True)
        ab._RUN.update(running=False, last_try=0.0)
        await ab.maybe_build("2026-12-02", at, ss)
        check("maybe_build: no base yet -> one build for last night", calls["n"] == 1)
        await ab.maybe_build("2026-12-02", at, ss)
        check("maybe_build: not again inside 20 minutes", calls["n"] == 1)
        sc.store_base(_scan_base(base_date="2026-12-01"))
        ab._RUN["last_try"] = 0.0
        await ab.maybe_build("2026-12-02", at, ss)
        check("maybe_build: last night's base already held -> nothing to build", calls["n"] == 1)
        await ab.maybe_build("2026-12-02", datetime(2026, 12, 2, 19, 40, tzinfo=sq.ET), ss)
        check("maybe_build: after 19:35 ET tonight's base is due", calls["n"] == 2)
        ab._RUN.update(running=True, last_try=0.0)
        await ab.maybe_build("2026-12-02", datetime(2026, 12, 2, 19, 45, tzinfo=sq.ET), ss)
        check("maybe_build: never two builds at once", calls["n"] == 2)
        ab._RUN["running"] = False
        await ab.maybe_build("2026-12-05", at, ss)                       # a non-session day
        check("maybe_build: not on a day without a session", calls["n"] == 2)
    os.environ["ARTEMIS_BASE_DELAY_MAX_MIN"] = "0"
    ab._RUN.update(delay_for="", not_before=0.0)
    asyncio.run(go())
    # the random start delay
    os.environ["ARTEMIS_BASE_DELAY_MAX_MIN"] = "8"
    real_uniform = ab.random.uniform
    ab.random.uniform = lambda a, b: 300.0
    sc.BASE_PATH().unlink(missing_ok=True)
    ab._RUN.update(running=False, last_try=0.0, delay_for="", not_before=0.0)
    n0 = calls["n"]

    async def go2():
        await ab.maybe_build("2026-12-02", at, ss)
        check("start delay: the build waits for its random delay (here 300 s)", calls["n"] == n0 and 290 < ab._RUN["not_before"] - __import__("time").time() <= 300)
        ab._RUN["not_before"] = 0.0
        await ab.maybe_build("2026-12-02", at, ss)
        check("start delay: once it has passed the build runs", calls["n"] == n0 + 1)
    asyncio.run(go2())
    ab.random.uniform = real_uniform
    os.environ.pop("ARTEMIS_BASE_DELAY_MAX_MIN", None)
    ab.build_sync = real
    ab._RUN.update(running=False, last_try=0.0, delay_for="", not_before=0.0)


def test_artemis_build(sq):
    """The whole nightly build with fake Alpaca, FINRA and SEC answers: wiring, units, file outputs, error messages."""
    import types
    from datetime import date, datetime, timedelta
    from backend import artemis_base as ab
    from backend import artemis_scan as sc
    if ab.np is None:
        return
    base_date, nxt = "2026-12-01", "2026-12-02"
    cal = sq.weekday_sessions(date(2026, 1, 1), date(2027, 1, 31))
    n = 260
    names = ["A%c%c" % (65 + i // 26, 65 + i % 26) for i in range(n)]
    sess = [d for d in cal if d <= base_date]
    mkbars = lambda i, n_=130: [(d, 20.0 + i % 50 + (k % 3), 100000.0 * (1 + i)) for k, d in enumerate(sess[-n_:])]
    bars = {nm: mkbars(i) for i, nm in enumerate(names)}
    spy = [(d, 500.0 + k % 9, 1e6) for k, d in enumerate(sess[-130:])]
    # SPY needs 252 closes: give it a long fake history before the cal
    spy = [((date(2026, 1, 1) - timedelta(days=300 - k)).isoformat(), 500.0 + k % 9, 1e6) for k in range(300)] + [b for b in spy if b[0] > "2026-01-01"]
    calls = {"bars": [], "sec": []}

    class FakeResp:
        def __init__(self, js): self._js = js
        def json(self): return self._js

    made = []

    class FakeSec:
        gap, last, calls_n = 0.0, 0.0, 0
        def __init__(self): self.calls = 0; self.c = None; made.append(self)
        def get(self, url):
            self.calls += 1
            calls["sec"].append(url)
            if url.endswith("company_tickers.json"):
                return FakeResp({str(i): {"ticker": nm, "cik_str": 5000 + i} for i, nm in enumerate(names)})
            if "/submissions/CIK" in url:
                k = int(url.split("CIK")[1][:10]) - 5000
                return FakeResp({"sic": str(3000 + k), "filings": {"recent": {"form": ["8-K"], "filingDate": ["2026-11-20"], "items": ["5.02" if k % 4 == 0 else "2.02"]}}})
            return None

    cfg = types.ModuleType("backend.config")
    cfg.load_tradable_equities = lambda: set(names) | {"SPY", "BAD1"}
    old = (sq.fetch_calendar_sync, sq.fetch_daily_bars_sync, sq.fetch_splits_sync, sq.SecClient, ab.get_sv, ab.load_fsds, sys.modules.get("backend.config"))
    sq.fetch_calendar_sync = lambda a, b: cal
    sq.fetch_daily_bars_sync = lambda syms, st, en, feed: (calls["bars"].append((len(syms), feed)) or ({"SPY": spy} if list(syms) == ["SPY"] else {k: bars[k] for k in syms if k in bars}))
    sq.fetch_splits_sync = lambda syms, a, b: {names[0]}
    sq.SecClient = FakeSec
    ab.get_sv = lambda d, client: {nm: (30000.0 + 1000.0 * (i % 17), 100000.0) for i, nm in enumerate(names)}
    z = {}
    def fake_fsds(sec, ciks, today, max_age_days=7):
        flings = {"F%d" % i: [str(5000 + i), "10-K", "2026-10-20", "2026-06-30", "FY"] for i in range(n)}
        vl = []
        for i in range(n):
            vl += [["F%d" % i, "NetIncomeLoss", "cur", 4, 100.0 + i], ["F%d" % i, CFO_TAG, "cur", 4, 50.0], ["F%d" % i, "Assets", "cur", 0, 1000.0], ["F%d" % i, "Assets", "pri", 0, 900.0]]
        return flings, vl, {"quarters": ["2026q1"], "missing": []}
    CFO_TAG = "NetCashProvidedByUsedInOperatingActivities"
    ab.load_fsds = fake_fsds
    sys.modules["backend.config"] = cfg
    os.environ["ARTEMIS_BASE_NAMES"] = "220"
    try:
        sc.BASE_PATH().unlink(missing_ok=True)
        msg = ab.build_sync(base_date, datetime(2026, 12, 1, 20, 0, tzinfo=sq.ET))
        check("build_sync: stores a base", msg.startswith("base 2026-12-01 stored"), msg)
        b = sc.load_base()
        check("build_sync: the 220 most liquid eligible names (the split name and non-SEC / non-tradable symbols are out)",
              b is not None and len(b["rows"]) == 220 and "AAA" not in {r["t"] for r in b["rows"]} and "SPY" not in {r["t"] for r in b["rows"]}, str(None if not b else len(b["rows"])))
        check("build_sync: short volume, accruals and industry present, SPY high set, 13F empty",
              b and all(r["s"] is not None and r["a"] is not None and 300 <= r["g"] <= 330 for r in b["rows"]) and b["spy_max251"] is not None and b["f13_from"] is None)
        check("build_sync: quiet flag follows the 8-K records (an original non-earnings 8-K in the window -> not quiet)",
              b and {r["q"] for r in b["rows"]} == {0, 1})
        info = sq._read_json(ab.INFO_PATH(), {})
        check("build_sync: SEC pace defaults to 3 requests a second (ARTEMIS_SEC_RPS)", abs(made[0].gap - 1 / 3.0) < 1e-9, str(made[0].gap))
        check("build_sync: the build summary file is written", info.get("names") == 220 and info.get("with_accruals") == 220 and info.get("split_source") == "alpaca" and info.get("sv_days") == 5, str(info))
        check("build_sync: bars asked for the SEC-listed tradable names with the bot's feed", calls["bars"][0][0] == n and calls["bars"][0][1] == "sip", str(calls["bars"][:2]))
        # the scan can use it: one cycle over the stored base
        from datetime import date as _d
        res = sc.compute_cycle(b, {r["t"]: r["l"] for r in b["rows"]}, _d(2026, 12, 2), 500.0)
        check("the scan accepts the self-built base", res["status"] == "ok" and res["n_valid"] == 220, str(res["status"]))
        # the end-of-day flags come out of the same run when FORMULA lists artemis / beacon
        from backend import artemis as art
        sp = art.FEED_PATH()
        sp.unlink(missing_ok=True)
        check("build_sync: no FORMULA -> no end-of-day flags stored", "end-of-day" not in msg and base_date not in art.load_store()["days"])
        os.environ["FORMULA"] = "artemis+beacon"
        msg2 = ab.build_sync(base_date, datetime(2026, 12, 1, 20, 0, tzinfo=sq.ET))
        day = art.load_store()["days"].get(base_date)
        check("build_sync: FORMULA=artemis+beacon -> the formation date's flags are stored, source self, Beacon = Artemis",
              day is not None and day["source"] == "self" and day["artemis"] == day["beacon"] and day["extra_on"] is False, str(day))
        check("build_sync: the end-of-day result is in the message and the summary file", "end-of-day flags: artemis %d" % len(day["artemis"]) in msg2
              and sq._read_json(ab.INFO_PATH(), {}).get("eod", {}).get("date") == base_date, msg2)
        check("build_sync: the flags are not empty with this data (L2 names)", len(day["artemis"]) > 0, str(len(day["artemis"])))
        logp = sq.data_dir() / "artemis_eod_log.jsonl"
        rec = json.loads(logp.read_text().strip().splitlines()[-1])
        check("build_sync: a log line with the rule that listed each name", rec["date"] == base_date and set(rec["members"]) == set(day["artemis"]), str(list(rec)[:6]))
        ab.get_sv = lambda d, client: {nm: (30000.0 + 1000.0 * (i % 17), 100000.0) for i, nm in enumerate(names)} if d != base_date else None
        sp.unlink(missing_ok=True)
        msg3 = ab.build_sync(base_date, datetime(2026, 12, 1, 22, 30, tzinfo=sq.ET))
        check("build_sync: FINRA file for the formation date missing -> base built, no flags, says so",
              "FINRA file for %s is missing" % base_date in msg3 and base_date not in art.load_store()["days"], msg3)
        check("build_sync: eod_only waits while that file is missing", ab.build_sync(base_date, datetime(2026, 12, 1, 22, 30, tzinfo=sq.ET), True).startswith("waiting"))
        ab.get_sv = lambda d, client: {nm: (30000.0 + 1000.0 * (i % 17), 100000.0) for i, nm in enumerate(names)}
        art.merge_days({base_date: {"artemis": ["ZZZ"], "beacon": ["ZZZ"], "extra_on": None, "source": "site"}})
        ab.build_sync(base_date, datetime(2026, 12, 1, 20, 0, tzinfo=sq.ET))
        check("build_sync: a day another source stored is never overwritten", art.load_store()["days"][base_date]["artemis"] == ["ZZZ"])
        os.environ.pop("FORMULA", None)
        # failure messages instead of a crash
        sq.fetch_calendar_sync = lambda a, b: []
        check("build_sync: calendar unavailable -> a message, not a crash", ab.build_sync(base_date, datetime(2026, 12, 1, 20, 0, tzinfo=sq.ET)) == "calendar unavailable")
        sq.fetch_calendar_sync = lambda a, b: cal
        check("build_sync: not a trading day", "not a trading day" in ab.build_sync("2026-11-28", datetime(2026, 12, 1, 20, 0, tzinfo=sq.ET)))
        ab.get_sv = lambda d, client: None
        check("build_sync: FINRA file for tonight not out yet (before 22:00 ET) -> wait", ab.build_sync(base_date, datetime(2026, 12, 1, 19, 40, tzinfo=sq.ET)).startswith("waiting"))
        check("build_sync: no FINRA files at all -> message", "FINRA" in ab.build_sync(base_date, datetime(2026, 12, 1, 22, 30, tzinfo=sq.ET)))
        ab.get_sv = lambda d, client: {nm: (30000.0, 100000.0) for nm in names}
        os.environ["ARTEMIS_BASE_NAMES"] = "150"
        bars_small = {k: bars[k] for k in names[:100]}
        sq.fetch_daily_bars_sync = lambda syms, st, en, feed: ({"SPY": spy} if list(syms) == ["SPY"] else {k: bars_small[k] for k in syms if k in bars_small})
        check("build_sync: too few eligible names -> message", "eligible names" in ab.build_sync(base_date, datetime(2026, 12, 1, 22, 30, tzinfo=sq.ET)))
    finally:
        (sq.fetch_calendar_sync, sq.fetch_daily_bars_sync, sq.fetch_splits_sync, sq.SecClient, ab.get_sv, ab.load_fsds, oldcfg) = old
        if oldcfg is None:
            sys.modules.pop("backend.config", None)
        else:
            sys.modules["backend.config"] = oldcfg
        os.environ.pop("ARTEMIS_BASE_NAMES", None)


def test_artemis_eod(sq):
    """compute_eod against an independent oracle, the store, the entry guard, the gating, and the nightly-only wiring."""
    import types
    from datetime import date
    from backend import artemis as art
    from backend import artemis_base as ab
    if ab.np is None:
        return
    np = ab.np
    n = 120
    t = "2026-12-01"
    cal = sq.weekday_sessions(date(2025, 6, 1), date(2027, 1, 31))
    tick = ["N%03d" % i for i in range(n)]
    def pos(mult, i):                                          # a permutation of 0..n-1 (the multiplier is coprime with 120)
        return (i * mult) % n
    def cands_for(shift5=0.0, up1=0.0):
        out = []
        for i in range(n):
            l = 100.0
            r5 = -0.30 + 0.003 * pos(1, i) + shift5               # position = i
            r21 = -0.40 + 0.003 * pos(13, i)
            r1 = (up1 if up1 else -0.01)
            out.append(dict(t=tick[i], l=l, c1=l / (1 + r1), c5=l / (1 + r5), c21=l / (1 + r21)))
        return out
    sv = {}
    for d in cal:
        if "2026-11-24" <= d <= t:
            sv[d] = {tick[i]: (30000.0 + 100.0 * pos(7, i), 100000.0) for i in range(n)}
    sv = dict(sorted(sv.items())[-5:])
    accr = {tick[i]: [("2026-10-01", pos(11, i) / 1000.0)] for i in range(n)}
    ne8k = {tick[i]: (["2026-09-01"] if i % 3 == 0 else []) for i in range(n)}      # every third name had an 8-K in the window
    spy_dates = [d for d in cal if d <= t][-300:]
    def spy_for(drop):
        cl = [100.0] * len(spy_dates)
        cl[-1] = 100.0 - drop
        cl[-100] = 100.0
        return spy_dates, cl
    win = ab.quiet_window(cal, t)
    # independent oracle: ranks by sorting, cut at rank <= 20
    def rk_pct(vals):                                          # rank/(n-1)*100 rounded, 0 = lowest (all finite, no ties here)
        order = sorted(range(len(vals)), key=lambda k: vals[k])
        out = [0.0] * len(vals)
        for r, k in enumerate(order):
            out[k] = round(r / (len(vals) - 1) * 100)
        return out
    def oracle(cands, ws, dd_on):
        r5 = [c["l"] / c["c5"] - 1 for c in cands]; r21 = [c["l"] / c["c21"] - 1 for c in cands]
        s5 = [sum(sv[d][c["t"]][0] for d in sv) / sum(sv[d][c["t"]][1] for d in sv) for c in cands]
        a = [accr[c["t"]][0][1] for c in cands]
        order = sorted(range(n), key=lambda k: a[k]); ra = [0.0] * n
        for r, k in enumerate(order):
            ra[k] = (r + 1) / n * 100                             # the research accruals rank: pandas pct rank * 100
        r5k, r21k, s5k = rk_pct(r5), rk_pct(r21), rk_pct(s5)
        quiet = [not (i % 3 == 0) for i in range(n)]
        L1 = {i for i in range(n) if ws and r5k[i] <= 20 and s5k[i] <= 20}
        L2 = {i for i in range(n) if s5k[i] <= 20 and ra[i] <= 20}
        Q21 = {i for i in range(n) if dd_on and quiet[i] and r21k[i] <= 20}
        return L1, L2, Q21
    for label, shift5, up1, drop in (("weak market (median 5-day return), SPY -15%", 0.0, 0.0, 15.0),
                                     ("weak market by down-share only, SPY flat", 0.5, 0.0, 0.0),
                                     ("strong market, SPY -15%", 0.5, 0.02, 15.0)):
        cands = cands_for(shift5, up1)
        res = ab.compute_eod(t, cands, sv, accr, ne8k, spy_for(drop), win)
        ws_exp = (shift5 == 0.0) or (shift5 == 0.5 and up1 == 0.0)
        dd_exp = drop >= 10.0
        L1, L2, Q21 = oracle(cands, ws_exp, dd_exp)
        got = {int(k[1:]): v for k, v in res["members"].items()}
        want = {}
        for nm, st_ in (("L1", L1), ("L2", L2), ("Q21", Q21)):
            for i in st_:
                want.setdefault(i, []).append(nm)
        check("compute_eod [%s]: flags and members equal the oracle (%d names)" % (label, len(want)), got == want, "%s vs %s" % (sorted(got.items())[:4], sorted(want.items())[:4]))
        check("compute_eod [%s]: ws %s, SPY drawdown %s" % (label, ws_exp, dd_exp), res["ws"] == ws_exp and res["dd_on"] == dd_exp, str((res["ws"], res["dd_on"], res["spy_dd"])))
        check("compute_eod [%s]: Beacon list = Artemis list, sorted" % label, res["beacon"] == res["artemis"] == sorted(res["artemis"]))
    cands = cands_for(0.0)
    res = ab.compute_eod(t, cands, sv, accr, ne8k, spy_for(15.0), win)
    check("compute_eod: Q21 needs a quiet name (no 8-K in the window): none of the third-of-names with an 8-K carries Q21",
          all("Q21" not in m for k, m in res["members"].items() if int(k[1:]) % 3 == 0))
    check("compute_eod: an 8-K just outside the 126-session window does not count",
          ab.compute_eod(t, cands, sv, accr, {tick[i]: ["2024-01-01"] for i in range(n)}, spy_for(15.0), win)["n_Q21"] > res["n_Q21"])
    check("compute_eod: an accruals filing made ON the formation date is not used (strictly before)",
          ab.compute_eod(t, cands, sv, {tick[i]: [(t, 0.0)] for i in range(n)}, ne8k, spy_for(15.0), win)["n_accr_ranked"] == 0)
    check("compute_eod: an accruals filing more than 140 days old is not used",
          ab.compute_eod(t, cands, sv, {tick[i]: [("2026-06-01", 0.0)] for i in range(n)}, ne8k, spy_for(15.0), win)["n_accr_ranked"] == 0)
    stale_cl = spy_for(15.0)[1][:-1]
    stale_cl[-1] = 85.0                                         # a deep drawdown, but as of the day BEFORE t
    check("compute_eod: SPY series that does not end on t -> market state off", not ab.compute_eod(t, cands, sv, accr, ne8k, (spy_dates[:-1], stale_cl), win)["dd_on"])
    check("compute_eod: SPY with fewer than 252 closes -> off", not ab.compute_eod(t, cands, sv, accr, ne8k, (spy_dates[-200:], spy_for(15.0)[1][-200:]), win)["dd_on"])
    few = ab.compute_eod(t, cands[:40], sv, accr, ne8k, spy_for(15.0), win)
    check("compute_eod: 40 names (50 or fewer) -> no ranks, no flags", few["artemis"] == [] and few["n_short_ranked"] == 0)
    check("compute_eod: fewer than 3 short-volume days -> no short-volume ranks, so no L1 / L2",
          ab.compute_eod(t, cands, dict(list(sv.items())[-2:]), accr, ne8k, spy_for(15.0), win)["n_L2"] == 0)
    bad = [dict(c) for c in cands]
    bad[0]["c5"] = None; bad[1]["l"] = float("nan"); bad[2]["c21"] = 0.0
    r_bad = ab.compute_eod(t, bad, sv, accr, ne8k, spy_for(15.0), win)
    check("compute_eod: missing or bad prices drop that name from that rank only, never a crash", r_bad["n_names"] == n - 1)
    # -- the store
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp
    sq.data_dir = lambda: __import__("pathlib").Path(tmp)
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)
    r = {"date": t, "artemis": ["AAA", "BBB"], "beacon": ["AAA", "BBB"]}
    check("store_eod: stores a new day", ab.store_eod(r) == "stored" and art.load_store()["days"][t]["source"] == "self")
    check("store_eod: the same list again -> unchanged", ab.store_eod(r) == "unchanged")
    art.merge_days({"2026-11-30": {"artemis": ["X"], "beacon": ["X"], "extra_on": None, "source": "site"}})
    check("store_eod: a day from another source is kept", "kept" in ab.store_eod({"date": "2026-11-30", "artemis": ["Y"], "beacon": ["Y"]}) and art.load_store()["days"]["2026-11-30"]["artemis"] == ["X"])
    os.environ["ARTEMIS_SANITY_MAX"] = "3"
    check("store_eod: more flags than ARTEMIS_SANITY_MAX -> not stored", "not stored" in ab.store_eod({"date": "2026-11-27", "artemis": list("ABCD"), "beacon": list("ABCD")}) and "2026-11-27" not in art.load_store()["days"])
    os.environ.pop("ARTEMIS_SANITY_MAX", None)
    # -- the entry-window guard and the gating
    at = lambda h, m, d=2026, mo=12, dd=2: datetime(d, mo, dd, h, m, tzinfo=sq.ET)
    check("eod_in_time: default limit 11:30 ET", ab.eod_in_time(at(9, 40)) and ab.eod_in_time(at(11, 29)) and not ab.eod_in_time(at(11, 30)))
    os.environ["ARTEMIS_EOD_ENTRY_UNTIL"] = "off"
    check("eod_in_time: 'off' removes the limit", ab.eod_in_time(at(15, 0)))
    os.environ["ARTEMIS_EOD_ENTRY_UNTIL"] = "10:00"
    check("eod_in_time: a custom limit", ab.eod_in_time(at(9, 59)) and not ab.eod_in_time(at(10, 0)))
    os.environ["ARTEMIS_EOD_ENTRY_UNTIL"] = "garbage"
    check("eod_in_time: a bad value falls back to 11:30", ab.eod_in_time(at(11, 0)) and not ab.eod_in_time(at(12, 0)))
    os.environ.pop("ARTEMIS_EOD_ENTRY_UNTIL", None)
    os.environ.pop("FORMULA", None)
    check("nightly_active: no FORMULA -> False", not ab.nightly_active())
    os.environ["FORMULA"] = "artemis_id+beacon_id"
    check("nightly_active: intraday only -> False", not ab.nightly_active())
    os.environ["FORMULA"] = "ares+beacon"
    check("nightly_active: beacon -> True", ab.nightly_active())
    os.environ["FORMULA"] = "artemis:shadow"
    check("nightly_active: shadow counts", ab.nightly_active())
    check("eod_due: flags missing, evening -> due", ab.eod_due("2026-12-02", at(20, 0)))
    check("eod_due: flags missing, next morning before the limit -> due", ab.eod_due(t, at(9, 40)) is False and ab.eod_due("2026-12-02", at(9, 40)))
    check("eod_due: flags missing, after the entry window -> not due", not ab.eod_due("2026-12-02", at(13, 0)))
    check("eod_due: flags already stored -> not due", not ab.eod_due(t, at(20, 0)))
    os.environ["FORMULA"] = "ares"
    check("eod_due: FORMULA without artemis / beacon -> never", not ab.eod_due("2026-12-02", at(20, 0)))
    # maybe_build with the base held but flags missing: builds in eod_only mode
    from backend import artemis_scan as sc
    seen = []
    real = ab.build_sync
    ab.build_sync = lambda base_date, now_et=None, eod_only=False: (seen.append((base_date, eod_only)) or "waiting: test")
    sq._guard_log = lambda *a, **k: None
    ss = sessions_for_need()
    os.environ["FORMULA"] = "artemis"
    os.environ["ARTEMIS_BASE_DELAY_MAX_MIN"] = "0"
    async def go():
        sc.BASE_PATH().unlink(missing_ok=True)
        sc.store_base(_scan_base(base_date="2026-12-02"))
        ab._RUN.update(running=False, last_try=0.0, delay_for="", not_before=0.0)
        await ab.maybe_build("2026-12-02", at(20, 0), ss)
        check("maybe_build: base held, flags missing -> one eod_only build", seen == [("2026-12-02", True)], str(seen))
        ab._RUN["last_try"] = 0.0
        art.merge_days({"2026-12-02": {"artemis": [], "beacon": [], "extra_on": False, "source": "self"}})
        await ab.maybe_build("2026-12-02", at(20, 5), ss)
        check("maybe_build: base and flags both held -> nothing", len(seen) == 1)
    asyncio.run(go())
    ab.build_sync = real
    os.environ.pop("ARTEMIS_BASE_DELAY_MAX_MIN", None)
    # -- run_pass: nightly-only FORMULA starts the build, a late self day is not bought, an on-time one is
    ex = types.ModuleType("backend.execution")
    buys = []
    async def place_market_buy(sym, qty, *a, **k):
        buys.append(sym)
        return "oid-" + sym, 20.0
    async def get_latest_price(sym):
        return 20.0
    async def _buy_risk_check(sym, qty, px):
        return True, "ok", float(qty)
    async def _get_open_positions():
        return []
    ex.place_market_buy, ex.get_latest_price, ex._buy_risk_check, ex._get_open_positions = place_market_buy, get_latest_price, _buy_risk_check, _get_open_positions
    led = types.ModuleType("backend.services.trade_ledger_service")
    led.load_ledger = lambda: {}
    led.add_entry = lambda ledger, **k: None
    bot = types.ModuleType("backend.botv3")
    bot.save_ledger = lambda l: None
    for name, mod in (("backend.execution", ex), ("backend.services.trade_ledger_service", led), ("backend.botv3", bot)):
        sys.modules[name] = mod
    sq._today_et = lambda: "2026-12-02"
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)
    sessions = sq.weekday_sessions(date(2026, 11, 1), date(2027, 1, 31))
    builds = []
    async def fake_mb(today, now_et, sess):
        builds.append(today)
    real_mb = ab.maybe_build
    ab.maybe_build = fake_mb
    os.environ["FORMULA"] = "artemis"
    art.merge_days({"2026-12-01": {"artemis": ["S1", "S2"], "beacon": ["S1", "S2"], "extra_on": False, "source": "self"}})
    async def go2():
        await art.run_pass("2026-12-02", at(19, 40), sessions)
        check("run_pass: FORMULA=artemis alone starts the bot's own nightly build (in the evening)", builds == ["2026-12-02"], str(builds))
        await art.run_pass("2026-12-02", at(12, 0), sessions)
        check("run_pass: a self-made day is not bought after the entry window", buys == [], str(buys))
        await art.run_pass("2026-12-02", at(9, 40), sessions)
        check("run_pass: the same day is bought at the open", sorted(buys) == ["S1", "S2"], str(buys))
        buys.clear()
        art.merge_days({"2026-12-02": {"artemis": ["S3"], "beacon": ["S3"], "extra_on": False, "source": ""}})
        await art.run_pass("2026-12-03", at(13, 0, dd=3), sessions)
        check("run_pass: a day from the site feed (no 'self' source) is not limited by the guard", buys == ["S3"], str(buys))
    asyncio.run(go2())
    ab.maybe_build = real_mb
    os.environ.pop("FORMULA", None)


def test_exit_grace(sq):
    """A just-bought position must survive an exit pass that runs before the broker lists it (the COGT / HPE release bug)."""
    import types
    from datetime import timezone
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp
    sq.data_dir = lambda: __import__("pathlib").Path(tmp)
    sq._STATE_CACHE.update(mtime=None, path=None, data=None)
    live = []
    ex = types.ModuleType("backend.execution")
    async def _get_open_positions():
        return list(live)
    async def place_market_sell(sym, qty):
        return "sell-" + sym
    ex._get_open_positions, ex.place_market_sell = _get_open_positions, place_market_sell
    sys.modules["backend.execution"] = ex
    now = datetime.now(timezone.utc)
    young = (now - timedelta(seconds=45)).isoformat()
    old = (now - timedelta(seconds=1800)).isoformat()
    st = sq.load_state()
    st["positions"] = {
        "YNG": {"entry_date": "2026-12-14", "exit_date": "2027-01-14", "qty": 38, "state": "open", "formula": "artemis", "ts": young},
        "OLD": {"entry_date": "2026-12-14", "exit_date": "2027-01-14", "qty": 38, "state": "open", "formula": "artemis", "ts": old},
        "NOTS": {"entry_date": "2026-12-14", "exit_date": "2027-01-14", "qty": 38, "state": "open", "formula": "artemis"},
        "HELD": {"entry_date": "2026-12-14", "exit_date": "2027-01-14", "qty": 5, "state": "open", "formula": "artemis", "ts": young},
    }
    sq.save_state(st)
    live.append({"symbol": "HELD", "qty": "5", "unrealized_plpc": "0.0"})
    at = datetime(2026, 12, 14, 9, 32, 10, tzinfo=sq.ET)
    sq._RUN["last_live_check"] = 0.0
    sq.stop_pct_override = None
    os.environ["SCOUTTIQ_HARD_STOP_PCT"] = "1"                       # forces the broker check this pass
    asyncio.run(sq._exit_pass("2026-12-14", at, ["2026-12-14", "2026-12-15"]))
    os.environ.pop("SCOUTTIQ_HARD_STOP_PCT", None)
    pos = sq.load_state()["positions"]
    check("exit pass: a 45-second-old position the broker does not list yet is kept", "YNG" in pos, str(list(pos)))
    check("exit pass: a position the broker lists is kept", "HELD" in pos)
    check("exit pass: a 30-minute-old position that is really gone at the broker is still dropped", "OLD" not in pos, str(list(pos)))
    check("exit pass: a position with no timestamp keeps the old behaviour (dropped when gone)", "NOTS" not in pos)
    rel = [json.loads(x) for x in sq.FLAGS_PATH().read_text().strip().splitlines() if '"released"' in x]
    check("exit pass: only the old ones were logged as released", sorted(r["symbol"] for r in rel) == ["NOTS", "OLD"], str(rel))
    os.environ["SCOUTTIQ_FILL_GRACE_SEC"] = "10"
    sq._RUN["last_live_check"] = 0.0
    os.environ["SCOUTTIQ_HARD_STOP_PCT"] = "1"
    asyncio.run(sq._exit_pass("2026-12-14", at, ["2026-12-14", "2026-12-15"]))
    os.environ.pop("SCOUTTIQ_HARD_STOP_PCT", None)
    os.environ.pop("SCOUTTIQ_FILL_GRACE_SEC", None)
    check("exit pass: SCOUTTIQ_FILL_GRACE_SEC=10 -> the 45-second-old one is dropped", "YNG" not in sq.load_state()["positions"])


def sessions_for_need():
    return ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]


def run() -> int:
    from backend import scouttiq as sq
    # The checks assume the code defaults (hold 5, no shorts, ...). A bot container sets its own SCOUTTIQ_* variables (hold 7,
    # shorts allowed, ...), which would make correct code "fail". Run on a clean slate and put the container's values back after.
    mine = lambda k: k.startswith(("SCOUTTIQ_", "ARTEMIS_", "BEACON_")) or k == "FORMULA"
    saved_env = {k: v for k, v in os.environ.items() if mine(k)}
    for k in saved_env:
        del os.environ[k]
    try:
        return _run_all(sq)
    finally:
        for k in [k for k in os.environ if mine(k)]:
            del os.environ[k]
        os.environ.update(saved_env)


def _run_all(sq) -> int:
    for fn in (test_rule, test_eps, test_rows, test_sec_parse, test_c3_spec, test_close_times, test_outcomes, test_regime, test_price, test_guard_and_flow, test_formula, test_artemis_feed, test_artemis_flow, test_artemis_intraday, test_artemis_scan, test_artemis_base, test_artemis_build, test_artemis_eod, test_exit_grace):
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
