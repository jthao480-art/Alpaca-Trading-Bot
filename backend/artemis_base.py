"""Nightly base for the intraday Artemis / Beacon scan, built by the bot ITSELF from public data (no website, no research PC).

What the scan needs overnight (see artemis_scan.validate_base): per liquid name the last close, the close 4 and 20 sessions earlier,
a short-volume rank, an accruals rank, a quiet flag, a 3-digit industry group, plus SPY's 251-day high. This module builds all of it:

  prices, SPY        Alpaca daily bars (raw closes, SCOUTTIQ_BARS_FEED / ARTEMIS_BASE_FEED, default sip), the bot's own tradable list
  short volume       FINRA's public daily files (CNMSshvolYYYYMMDD.txt), last 5 trading days up to the base date
  accruals           SEC "Financial Statement Data Sets" (public zips, first-filed 10-K / 10-Q numbers)
  quiet, industry    SEC submissions service (public), one request per name
  13F                NOT built: the 13F input is left empty, so the third-party-holdings rule stays off (Beacon = Artemis), as it is today

Disclosed differences from the research base (it uses the research engine's cleaned snapshot, which the bot does not have):
  * the liquid list is the top ARTEMIS_BASE_NAMES (default 1100) names by 20-day dollar volume among SEC-listed names priced at least
    ARTEMIS_BASE_MIN_PRICE (default 3) with at least 21 sessions of bars, not the research engine's exact list;
  * accruals come from the latest quarterly SEC data set, so a filing made after the newest published set is not seen yet.

  ARTEMIS_BASE_SOURCE   self (default when ARTEMIS_BASE_URL is empty) | url (download the base from ARTEMIS_BASE_URL instead)
  ARTEMIS_BASE_NAMES    size of the liquid list (default 1100)
  ARTEMIS_BASE_MIN_PRICE / ARTEMIS_BASE_MIN_DV20   eligibility floors (default 3 and 1,000,000)
  ARTEMIS_BASE_FEED     Alpaca feed for the bars (default SCOUTTIQ_BARS_FEED, else sip)
  ARTEMIS_SEC_BUDGET_CALLS   SEC requests per build (default 4000)
  ARTEMIS_SEC_RPS       SEC requests per second during the build (default 3; the SEC allows 10 per address, and the bots may share one)
  ARTEMIS_BASE_DELAY_MAX_MIN   the build starts a random 0 to N minutes after it is due (default 8), so two bots do not hit the SEC together
  SEC_USER_AGENT        required by the SEC ("Name contact@email"), the same variable the Ares nightly build uses

The same nightly run also makes the END-OF-DAY flags (the `artemis` / `beacon` formulas of FORMULA): once the FINRA file for the session
is out, it scores that session's close with the same rules (L1, L2, Q21; R21 stays off without 13F) and stores the day in artemis_feed.json
(source "self"), so the bot buys the names at the next open and sells at the close of ARTEMIS_HOLD_SESSIONS later.
  ARTEMIS_EOD_ENTRY_UNTIL   latest ET time (default 11:30) at which a self-made day may still be bought; later it is skipped, never chased
                            ("off" turns the limit off)

  python -m backend.artemis_base build [YYYY-MM-DD] | status | selftest
"""
from __future__ import annotations

import asyncio
import bisect
import gzip
import io
import json
import logging
import math
import os
import random
import sys
import tempfile
import time as _time
import zipfile
import csv
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from backend import scouttiq as sq
from backend import artemis_scan as scan

try:
    import numpy as np
except Exception:
    np = None

logger = logging.getLogger(__name__)

FINRA_URL = "https://cdn.finra.org/equity/regsho/daily/CNMSshvol{d}.txt"
FSDS_URL = "https://www.sec.gov/files/dera/data/financial-statement-data-sets/{q}.zip"
SV_MIN_TOTAL = 50000
ACCR_AGE = 140
QUIET_N = 126
NE_EXCLUDE = {"2.02", "9.01"}
SHS = "WeightedAverageNumberOfDilutedSharesOutstanding"
NI = ("NetIncomeLoss", "ProfitLoss")
CFO = "NetCashProvidedByUsedInOperatingActivities"
_REV = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet")
_COGS = ("CostOfRevenue", "CostOfGoodsAndServicesSold")
_LTD = ("LongTermDebtNoncurrent", "LongTermDebt")
# every tag the research builder keeps: a filing counts as "known" if any of them survives the filters (it can then shadow an older filing)
KEEP = set(_REV + _COGS + NI + _LTD) | {"GrossProfit", "OperatingIncomeLoss", "Assets", "Liabilities", "AssetsCurrent", "LiabilitiesCurrent", CFO,
                                        "PaymentsToAcquirePropertyPlantAndEquipment", SHS}
VALUE_TAGS = set(NI) | {CFO, "Assets"}                 # the only values the accruals need
NAN = float("nan")
INFO_PATH = lambda: sq.data_dir() / "artemis_base_info.json"
SEC_PATH = lambda: sq.data_dir() / "artemis_sec.json"
FSDS_DIR = lambda: sq.data_dir() / "artemis_fsds"
FINRA_DIR = lambda: sq.data_dir() / "artemis_finra"
_RUN: dict[str, Any] = {"running": False, "last_try": 0.0, "day": "", "delay_for": "", "not_before": 0.0}


