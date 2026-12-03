"""Intraday Artemis / Beacon scan, run by the bot itself (no dependence on the website for flags).

Each bot builds last night's base ITSELF (artemis_base.py: Alpaca bars, FINRA short volume and SEC filings, all public data) and keeps
it on disk; optionally it can download one from a URL instead (ARTEMIS_BASE_SOURCE=url). Then about every 15 minutes during the
session it applies the rules to that base plus its OWN live Alpaca prices. New flags become intraday rows in the same store the feed uses, and artemis.run_intraday_pass buys them
(FORMULA=artemis_id / beacon_id). If the website is down during the day nothing changes: the scan only needs the saved base.

The compute step is a copy of the site's scan (backend/app/services/fwd3_intraday.py, compute_cycle) with the price source swapped,
so the same inputs give the same flags. Flags can still differ a little from the site's tracker because the price source and the
moment of each scan differ.

  ARTEMIS_BASE_SOURCE  self (default when no URL is set) | url ; see artemis_base.py for the self-build settings
  ARTEMIS_BASE_URL     optional: download the base from a URL instead, ARTEMIS_FEED_TOKEN is sent as a Bearer key
  ARTEMIS_SCAN_MINUTES scan interval (default 15, minimum 5)
  ARTEMIS_SCAN_FEED    Alpaca price feed for the scan (default: SCOUTTIQ_FEED, else iex)
  ARTEMIS_ID_SOURCE    scan (default) | feed | both: where intraday rows come from

  python -m backend.artemis_scan status | fetchbase | loadbase FILE | scan-now
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sys
import time as _time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from backend import scouttiq as sq

try:
    import numpy as np
except Exception:                                    # the scan is simply off without numpy
    np = None

logger = logging.getLogger(__name__)

VERSION_BASE = "fwd3-id-base-1"
CUT = 20
WS_DOWN = 0.80
WS_MED5 = -0.03
DD_CUT = -0.10
MIN_RANK_N = 50                                      # a rank needs more than this many finite values
MIN_GROUP = 4
SPY_STALE_DAYS = 5
SPLIT_GUARD = 0.45
MIN_PRICED_FRAC = 0.85
MIN_BASE = 200
MAX_BASE_AGE_DAYS = 4
MAX_ROWS = 6000
LISTS = ("artemis", "beacon")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TICKER = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")
BASE_PATH = lambda: sq.data_dir() / "artemis_base.json"
CYCLES_PATH = lambda: sq.data_dir() / "artemis_scan_cycles.jsonl"
_SC: dict[str, Any] = {"last": 0.0, "last_base_try": 0.0, "warned": set()}


# ───────────────────────────── the base ─────────────────────────────
def _fin(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _opt(x, lo, hi, what):
    if x is None:
        return None
    if not (_fin(x) and lo <= x <= hi):
        raise ValueError("base: %s must be a number from %s to %s or null" % (what, lo, hi))
    return float(x)


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except Exception:
        return None
    return v if math.isfinite(v) else None


def validate_base(p: Any) -> dict:
    """Whitelist-only. Returns the cleaned base or raises ValueError."""
    if not isinstance(p, dict) or p.get("version") != VERSION_BASE:
        raise ValueError("base: wrong or missing version")
    for k in ("base_date", "sv_asof", "f13_from", "f13_to", "spy_asof"):
        v = p.get(k)
        if v is not None and not (isinstance(v, str) and _DATE.match(v)):
            raise ValueError("base: %s must be YYYY-MM-DD or null" % k)
    if not (isinstance(p.get("base_date"), str) and _DATE.match(p["base_date"])):
        raise ValueError("base: base_date is required")
    rows_in = p.get("rows")
    if not isinstance(rows_in, list) or len(rows_in) > MAX_ROWS:
        raise ValueError("base: rows must be a list (at most %d)" % MAX_ROWS)
    rows = []
    for r in rows_in:
        if not isinstance(r, dict):
            raise ValueError("base: row must be an object")
        t = r.get("t")
        if not isinstance(t, str) or not _TICKER.match(t):
            raise ValueError("base: bad ticker")
        l, b5 = r.get("l"), r.get("b5")
        if not (_fin(l) and l > 0 and _fin(b5) and b5 > 0):
            raise ValueError("base: l and b5 must be positive numbers")
        q = r.get("q")
        if q not in (0, 1) or isinstance(q, bool):
            raise ValueError("base: q must be 0 or 1")
        g = r.get("g")
        if not (_fin(g) and -1 <= g <= 999):
            raise ValueError("base: g must be -1 or a 3-digit group")
        rows.append(dict(t=t, l=round(float(l), 4), b5=round(float(b5), 4),
                         b21=None if r.get("b21") is None else _opt(r.get("b21"), 1e-9, 1e9, "b21"),
                         s=_opt(r.get("s"), 0, 100, "s"), a=_opt(r.get("a"), 0, 100, "a"), q=int(q),
                         f=_opt(r.get("f"), 0, 100, "f"), g=int(g)))
    smax = _opt(p.get("spy_max251"), 1e-9, 1e9, "spy_max251")
    return dict(version=VERSION_BASE, base_date=p["base_date"], sv_asof=p.get("sv_asof"), spy_max251=smax, spy_asof=p.get("spy_asof"),
                f13_from=p.get("f13_from"), f13_to=p.get("f13_to"), rows=rows)


def load_base() -> Optional[dict]:
    d = sq._read_json(BASE_PATH(), None)
    if isinstance(d, dict) and isinstance(d.get("base"), dict):
        return d["base"]
    return None


def store_base(payload: Any, source: str = "") -> str:
    """Validate and keep a base (never replaces a newer one). Returns a one-line result."""
    js = payload.get("base", payload) if isinstance(payload, dict) else payload
    clean = validate_base(js)
    cur = load_base()
    if cur and cur["base_date"] > clean["base_date"]:
        return "ignored: stored base %s is newer than %s" % (cur["base_date"], clean["base_date"])
    sq._write_json(BASE_PATH(), {"fetched_at": datetime.now(timezone.utc).isoformat(), "source": source[:60], "base": clean})
    return "base %s stored: %d names" % (clean["base_date"], len(clean["rows"]))


def fetch_base_sync(url: str = "") -> str:
    url = url or sq._env("ARTEMIS_BASE_URL", "")
    if not url:
        return "no ARTEMIS_BASE_URL"
    try:
        import httpx
        headers = {"Accept": "application/json", "User-Agent": "artemis-base"}
        tok = sq._env("ARTEMIS_FEED_TOKEN", "")
        if tok:
            headers["Authorization"] = "Bearer " + tok
        r = httpx.get(url, headers=headers, timeout=60, follow_redirects=True)
        if r.status_code != 200:
            return "base HTTP %d" % r.status_code
        return store_base(json.loads(r.text), source="url")
    except Exception as exc:
        return "base fetch failed: %r" % (exc,)


def _need_base_date(today: str, now_et: datetime, sessions: list[str]) -> Optional[str]:
    """The base we should hold now: last night's during the session, tonight's once the evening push is due (19:35 ET)."""
    if today not in sessions:
        return None
    if (now_et.hour, now_et.minute) >= (19, 35):
        return today
    i = sessions.index(today)
    return sessions[i - 1] if i > 0 else None


async def maybe_fetch_base(today: str, now_et: datetime, sessions: list[str]) -> None:
    from backend import artemis_base as ab
    if ab.source() == "self":                         # the bot builds its own base (artemis_base.py): no website, no research PC
        await ab.maybe_build(today, now_et, sessions)
        return
    if not sq._env("ARTEMIS_BASE_URL", ""):
        return
    need = _need_base_date(today, now_et, sessions)
    cur = load_base()
    if not need or (cur and cur["base_date"] >= need):
        return
    if _time.time() - _SC["last_base_try"] < 600:
        return
    _SC["last_base_try"] = _time.time()
    msg = await asyncio.to_thread(fetch_base_sync)
    if msg.startswith("base ") and "stored" in msg:
        logger.info("artemis scan: %s", msg)
    else:
        sq._guard_log("artemis_base", "artemis scan: " + msg)


# ───────────────────────────── the cycle (pure) ─────────────────────────────
def pct_rank(x):
    """rank / (n-1) * 100, rounded, among finite values; ties by position; needs more than 50 finite values."""
    x = np.asarray(x, float)
    m = np.isfinite(x)
    out = np.full(len(x), np.nan)
    if m.sum() > MIN_RANK_N:
        rk = np.argsort(np.argsort(x[m], kind="stable"), kind="stable")
        out[m] = np.round(rk / max(m.sum() - 1, 1) * 100)
    return out


def compute_cycle(base: dict, prices: dict, session_date: date, spy_price=None, split_guard: float = SPLIT_GUARD,
                  min_frac: float = MIN_PRICED_FRAC) -> dict:
    """base: a validated base. prices: {ticker: price} already limited to trades stamped today. Never raises on bad rows.
    Returns {"status","n_base","n_valid","ws","down_share","med5","dd","dd_on","f13_ok","flagged":[...],"prices":{ticker: price}}.
    flagged items: ticker, price, r5, r21, members, artemis, beacon."""
    rows = base["rows"]
    n_base = len(rows)
    idx, price, b5, b21, last = [], [], [], [], []
    for i, r in enumerate(rows):
        p = _num(prices.get(r["t"]))
        l, b = _num(r.get("l")), _num(r.get("b5"))
        if p is None or p <= 0 or b is None or b <= 0 or l is None or l <= 0:
            continue
        if abs(p / l - 1.0) > split_guard:
            continue                                  # probable split or bad print
        idx.append(i); price.append(p); b5.append(b); last.append(l)
        v21 = _num(r.get("b21"))
        b21.append(v21 if v21 is not None and v21 > 0 else float("nan"))
    out = dict(status="ok", n_base=n_base, n_valid=len(idx), ws=None, down_share=None, med5=None, dd=None, dd_on=False, f13_ok=False,
               flagged=[], prices={})
    if n_base == 0 or len(idx) < min_frac * n_base:
        out["status"] = "too_few_prices"
        return out
    price, b5, b21, last = (np.array(a, float) for a in (price, b5, b21, last))
    sel = [rows[i] for i in idx]
    n = len(sel)
    r5 = price / b5 - 1.0
    r21 = price / b21 - 1.0                           # nan where b21 is missing
    r5rk, r21rk = pct_rank(r5), pct_rank(r21)
    down = float((price < last).mean()) if n > MIN_RANK_N else float("nan")
    med5 = float(np.median(r5)) if n else float("nan")
    ws = bool((np.isfinite(down) and down >= WS_DOWN) or (np.isfinite(med5) and med5 <= WS_MED5))
    dd, dd_on = None, False
    smax = _num(base.get("spy_max251"))
    sp = _num(spy_price)
    spy_ok = smax is not None and sp is not None and sp > 0
    if spy_ok and base.get("spy_asof") and base.get("base_date"):
        try:
            spy_ok = (date.fromisoformat(base["base_date"]) - date.fromisoformat(base["spy_asof"])).days <= SPY_STALE_DAYS
        except ValueError:
            spy_ok = False
    if spy_ok:
        dd = sp / max(smax, sp) - 1.0
        dd_on = bool(dd <= DD_CUT)
    g = np.array([r["g"] for r in sel], int)
    ok = np.isfinite(r21) & (g >= 0)
    rel = np.full(n, np.nan)
    if ok.any():
        gs = g[ok]; xs = r21[ok]; pos = np.flatnonzero(ok)
        for gv in np.unique(gs):
            mk = gs == gv
            if mk.sum() >= MIN_GROUP:
                rel[pos[mk]] = xs[mk] - xs[mk].mean()
    relrk = pct_rank(rel)
    f13_ok = False
    try:
        f13_ok = date.fromisoformat(base["f13_from"]) <= session_date <= date.fromisoformat(base["f13_to"])
    except (TypeError, ValueError):
        f13_ok = False
    s = np.array([np.nan if r["s"] is None else r["s"] for r in sel], float)
    a = np.array([np.nan if r["a"] is None else r["a"] for r in sel], float)
    f = np.array([np.nan if r["f"] is None else r["f"] for r in sel], float)
    qt = np.array([bool(r["q"]) for r in sel])
    c = lambda x: np.isfinite(x) & (x <= CUT)
    L1 = c(r5rk) & c(s) & ws
    L2 = c(s) & c(a)
    Q21 = c(r21rk) & dd_on & qt
    R21 = c(relrk) & c(f) & f13_ok
    ART = L1 | L2 | Q21
    BEA = ART | R21
    out.update(ws=ws, down_share=None if not np.isfinite(down) else round(down, 4), med5=None if not np.isfinite(med5) else round(med5, 5),
               dd=None if dd is None else round(dd, 5), dd_on=dd_on, f13_ok=bool(f13_ok))
    for k, r in enumerate(sel):
        out["prices"][r["t"]] = round(float(price[k]), 4)
    for k in np.flatnonzero(BEA):
        mem = [nm for nm, arr in (("L1", L1), ("L2", L2), ("Q21", Q21), ("R21", R21)) if arr[k]]
        out["flagged"].append(dict(ticker=sel[k]["t"], price=float(price[k]), r5=float(r5[k]),
                                   r21=None if not np.isfinite(r21[k]) else float(r21[k]),
                                   members=mem, artemis=bool(ART[k]), beacon=True))
    out["flagged"].sort(key=lambda x: (not x["artemis"], x["ticker"]))
    return out


def rows_from_cycle(res: dict, minute: int) -> list[dict]:
    """Intraday rows (the feed shape) for the flags of one cycle: Artemis names on both lists' rules as the site records them."""
    rows = []
    for f in res["flagged"]:
        for ln in LISTS:
            if ln == "artemis" and not f["artemis"]:
                continue
            rows.append({"list": ln, "symbol": f["ticker"], "minute": minute, "price": round(f["price"], 4), "rules": list(f["members"])})
    return rows


