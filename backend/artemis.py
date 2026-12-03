"""Artemis and Beacon: trade the flags that the research side publishes.

This module does NOT score anything and holds no formula. The flags are produced elsewhere and arrive as small feed documents;
the bots only buy what a feed lists, under the caps below, and sell on the exit date.

Two kinds of flag, two switch names (FORMULA, same variable as Ares):
  artemis, beacon        end-of-day flags: a list per formation session t, bought at the open of t+1, sold at the close of t+22
  artemis_id, beacon_id  intraday flags: bought when the flag appears (live price), sold at the close 22 sessions after the entry session
  e.g.  FORMULA=artemis | artemis+beacon | ares+artemis_id | old+artemis:shadow+beacon_id:shadow | none
Both bots read the same feed, each trades its own account. The intraday flags come from the bot's own scan by default
(backend/artemis_scan.py, ARTEMIS_ID_SOURCE=scan); ARTEMIS_ID_SOURCE=feed or both also accepts intraday rows from a feed.

How the flags arrive (any of these; the bots merge them all into DATA_DIR/artemis_feed.json):
  1. ARTEMIS_FEED_URL (+ ARTEMIS_FEED_TOKEN for a private GitHub repo); intraday flags may use their own ARTEMIS_ID_FEED_URL
  2. python -m backend.artemis add 2026-11-30 artemis=AAA,BBB beacon=AAA,BBB,CCC     (typed inside `railway ssh`)
  3. python -m backend.artemis load flags.json

Feed format (one day, or {"days": [ ...days... ]}, plus an optional "intraday" list):
  {"formation_date": "2026-11-30", "artemis": ["AAA", "BBB"], "beacon": ["AAA", "BBB", "CCC"], "extra_on": false, "source": "x"}
  {"intraday": [{"date": "2026-12-02", "list": "artemis", "symbol": "AAA", "time": "09:37", "price": 12.34, "rules": ["m1"]}]}
  "beacon" may list the whole Beacon set or only the extra names: it is merged with "artemis" either way. For the intraday list
  "time" is ET (HH:MM or an ISO timestamp), and the first row per (date, list, symbol) is the one that counts.

Positions go into the same state file and flags log as Ares (with "formula" set), so the hold guard protects them and the
exit loop sells them at the close of their exit date. Ares outcome scoring ignores them.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
import time as _time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from backend import scouttiq as sq

logger = logging.getLogger(__name__)

FORMULAS = ("artemis", "beacon")
INTRADAY = ("artemis_id", "beacon_id")
_ID_LIST = {"artemis_id": "artemis", "beacon_id": "beacon"}
HOLD_DEFAULT = 22
KEEP_DAYS = 60
FEED_PATH = lambda: sq.data_dir() / "artemis_feed.json"
_SYM = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_RUN: dict[str, Any] = {"last_fetch": 0.0, "warned": set()}


# ───────────────────────────── config ─────────────────────────────
def hold_sessions() -> int:
    """Sessions after the formation date at which a position is sold (the spec: 22 = the close of t+22)."""
    return max(1, min(60, sq._env_i("ARTEMIS_HOLD_SESSIONS", HOLD_DEFAULT)))


def _cap(name: str, default: int) -> int:
    return sq._env_i(name, default)


def _per(f: str, name: str, default: float) -> float:
    """ARTEMIS_<name> / BEACON_<name>: a variable named for the formula wins, then the shared ARTEMIS_ one."""
    v = sq._env(f.upper() + "_" + name, "")
    return sq._env_f(f.upper() + "_" + name, default) if v else sq._env_f("ARTEMIS_" + name, default)


def _entry_after() -> tuple[int, int]:
    s = sq._env("ARTEMIS_ENTRY_AFTER", "09:31")
    try:
        h, m = s.split(":")[:2]
        return (int(h), int(m))
    except Exception:
        return (9, 31)


def id_source() -> str:
    """ARTEMIS_ID_SOURCE: where intraday rows come from. scan (default) = the bot's own scan, feed = the site's flag feed, both."""
    v = sq._env("ARTEMIS_ID_SOURCE", "scan").lower()
    return v if v in ("scan", "feed", "both") else "scan"


def _warn_once(key: str, msg: str) -> None:
    if key not in _RUN["warned"]:
        _RUN["warned"].add(key)
        logger.warning(msg)


# ───────────────────────────── the feed ─────────────────────────────
def _clean_syms(v: Any) -> tuple[list[str], list[str]]:
    """(valid symbols, rejected text). Accepts a list or a comma/space separated string."""
    if isinstance(v, str):
        v = re.split(r"[,\s;]+", v)
    good, bad, seen = [], [], set()
    for x in (v or []):
        s = str(x).strip().upper()
        if not s:
            continue
        if not _SYM.match(s):
            bad.append(s)
        elif s not in seen:
            seen.add(s)
            good.append(s)
    return good, bad


def parse_feed(obj: Any) -> tuple[dict[str, dict], list[str]]:
    """Normalise a feed document into {formation_date: day}. Returns (days, problems). A day with a problem that makes it
    unsafe to trade (bad date, no list, an implausibly long list) is left out, never half-used."""
    problems: list[str] = []
    if isinstance(obj, dict) and isinstance(obj.get("days"), list):
        items = obj["days"]
    elif isinstance(obj, dict) and isinstance(obj.get("signals"), list):
        items = obj["signals"]
    elif isinstance(obj, list):
        items = obj
    else:
        items = [obj]
    sane = _cap("ARTEMIS_SANITY_MAX", 300)
    days: dict[str, dict] = {}
    for it in items:
        if not isinstance(it, dict):
            problems.append("entry is not an object")
            continue
        d = str(it.get("formation_date") or it.get("date") or "").strip()
        try:
            datetime.strptime(d, "%Y-%m-%d")
        except Exception:
            problems.append("bad or missing formation_date %r" % d)
            continue
        art, bad_a = _clean_syms(it.get("artemis"))
        bea, bad_b = _clean_syms(it.get("beacon"))
        if bad_a or bad_b:
            problems.append("%s: dropped invalid symbols %s" % (d, (bad_a + bad_b)[:8]))
        if "artemis" not in it and "beacon" not in it:
            problems.append("%s: no artemis or beacon list" % d)
            continue
        bea = art + [s for s in bea if s not in set(art)]          # Beacon is always a superset of Artemis
        if len(bea) > sane or len(art) > sane:
            problems.append("%s: %d flags is more than ARTEMIS_SANITY_MAX=%d - refusing the whole day" % (d, len(bea), sane))
            continue
        r21 = it.get("extra_on")
        days[d] = {"artemis": art, "beacon": bea, "extra_on": r21 if isinstance(r21, bool) else None,
                   "source": str(it.get("source") or "")[:80]}
    return days, problems


def _parse_when(v: Any) -> tuple[Optional[str], Optional[int]]:
    """(ET date or None, minutes after midnight ET or None) from 'HH:MM[:SS]' or an ISO timestamp (naive = already ET)."""
    t = str(v or "").strip()
    if not t:
        return None, None
    m = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?$", t)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        return (None, h * 60 + mi) if h < 24 and mi < 60 else (None, None)
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(sq.ET)
        return dt.date().isoformat(), dt.hour * 60 + dt.minute
    except Exception:
        return None, None


def parse_intraday(obj: Any) -> tuple[dict[str, list[dict]], list[str]]:
    """Normalise the optional "intraday" list into {date: [row, ...]} sorted by time. A bad row is dropped and reported."""
    items = obj.get("intraday") if isinstance(obj, dict) else None
    if not isinstance(items, list):
        return {}, []
    problems: list[str] = []
    out: dict[str, dict[tuple, dict]] = {}
    for it in items:
        if not isinstance(it, dict):
            problems.append("intraday row is not an object")
            continue
        sym = str(it.get("symbol") or it.get("ticker") or "").strip().upper()
        lst = str(it.get("list") or it.get("signal") or it.get("formula") or "").strip().lower()
        d_in, mins = _parse_when(it.get("time") or it.get("flag_time") or it.get("ts"))
        d = str(it.get("date") or it.get("session") or d_in or "").strip()
        try:
            datetime.strptime(d, "%Y-%m-%d")
            px = float(it.get("price") if it.get("price") is not None else it.get("flag_price"))
        except Exception:
            problems.append("intraday %s: bad date or price" % (sym or "?"))
            continue
        if not _SYM.match(sym) or lst not in FORMULAS or mins is None or not (px > 0):
            problems.append("intraday row dropped (%s %s %s)" % (sym or "?", lst or "?", d))
            continue
        rules = [re.sub(r"[^A-Za-z0-9_]", "", str(x))[:8] for x in (it.get("rules") or it.get("members") or []) if str(x).strip()][:6]
        key = (lst, sym)
        row = {"list": lst, "symbol": sym, "minute": mins, "price": px, "rules": rules}
        cur = out.setdefault(d, {}).get(key)
        if cur is None or mins < cur["minute"]:
            out[d][key] = row                                   # only the first flag of the session counts
    return {d: sorted(rows.values(), key=lambda r: (r["minute"], r["symbol"])) for d, rows in out.items()}, problems


def load_store() -> dict:
    s = sq._read_json(FEED_PATH(), {})
    if not isinstance(s, dict):
        s = {}
    if not isinstance(s.get("days"), dict):
        s["days"] = {}
    return s


def merge_days(days: dict[str, dict]) -> tuple[int, list[str]]:
    """Merge parsed days into the local store. A day a formula has already traded keeps its list (a changed file after the
    orders went out is ignored and reported). Returns (days written, notes)."""
    notes: list[str] = []
    store = load_store()
    done = sq.load_state().get("sig_done", {})
    n = 0
    for d, day in days.items():
        old = store["days"].get(d)
        if old:
            traded = [f for f in FORMULAS if any(k.startswith("%s:%s:" % (d, f)) and v.get("n_taken", 0) > 0 for k, v in done.items())]
            same = old.get("artemis") == day["artemis"] and old.get("beacon") == day["beacon"]
            if traded and not same:
                notes.append("%s: already traded by %s - the changed list was ignored" % (d, "+".join(traded)))
                continue
            if same:
                continue
        store["days"][d] = {**day, "loaded_at": datetime.now(timezone.utc).isoformat()}
        n += 1
    keep = sorted(store["days"])[-KEEP_DAYS:]
    store["days"] = {k: store["days"][k] for k in keep}
    if n:
        sq._write_json(FEED_PATH(), store)
    return n, notes


def merge_intraday(rows_by_date: dict[str, list[dict]]) -> int:
    """Add intraday rows to the local store; a row already stored (same date/list/symbol) is never replaced. Returns rows added."""
    if not rows_by_date:
        return 0
    store = load_store()
    ind = store.setdefault("intraday", {})
    n = 0
    for d, rows in rows_by_date.items():
        have = {(r["list"], r["symbol"]) for r in ind.get(d, [])}
        add = [r for r in rows if (r["list"], r["symbol"]) not in have]
        if add:
            ind[d] = sorted(ind.get(d, []) + add, key=lambda r: (r["minute"], r["symbol"]))
            n += len(add)
    store["intraday"] = {k: ind[k] for k in sorted(ind)[-10:]}
    if n:
        sq._write_json(FEED_PATH(), store)
    return n


def fetch_feed_sync(url: str = "") -> str:
    """Pull ARTEMIS_FEED_URL and merge it. Returns a one-line result (never raises)."""
    url = url or sq._env("ARTEMIS_FEED_URL", "") or sq._env("ARTEMIS_ID_FEED_URL", "")
    if not url:
        return "no ARTEMIS_FEED_URL"
    try:
        import httpx
        headers = {"Accept": "application/vnd.github.raw+json, application/json;q=0.9, */*;q=0.5", "User-Agent": "artemis-feed"}
        tok = sq._env("ARTEMIS_FEED_TOKEN", "")
        if tok:
            headers["Authorization"] = "Bearer " + tok
        r = httpx.get(url, headers=headers, timeout=20, follow_redirects=True)
        if r.status_code != 200:
            return "feed HTTP %d" % r.status_code
        js = json.loads(r.text)
        has_days = isinstance(js, list) or (isinstance(js, dict) and any(k in js for k in ("days", "signals", "formation_date", "date")))
        days, problems = parse_feed(js) if has_days else ({}, [])
        n, notes = merge_days(days)
        rows_by_date, p2 = parse_intraday(js)
        n_id = merge_intraday(rows_by_date) if id_source() != "scan" else 0
        problems = problems + p2
        for p in problems + notes:
            logger.warning("artemis feed: %s", p)
        return "feed ok: %d day(s) in file, %d new/changed, %d new intraday row(s)%s" % (
            len(days), n, n_id, "; problems: " + "; ".join(problems + notes) if problems or notes else "")
    except Exception as exc:
        return "feed fetch failed: %r" % (exc,)


async def _maybe_fetch(now_et: datetime) -> None:
    url1 = sq._env("ARTEMIS_FEED_URL", "")
    url2 = sq._env("ARTEMIS_ID_FEED_URL", "") if id_source() != "scan" else ""
    if not (url1 or url2):
        return
    sp = sq.formula_spec() or {}
    id_on = any(sp.get(f) in ("on", "shadow") for f in INTRADAY) and id_source() != "scan"
    mins = sq._env_i("ARTEMIS_ID_FEED_MINUTES", 3) if id_on else sq._env_i("ARTEMIS_FEED_MINUTES", 10)
    if _time.time() - _RUN["last_fetch"] < max(1, mins) * 60:
        return
    _RUN["last_fetch"] = _time.time()
    for u in dict.fromkeys([x for x in (url1, url2) if x]):
        msg = await asyncio.to_thread(fetch_feed_sync, u)
        if "failed" in msg or "HTTP" in msg:
            sq._guard_log("artemis_feed", "artemis: " + msg)
        else:
            logger.info("artemis: %s", msg)


# ───────────────────────────── entries ─────────────────────────────
def pick_order(date_: str, formula: str, syms: list[str]) -> list[str]:
    """When more names are flagged than the caps allow, which ones get bought must not depend on the alphabet: a fixed
    pseudo-random order per (day, formula), the same on both bots."""
    return sorted(syms, key=lambda s: hashlib.sha256(("%s|%s|%s" % (date_, formula, s)).encode()).hexdigest())


def _count_open(st: dict, f: str) -> int:
    return sum(1 for p in st["positions"].values() if p.get("formula") == f)


async def _enter_one(f: str, md: str, sym: str, fdate: str, st: dict, today: str, sessions: list[str], now_et: datetime,
                     usd: float, max_pos: int, max_day: int, info: dict, ref_px: float = 0.0, max_slip: float = 0.0) -> bool:
    from backend.execution import place_market_buy, get_latest_price
    rec = {"ts": datetime.now(timezone.utc).isoformat(), "date": today, "symbol": sym, "formula": f, "version": f,
           "formation_date": fdate, "mode": md, **info, "taken": False, "why_not": None}
    today_n = st["entries_today"].setdefault("by", {}).get(f, 0)
    taken = False
    if md != "on":
        rec["why_not"] = "shadow"
    elif sym in st["positions"]:
        rec["why_not"] = "already_held"
    elif _count_open(st, f) >= max_pos:
        rec["why_not"] = "max_positions"
    elif today_n >= max_day:
        rec["why_not"] = "max_new_per_day"
    elif (await sq._broker_qty(sym)) not in (None, 0.0):
        rec["why_not"] = "already_at_broker"
    else:
        exit_date = sq.session_offset(sessions, fdate, hold_sessions())
        px = await get_latest_price(sym)
        qty = int(usd // px) if px else 0
        risk_why = await sq._risk_refusal(sym, qty, px) if qty >= 1 else None
        if not exit_date or exit_date <= today:
            rec["why_not"] = "no_exit_date"
        elif not px:
            rec["why_not"] = "no_price"
        elif ref_px > 0 and max_slip > 0 and abs(px / ref_px - 1) > max_slip:
            rec["why_not"] = "price_moved"                       # delayed feed price vs our live price: do not chase
        elif qty < 1:
            rec["why_not"] = "qty_lt_1"
        elif risk_why:
            rec["why_not"] = risk_why
            logger.warning("%s: not buying %s - risk check says %s", f, sym, risk_why)
        else:
            rec["flag_price"] = round(px, 4)
            st["positions"][sym] = {"entry_date": today, "exit_date": exit_date, "qty": qty, "flag_price": px, "version": f,
                                    "formula": f, "formation_date": fdate, "state": "pending", "ts": rec["ts"]}
            sq.save_state(st)
            tok = sq.SCOUTTIQ_CTX.set(True)
            try:
                order_id, fill = await place_market_buy(sym, qty)
            finally:
                sq.SCOUTTIQ_CTX.reset(tok)
            if not order_id:
                st["positions"].pop(sym, None)
                sq.save_state(st)
                rec["why_not"] = "order_failed"
            else:
                entry_px = fill or px
                st["positions"][sym].update(state="open", order_id=order_id, entry_price=entry_px)
                st["entries_today"]["by"][f] = today_n + 1
                taken = True
                rec.update(taken=True, order_id=order_id, entry_price=entry_px, qty=qty, exit_date=exit_date,
                           entry_minute=(now_et.hour * 60 + now_et.minute) - (9 * 60 + 30))
                try:
                    from backend.services.trade_ledger_service import load_ledger, add_entry
                    from backend.botv3 import save_ledger
                    ledger = load_ledger()
                    add_entry(ledger, symbol=sym, side="long", qty=qty, entry_price=entry_px, order_id=order_id, strategy=f,
                              cooldown_minutes=0,
                              metadata={"source": f, "formation_date": fdate, "exit_date": exit_date,
                                        "hold_sessions": hold_sessions(), **info})
                    save_ledger(ledger)
                except Exception:
                    logger.exception("%s ledger entry failed for %s", f, sym)
                logger.info("%s ENTRY %s qty=%d @%.2f formed=%s exit=%s", f.upper(), sym, qty, entry_px, fdate, exit_date)
    sq.save_state(st)
    sq.append_flag_log(rec)
    return taken


async def _enter_day(f: str, md: str, fdate: str, syms: list[str], st: dict, today: str, sessions: list[str], now_et: datetime,
                     feed_day: dict) -> None:
    usd = _per(f, "POSITION_USD", sq._env_f("SCOUTTIQ_POSITION_USD", 500.0))
    max_pos = int(_per(f, "MAX_POSITIONS", 20))
    max_day = int(_per(f, "MAX_NEW_PER_DAY", 5))
    info = {"extra_on": feed_day.get("extra_on"), "n_flags": len(syms)}
    taken = 0
    for sym in pick_order(fdate, f, syms):
        try:
            if await _enter_one(f, md, sym, fdate, st, today, sessions, now_et, usd, max_pos, max_day, info):
                taken += 1
        except Exception:
            logger.exception("%s entry failed for %s", f, sym)
    st.setdefault("sig_done", {})["%s:%s:%s" % (fdate, f, md)] = {"ts": datetime.now(timezone.utc).isoformat(),
                                                                 "n_flags": len(syms), "n_taken": taken}
    sq.save_state(st)
    logger.info("%s %s: formation %s, %d flagged, %d bought", f.upper(), md, fdate, len(syms), taken)



async def run_intraday_pass(sp: dict, today: str, now_et: datetime, sessions: list[str]) -> None:
    """Buy the intraday flags that have appeared today, in the order they were flagged. Each (session, list, symbol, mode)
    is acted on once, bought or refused, so a refusal is never retried into a chase."""
    active = {f: sp[f] for f in INTRADAY if sp.get(f) in ("on", "shadow")}
    if not active:
        return
    hm = (now_et.hour, now_et.minute)
    ch, cm = sq.close_hm(today)
    end = ((ch * 60 + cm - 30) // 60, (ch * 60 + cm - 30) % 60)
    if not ((9, 31) <= hm < end):
        return
    rows = load_store().get("intraday", {}).get(today) or []
    if not rows:
        return
    st = sq.load_state()
    sq._roll_counters(st, today)
    done = st.setdefault("sig_done", {})
    cutoff = (sq._d(today) - timedelta(days=45)).isoformat()
    for k in [k for k in done if k[:10] < cutoff]:
        del done[k]
    now_min = now_et.hour * 60 + now_et.minute
    max_age = sq._env_i("ARTEMIS_ID_MAX_AGE_MIN", 30)
    for f, md in active.items():
        lst = _ID_LIST[f]
        usd = _per(f, "POSITION_USD", sq._env_f("SCOUTTIQ_POSITION_USD", 500.0))
        max_pos = int(_per(f, "MAX_POSITIONS", 20))
        max_day = int(_per(f, "MAX_NEW_PER_DAY", 5))
        slip = _per(f, "ID_MAX_SLIP_PCT", 3.0) / 100.0
        art_syms = {r["symbol"] for r in rows if r["list"] == "artemis"} if (f == "beacon_id" and "artemis_id" in active) else set()
        for r in [x for x in rows if x["list"] == lst]:
            sym = r["symbol"]
            key = "%s:%s:%s:%s" % (today, f, sym, md)
            if key in done or sym in art_syms:
                continue                                           # Artemis runs too: Beacon only adds its own extra names
            done[key] = {"ts": datetime.now(timezone.utc).isoformat()}
            flag_time = "%02d:%02d" % divmod(r["minute"], 60)
            info = {"flag_time": flag_time, "feed_price": r["price"], "rules": r["rules"], "intraday": True}
            if now_min - r["minute"] > max_age:
                sq.append_flag_log({"ts": datetime.now(timezone.utc).isoformat(), "date": today, "symbol": sym, "formula": f, "version": f,
                                    "formation_date": today, "mode": md, **info, "taken": False, "why_not": "stale_flag"})
                continue
            try:
                await _enter_one(f, md, sym, today, st, today, sessions, now_et, usd, max_pos, max_day, info, ref_px=r["price"], max_slip=slip)
            except Exception:
                logger.exception("%s entry failed for %s", f, sym)
    sq.save_state(st)


async def run_pass(today: str, now_et: datetime, sessions: list[str]) -> None:
    """Called every 30 s from the scoutTiq loop. Does nothing unless FORMULA lists artemis and/or beacon."""
    sp = sq.formula_spec()
    if sp is None:
        return
    active = {f: sp[f] for f in FORMULAS if sp[f] in ("on", "shadow")}
    id_active = any(sp.get(f) in ("on", "shadow") for f in INTRADAY)
    if not active and not id_active:
        return
    if today not in sessions:
        return
    await _maybe_fetch(now_et)
    if active and not (id_active and id_source() != "feed"):
        try:                                                        # the end-of-day flags: the bot's own nightly build (artemis_base.py)
            from backend import artemis_base as ab
            if ab.source() == "self":
                await ab.maybe_build(today, now_et, sessions)
        except Exception:
            logger.exception("artemis nightly build error")
    if id_active:
        if id_source() != "feed":
            try:
                from backend import artemis_scan as scan            # the bot's own intraday scan: base from disk, prices from Alpaca
                await scan.maybe_fetch_base(today, now_et, sessions)
                await scan.run_scan(today, now_et, sessions)
            except Exception:
                logger.exception("artemis scan error")
        await run_intraday_pass(sp, today, now_et, sessions)
    if not active:
        return
    hm = (now_et.hour, now_et.minute)
    ch, cm = sq.close_hm(today)
    end = ((ch * 60 + cm - 30) // 60, (ch * 60 + cm - 30) % 60)
    if not (_entry_after() <= hm < end):
        return
    idx = sessions.index(today)
    lag = max(0, sq._env_i("ARTEMIS_MAX_LAG_SESSIONS", 0))
    allowed = sessions[max(0, idx - 1 - lag): idx]                 # the formation session(s) whose t+1 open is today (or a late one)
    if not allowed:
        return
    store = load_store()
    st = sq.load_state()
    sq._roll_counters(st, today)
    done = st.setdefault("sig_done", {})
    for fdate in allowed:
        day = store["days"].get(fdate)
        for f in FORMULAS:
            if f not in active:
                continue
            key = "%s:%s:%s" % (fdate, f, active[f])
            if key in done:
                continue
            if not day:
                _warn_once("nofeed:%s:%s" % (fdate, today), "%s: no flags loaded for formation date %s yet (feed or `artemis add`)" % (f, fdate))
                continue
            if day.get("source") == "self":
                try:
                    from backend import artemis_base as ab
                    in_time = ab.eod_in_time(now_et)
                except Exception:
                    in_time = True
                if not in_time:                                    # a flag set that arrived long after the open is skipped, never chased
                    _warn_once("late:%s:%s:%s" % (fdate, f, today), "%s: the %s flags are ready only after the entry window "
                               "(ARTEMIS_EOD_ENTRY_UNTIL) - not buying today" % (f, fdate))
                    continue
            syms = day["artemis"] if f == "artemis" else day["beacon"]
            if f == "beacon" and "artemis" in active:
                a = set(day["artemis"])
                syms = [s for s in syms if s not in a]             # Artemis runs too: Beacon only adds its own extra names
            if fdate != allowed[-1]:
                logger.warning("%s: trading a late signal (formed %s, today %s)", f, fdate, today)
            await _enter_day(f, active[f], fdate, syms, st, today, sessions, now_et, day)


# ───────────────────────────── CLI ─────────────────────────────
def _status() -> None:
    sp = sq.formula_spec()
    print("FORMULA=%s" % sq._env("FORMULA", "(unset)"), "->", "legacy (Artemis/Beacon inactive)" if sp is None else {k: v for k, v in sp.items() if k != "raw"})
    print("intraday source:", id_source())
    print("feed url set:", bool(sq._env("ARTEMIS_FEED_URL", "")), "| hold %d sessions | caps/day %s positions %s usd %s" % (
        hold_sessions(), int(_per("artemis", "MAX_NEW_PER_DAY", 5)), int(_per("artemis", "MAX_POSITIONS", 20)),
        _per("artemis", "POSITION_USD", sq._env_f("SCOUTTIQ_POSITION_USD", 500.0))))
    store = load_store()
    for d in sorted(store["days"])[-6:]:
        x = store["days"][d]
        print("  feed %s: artemis %d, beacon %d, extra_on=%s, source=%s, loaded %s" % (d, len(x["artemis"]), len(x["beacon"]), x.get("extra_on"),
                                                                                    x.get("source") or "?", x.get("loaded_at", "")[:16]))
    for d in sorted(store.get("intraday", {}))[-3:]:
        rows = store["intraday"][d]
        print("  intraday %s: %d row(s) (%s)" % (d, len(rows), ", ".join("%s %s@%02d:%02d" % (r["list"][0].upper(), r["symbol"], *divmod(r["minute"], 60)) for r in rows[:12])))
    st = sq.load_state()
    for k, v in sorted(st.get("sig_done", {}).items())[-8:]:
        print("  done", k, v)
    try:
        from backend import artemis_scan as scan
        scan._status()
    except Exception as exc:
        print("scan status unavailable:", exc)
    print("open artemis/beacon positions:", {k: (v.get("formula"), v.get("state"), v.get("formation_date"), v.get("exit_date"))
                                              for k, v in st["positions"].items() if v.get("formula")})


def _cli(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "status":
        _status()
        return 0
    if cmd == "add" and len(argv) >= 4:
        doc: dict = {"formation_date": argv[2], "source": "cli"}
        for a in argv[3:]:
            k, _, v = a.partition("=")
            k = k.lower()
            if k in ("artemis", "beacon"):
                doc[k] = v
            elif k == "extra":
                doc["extra_on"] = v.lower() in ("1", "true", "on", "yes")
        days, problems = parse_feed(doc)
        n, notes = merge_days(days)
        print("stored %d day(s)" % n, problems + notes)
        for d, x in days.items():
            print("  %s: artemis %d, beacon %d" % (d, len(x["artemis"]), len(x["beacon"])))
        return 1 if problems and not days else 0
    if cmd in ("load", "check") and len(argv) >= 3:
        with open(argv[2], "r", encoding="utf-8") as f:
            obj = json.load(f)
        has_days = isinstance(obj, list) or (isinstance(obj, dict) and any(k in obj for k in ("days", "signals", "formation_date", "date")))
        days, problems = parse_feed(obj) if has_days else ({}, [])
        rows_by_date, p2 = parse_intraday(obj)
        problems = problems + p2
        for d, x in sorted(days.items()):
            print("  %s: artemis %d, beacon %d, extra_on=%s" % (d, len(x["artemis"]), len(x["beacon"]), x.get("extra_on")))
        for d, rows in sorted(rows_by_date.items()):
            print("  intraday %s: %d row(s)" % (d, len(rows)))
        for p in problems:
            print("  PROBLEM:", p)
        if cmd == "load":
            n, notes = merge_days(days)
            print("stored %d day(s), %d intraday row(s)" % (n, merge_intraday(rows_by_date)), notes)
        return 1 if problems and not days and not rows_by_date else 0
    if cmd == "fetch":
        print(fetch_feed_sync())
        return 0
    print("usage: python -m backend.artemis [status | add DATE artemis=A,B beacon=A,B,C [extra=off] | load FILE | check FILE | fetch]")
    return 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(_cli(sys.argv))