def source() -> str:
    s = sq._env("ARTEMIS_BASE_SOURCE", "").strip().lower()
    if s in ("self", "url"):
        return s
    return "url" if sq._env("ARTEMIS_BASE_URL", "") else "self"


def _fin(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


# ───────────────────────────── ranks ─────────────────────────────
def pct_avg(x):
    """pandas rank(pct=True) * 100: ties share the average rank, not rounded; needs more than 50 finite values."""
    x = np.asarray(x, float)
    m = np.isfinite(x)
    out = np.full(len(x), np.nan)
    if m.sum() > 50:
        v = x[m]
        _, inv, cnt = np.unique(v, return_inverse=True, return_counts=True)
        avg = np.cumsum(cnt) - (cnt - 1) / 2.0
        out[m] = avg[inv] / len(v) * 100.0
    return out


# ───────────────────────────── FINRA short volume ─────────────────────────────
def parse_sv(raw: bytes) -> dict:
    """{SYMBOL: (short, total)} from one FINRA daily file (pipe separated, header row)."""
    lines = raw.decode("utf-8", errors="replace").splitlines()
    out: dict = {}
    if not lines:
        return out
    rd = csv.reader(lines, delimiter="|", quoting=csv.QUOTE_NONE)
    head = [h.strip().lower().replace(" ", "") for h in next(rd)]
    try:
        ci = {k: head.index(k) for k in ("symbol", "shortvolume", "totalvolume")}
    except ValueError:
        raise ValueError("FINRA file columns not recognised: %s" % head)
    for r in rd:
        if len(r) <= max(ci.values()):
            continue
        try:
            out[r[ci["symbol"]].strip().upper()] = (float(r[ci["shortvolume"]]), float(r[ci["totalvolume"]]))
        except ValueError:
            continue
    return out


def get_sv(day: str, client) -> Optional[dict]:
    """One FINRA file, cached on disk (raw text, gzip). None when the file is not published (holiday, or not out yet)."""
    p = FINRA_DIR() / ("%s.txt.gz" % day)
    if p.exists():
        try:
            return parse_sv(gzip.decompress(p.read_bytes()))
        except Exception:
            p.unlink(missing_ok=True)
    r = client.get(FINRA_URL.format(d=day.replace("-", "")))
    if r.status_code != 200 or not r.content:
        return None
    try:
        out = parse_sv(r.content)
    except ValueError:
        return None
    if not out:
        return None
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(gzip.compress(r.content))
    return out


def sv_days(base_date: str, sessions: list[str], getter) -> dict:
    """The 5 newest available files walking back from base_date (at most 14 calendar days), {iso date: {SYM: (short,total)}}."""
    ss = set(sessions)
    out: dict = {}
    x = date.fromisoformat(base_date)
    got = guard = 0
    while got < 5 and guard < 14:
        iso = x.isoformat()
        if iso in ss:
            v = getter(iso)
            if v is not None:
                out[iso] = v
                got += 1
        x -= timedelta(days=1)
        guard += 1
    return out


# ───────────────────────────── SEC financial statement data sets → accruals ─────────────────────────────
def _d8(s: str) -> Optional[date]:
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except Exception:
        return None


def _tsv(z: zipfile.ZipFile, name: str):
    with z.open(name) as f:
        for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8", errors="replace", newline=""), delimiter="\t", quoting=csv.QUOTE_NONE):
            yield row


def condense_zip(path: str, ciks: Optional[set]) -> tuple[dict, list]:
    """One quarterly data-set zip -> (filings, vals).
    filings: {adsh: [cik, form, filed, period, fp]} for 10-K / 10-Q filings that have at least one kept number;
    vals:    [[adsh, tag, which, qtrs, value]] for net income, operating cash flow and assets only.
    Same filters as the research builder: whole-company rows (no co-registrant, no segment), the filing's own period (which=cur)
    or the same period a year earlier (which=pri, 350 to 380 days), quarters 0 to 4, USD (shares for the share count), first row wins."""
    z = zipfile.ZipFile(path)
    names = {n.lower(): n for n in z.namelist()}
    if "sub.txt" not in names or "num.txt" not in names:
        raise ValueError("sub.txt or num.txt missing in %s" % os.path.basename(path))
    sub: dict = {}
    for r in _tsv(z, names["sub.txt"]):
        form = (r.get("form") or "").strip()
        if form not in ("10-K", "10-Q"):
            continue
        cik = (r.get("cik") or "").strip().lstrip("0")
        if ciks is not None and cik not in ciks:
            continue
        per, fil = _d8((r.get("period") or "").strip()), _d8((r.get("filed") or "").strip())
        if per is None or fil is None:
            continue
        sub[r["adsh"]] = (cik, form, fil, per, (r.get("fp") or "").strip())
    known: dict = {}                      # insertion order = first surviving row, as in the research builder (it decides ties between 10-Ks of one period)
    seen: dict = {}
    for r in _tsv(z, names["num.txt"]):
        a = r.get("adsh")
        if a not in sub or (r.get("coreg") or "").strip() or (r.get("segments") or "").strip():
            continue
        tag = (r.get("tag") or "").strip()
        if tag not in KEEP:
            continue
        dd = _d8((r.get("ddate") or "").strip())
        v = (r.get("value") or "").strip()
        if dd is None or v == "":
            continue
        gap = (sub[a][3] - dd).days
        if not (gap == 0 or 350 <= gap <= 380):
            continue
        try:
            val = float(v)
        except ValueError:
            continue
        uom = (r.get("uom") or "").strip()
        if (uom != "shares") if tag == SHS else (uom != "USD"):
            continue
        try:
            q = int(float((r.get("qtrs") or "").strip()))
        except ValueError:
            continue
        if q not in (0, 1, 2, 3, 4):
            continue
        known[a] = True
        key = (a, tag, "cur" if gap == 0 else "pri", q)
        if key not in seen:
            seen[key] = val
    filings = {a: [sub[a][0], sub[a][1], sub[a][2].isoformat(), sub[a][3].isoformat(), sub[a][4]] for a in known}
    vals = [[k[0], k[1], k[2], k[3], v] for k, v in seen.items() if k[1] in VALUE_TAGS]
    return filings, vals


def accr_rows(filings: dict, vals: list, since: str) -> list[tuple[str, str, float]]:
    """[(cik, filed, accruals)] for every filing filed on or after `since`. Accruals = (trailing-12-month net income - trailing-12-month
    operating cash flow) / average total assets. 10-K: the annual figure; 10-Q: the latest 10-K filed before it (period 60 to 300 days earlier)
    plus this year's year-to-date minus last year's. The same tag variant is used for all three numbers. A filing whose inputs are missing
    is kept with NaN (it still hides an older filing, as in the research builder)."""
    V: dict = {}
    for a, tag, w, q, v in vals:
        V.setdefault((a, tag, w, q), v)
    ok = math.isfinite
    recs: dict = {}
    ann: dict = {}
    ytd = {"Q1": 1, "Q2": 2, "Q3": 3}
    for a, (cik, form, filed, period, fp) in filings.items():
        q = 4 if form == "10-K" else ytd.get(fp)
        if q is None:
            continue
        cur = {"ni": [V.get((a, t, "cur", q), NAN) for t in NI], "cfo": [V.get((a, CFO, "cur", q), NAN)]}
        pri = {"ni": [V.get((a, t, "pri", q), NAN) for t in NI], "cfo": [V.get((a, CFO, "pri", q), NAN)]}
        pdt, fdt = date.fromisoformat(period), date.fromisoformat(filed)
        recs[a] = (cik, form, pdt, fdt, cur, pri)
        if form == "10-K":
            ann.setdefault(cik, []).append((pdt, fdt, cur))
    for c in ann:
        ann[c].sort(key=lambda x: x[0])
    out = []
    for a, (cik, form, pdt, fdt, cur, pri) in recs.items():
        if filings[a][2] < since:
            continue
        A, A0 = V.get((a, "Assets", "cur", 0), NAN), V.get((a, "Assets", "pri", 0), NAN)
        fy = None
        if form != "10-K":
            for (p, f, c) in ann.get(cik, ()):
                if f < fdt and 60 <= (pdt - p).days <= 300:
                    fy = c

        def ttm(k):
            for i in range(len(cur[k])):
                if form == "10-K":
                    if ok(cur[k][i]):
                        return cur[k][i]
                elif fy is not None and ok(fy[k][i]) and ok(cur[k][i]) and ok(pri[k][i]):
                    return fy[k][i] + cur[k][i] - pri[k][i]
            return NAN
        tni, tcfo = ttm("ni"), ttm("cfo")
        avg = (A + A0) / 2 if ok(A) and ok(A0) else NAN
        acc = (tni - tcfo) / avg if ok(tni) and ok(tcfo) and ok(avg) and avg > 0 else NAN
        out.append((cik, filings[a][2], float(acc)))
    return out


def accr_by_ticker(rows: list, cik2tickers: dict) -> dict:
    """{TICKER: [(filed, accruals)] sorted}"""
    out: dict = {}
    for ck, f, a in rows:
        for tk in cik2tickers.get(ck, ()):
            out.setdefault(tk, set()).add((f, a))
    return {tk: sorted(v) for tk, v in out.items()}


def accr_of(lst, d: str) -> tuple[float, Optional[str]]:
    """Accruals of the latest filing filed strictly before d, NaN when it is more than 140 days old or there is none."""
    if not lst:
        return NAN, None
    i = bisect.bisect_left([f for f, _ in lst], d) - 1
    if i < 0:
        return NAN, None
    f, a = lst[i]
    return (a if (date.fromisoformat(d) - date.fromisoformat(f)).days <= ACCR_AGE else NAN), f


def quarters_between(a: date, b: date) -> list[str]:
    out = []
    y, q = a.year, (a.month - 1) // 3 + 1
    yb, qb = b.year, (b.month - 1) // 3 + 1
    while (y, q) <= (yb, qb):
        out.append("%dq%d" % (y, q))
        q += 1
        if q == 5:
            y, q = y + 1, 1
    return out


def load_fsds(sec, ciks: set, today: date, max_age_days: int = 7) -> tuple[dict, list, dict]:
    """Merge the condensed quarters (downloading the missing ones; the two newest are refreshed weekly). -> (filings, vals, info)."""
    qs = quarters_between(today - timedelta(days=640), today)
    d = FSDS_DIR()
    d.mkdir(parents=True, exist_ok=True)
    filings: dict = {}
    vals: list = []
    info = {"quarters": [], "missing": []}
    for n, q in enumerate(qs):
        p = d / ("%s.json.gz" % q)
        stale = p.exists() and n >= len(qs) - 2 and (_time.time() - p.stat().st_mtime) > max_age_days * 86400
        if not p.exists() or stale:
            try:
                with tempfile.TemporaryDirectory() as td:
                    zp = os.path.join(td, q + ".zip")
                    ok = _download(sec, FSDS_URL.format(q=q), zp)
                    if ok:
                        f, v = condense_zip(zp, ciks)
                        tmp = p.with_suffix(".part")
                        tmp.write_bytes(gzip.compress(json.dumps({"filings": f, "vals": v}).encode("utf-8")))
                        os.replace(tmp, p)
                        logger.info("artemis base: SEC data set %s condensed (%d filings)", q, len(f))
            except Exception:
                logger.exception("artemis base: SEC data set %s failed", q)
        if p.exists():
            try:
                js = json.loads(gzip.decompress(p.read_bytes()))
                filings.update(js["filings"])
                vals.extend(js["vals"])
                info["quarters"].append(q)
                continue
            except Exception:
                logger.exception("artemis base: cached %s unreadable", q)
        info["missing"].append(q)
    return filings, vals, info


def _download(sec, url: str, dest: str) -> bool:
    """Stream a file with the SEC client's session (polite pacing, User-Agent). False when the file is not published (404)."""
    for attempt in range(3):
        try:
            wait = sec.gap - (_time.time() - sec.last)
            if wait > 0:
                _time.sleep(wait)
            sec.last = _time.time()
            with sec.c.stream("GET", url, timeout=180) as r:
                if r.status_code == 404:
                    return False
                if r.status_code != 200:
                    _time.sleep(5 * (attempt + 1))
                    continue
                with open(dest, "wb") as fh:
                    for chunk in r.iter_bytes(1 << 20):
                        fh.write(chunk)
            return True
        except Exception as exc:
            logger.warning("artemis base: download %s failed (%s)", url, exc)
            _time.sleep(5 * (attempt + 1))
    return False


# ───────────────────────────── SEC submissions → quiet flag and industry group ─────────────────────────────
def parse_company(js: dict, since: str) -> dict:
    """{"sic": "3571" or "", "ne8k": [filing dates >= since of original 8-Ks with an item other than 2.02 / 9.01]}"""
    rec = (js.get("filings") or {}).get("recent") or {}
    return {"sic": str(js.get("sic") or "").strip(), "ne8k": _ne8k(rec, since)}


def _ne8k(rec: dict, since: str) -> list[str]:
    forms, dates, items = rec.get("form") or [], rec.get("filingDate") or [], rec.get("items") or []
    out = []
    for i, f in enumerate(forms):
        if f != "8-K" or i >= len(dates) or dates[i] < since:
            continue
        its = {x.strip() for x in str(items[i] if i < len(items) else "").split(",") if x.strip()}
        if its - NE_EXCLUDE:
            out.append(dates[i])
    return sorted(set(out))


def refresh_sec(sec, ciks: list[str], today: date, budget: int) -> dict:
    """Refresh the per-company records (sic + recent non-earnings 8-K dates) in artemis_sec.json; never-fetched names first."""
    store = sq._read_json(SEC_PATH(), {})
    if not isinstance(store, dict):
        store = {}
    since = (today - timedelta(days=260)).isoformat()
    todo = sorted(ciks, key=lambda c: (store.get(c, {}).get("updated", ""), c))
    n = 0
    for cik in todo:
        if sec.calls >= budget:
            break
        r = sec.get("https://data.sec.gov/submissions/CIK%s.json" % sq._cik10(cik))
        if r is None:
            continue
        try:
            js = r.json()
            rec = parse_company(js, since)
            oldest = min((js.get("filings", {}).get("recent", {}).get("filingDate") or []), default="")
            files = (js.get("filings") or {}).get("files") or []
            if files and oldest and oldest > since and files[0].get("name"):         # a very busy filer: one older page
                rr = sec.get("https://data.sec.gov/submissions/" + files[0]["name"])
                if rr is not None:
                    rec["ne8k"] = sorted(set(rec["ne8k"]) | set(_ne8k(rr.json(), since)))
            rec["updated"] = today.isoformat()
            store[cik] = rec
            n += 1
        except Exception:
            logger.exception("artemis base: SEC record failed for CIK %s", cik)
        if n % 200 == 0:
            sq._write_json(SEC_PATH(), store)
    sq._write_json(SEC_PATH(), store)
    return store


def sic3_of(sic: str) -> int:
    s = (sic or "").strip()
    return int(s.zfill(4)[:3]) if s.isdigit() and 3 <= len(s) <= 4 else -1


# ───────────────────────────── the base (pure) ─────────────────────────────
def quiet_window(cal: list[str], next_date: str) -> tuple[str, str]:
    """(lo, hi): 126 sessions back through the session before next_date, both inclusive."""
    i = cal.index(next_date)
    return cal[max(0, i - QUIET_N)], cal[i - 1]


def short_ratio(U: list[str], sv: dict):
    """(5-day short-volume ratio per name, the days used): the newest 5 FINRA days, days with total volume under 50,000 ignored,
    at least 3 usable days per name."""
    days = sorted((x for x in sv if sv[x] is not None), reverse=True)[:5]
    s5 = np.full(len(U), np.nan)
    if len(days) >= 3:
        for i, t in enumerate(U):
            sh = to = 0.0
            c = 0
            for x in days:
                v = sv[x].get(t)
                if v and v[1] >= SV_MIN_TOTAL:
                    sh += v[0]
                    to += v[1]
                    c += 1
            if c >= 3 and to > 0:
                s5[i] = sh / to
    return s5, days


def compute_base(base_date: str, next_date: str, cands: list[dict], sv: dict, accr: dict, ne8k: dict, sic3: dict, spy: tuple,
                 window: tuple[str, str], now_iso: str = "") -> dict:
    """cands: liquid names in base-file order [{t, l, b5, b21}] (l = close of base_date, b5/b21 = the closes 4 and 20 sessions before it);
    sv: {iso date: {SYM: (short,total)}} (newest 5 used); accr: {TICKER: [(filed, accruals)]}; ne8k: {TICKER: [dates]}; sic3: {TICKER: int};
    spy: (dates, closes). Returns a base accepted by artemis_scan.validate_base."""
    n = len(cands)
    U = [c["t"].upper() for c in cands]
    s5, days = short_ratio(U, sv)
    s5rk = scan.pct_rank(s5)
    ac = np.array([accr_of(accr.get(t), next_date)[0] for t in U], float)
    acrk = pct_avg(ac)
    ds_, cl_ = spy
    k = bisect.bisect_right(ds_, base_date) - 1
    spy_max = float(max(cl_[k - 250:k + 1])) if k >= 250 else None
    spy_asof = ds_[k] if k >= 0 else None
    lo, hi = window
    rows = []
    for i, c in enumerate(cands):
        l, b5, b21 = c["l"], c["b5"], c.get("b21")
        if not (_fin(l) and l > 0 and _fin(b5) and b5 > 0):
            continue
        L = ne8k.get(U[i], [])
        j = bisect.bisect_left(L, lo)
        quiet = not (j < len(L) and L[j] <= hi)
        rows.append(dict(t=c["t"], l=round(float(l), 4), b5=round(float(b5), 4),
                         b21=round(float(b21), 4) if _fin(b21) and b21 > 0 else None,
                         s=None if not np.isfinite(s5rk[i]) else float(s5rk[i]),
                         a=None if not np.isfinite(acrk[i]) else round(float(acrk[i]), 4),
                         q=1 if quiet else 0, f=None, g=int(sic3.get(U[i], -1))))
    return dict(version=scan.VERSION_BASE, generated_at=now_iso, base_date=base_date, sv_asof=max(days) if days else None,
                sv_days=len(days), spy_max251=spy_max, spy_asof=spy_asof, f13_from=None, f13_to=None, rows=rows)


def select_liquid(bars: dict, base_date: str, tradable: set, t2c: dict, splits, names: int, min_price: float, min_dv20: float) -> list[dict]:
    """Names with a bar on base_date, at least 21 bars, price and dollar-volume floors, no recent split; the top `names` by 20-day dollar
    volume, in alphabetical order. bars: {sym: [(date, close, volume)]} sorted by date."""
    out = []
    for s, bs in bars.items():
        if s not in tradable or s not in t2c:
            continue
        bs = [b for b in bs if b[0] <= base_date]
        if len(bs) < 21 or bs[-1][0] != base_date:
            continue
        l = bs[-1][1]
        if l < min_price:
            continue
        dv = sum(c * v for _, c, v in bs[-20:]) / 20.0
        if dv < min_dv20:
            continue
        if (splits is not None and s in splits) or (splits is None and sq.split_heuristic(bs)):
            continue
        out.append({"t": s, "l": l, "b5": bs[-5][1], "b21": bs[-21][1], "dv20": dv,
                    "c1": bs[-2][1], "c5": bs[-6][1] if len(bs) >= 6 else None, "c21": bs[-22][1] if len(bs) >= 22 else None})
    out.sort(key=lambda c: -c["dv20"])
    out = out[:max(1, names)]
    out.sort(key=lambda c: c["t"])
    return out


# ───────────────────────────── the end-of-day flags (pure) ─────────────────────────────
def _ratio(l, c):
    """l / c - 1 where both are positive and finite, else nan."""
    out = np.full(len(l), np.nan)
    for i, (a, b) in enumerate(zip(l, c)):
        if _fin(a) and a > 0 and _fin(b) and b > 0:
            out[i] = a / b - 1.0
    return out


def compute_eod(t: str, cands: list[dict], sv: dict, accr: dict, ne8k: dict, spy: tuple, window: tuple[str, str]) -> dict:
    """The research end-of-day rules for the session t, scored on t's close (the bot buys at the next open).
    cands: liquid names [{t, l, c1, c5, c21}] where l is the close of t and c1/c5/c21 the closes 1, 5 and 21 sessions earlier;
    sv: {iso date: {SYM: (short,total)}} including t; accr: {TICKER: [(filed, accruals)]}; ne8k: {TICKER: [dates]};
    spy: (dates, closes); window: quiet_window(cal, t).
      L1  = 5-day return rank <= 20 & 5-day short-volume ratio rank <= 20 & weak market (WS)
      L2  = short-volume ratio rank <= 20 & accruals rank <= 20 (latest filing strictly before t, at most 140 days old)
      Q21 = 21-day return rank <= 20 & SPY at least 10% under its 252-day high & no non-earnings 8-K in the last 126 sessions
      ARTEMIS = L1 | L2 | Q21;  BEACON = ARTEMIS | R21, and R21 (13F holdings) is off, so Beacon equals Artemis.
    Ranks are percentiles, 0 = the lowest value; WS = share of names down on the day >= 0.80 or median 5-day return <= -3%.
    Rank cut 20 is applied to the same percentile ranks the research engine uses (>50 finite values, else no ranks)."""
    rows = [c for c in cands if _fin(c.get("l")) and c["l"] > 0]
    n = len(rows)
    U = [c["t"].upper() for c in rows]
    l = np.array([c["l"] for c in rows], float)
    r1 = _ratio(l, [c.get("c1") for c in rows])
    r5 = _ratio(l, [c.get("c5") for c in rows])
    r21 = _ratio(l, [c.get("c21") for c in rows])
    f1 = np.isfinite(r1)
    down = float((r1[f1] < 0).mean()) if f1.sum() > 50 else float("nan")
    f5 = np.isfinite(r5)
    med5 = float(np.median(r5[f5])) if f5.any() else float("nan")
    ws = bool((np.isfinite(down) and down >= scan.WS_DOWN) or (np.isfinite(med5) and med5 <= scan.WS_MED5))
    r5rk, r21rk = scan.pct_rank(r5), scan.pct_rank(r21)
    s5, days = short_ratio(U, sv)
    s5rk = scan.pct_rank(s5)
    ac = np.array([accr_of(accr.get(u), t)[0] for u in U], float)
    acrk = pct_avg(ac)
    ds_, cl_ = spy
    k = bisect.bisect_right(ds_, t) - 1
    dd = None
    if k >= 251 and ds_[k] == t:
        dd = float(cl_[k] / max(cl_[k - 251:k + 1]) - 1.0)
    dd_on = bool(dd is not None and dd <= scan.DD_CUT)
    lo, hi = window
    qt = np.zeros(n, bool)
    for i, u in enumerate(U):
        L = ne8k.get(u, [])
        j = bisect.bisect_left(L, lo)
        qt[i] = not (j < len(L) and L[j] <= hi)
    c = lambda x: np.isfinite(x) & (x <= scan.CUT)
    L1 = c(r5rk) & c(s5rk) & ws
    L2 = c(s5rk) & c(acrk)
    Q21 = c(r21rk) & dd_on & qt
    ART = L1 | L2 | Q21
    members = {}
    for i in np.flatnonzero(ART):
        members[rows[i]["t"]] = [nm for nm, a in (("L1", L1), ("L2", L2), ("Q21", Q21)) if a[i]]
    art = sorted(members)
    return dict(date=t, n_names=n, ws=ws, down_share=None if not np.isfinite(down) else round(down, 4),
                med5=None if not np.isfinite(med5) else round(med5, 5), spy_dd=None if dd is None else round(dd, 5), dd_on=dd_on,
                sv_days=len(days), n_short_ranked=int(np.isfinite(s5rk).sum()), n_accr_ranked=int(np.isfinite(acrk).sum()),
                n_L1=int(L1.sum()), n_L2=int(L2.sum()), n_Q21=int(Q21.sum()), artemis=art, beacon=list(art), members=members)


def nightly_active() -> bool:
    """True when FORMULA lists the end-of-day artemis and/or beacon (live or shadow)."""
    sp = sq.formula_spec()
    return bool(sp) and any(sp.get(f) in ("on", "shadow") for f in ("artemis", "beacon"))


def eod_until() -> Optional[tuple[int, int]]:
    """ARTEMIS_EOD_ENTRY_UNTIL as (hour, minute), None when switched off."""
    v = sq._env("ARTEMIS_EOD_ENTRY_UNTIL", "11:30").strip().lower()
    if v in ("off", "none", "no", "-"):
        return None
    try:
        h, m = v.split(":")[:2]
        return (int(h), int(m))
    except Exception:
        return (11, 30)


def eod_in_time(now_et: datetime) -> bool:
    lim = eod_until()
    return lim is None or (now_et.hour, now_et.minute) < lim


def store_eod(res: dict) -> str:
    """Put a day in the feed store (artemis_feed.json), never over a day another source wrote. Returns a short note."""
    from backend import artemis as art
    sane = art._cap("ARTEMIS_SANITY_MAX", 300)
    if len(res["beacon"]) > sane:
        return "%d flags is more than ARTEMIS_SANITY_MAX=%d, day not stored" % (len(res["beacon"]), sane)
    old = art.load_store()["days"].get(res["date"])
    if old and old.get("source") != "self":
        return "day already stored from another source (%s), kept" % (old.get("source") or "?")
    n, notes = art.merge_days({res["date"]: {"artemis": list(res["artemis"]), "beacon": list(res["beacon"]), "extra_on": False, "source": "self"}})
    return "stored" if n else ("; ".join(notes) if notes else "unchanged")


def log_eod(res: dict) -> None:
    """One line per formation date in artemis_eod_log.jsonl: the counts and which rule listed each name (for later outcome checks)."""
    try:
        p = sq.data_dir() / "artemis_eod_log.jsonl"
        rec = {k: v for k, v in res.items() if k not in ("beacon",)}
        rec["logged_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        logger.exception("could not write the EOD log")


# ───────────────────────────── the nightly job ─────────────────────────────
def build_sync(base_date: str, now_et: Optional[datetime] = None, eod_only: bool = False) -> str:
    """Build the base for base_date (blocking: run it in a thread), store it, return a one-line result. When FORMULA lists the end-of-day
    artemis / beacon it also scores base_date's close and stores those flags. eod_only: the base is already held, the flags are what is
    missing, so give up early while the FINRA file is still absent."""
    import httpx
    t0 = _time.time()
    now_et = now_et or datetime.now(sq.ET)
    today = now_et.date()
    cal = sq.fetch_calendar_sync((today - timedelta(days=300)).isoformat(), (today + timedelta(days=30)).isoformat())
    if not cal:
        return "calendar unavailable"
    if base_date not in cal:
        return "%s is not a trading day" % base_date
    nxt = next((s for s in cal if s > base_date), None)
    if nxt is None:
        return "no next session in the calendar"
    with httpx.Client(headers={"User-Agent": "Mozilla/5.0 (public FINRA files)"}, timeout=60, follow_redirects=True) as fc:
        sv = sv_days(base_date, cal, lambda d: get_sv(d, fc))
    if base_date not in sv and (now_et.hour, now_et.minute) < (22, 0) and base_date >= today.isoformat():
        return "waiting: FINRA file for %s not published yet" % base_date
    if len(sv) < 3:
        return "only %d FINRA files available (need 3)" % len(sv)
    if eod_only and base_date not in sv:
        return "waiting: FINRA file for %s not available" % base_date
    from backend import config
    tradable = {s for s in config.load_tradable_equities() if s.isalpha() and len(s) <= 5}
    sec = sq.SecClient()
    sec.gap = 1.0 / max(0.5, sq._env_f("ARTEMIS_SEC_RPS", 3.0))        # the SEC allows 10 requests a second per address; two bots and other jobs may share one
    r = sec.get("https://www.sec.gov/files/company_tickers.json")
    if r is None:
        return "could not load the SEC ticker map"
    t2c: dict = {}
    cik2t: dict = {}
    for v in r.json().values():
        tk, ck = str(v["ticker"]).upper(), str(v["cik_str"]).lstrip("0")
        t2c[tk] = ck
        cik2t.setdefault(ck, []).append(tk)
    feed = sq._env("ARTEMIS_BASE_FEED", "") or sq._env("SCOUTTIQ_BARS_FEED", "sip")
    end_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    start = (date.fromisoformat(base_date) - timedelta(days=60)).isoformat()
    bars = sq.fetch_daily_bars_sync(sorted(tradable & set(t2c)), start, end_ts, feed)
    spy_bars = sq.fetch_daily_bars_sync(["SPY"], (date.fromisoformat(base_date) - timedelta(days=430)).isoformat(), end_ts, feed).get("SPY") or []
    spy_bars = [b for b in spy_bars if b[0] <= base_date]
    if len(spy_bars) < 252:
        return "SPY history too short (%d bars)" % len(spy_bars)
    splits = sq.fetch_splits_sync(list(bars.keys()), (date.fromisoformat(base_date) - timedelta(days=35)).isoformat(), base_date)
    cands = select_liquid(bars, base_date, tradable, t2c, splits, sq._env_i("ARTEMIS_BASE_NAMES", 1100),
                          sq._env_f("ARTEMIS_BASE_MIN_PRICE", 3.0), sq._env_f("ARTEMIS_BASE_MIN_DV20", 1_000_000.0))
    if len(cands) < scan.MIN_BASE:
        return "only %d eligible names (need %d); check the bar feed" % (len(cands), scan.MIN_BASE)
    budget = sq._env_i("ARTEMIS_SEC_BUDGET_CALLS", 4000)
    store = refresh_sec(sec, sorted({t2c[c["t"]] for c in cands}), date.fromisoformat(base_date), budget)
    filings, vals, finfo = load_fsds(sec, set(cik2t), date.fromisoformat(base_date))
    arows = accr_rows(filings, vals, (date.fromisoformat(base_date) - timedelta(days=300)).isoformat())
    accr = accr_by_ticker(arows, cik2t)
    ne8k = {t: store.get(ck, {}).get("ne8k", []) for t, ck in t2c.items() if ck in store}
    sic3 = {t: sic3_of(store.get(ck, {}).get("sic", "")) for t, ck in t2c.items() if ck in store}
    window = quiet_window(cal, nxt)
    base = compute_base(base_date, nxt, cands, sv, accr, ne8k, sic3, ([b[0] for b in spy_bars], [b[1] for b in spy_bars]), window,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"))
    msg = scan.store_base(base, source="self")
    eod_note = ""
    eod_res = None
    if nightly_active():
        try:
            if base_date not in sv:
                eod_note = "no end-of-day flags: the FINRA file for %s is missing" % base_date
            else:
                eod_cands = [dict(t=c["t"], l=c["l"], c1=c.get("c1"), c5=c.get("c5"), c21=c.get("c21")) for c in cands]
                eod_res = compute_eod(base_date, eod_cands, sv, accr, ne8k, ([b[0] for b in spy_bars], [b[1] for b in spy_bars]),
                                      quiet_window(cal, base_date))
                eod_note = "end-of-day flags: artemis %d, beacon %d (%s)" % (len(eod_res["artemis"]), len(eod_res["beacon"]),
                                                                              store_eod(eod_res))
                log_eod(eod_res)
        except Exception as exc:
            logger.exception("end-of-day flags failed")
            eod_note = "end-of-day flags failed: %r" % (exc,)
    n_a = sum(1 for r2 in base["rows"] if r2["a"] is not None)
    n_s = sum(1 for r2 in base["rows"] if r2["s"] is not None)
    n_g = sum(1 for r2 in base["rows"] if r2["g"] >= 0)
    n_sec = sum(1 for c in cands if t2c[c["t"]] in store)
    info = dict(base_date=base_date, names=len(base["rows"]), with_short_volume=n_s, with_accruals=n_a, with_industry=n_g, with_sec_record=n_sec,
                quiet=sum(1 for r2 in base["rows"] if r2["q"]), sv_days=base["sv_days"], sv_asof=base["sv_asof"], fsds=finfo,
                accr_latest_filed=max((x[1] for x in arows), default=None), sec_calls=sec.calls, feed=feed,
                split_source="alpaca" if splits is not None else "heuristic", seconds=round(_time.time() - t0, 1),
                eod=None if eod_res is None else {k: v for k, v in eod_res.items() if k not in ("artemis", "beacon", "members")},
                eod_note=eod_note,
                built_at=datetime.now(timezone.utc).isoformat())
    sq._write_json(INFO_PATH(), info)
    logger.info("artemis base: %s | %s", msg, info)
    return "%s (short volume %d, accruals %d, industry %d of %d names; %.0fs)%s" % (msg, n_s, n_a, n_g, len(base["rows"]), info["seconds"],
                                                                                   "; " + eod_note if eod_note else "")


def eod_due(need: str, now_et: datetime) -> bool:
    """The end-of-day flags for session `need` are wanted and not stored yet, and there is still time to use them."""
    if not nightly_active() or not (np is not None):
        return False
    hm = (now_et.hour, now_et.minute)
    if not (hm >= (19, 35) or eod_in_time(now_et)):
        return False
    try:
        from backend import artemis as art
        return need not in art.load_store()["days"]
    except Exception:
        return False


async def maybe_build(today: str, now_et: datetime, sessions: list[str]) -> None:
    """Called from artemis_scan.maybe_fetch_base every 30 s when the base source is 'self': builds last night's base on start-up and
    tonight's after 19:35 ET, in a worker thread, at most one try per 20 minutes."""
    if np is None or _RUN["running"]:
        return
    need = scan._need_base_date(today, now_et, sessions)
    if not need:
        return
    cur = scan.load_base()
    base_ok = bool(cur and cur["base_date"] >= need)
    if base_ok and not eod_due(need, now_et):
        return
    if _RUN["delay_for"] != need:                       # a random wait, so the paper and cash bots do not hit the SEC in the same minute
        mx = max(0, sq._env_i("ARTEMIS_BASE_DELAY_MAX_MIN", 8))
        _RUN["delay_for"] = need
        _RUN["not_before"] = _time.time() + random.uniform(0, mx * 60.0)
        if mx:
            logger.info("artemis base: building the %s base in about %d s", need, int(_RUN["not_before"] - _time.time()))
    if _time.time() < _RUN["not_before"]:
        return
    if _time.time() - _RUN["last_try"] < 1200:
        return
    _RUN["running"] = True
    _RUN["last_try"] = _time.time()
    try:
        msg = await asyncio.to_thread(build_sync, need, now_et, base_ok)
        if msg.startswith("base ") and "stored" in msg.split("(")[0] and "failed" not in msg and "missing" not in msg:
            logger.info("artemis base: %s", msg)
        else:
            sq._guard_log("artemis_selfbase", "artemis base: " + msg)
    except Exception as exc:
        logger.exception("artemis base build failed")
        sq._guard_log("artemis_selfbase", "artemis base: build failed %r" % (exc,))
    finally:
        _RUN["running"] = False


# ───────────────────────────── CLI ─────────────────────────────
def _status() -> None:
    print("source:", source(), "| numpy:", np is not None, "| SEC_USER_AGENT set:", bool(sq._env("SEC_USER_AGENT", "")))
    info = sq._read_json(INFO_PATH(), None)
    print("last build:", info if info else "none yet")
    b = scan.load_base()
    print("base held:", None if not b else {"base_date": b["base_date"], "names": len(b["rows"])})


def _last_session(now_et: datetime) -> Optional[str]:
    cal = sq.fetch_calendar_sync((now_et.date() - timedelta(days=20)).isoformat(), now_et.date().isoformat())
    if not cal:
        return None
    today = now_et.date().isoformat()
    if today in cal and (now_et.hour, now_et.minute) >= (19, 35):
        return today
    prev = [s for s in cal if s < today]
    return prev[-1] if prev else None


def _cli(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "status":
        _status()
        return 0
    if cmd == "build":
        now = datetime.now(sq.ET)
        bd = argv[2] if len(argv) > 2 else _last_session(now)
        if not bd:
            print("could not work out the base date")
            return 1
        print("building the base for", bd, "(a few minutes the first time: it downloads the SEC data sets)")
        print(build_sync(bd, now))
        return 0
    if cmd == "selftest":
        from backend.scouttiq_selftest import run
        return run()
    print("usage: python -m backend.artemis_base [status | build [YYYY-MM-DD] | selftest]")
    return 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(_cli(sys.argv))