# ───────────────────────────── running it ─────────────────────────────
def _log_cycle(rec: dict) -> None:
    try:
        p = CYCLES_PATH()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except Exception:
        logger.exception("artemis scan: cycle log write failed")


async def _live_inputs(base: dict, today: str) -> tuple[dict, Optional[float]]:
    feed = sq._env("ARTEMIS_SCAN_FEED", "") or sq._env("SCOUTTIQ_FEED", "iex")
    raw = await sq.fetch_prices([r["t"] for r in base["rows"]], today, feed)
    prices = sq.valid_prices(raw, today)
    spy_raw = await sq.fetch_prices(["SPY"], today, feed)
    spy = spy_raw.get("SPY")
    return prices, (spy[0] if spy and spy[1] == today and spy[0] > 0 else None)


async def run_scan(today: str, now_et: datetime, sessions: list[str]) -> int:
    """One scan if it is due. Returns the number of NEW intraday rows stored (the buying is done by artemis.run_intraday_pass)."""
    if np is None:
        if "np" not in _SC["warned"]:
            _SC["warned"].add("np")
            logger.error("artemis scan: numpy is not installed, the scan is off")
        return 0
    hm = (now_et.hour, now_et.minute)
    if not ((9, 35) <= hm < sq.close_hm(today)):
        return 0
    gap = max(5, sq._env_i("ARTEMIS_SCAN_MINUTES", 15)) * 60
    if _time.time() - _SC["last"] < gap - 30:
        return 0
    _SC["last"] = _time.time()
    from backend import artemis as art
    stamp = {"ts": datetime.now(timezone.utc).isoformat(), "date": today, "time_et": "%02d:%02d" % hm}
    base = load_base()
    if base is None:
        _log_cycle({**stamp, "status": "no_base"})
        sq._guard_log("scan_nobase", "artemis scan: no base yet (it is built after the close or at start-up; or run `python -m backend.artemis_base build`)")
        return 0
    age = (sq._d(today) - sq._d(base["base_date"])).days
    if len(base["rows"]) < MIN_BASE:
        _log_cycle({**stamp, "status": "no_base", "n_base": len(base["rows"])})
        return 0
    if age > MAX_BASE_AGE_DAYS:
        _log_cycle({**stamp, "status": "stale_base", "base_date": base["base_date"]})
        sq._guard_log("scan_stale", "artemis scan: base %s is %d days old, skipping" % (base["base_date"], age))
        return 0
    try:
        prices, spy = await _live_inputs(base, today)
    except Exception as exc:
        logger.exception("artemis scan: price fetch failed")
        _log_cycle({**stamp, "status": "error", "note": "price fetch failed: %s" % type(exc).__name__})
        return 0
    res = compute_cycle(base, prices, sq._d(today), spy)
    if res["status"] != "ok":
        _log_cycle({**stamp, "status": res["status"], "n_base": res["n_base"], "n_valid": res["n_valid"]})
        sq._guard_log("scan_few", "artemis scan: %d of %d names priced (need %d%%), skipping" % (res["n_valid"], res["n_base"], int(MIN_PRICED_FRAC * 100)))
        return 0
    rows = rows_from_cycle(res, now_et.hour * 60 + now_et.minute)
    n_new = art.merge_intraday({today: rows}) if rows else 0
    _log_cycle({**stamp, "status": "ok", "n_base": res["n_base"], "n_valid": res["n_valid"], "ws": res["ws"], "dd_on": res["dd_on"],
                "f13_ok": res["f13_ok"], "n_artemis": sum(1 for f in res["flagged"] if f["artemis"]), "n_beacon": len(res["flagged"]), "n_new": n_new})
    logger.info("artemis scan %s: %d/%d priced, ws=%s dd_on=%s, %d flagged, %d new", stamp["time_et"], res["n_valid"], res["n_base"],
                res["ws"], res["dd_on"], len(res["flagged"]), n_new)
    return n_new


# ───────────────────────────── CLI ─────────────────────────────
def _status() -> None:
    b = load_base()
    print("base:", None if not b else {"base_date": b["base_date"], "names": len(b["rows"]), "spy_asof": b.get("spy_asof"),
                                       "f13_window": (b.get("f13_from"), b.get("f13_to"))})
    from backend import artemis_base as ab
    print("base source:", ab.source(), "| url set:", bool(sq._env("ARTEMIS_BASE_URL", "")), "| SEC_USER_AGENT set:", bool(sq._env("SEC_USER_AGENT", "")), "| numpy:", np is not None, "| source:", sq._env("ARTEMIS_ID_SOURCE", "scan"),
          "| every", max(5, sq._env_i("ARTEMIS_SCAN_MINUTES", 15)), "min")
    p = CYCLES_PATH()
    if p.exists():
        for line in p.read_text(encoding="utf-8").strip().splitlines()[-5:]:
            print("  cycle", line)


def _cli(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "status":
        _status()
        return 0
    if cmd == "fetchbase":
        print(fetch_base_sync())
        return 0
    if cmd == "loadbase" and len(argv) >= 3:
        with open(argv[2], "r", encoding="utf-8") as fh:
            print(store_base(json.load(fh), source="file"))
        return 0
    if cmd == "scan-now":
        base = load_base()
        if base is None:
            print("no base stored")
            return 1
        today = datetime.now(sq.ET).date().isoformat()
        prices, spy = asyncio.run(_live_inputs(base, today))
        res = compute_cycle(base, prices, sq._d(today), spy)
        print({k: v for k, v in res.items() if k not in ("flagged", "prices")})
        for f in res["flagged"][:40]:
            print("  ", f["ticker"], round(f["price"], 2), "artemis" if f["artemis"] else "beacon-only", f["members"])
        return 0
    print("usage: python -m backend.artemis_scan [status | fetchbase | loadbase FILE | scan-now]")
    return 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(_cli(sys.argv))
