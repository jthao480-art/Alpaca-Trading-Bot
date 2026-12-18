from __future__ import annotations
import asyncio
import json
import logging
import pathlib
from collections.abc import Iterable
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from typing import Any, Optional
from alpaca.trading.enums import AssetClass, AssetStatus
from alpaca.trading.requests import GetAssetsRequest
from backend import config
from backend.agents.news_agent import NewsAgent
from backend.agents.momentum_agent import MomentumAgent
from backend.agents.volume_agent import VolumeAgent
from backend.agents.forecast_agent import ForecastAgent
from backend.agents.fundamentals_agent import FundamentalsAgent
from backend.agents.intraday_agent import IntradayAgent
from backend.agents.wallet_agent import WalletAgent
from backend.agents.insideragent import InsiderAgent
from backend.agents.wave_agent import WaveAgent
from backend.agents.ares_agent import AresAgent
from backend.agents.social_agent import SocialAgent
from backend.execution import (
    get_latest_price,
    place_bracket_buy as execution_place_bracket_buy,
    place_bracket_short as execution_place_bracket_short,
    place_market_sell,
    place_trailing_stop_sell,
    place_trailing_stop_buy,
    _get_open_orders_for_symbol,
    _get_open_positions_unheld as _get_open_positions,  # SCOUTTIQ: held names are invisible to every botv3 exit/stop pass
    _cancel_order_by_id,
    _is_regular_market_hours,
    cancel_stray_bracket_legs,
)
from backend.services.bars_service import get_bars
from backend.services.account_service import get_account_buying_power
from backend.services.trade_ledger_service import (
    add_entry,
    close_entry as _ledger_close_entry,
    is_in_cooldown,
    load_ledger,
    save_ledger as _ledger_save_ledger,
    _from_iso,
)
from backend.agents.tradetiq_agent import TradetiqAgent

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

# CLOSE-REGISTRY BEGIN
# The exit timer (and any other pass that closes a ledger entry on its own copy of
# the ledger) used to leave the entry "open" on disk: the main loop later saved its
# own stale copy and the reconcile step tagged the position "alpaca_exit". Every
# close made through close_entry() is now remembered here, and every save_ledger()
# re-applies the closes it is missing, so a close can no longer be overwritten.
import time as _time_mod

_RECENT_CLOSES: list[dict[str, Any]] = []
_CLOSE_SEQ: list[int] = [0]
_CLOSE_KEEP_SECONDS = 12 * 3600
_CLOSE_FIELDS = ("status", "exit_price", "close_order_id", "close_reason", "closed_at", "last_action_at", "cooldown_until")


def close_entry(ledger, *args, **kwargs):
    entry = _ledger_close_entry(ledger, *args, **kwargs)
    try:
        if entry is not None:
            _RECENT_CLOSES.append({
                "symbol": entry.get("symbol"),
                "created_at": entry.get("created_at"),
                "entry_order_id": entry.get("order_id"),
                "fields": {k: entry.get(k) for k in _CLOSE_FIELDS},
                "ts": _time_mod.time(),
            })
            _CLOSE_SEQ[0] += 1
    except Exception:
        logger.exception("close registry record failed")
    return entry


def _reapply_recent_closes(ledger: Any) -> int:
    cutoff = _time_mod.time() - _CLOSE_KEEP_SECONDS
    _RECENT_CLOSES[:] = [r for r in _RECENT_CLOSES if r["ts"] >= cutoff]
    fixed = 0
    for r in _RECENT_CLOSES:
        entries = ledger.get(r["symbol"]) if isinstance(ledger, dict) else None
        if not isinstance(entries, list):
            continue
        for e in entries:
            if not isinstance(e, dict):
                continue
            if e.get("created_at") != r["created_at"] or e.get("order_id") != r["entry_order_id"]:
                continue
            if e.get("status") == "open" or e.get("close_reason") == "alpaca_exit":
                if e.get("close_reason") != r["fields"].get("close_reason") or e.get("status") != "closed":
                    e.update(r["fields"])
                    fixed += 1
    return fixed


def save_ledger(ledger):
    try:
        n = _reapply_recent_closes(ledger)
        if n:
            logger.info("ledger_close_reapplied entries=%d", n)
    except Exception:
        logger.exception("reapply recent closes failed")
    _ledger_save_ledger(ledger)
# CLOSE-REGISTRY END

_PENDING_SELLS: set[str] = set()
_PENDING_BUYS: set[str] = set()
_BOUGHT_THIS_SESSION: set[str] = set()
_LAST_LOSER_SWEEP: datetime | None = None
# Keeps Tradetiq buys balanced ~50/50 between EOD (validated, prior-close)
# signals and same-day provisional signals over the course of a trading day,
# instead of letting whichever type happens to score higher that cycle
# dominate all of the day's Tradetiq-sourced capital. Reset each trading day
# in run_once() alongside _BOUGHT_THIS_SESSION.
_TRADETIQ_CATEGORY_COUNTS: dict[str, int] = {"eod": 0, "provisional": 0}
_FAILED_SELL_ATTEMPTS: dict[str, int] = {}
_MAX_SELL_ATTEMPTS: int = 3
# Grace period before _protect_positions will evaluate a just-opened position.
# The exchange needs a moment to finish propagating a brand-new bracket
# order's legs into its own "open orders" list; checking too soon can see a
# stale/empty result and wrongly conclude the position has no protection.
_PROTECT_GRACE_SECONDS: float = float(getattr(config, "PROTECT_GRACE_SECONDS", 45))

# Re-protect after sales. Alpaca cancels the OTHER positions' resting trailing
# stops around a same-day sale (seen 4x on 2026-10-27, 9 stops each time, all in
# one second, ~1 s before the sold position filled). The regular protect pass
# can be 5-10 minutes away, so after any market sell we run extra passes.
_POST_SELL_STATE: dict = {"task": None, "again": False}
_PROTECT_LOCK: list = [None]
_TOPUP_LAST: dict[str, float] = {}
_TOPUP_COOLDOWN_SECONDS = 300.0


async def _top_up_stop_cover(symbol: str, qty: float, orders: list[dict], trail_pct: float) -> bool:
    """A long position already has a stop, but the stop(s) may cover only part
    of the shares (e.g. a restore after the open re-attached a stop for the
    shares that were free at that moment while a market sell held the rest and
    then got cancelled/rejected). Attach a trailing stop for the uncovered
    remainder.

    Deliberately conservative: only acts when the order list was read OK and
    holds nothing but plain stop / trailing-stop sells (no brackets, limits or
    market sells, which are exits in flight), only for whole shares, and at
    most once per symbol per cooldown."""
    import os as _os_mod
    try:
        if _os_mod.getenv("STOP_TOPUP_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
            return False
        if qty < 1 or not orders:
            return False
        held = 0.0
        for o in orders:
            if str(o.get("side", "")).lower() != "sell":
                continue
            otype = str(o.get("type", "")).lower()
            if otype not in ("trailing_stop", "stop"):
                return False
            if o.get("legs") or str(o.get("order_class", "")).lower() in ("bracket", "oco", "oto"):
                return False
            try:
                held += max(0.0, float(o.get("qty") or 0) - float(o.get("filled_qty") or 0))
            except Exception:
                return False
        missing = qty - held
        if held <= 0 or missing < 1.0:
            return False
        now = _time_mod.time()
        if now - _TOPUP_LAST.get(symbol, 0.0) < _TOPUP_COOLDOWN_SECONDS:
            return False
        _TOPUP_LAST[symbol] = now
        logger.warning("Long %s — stops cover %.0f of %.0f shares; attaching trailing stop for the other %.0f",
                       symbol, held, qty, missing)
        # place_trailing_stop_sell sizes itself as (requested - held), so pass
        # the full position quantity, not the missing part.
        trail_id = await place_trailing_stop_sell(symbol, qty, trail_percent=trail_pct)
        if trail_id:
            logger.info("Long %s — stop top-up placed (%s)", symbol, trail_id)
            return True
        logger.warning("Long %s — stop top-up failed (will retry after cooldown)", symbol)
    except Exception:
        logger.exception("stop top-up failed for %s", symbol)
    return False


_VOLUME_FADE_STATE: dict[str, dict[str, float]] = {}


async def _volume_fade_reading(symbol: str, recent_minutes: int, now_et: datetime):
    """Today's volume pace for `symbol`: last `recent_minutes` vs everything
    earlier in the session (1-minute bars, shares per wall-clock minute so
    minutes with no prints count as zero). Returns
    (ratio, recent_rate, earlier_rate, earlier_minutes, earlier_shares) or None."""
    bars = await get_bars(symbol, timeframe="1Min", limit=1000)
    open_et = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    cutoff = now_et - timedelta(minutes=recent_minutes)
    recent_vol = 0.0
    earlier_vol = 0.0
    for b in bars or []:
        try:
            ts = datetime.fromisoformat(str(b.get("t")).replace("Z", "+00:00")).astimezone(ET)
            vol = float(b.get("v") or 0)
        except Exception:
            continue
        if ts < open_et:
            continue
        if ts >= cutoff:
            recent_vol += vol
        else:
            earlier_vol += vol
    earlier_minutes = (cutoff - open_et).total_seconds() / 60.0
    if earlier_minutes <= 0 or recent_minutes <= 0:
        return None
    recent_rate = recent_vol / recent_minutes
    earlier_rate = earlier_vol / earlier_minutes
    if earlier_rate <= 0:
        return None
    return recent_rate / earlier_rate, recent_rate, earlier_rate, earlier_minutes, earlier_vol

_PULLBACK_FADE_STATE: dict[str, dict[str, float]] = {}


async def _pullback_fade_reading(symbol: str, recent_minutes: int, now_et: datetime, entry_dt: datetime, entry_px: float):
    """Pullback depth and volume pace for a held long, from 1-minute bars.
    dd_pct = % below the highest high since entry (entry price counts as the
    starting high); ratio = last `recent_minutes` of volume per minute vs the
    session's earlier pace (same measure as _volume_fade_reading). Returns a
    dict, or None when the data is missing or stale."""
    bars = await get_bars(symbol, timeframe="1Min", limit=1000)
    open_et = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    cutoff = now_et - timedelta(minutes=recent_minutes)
    entry_min = entry_dt.astimezone(ET).replace(second=0, microsecond=0)
    recent_vol = 0.0
    earlier_vol = 0.0
    high = float(entry_px) if entry_px and entry_px > 0 else 0.0
    last = None
    last_ts = None
    for b in bars or []:
        try:
            ts = datetime.fromisoformat(str(b.get("t")).replace("Z", "+00:00")).astimezone(ET)
            vol = float(b.get("v") or 0)
            hi = float(b.get("h") or 0)
            cl = float(b.get("c") or 0)
        except Exception:
            continue
        if ts < open_et:
            continue
        if ts >= cutoff:
            recent_vol += vol
        else:
            earlier_vol += vol
        if ts > entry_min and hi > high:
            high = hi
        if cl > 0:
            last, last_ts = cl, ts
    earlier_minutes = (cutoff - open_et).total_seconds() / 60.0
    if earlier_minutes <= 0 or recent_minutes <= 0 or last is None or high <= 0:
        return None
    if (now_et - last_ts).total_seconds() > 600:
        return None  # stale bars (thin print) - do not act on them
    earlier_rate = earlier_vol / earlier_minutes
    if earlier_rate <= 0:
        return None
    ratio = (recent_vol / recent_minutes) / earlier_rate
    return {"ratio": ratio, "dd_pct": 100.0 * (high - last) / high, "high": high, "last": last,
            "earlier_minutes": earlier_minutes, "earlier_shares": earlier_vol}


MAX_POSITIONS = int(getattr(config, "MAX_POSITIONS", 150))
DAILY_LOSS_LIMIT = float(getattr(config, "DAILY_LOSS_LIMIT", -2000))
MARKET_FILTER_THRESHOLD = float(getattr(config, "MARKET_FILTER_THRESHOLD", -0.005))
HARD_STOP_PCT = float(getattr(config, "HARD_STOP_PCT", 0.94))
TRAIL_PCT = float(getattr(config, "TRAIL_PCT", 4.0))
LOSER_EXIT_THRESHOLD = float(getattr(config, "LOSER_EXIT_THRESHOLD", -0.05))
HALT_ENTRIES = False
_DATA_DIR = pathlib.Path(getattr(config, "DATA_DIR", "."))
_BLACKLIST_FILE = _DATA_DIR / "blacklist.json"
_BLACKLIST_TTL_DAYS = 15

# Bond ETFs and low-vol ETFs that should never be shorted
_SHORT_BLACKLIST = {
    'TLT', 'IEF', 'SHY', 'BND', 'AGG', 'LQD', 'HYG', 'JNK',
    'VCIT', 'VCSH', 'VCLT', 'BSV', 'BIV', 'BLV', 'VCRB',
    'TBIL', 'SHV', 'SGOV', 'SCHO', 'SCHR', 'SCHZ',
    'SPIP', 'STIP', 'TIP', 'TIPX',
    'SJNK', 'ANGL', 'HYLS', 'PGHY', 'PCY',
    'IBDS', 'IBDT', 'IBDY', 'IBDZ',
    'VMBS', 'MBB', 'GNMA',
    'TOTL', 'FNDX', 'FXNAX',
    'UUP', 'FXE', 'FXY', 'FXB',
    'GLD', 'SLV', 'IAU', 'GLDM',
    'VIX', 'VIXY', 'UVXY',
}


def _load_blacklist() -> set:
    base = {
        "POEL", "BEEP", "SAFX", "CBUS", "ALGS", "AMOD", "RXT",
        "TGEN", "SHMD", "ARBE", "RDCM", "OUST", "FDMT", "CTM", "CYPH",
        "GLOB", "SSPC", "CXE", "HWM", "DCTH", "ARES",
    }
    if not _BLACKLIST_FILE.exists():
        return base
    try:
        data = json.loads(_BLACKLIST_FILE.read_text())
        now = datetime.utcnow()
        cutoff = now - timedelta(days=_BLACKLIST_TTL_DAYS)
        if isinstance(data, list):
            active = {s: now.isoformat() for s in data}
        elif isinstance(data, dict):
            active = {
                s: ts for s, ts in data.items()
                if datetime.fromisoformat(ts) > cutoff
            }
        else:
            active = {}
        _BLACKLIST_FILE.write_text(json.dumps(active, indent=2))
        expired = set(data.keys() if isinstance(data, dict) else data) - set(active.keys())
        if expired:
            logger.info("Blacklist cleanup — expired %d symbols: %s", len(expired), sorted(expired))
        return base | set(active.keys())
    except Exception:
        logger.exception("Failed to load blacklist")
        return base


def _save_blacklist() -> None:
    base = {
        "POEL", "BEEP", "SAFX", "CBUS", "ALGS", "AMOD", "RXT",
        "TGEN", "SHMD", "ARBE", "RDCM", "OUST", "FDMT", "CTM", "CYPH",
        "GLOB", "SSPC", "CXE", "HWM", "DCTH", "ARES",
    }
    try:
        existing = {}
        if _BLACKLIST_FILE.exists():
            try:
                data = json.loads(_BLACKLIST_FILE.read_text())
                if isinstance(data, dict):
                    existing = data
            except Exception:
                pass
        now = datetime.utcnow().isoformat()
        updated = {**existing}
        for symbol in BLACKLIST - base:
            if symbol not in updated:
                updated[symbol] = now
        _BLACKLIST_FILE.write_text(json.dumps(updated, indent=2))
    except Exception:
        logger.exception("Failed to save blacklist")


def maybe_blacklist(symbol: str, return_pct: float) -> None:
    if return_pct < LOSER_EXIT_THRESHOLD:
        BLACKLIST.add(symbol)
        _save_blacklist()
        logger.info(
            "Blacklisted %s after %.1f%% loss — expires in %d days",
            symbol, return_pct * 100, _BLACKLIST_TTL_DAYS,
        )


BLACKLIST: set = _load_blacklist()

_LONG_HOLD_KINDS = ("smarttiq", "nexus")


def _entry_kind(entry: dict[str, Any] | None) -> str:
    if not entry:
        return ""
    strategy = str(entry.get("strategy", "")).lower()
    if strategy in _LONG_HOLD_KINDS:
        return strategy
    sig_type = str((entry.get("metadata") or {}).get("signal_type", "")).lower()
    return sig_type if sig_type in _LONG_HOLD_KINDS else strategy


def _cfg_float(name: str, default: float) -> float:
    return float(getattr(config, name, default) or default)


def _cfg_int(name: str, default: int) -> int:
    return int(getattr(config, name, default) or default)


def _cfg_int_zero_ok(name: str, default: int) -> int:
    """Like _cfg_int, but an explicit 0 stays 0 (used for '0 = unlimited' caps)."""
    try:
        return int(getattr(config, name, default))
    except Exception:
        return default


def _entry_blocklist() -> set[str]:
    raw = str(getattr(config, "ENTRY_BLOCKLIST", "") or "")
    return {s.strip().upper() for s in raw.split(",") if s.strip()}


def _entries_opened_today(ledger: dict[str, Any]) -> int:
    """New non-Tradetiq entries created today (ET), counted from the ledger so
    the daily cap survives restarts and redeploys."""
    today = datetime.now(ET).date()
    n = 0
    for entries in ledger.values():
        if not isinstance(entries, list):
            continue
        for e in entries:
            if not isinstance(e, dict) or str(e.get("strategy", "")).lower() in ("tradetiq", "newsbuy"):
                continue
            dt = _from_iso(e.get("created_at"))
            if dt is not None and dt.astimezone(ET).date() == today:
                n += 1
    return n


def _closed_within_hours(ledger: dict[str, Any], symbol: str, hours: float) -> bool:
    """True if `symbol` had a position closed within the last `hours` hours."""
    if hours <= 0:
        return False
    entries = ledger.get(symbol, [])
    if not isinstance(entries, list):
        return False
    cutoff = datetime.now(ET) - timedelta(hours=hours)
    for e in entries:
        if not isinstance(e, dict) or e.get("status") == "open":
            continue
        dt = _from_iso(e.get("closed_at"))
        if dt is not None and dt.astimezone(ET) >= cutoff:
            return True
    return False


def _cfg_any_float(*names: str, default: float = 0.0) -> float:
    for name in names:
        value = getattr(config, name, None)
        if value is not None:
            try:
                return float(value)
            except Exception:
                continue
    return float(default)


def _ratchet_tiers() -> list[tuple[float, float]]:
    """
    Parses TRAILING_STOP_RATCHET ("gain1:trail1,gain2:trail2,...") into a
    list of (gain_threshold, trail_pct) pairs sorted by gain threshold. See
    the config comment for the full rationale. Malformed entries are
    skipped rather than raising, since this runs on every protect pass.
    """
    raw = str(getattr(config, "TRAILING_STOP_RATCHET", "") or "").strip()
    if not raw:
        return []
    tiers: list[tuple[float, float]] = []
    for part in raw.split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        gain_str, _, trail_str = part.partition(":")
        try:
            tiers.append((float(gain_str), float(trail_str)))
        except ValueError:
            continue
    tiers.sort(key=lambda t: t[0])
    return tiers


async def _avg_daily_range_pct(symbol: str, days: int = 14) -> float | None:
    """
    Average (high - low) / close over the last ~`days` daily bars, as a
    fraction (0.012 = 1.2%). None when there isn't enough data to say, in
    which case callers fail OPEN (don't block the entry). Used by the
    MIN_DAILY_RANGE_PCT entry floor: a low-volatility fund that typically
    moves a few tenths of a percent a day cannot reach a take-profit and just
    gets flushed flat by the stagnant exit the next morning, paying the spread
    both ways for nothing.
    """
    try:
        bars = await get_bars(symbol, timeframe="1Day", limit=days + 1)
    except Exception:
        logger.exception("daily range lookup failed for %s", symbol)
        return None
    ranges: list[float] = []
    for b in (bars or [])[-days:]:
        try:
            h = float(b.get("h") or 0)
            l = float(b.get("l") or 0)
            c = float(b.get("c") or 0)
        except Exception:
            continue
        if c > 0 and h >= l > 0:
            ranges.append((h - l) / c)
    if len(ranges) < 5:
        return None
    return sum(ranges) / len(ranges)


def compute_momentum_score(signal: dict[str, Any]) -> float:
    metadata = signal.get("metadata", {}) or {}
    base_score = float(signal.get("score", 0.0) or 0.0)
    confidence = float(signal.get("confidence", 0.0) or 0.0)
    volume_ratio = float(metadata.get("volume_ratio", 1.0) or 1.0)
    velocity_score = float(metadata.get("velocity_score", 0.25) or 0.25)
    news_spike = bool(metadata.get("news_spike", False))
    spike_bonus = 0.10 if news_spike else 0.0
    social_proxy = min(1.0, velocity_score + spike_bonus)
    news_confidence = float(metadata.get("news_confidence", 0.0) or 0.0)
    insider_adj = float(metadata.get("insider_adjustment", 0.0) or 0.0)
    insider_score = min(1.0, max(0.0, insider_adj + 0.5))
    vol_normalized = min(1.0, max(0.0, (volume_ratio - 1.0) / 3.0))
    score = (
        0.30 * social_proxy
        + 0.20 * news_confidence
        + 0.20 * vol_normalized
        + 0.10 * insider_score
        + 0.10 * base_score
        + 0.10 * confidence
    )
    return round(min(1.0, max(0.0, score)), 4)


def compute_short_score(signal: dict[str, Any]) -> float:
    metadata = signal.get("metadata", {}) or {}
    base_score = float(signal.get("score", 0.0) or 0.0)
    confidence = float(signal.get("confidence", 0.0) or 0.0)
    volume_ratio = float(metadata.get("volume_ratio", 1.0) or 1.0)
    volume_acceleration = float(metadata.get("volume_acceleration", 1.0) or 1.0)
    vol_fade = min(1.0, max(0.0, (1.0 - volume_ratio) / 0.5))
    accel_fade = min(1.0, max(0.0, (1.0 - volume_acceleration) / 0.5))
    news_confidence = float(metadata.get("news_confidence", 0.0) or 0.0)
    news_label = str(metadata.get("news_label", "neutral")).lower()
    news_bearish = news_confidence if news_label == "negative" else 0.0
    score = (
        0.35 * base_score
        + 0.25 * confidence
        + 0.20 * vol_fade
        + 0.10 * accel_fade
        + 0.10 * news_bearish
    )
    return round(min(1.0, max(0.0, score)), 4)


def trade_priority(signal: dict[str, Any]) -> float:
    metadata = signal.get("metadata", {}) or {}
    momentum_score = compute_momentum_score(signal)
    score = float(signal.get("score", 0.0) or 0.0)
    confidence = float(signal.get("confidence", 0.0) or 0.0)
    volume_ratio = float(metadata.get("volume_ratio", 0.0) or 0.0)
    volume_acceleration = float(metadata.get("volume_acceleration", 0.0) or 0.0)
    breakout = 1.0 if bool(metadata.get("breakout", False)) else 0.0
    news_strength = float(metadata.get("news_strength", 0.0) or 0.0)
    return (
        0.40 * momentum_score
        + 0.30 * confidence
        + 0.20 * score
        + 0.05 * max(0.0, volume_ratio - 1.0)
        + 0.03 * max(0.0, volume_acceleration - 1.0)
        + 0.02 * breakout
        + 0.02 * news_strength
    )


def size_multiplier(momentum_score: float) -> float:
    if momentum_score < 0.35:
        return 0.5
    if momentum_score < 0.60:
        return 0.8
    if momentum_score < 0.95:
        return 1.0
    if momentum_score < 1.30:
        return 1.35
    return 1.70


def build_exit_plan(signal: dict[str, Any], bars_held: int = 0, green_gain_pct: float = 0.0) -> dict[str, float | bool]:
    agent = str(signal.get("agent", "")).lower()
    metadata = signal.get("metadata", {}) or {}
    signal_type = str(metadata.get("signal_type", "")).lower()
    is_long_hold = (agent == "tradetiq" and signal_type in ("smarttiq", "nexus"))
    if is_long_hold:
        return {
            "take_profit_pct": 0.40,
            "stop_loss_pct": 0.08,
            "use_trailing": False,
            "trailing_stop_pct": 0.0,
        }
    momentum_score = compute_momentum_score(signal)
    if momentum_score < 0.35:
        tp, sl = 0.008, 0.005
    elif momentum_score < 0.60:
        tp, sl = 0.012, 0.007
    elif momentum_score < 0.95:
        tp, sl = 0.018, 0.010
    elif momentum_score < 1.30:
        tp, sl = 0.025, 0.012
    else:
        tp, sl = 0.035, 0.015
    tighten_after_bars = _cfg_int("EXIT_TIGHTEN_AFTER_BARS", 3)
    tight_loss_stop_pct = _cfg_float("TIGHT_LOSS_STOP_PCT", 0.004)
    if bars_held >= tighten_after_bars and green_gain_pct <= 0.0:
        sl = min(sl, tight_loss_stop_pct)
    # The trailing-stop percent now tracks this trade's own momentum-scaled
    # stop_loss_pct instead of a flat TRAILING_STOP_PCT (previously defaulted
    # to 4% regardless of the trade's actual risk tier). A signal sized as a
    # tight 0.5% scalp was previously protected by a stop up to 8x wider than
    # the risk it was scored on; the trailing stop now matches what was
    # actually calculated. An optional TRAILING_STOP_PCT config value still
    # acts as a ceiling, for anyone who wants a floor on how tight it can get.
    trailing_stop_pct = round(sl * 100, 3)
    # Low-momentum signals land at 0.5%, which is inside normal bid-ask noise
    # for a volatile ticker and gets stopped out almost instantly regardless
    # of whether the signal's direction call was correct (observed on CBRX:
    # a 70-second round trip on a stock that had just dropped 13.8% the prior
    # day). Floor keeps weak signals cut fast without being noise-sensitive.
    trailing_stop_floor = _cfg_float("TRAILING_STOP_FLOOR_PCT", 1.0)
    if trailing_stop_floor > 0:
        trailing_stop_pct = max(trailing_stop_pct, trailing_stop_floor)
    trailing_stop_cap = _cfg_float("TRAILING_STOP_PCT", 0.0)
    if trailing_stop_cap > 0:
        trailing_stop_pct = min(trailing_stop_pct, trailing_stop_cap)
    return {
        "take_profit_pct": tp,
        "stop_loss_pct": sl,
        "use_trailing": True,
        "trailing_stop_pct": trailing_stop_pct,
    }


def load_all_tradable_symbols(trading_client: Any) -> list[str]:
    if trading_client is None:
        return list(getattr(config, "SYMBOL_UNIVERSE", []))
    try:
        req = GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY)
        assets = trading_client.get_all_assets(req)
    except Exception:
        logger.exception("failed to load alpaca assets")
        return list(getattr(config, "SYMBOL_UNIVERSE", []))
    symbols: list[str] = []
    for asset in assets:
        try:
            symbol = getattr(asset, "symbol", None)
            if not symbol:
                continue
            if not getattr(asset, "active", False):
                continue
            if not getattr(asset, "tradable", False):
                continue
            if str(getattr(asset, "class", "")).lower() != "us_equity":
                continue
            symbols.append(symbol)
        except Exception:
            continue
    return sorted(set(symbols))


def already_have_position(trading_client: Any, symbol: str) -> bool:
    try:
        trading_client.get_open_position(symbol)
        return True
    except Exception:
        return False


def under_position_limit(trading_client: Any) -> bool:
    try:
        positions = trading_client.get_all_positions()
        if len(positions) >= MAX_POSITIONS:
            logger.info("Position cap reached: %s/%s", len(positions), MAX_POSITIONS)
            return False
        return True
    except Exception:
        return True


def check_daily_loss_limit(trading_client: Any) -> bool:
    try:
        account = trading_client.get_account()
        today_pl = float(account.equity) - float(account.last_equity)
        if today_pl <= DAILY_LOSS_LIMIT:
            logger.warning("DAILY LOSS LIMIT HIT: %.2f — halting all entries", today_pl)
            return True
        return False
    except Exception:
        return False


def market_is_bullish(data_client: Any) -> bool:
    try:
        if data_client is None:
            return True
        bars = data_client.get_stock_bars("SPY", "1Min", limit=30).df
        if bars is None or bars.empty:
            return True
        spy_change = (bars["close"].iloc[-1] - bars["close"].iloc[0]) / bars["close"].iloc[0]
        if spy_change < MARKET_FILTER_THRESHOLD:
            logger.info("Market filter: SPY %.2f%% — skipping entries", spy_change * 100)
            return False
        return True
    except Exception:
        logger.exception("market filter failed")
        return True


def close_losing_positions(trading_client: Any, threshold_pct: float = LOSER_EXIT_THRESHOLD) -> None:
    try:
        positions = trading_client.get_all_positions()
        losers = sorted(
            [p for p in positions if float(p.unrealized_plpc) < threshold_pct],
            key=lambda p: float(p.unrealized_plpc),
        )
        for p in losers:
            if p.symbol in _PENDING_SELLS:
                continue
            logger.info("Closing loser: %s %.1f%%", p.symbol, float(p.unrealized_plpc) * 100)
            _PENDING_SELLS.add(p.symbol)
            try:
                place_market_sell(p.symbol, abs(float(p.qty)))
                maybe_blacklist(p.symbol, float(p.unrealized_plpc))
            finally:
                _PENDING_SELLS.discard(p.symbol)
    except Exception:
        logger.exception("loser sweep failed")


class botV3:
    def __init__(
        self,
        symbols: Optional[Iterable[str]] = None,
        trading_client: Any | None = None,
        use_news: bool = True,
        use_volume: bool = True,
        use_momentum: bool = True,
        use_forecast: bool = True,
        use_fundamentals: bool = True,
        use_wallet: bool = True,
        use_insider: bool = True,
        max_concurrent_symbols: int = 50,
        batch_size: int = 50,
        cooldown_minutes: int = 20,
        buy_power_cap: float = 0.20,
        early_entry_threshold: float = 0.55,
        volume_ratio_entry: float = 1.15,
        volume_ratio_exit: float = 0.95,
    ) -> None:
        self.trading_client = trading_client
        self.symbols = list(symbols) if symbols is not None else load_all_tradable_symbols(trading_client)
        self.use_news = use_news
        self.use_volume = use_volume
        self.use_momentum = use_momentum
        self.use_forecast = use_forecast
        self.use_fundamentals = use_fundamentals
        self.use_wallet = use_wallet
        self.use_insider = use_insider
        self.max_concurrent_symbols = max(1, int(max_concurrent_symbols))
        self.batch_size = max(1, int(batch_size))
        self.cooldown_minutes = max(1, int(cooldown_minutes))
        self.buy_power_cap = max(0.01, min(float(buy_power_cap), 1.0))
        self.early_entry_threshold = max(0.0, min(float(early_entry_threshold), 1.0))
        self.volume_ratio_entry = max(0.0, float(volume_ratio_entry))
        self.volume_ratio_exit = max(0.0, float(volume_ratio_exit))
        self.agents: list[Any] = []
        self.exit_tighten_after_bars = _cfg_int("EXIT_TIGHTEN_AFTER_BARS", 3)
        self.tight_loss_stop_pct = _cfg_float("TIGHT_LOSS_STOP_PCT", 0.004)
        self.trailing_trigger_pct = _cfg_float("TRAILING_TRIGGER_PCT", 0.008)
        self.trailing_stop_pct = _cfg_float("TRAILING_STOP_PCT", 4.0)
        self.market_filter_threshold = _cfg_float("MARKET_FILTER_THRESHOLD", -0.005)
        self.market_filter_enabled = bool(getattr(config, "MARKET_FILTER_ENABLED", False))
        self.daily_position_cap = _cfg_int("DAILY_POSITION_CAP", MAX_POSITIONS)
        self.time_exit_minutes = _cfg_int("TIME_EXIT_MINUTES", 90)
        self.session_flatten_time = getattr(config, "SESSION_FLATTEN_TIME", "15:45")
        self.vix_threshold = _cfg_float("VIX_THRESHOLD", 25.0)
        self.vix_size_multiplier = _cfg_float("VIX_SIZE_MULTIPLIER", 0.5)
        self.order_size_multiplier = 1.0
        self._open_positions_cache: dict[str, float] | None = None
        self._bars_cache: dict[Any, Any] = {}
        self._news_cache: dict[Any, Any] = {}
        self._LAST_LOSER_SWEEP: datetime | None = None
        self._session_date: Any = None

        use_wave = bool(getattr(config, "USE_WAVE_AGENT", False))
        use_default = bool(getattr(config, "USE_DEFAULT_AGENTS", True))
        if use_default:
            if self.use_news:
                self.agents.append(NewsAgent())
            if self.use_volume:
                self.agents.append(VolumeAgent())
            if self.use_momentum:
                self.agents.append(MomentumAgent())
            if self.use_forecast:
                self.agents.append(ForecastAgent())
            if self.use_fundamentals:
                self.agents.append(FundamentalsAgent())
            if self.use_wallet:
                self.agents.append(WalletAgent())
            if self.use_insider:
                self.agents.append(InsiderAgent())
            self.agents.append(SocialAgent())
        if use_wave:
            self.agents.append(WaveAgent())
            logger.info("WaveAgent enabled")
        use_ares = bool(getattr(config, "USE_ARES_AGENT", False))
        if use_ares:
            self.agents.append(AresAgent())
            logger.info("AresAgent enabled")
        use_intraday = bool(getattr(config, "USE_INTRADAY_AGENT", False))
        if use_intraday:
            self.agents.append(IntradayAgent())
            logger.info("IntradayAgent enabled (Ripple/Ares/Wave/Surge)")
        use_tradetiq = bool(getattr(config, "USE_TRADETIQ_AGENT", False))
        if use_tradetiq:
            self.agents.append(TradetiqAgent())
            logger.info("TradetiqAgent enabled")

    def _reset_cycle_cache(self) -> None:
        from backend.services.bars_service import clear_bars_cache
        clear_bars_cache()
        self._open_positions_cache = None
        self._bars_cache = {}
        self._news_cache = {}

    def _load_open_positions(self) -> dict[str, float]:
        if self._open_positions_cache is not None:
            return self._open_positions_cache
        if self.trading_client is None:
            self._open_positions_cache = {}
            return {}
        positions: dict[str, float] = {}
        try:
            raw_positions = self.trading_client.get_all_positions()
            for p in raw_positions:
                try:
                    positions[p.symbol] = float(p.qty or 0)
                except Exception:
                    continue
        except Exception:
            logger.exception("failed to load open positions")
        self._open_positions_cache = positions
        return positions

    def _load_position_objects(self) -> list[Any]:
        if self.trading_client is None:
            return []
        try:
            from backend import scouttiq as _sq3
            return [p for p in self.trading_client.get_all_positions() if not _sq3.is_held(str(getattr(p, "symbol", "")).upper())]
        except Exception:
            logger.exception("failed to fetch position objects")
            return []

    def _position_unrealized_plpc(self, position: Any) -> float | None:
        try:
            value = getattr(position, "unrealized_plpc", None)
            if value is None:
                return None
            return float(value)
        except Exception:
            return None

    def _position_unrealized_pl(self, position: Any) -> float | None:
        try:
            value = getattr(position, "unrealized_pl", None)
            if value is None:
                return None
            return float(value)
        except Exception:
            return None

    async def _liquidate_loser_sweep(self, ledger: Any) -> None:
        global _LAST_LOSER_SWEEP
        if not _is_regular_market_hours():
            # This sweep cancels the position's existing protective order
            # (trailing stop / hard stop / limit) and replaces it with a
            # plain market sell (time_in_force="day"). Outside 9:30-4:00 ET
            # that market sell cannot fill, so firing here would only strip
            # real, working protection for a sell that's doomed to fail —
            # leaving the position naked until the next protect pass. Skip
            # and let the resting order keep doing its job; this sweep
            # picks the position back up the moment regular hours resume.
            return
        _now = datetime.now(ET)
        if _LAST_LOSER_SWEEP is not None:
            elapsed = (_now - _LAST_LOSER_SWEEP).total_seconds()
            if elapsed < 300:
                logger.debug("loser_sweep: skipping — ran %.0fs ago", elapsed)
                return
        _LAST_LOSER_SWEEP = _now
        positions = self._load_position_objects()
        if not positions:
            logger.debug("loser_sweep: no open positions")
            return
        candidates: list[tuple[float, Any]] = []
        for p in positions:
            symbol = getattr(p, "symbol", "")
            qty = float(getattr(p, "qty", 0) or 0)
            plpc = self._position_unrealized_plpc(p)
            if not symbol or qty == 0:
                continue  # covers both longs and shorts — Alpaca reports
                # unrealized_plpc positive-for-winning on either side, so
                # the -5% threshold below means the same thing regardless
            if plpc is None:
                continue
            candidates.append((plpc, p))
        candidates.sort(key=lambda x: x[0])
        for plpc, p in candidates:
            symbol = getattr(p, "symbol", "")
            qty = float(getattr(p, "qty", 0) or 0)
            is_short = qty < 0
            if plpc > LOSER_EXIT_THRESHOLD:
                continue
            if symbol in _PENDING_SELLS:
                continue
            if _FAILED_SELL_ATTEMPTS.get(symbol, 0) >= _MAX_SELL_ATTEMPTS:
                logger.debug("loser_sweep_skip symbol=%s reason=too_many_failed_attempts", symbol)
                continue
            in_cooldown, cooldown_until = is_in_cooldown(ledger, symbol)
            if in_cooldown:
                continue
            # Longs are protected by a resting SELL order; shorts by a
            # resting BUY order (covers the short). Match the side that
            # actually applies to this position.
            match_side = "buy" if is_short else "sell"
            existing_orders = await _get_open_orders_for_symbol(symbol)
            active_exits = [
                o for o in existing_orders
                if str(o.get("side", "")).lower() == match_side
                and str(o.get("status", "")).lower() in ("new", "held", "accepted")
                and str(o.get("type", "")).lower() in ("trailing_stop", "stop", "limit")
            ]
            if active_exits:
                # The -5% backstop is a last line of defense — it must fire even
                # when a stop/trailing-stop order is already resting on this
                # position, since the whole point is to catch cases where that
                # order didn't do its job (gap-through, stuck/rejected order,
                # API hiccup). Cancel it and sell/cover at market now, same
                # cancel-then-close pattern used by the time exits and the
                # momentum/volume-fade exit override.
                logger.info(
                    "loser_sweep for %s overriding active %s order (plpc=%.4f)",
                    symbol, active_exits[0].get("type"), plpc,
                )
                for o in active_exits:
                    await _cancel_order_by_id(str(o.get("id", "")))
                await asyncio.sleep(1.0)
            _PENDING_SELLS.add(symbol)
            try:
                logger.info(
                    "loser_sweep_%s symbol=%s qty=%.4f unrealized_plpc=%.6f",
                    "cover" if is_short else "sell", symbol, qty, plpc,
                )
                if is_short:
                    from backend.execution import place_market_cover
                    order_id = await place_market_cover(symbol, abs(qty))
                else:
                    order_id = await place_market_sell(symbol, qty)
                if order_id:
                    fill_price = None
                    try:
                        pos_objects = self._load_position_objects()
                        pos = next((p for p in pos_objects if getattr(p, "symbol", "") == symbol), None)
                        if pos:
                            fill_price = float(getattr(pos, "current_price", None) or 0) or None
                    except Exception:
                        pass
                    close_entry(
                        ledger,
                        symbol=symbol,
                        order_id=order_id,
                        exit_price=fill_price,
                        reason="loser_sweep",
                        cooldown_minutes=self.cooldown_minutes,
                    )
                    _BOUGHT_THIS_SESSION.add(symbol)
                    logger.info("loser_sweep_submitted symbol=%s order_id=%s qty=%.4f", symbol, order_id, qty)
                else:
                    _FAILED_SELL_ATTEMPTS[symbol] = _FAILED_SELL_ATTEMPTS.get(symbol, 0) + 1
                    logger.warning("loser_sweep_failed symbol=%s qty=%.4f attempts=%d", symbol, qty, _FAILED_SELL_ATTEMPTS[symbol])
                    if _FAILED_SELL_ATTEMPTS.get(symbol, 0) >= _MAX_SELL_ATTEMPTS:
                        logger.warning("Blacklisting %s — too many failed sell attempts", symbol)
                        BLACKLIST.add(symbol)
                        _BOUGHT_THIS_SESSION.add(symbol)
            except Exception:
                logger.exception("loser_sweep_exception symbol=%s qty=%.4f", symbol, qty)
            finally:
                _PENDING_SELLS.discard(symbol)

    async def _rotate_weakest_position(
        self, ledger: Any, new_priority: float, margin: float,
    ) -> str | None:
        """
        Called only when the book is already at MAX_POSITIONS and a ranked
        candidate (see trade_priority / candidates.sort in _handle_signals)
        is ready to buy. Finds the open long position with the lowest
        trade_priority score recorded at its own entry and, if the new
        candidate beats it by at least `margin`, sells it at market to free
        a slot. Positions already up more than ROTATION_MAX_WINNER_PLPC are
        never rotation targets — a stale, low entry-time priority score
        isn't a reason to cut a position that's actually working; its own
        take-profit/trailing-stop stays in charge of that exit. Long-hold
        positions (smarttiq/nexus) are excluded too — their exit plan
        assumes a multi-week hold, not a same-cycle swap. Returns the
        rotated-out symbol, or None if nothing was rotated.
        """
        if not _is_regular_market_hours():
            # Same reasoning as every other sell path here: a market sell
            # submitted outside 9:30-4:00 ET can't fill, so rotating now
            # would strip a resting stop/trailing-stop for a sell that's
            # doomed to fail. Skip; the cap just stays enforced (no new buy)
            # until regular hours resume.
            return None
        positions = self._load_position_objects()
        if not positions:
            return None
        max_winner_plpc = _cfg_float("ROTATION_MAX_WINNER_PLPC", 0.015)
        weakest: tuple[float, str, Any, float] | None = None
        for p in positions:
            symbol = getattr(p, "symbol", "")
            qty = float(getattr(p, "qty", 0) or 0)
            if not symbol or qty <= 0:
                continue  # shorts aren't rotation targets
            if symbol in _PENDING_SELLS or symbol in _PENDING_BUYS:
                continue
            plpc = self._position_unrealized_plpc(p)
            if plpc is not None and plpc > max_winner_plpc:
                continue
            entries = ledger.get(symbol, [])
            open_entry = (
                next((e for e in reversed(entries) if e.get("status") == "open"), None)
                if isinstance(entries, list) else None
            )
            if _entry_kind(open_entry) in _LONG_HOLD_KINDS:
                continue
            if str((open_entry or {}).get("strategy", "")).lower() == "newsbuy":
                continue  # news-buys carry no entry priority score; never the first rotation victim
            held_priority = float(((open_entry or {}).get("metadata", {}) or {}).get("priority", 0.0) or 0.0)
            if weakest is None or held_priority < weakest[0]:
                weakest = (held_priority, symbol, p, qty)
        if weakest is None:
            return None
        held_priority, symbol, p, qty = weakest
        if new_priority < held_priority + margin:
            logger.debug(
                "rotation_skip weakest=%s held_priority=%.3f candidate_priority=%.3f margin=%.3f",
                symbol, held_priority, new_priority, margin,
            )
            return None
        existing_orders = await _get_open_orders_for_symbol(symbol)
        active_exits = [
            o for o in existing_orders
            if str(o.get("side", "")).lower() == "sell"
            and str(o.get("status", "")).lower() in ("new", "held", "accepted")
            and str(o.get("type", "")).lower() in ("trailing_stop", "stop", "limit")
        ]
        if active_exits:
            for o in active_exits:
                await _cancel_order_by_id(str(o.get("id", "")))
            await asyncio.sleep(1.0)
        _PENDING_SELLS.add(symbol)
        try:
            order_id = await place_market_sell(symbol, qty)
            if not order_id:
                logger.warning("rotation_sell_failed symbol=%s qty=%.4f", symbol, qty)
                return None
            fill_price = None
            try:
                fill_price = float(getattr(p, "current_price", None) or 0) or None
            except Exception:
                pass
            close_entry(
                ledger,
                symbol=symbol,
                order_id=order_id,
                exit_price=fill_price,
                reason="priority_rotation",
                cooldown_minutes=self.cooldown_minutes,
            )
            _BOUGHT_THIS_SESSION.add(symbol)
            logger.info(
                "priority_rotation symbol=%s held_priority=%.3f replaced_by_priority=%.3f",
                symbol, held_priority, new_priority,
            )
            return symbol
        except Exception:
            logger.exception("rotation_sell_exception symbol=%s qty=%.4f", symbol, qty)
            return None
        finally:
            _PENDING_SELLS.discard(symbol)

    async def submit_order(self, **kwargs):
        try:
            return await execution_place_bracket_buy(**kwargs)
        except Exception:
            logger.exception("submit_order failed kwargs=%s", kwargs)
            raise

    async def _run_agent(self, agent: Any, symbol: str) -> Optional[dict[str, Any]]:
        try:
            result = await agent.analyze(symbol)
            if isinstance(result, dict):
                return result
            return None
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("agent_failed symbol=%s agent=%s", symbol, getattr(agent, "name", "unknown"))
            return None

    async def _analyze_symbol(self, symbol: str, sem: asyncio.Semaphore) -> list[dict[str, Any]]:
        async with sem:
            tasks = [asyncio.create_task(self._run_agent(agent, symbol)) for agent in self.agents]
            try:
                gathered = await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                for t in tasks:
                    t.cancel()
                raise
            results: list[dict[str, Any]] = []
            for item in gathered:
                if isinstance(item, dict):
                    results.append(item)
            return results

    async def _scan_batch(self, batch: list[str]) -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(self.max_concurrent_symbols)
        tasks = [asyncio.create_task(self._analyze_symbol(symbol, sem)) for symbol in batch]
        try:
            gathered = await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            for t in tasks:
                t.cancel()
            raise
        signals: list[dict[str, Any]] = []
        for item in gathered:
            if isinstance(item, list):
                signals.extend(item)
        return signals

    def _effective_signal_confidence(self, signal: dict[str, Any]) -> float:
        confidence = float(signal.get("confidence", 0.0) or 0.0)
        metadata = signal.get("metadata", {}) or {}
        agent = str(signal.get("agent", "")).lower()
        if agent == "news":
            news_conf = float(metadata.get("news_confidence", 0.0) or 0.0)
            news_label = str(metadata.get("news_label", "neutral") or "neutral").lower()
            confidence = max(confidence, news_conf)
            if news_label in {"positive", "negative"}:
                confidence = min(0.95, confidence * 1.10)
        if agent == "insider":
            confidence = max(0.0, min(1.0, confidence + self._insider_confidence_adjustment(signal)))
        return max(0.0, min(1.0, confidence))

    def _insider_confidence_adjustment(self, signal: dict[str, Any]) -> float:
        metadata = signal.get("metadata", {}) or {}
        stats = metadata.get("stats", {}) or {}
        thresholds = metadata.get("thresholds", {}) or {}
        trade_count = int(stats.get("trade_count", 0) or 0)
        win_rate = float(stats.get("win_rate", 0.0) or 0.0)
        min_trades = int(thresholds.get("min_trades", 100) or 100)
        min_win_rate = float(thresholds.get("min_win_rate", 0.70) or 0.70)
        insider_base_boost = _cfg_float("INSIDER_BASE_BOOST", 0.06)
        insider_low_penalty = _cfg_float("INSIDER_LOW_PENALTY", -0.08)
        if trade_count < min_trades or win_rate < min_win_rate:
            return insider_low_penalty
        trade_bonus = min(0.10, (trade_count - min_trades) / max(min_trades, 1) * 0.05)
        win_bonus = min(0.12, max(0.0, win_rate - min_win_rate) * 0.80)
        return insider_base_boost + trade_bonus + win_bonus

    def _current_position_count(self) -> int:
        return len(self._load_open_positions())

    def _parse_flatten_time(self) -> time:
        try:
            hh, mm = str(self.session_flatten_time).split(":")
            return time(int(hh), int(mm))
        except Exception:
            return time(15, 45)

    def _should_flatten_now(self) -> bool:
        now = self._et_now()
        if now.weekday() >= 5:
            return False
        current = now.time()
        flatten = self._parse_flatten_time()
        market_close = time(16, 0)
        return flatten <= current < market_close

    def _et_now(self) -> datetime:
        return datetime.now(ET)

    def _position_opened_today(self, position: Any) -> bool:
        opened_at = getattr(position, "opened_at", None) or getattr(position, "created_at", None) or getattr(position, "entry_time", None)
        if opened_at is None:
            return False
        try:
            if isinstance(opened_at, str):
                opened_dt = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
            else:
                opened_dt = opened_at
            if opened_dt.tzinfo is None:
                opened_dt = opened_dt.replace(tzinfo=ET)
            return opened_dt.astimezone(ET).date() == self._et_now().date()
        except Exception:
            return False

    def _position_age_minutes(self, position: Any) -> float | None:
        opened_at = getattr(position, "opened_at", None) or getattr(position, "created_at", None) or getattr(position, "entry_time", None)
        if opened_at is None:
            return None
        try:
            if isinstance(opened_at, str):
                opened_dt = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
            else:
                opened_dt = opened_at
            if opened_dt.tzinfo is None:
                opened_dt = opened_dt.replace(tzinfo=ET)
            return (self._et_now() - opened_dt.astimezone(ET)).total_seconds() / 60.0
        except Exception:
            return None

    async def _market_allows_longs(self) -> bool:
        if not self.market_filter_enabled:
            return True
        if not hasattr(self, "data_client") or self.data_client is None:
            return True
        try:
            spy_bars = self.data_client.get_stock_bars("SPY", "1Min", limit=30).df
            if spy_bars is None or spy_bars.empty:
                return True
            spy_change = (spy_bars["close"].iloc[-1] - spy_bars["close"].iloc[0]) / spy_bars["close"].iloc[0]
            if spy_change < self.market_filter_threshold:
                logger.info("Market filter: SPY down %.2f%% — skipping long entries", spy_change * 100)
                return False
            return True
        except Exception:
            logger.exception("market filter failed")
            return True

    def _vix_session_multiplier(self) -> float:
        return 1.0

    async def _close_position_market(self, symbol: str, qty: float, reason: str, ledger: Any) -> None:
        try:
            from backend import scouttiq as _sq  # SCOUTTIQ: held 5 sessions; only the daily-loss halt may override
            if reason != "daily_loss_halt" and _sq.is_held(symbol):
                return
        except Exception:
            pass
        try:
            if reason in ("intraday_time_exit", "stagnant_exit", "runner_volume_fade", "eod_sell_winner", "eod_flatten", "eod_red_open", "pullback_volume_fade"):
                existing_orders = await _get_open_orders_for_symbol(symbol)
                for o in existing_orders:
                    if str(o.get("side", "")).lower() == "sell":
                        await _cancel_order_by_id(str(o.get("id", "")))
                        logger.info("Time exit: cancelled existing sell order for %s", symbol)
                await asyncio.sleep(1.0)
            _sq_tok = None
            if reason == "daily_loss_halt":
                from backend import scouttiq as _sq2
                _sq_tok = _sq2.SCOUTTIQ_CTX.set(True)
            try:
                order_id = await place_market_sell(symbol, qty)
            finally:
                if _sq_tok is not None:
                    _sq2.SCOUTTIQ_CTX.reset(_sq_tok)
            if order_id:
                close_entry(ledger, symbol=symbol, order_id=order_id, exit_price=None, reason=reason, cooldown_minutes=self.cooldown_minutes)
                _BOUGHT_THIS_SESSION.add(symbol)
        except Exception:
            logger.exception("close_position_market failed symbol=%s reason=%s", symbol, reason)

    async def _session_exit_pass(self, ledger: Any) -> None:
        positions = self._load_position_objects()
        if not positions:
            return
        for p in positions:
            try:
                if not self._position_opened_today(p):
                    continue
                age = self._position_age_minutes(p)
                qty = float(getattr(p, "qty", 0) or 0)
                if qty <= 0:
                    continue
                if age is not None and age >= self.time_exit_minutes:
                    await self._close_position_market(getattr(p, "symbol", ""), qty, "time_exit_90m", ledger)
            except Exception:
                logger.exception("session_exit_pass failed symbol=%s", getattr(p, "symbol", "unknown"))

    async def _end_of_day_sweep(self, ledger: Any) -> None:
        if not self._should_flatten_now():
            return
        positions = self._load_position_objects()
        for p in positions:
            try:
                if not self._position_opened_today(p):
                    continue
                qty = float(getattr(p, "qty", 0) or 0)
                if qty > 0:
                    symbol = getattr(p, "symbol", "")
                    _sym_entries = ledger.get(symbol, [])
                    _sym_strategy = ""
                    if isinstance(_sym_entries, list):
                        _open = next((e for e in reversed(_sym_entries) if e.get("status") == "open"), None)
                        if _open:
                            _sym_strategy = _entry_kind(_open)
                    if _sym_strategy in ("smarttiq", "nexus"):
                        logger.info("EOD sweep skipped for %s — long-hold signal (%s)", symbol, _sym_strategy)
                        continue
                    await self._close_position_market(symbol, qty, "eod_sweep", ledger)
            except Exception:
                logger.exception("end_of_day_sweep failed symbol=%s", getattr(p, "symbol", "unknown"))

    async def _protect_one_position(self, p: dict[str, Any]) -> None:
        """Ensure ONE open position has a resting stop. Split out of
        _protect_positions so a failure on one symbol can't abort the whole
        pass and leave every later symbol in the list unprotected."""
        symbol = p.get("symbol")
        qty = float(p.get("qty", 0))
        if not symbol or qty == 0:
            return
        _ledger = load_ledger()
        _sym_entries = _ledger.get(symbol, [])
        _sym_open_entry = None
        if isinstance(_sym_entries, list):
            _sym_open_entry = next((e for e in reversed(_sym_entries) if e.get("status") == "open"), None)
        _sym_strategy = _entry_kind(_sym_open_entry) if _sym_open_entry else ""
        _is_long_hold = _sym_strategy in ("smarttiq", "nexus")
        _entry_trail = 0.0
        if _sym_open_entry:
            try:
                _entry_trail = float((_sym_open_entry.get("metadata") or {}).get("trailing_stop_pct") or 0.0)
            except Exception:
                _entry_trail = 0.0
        if _entry_trail > 0:
            _entry_trail = max(_entry_trail, _cfg_float("TRAILING_STOP_FLOOR_PCT", 1.0))
        if _sym_open_entry:
            _entry_created = _from_iso(_sym_open_entry.get("created_at"))
            if _entry_created and (datetime.now(ET) - _entry_created).total_seconds() < _PROTECT_GRACE_SECONDS:
                return
        orders = await _get_open_orders_for_symbol(symbol)
        order_types = [str(o.get("type", "")).lower() for o in orders]
        order_sides = [str(o.get("side", "")).lower() for o in orders]
        _exit_side = "sell" if qty > 0 else "buy"
        if not any(t in ("trailing_stop", "stop") for t, s in zip(order_types, order_sides) if s == _exit_side):
            # No stop at all. If a leftover bracket take-profit leg is still
            # live it reserves the shares and every stop we try gets rejected,
            # so clear it first and re-read the open orders.
            if await cancel_stray_bracket_legs(symbol, _exit_side):
                logger.warning("%s — cleared stray bracket take-profit leg before attaching stop", symbol)
                orders = await _get_open_orders_for_symbol(symbol)
                order_types = [str(o.get("type", "")).lower() for o in orders]
                order_sides = [str(o.get("side", "")).lower() for o in orders]
        if qty > 0:
            has_trailing = any(t == "trailing_stop" for t, s in zip(order_types, order_sides) if s == "sell")
            has_hard_stop = any(t == "stop" for t, s in zip(order_types, order_sides) if s == "sell")
            if _is_long_hold and not has_hard_stop:
                price = await get_latest_price(symbol)
                if price:
                    stop_price = round(price * 0.92, 2)
                    from backend.execution import _post_order
                    await _post_order({
                        "symbol": symbol,
                        "qty": str(int(qty)),
                        "side": "sell",
                        "type": "stop",
                        "time_in_force": "gtc",
                        "stop_price": str(stop_price),
                    })
                    logger.info("Long-hold %s — hard stop placed at %.2f (8%% below)", symbol, stop_price)
            if not has_trailing and not has_hard_stop and not _is_long_hold:
                logger.warning("Long %s — attempting trailing stop sell (has_hard_stop=%s)", symbol, has_hard_stop)
                trail_id = await place_trailing_stop_sell(symbol, qty, trail_percent=(_entry_trail or 5.0))
                if trail_id:
                    if has_hard_stop:
                        for o in orders:
                            if str(o.get("type", "")).lower() == "stop" and str(o.get("side", "")).lower() == "sell":
                                await _cancel_order_by_id(str(o.get("id", "")))
                                logger.info("Long %s — hard stop replaced by trailing stop", symbol)
                else:
                    if not has_hard_stop:
                        price = await get_latest_price(symbol)
                        if price:
                            stop_price = round(price * 0.95, 2)
                            from backend.execution import _post_order
                            _fb = await _post_order({
                                "symbol": symbol,
                                "qty": str(int(qty)),
                                "side": "sell",
                                "type": "stop",
                                "time_in_force": "gtc",
                                "stop_price": str(stop_price),
                            })
                            if _fb:
                                logger.warning("Long %s — hard stop fallback placed at %.2f", symbol, stop_price)
                            else:
                                logger.error("Long %s — UNPROTECTED: trailing stop AND hard stop fallback both failed (qty=%s)", symbol, qty)
                    else:
                        logger.warning("Long %s — trailing stop failed, hard stop still active", symbol)
            elif not _is_long_hold:
                await _top_up_stop_cover(symbol, qty, orders, _entry_trail or 5.0)
        elif qty < 0:
            has_trailing = any(t == "trailing_stop" for t, s in zip(order_types, order_sides) if s == "buy")
            has_hard_stop = any(t == "stop" for t, s in zip(order_types, order_sides) if s == "buy")
            if not has_trailing and not has_hard_stop:
                logger.warning("Short %s — attempting trailing stop buy (has_hard_stop=%s)", symbol, has_hard_stop)
                trail_id = await place_trailing_stop_buy(symbol, abs(qty), (_entry_trail or 4.0))
                if trail_id:
                    if has_hard_stop:
                        for o in orders:
                            if str(o.get("type", "")).lower() == "stop" and str(o.get("side", "")).lower() == "buy":
                                await _cancel_order_by_id(str(o.get("id", "")))
                                logger.info("Short %s — hard stop replaced by trailing stop", symbol)
                else:
                    if not has_hard_stop:
                        price = await get_latest_price(symbol)
                        if price:
                            stop_price = round(price * 1.02, 2)
                            from backend.execution import _post_order
                            _fb = await _post_order({
                                "symbol": symbol,
                                "qty": str(int(abs(qty))),
                                "side": "buy",
                                "type": "stop",
                                "time_in_force": "gtc",
                                "stop_price": str(stop_price),
                            })
                            if _fb:
                                logger.warning("Short %s — hard stop fallback placed at %.2f", symbol, stop_price)
                            else:
                                logger.error("Short %s — UNPROTECTED: trailing stop AND hard stop fallback both failed (qty=%s)", symbol, qty)
                    else:
                        logger.warning("Short %s — trailing stop failed, hard stop still active", symbol)

    def _schedule_post_sell_protect(self) -> None:
        """Sync hook called by execution.place_market_sell after a sell is
        accepted. Starts (or extends) a short background re-protect run."""
        import os as _o
        if _o.getenv("POST_SELL_PROTECT_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
            return
        t = _POST_SELL_STATE.get("task")
        if t is not None and not t.done():
            _POST_SELL_STATE["again"] = True
            return
        _POST_SELL_STATE["again"] = False
        _POST_SELL_STATE["task"] = asyncio.get_running_loop().create_task(self._post_sell_protect_run())

    async def _post_sell_protect_run(self) -> None:
        import os as _o
        try:
            raw = _o.getenv("POST_SELL_PROTECT_DELAYS", "6,25")
            delays = [max(0.0, float(x)) for x in raw.split(",") if x.strip()] or [6.0, 25.0]
        except Exception:
            delays = [6.0, 25.0]
        try:
            for d in delays:
                await asyncio.sleep(d)
                await self._protect_positions()
            if _POST_SELL_STATE.get("again"):
                _POST_SELL_STATE["again"] = False
                await asyncio.sleep(delays[0])
                await self._protect_positions()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("post-sell protect run failed")

    async def _protect_positions(self) -> None:
        """Serialised wrapper: the scan loop, the exit timer and the post-sell
        run can all call this, and two passes at once would both see 'no stop'
        and double-post."""
        try:
            from backend import execution as _exec_mod
            _exec_mod.register_post_sell_hook(self._schedule_post_sell_protect)
        except Exception:
            logger.exception("could not register post-sell hook")
        lock = _PROTECT_LOCK[0]
        if lock is None:
            lock = _PROTECT_LOCK[0] = asyncio.Lock()
        try:
            await asyncio.wait_for(lock.acquire(), timeout=90.0)
        except asyncio.TimeoutError:
            logger.warning("_protect_positions: another pass has run >90s; skipping this one")
            return
        try:
            await self._protect_positions_inner()
        finally:
            lock.release()

    async def _protect_positions_inner(self) -> None:
        if not _is_regular_market_hours():
            # A trailing stop or hard stop submitted here cannot fill until
            # the next regular session (Alpaca RTH rule — same one already
            # applied to monitor_hard_stops in execution.py). Submitting one
            # anyway just creates a resting order that *looks* like
            # protection in the order list but can't actually trigger
            # overnight — a false sense of safety. Skip; whatever real,
            # fillable protection is already resting (bracket leg, prior
            # trailing stop) stays untouched, and any position that's
            # genuinely unprotected gets picked up here the moment regular
            # hours resume.
            return
        try:
            positions = await _get_open_positions()
            for p in positions:
                try:
                    await self._protect_one_position(p)
                except Exception:
                    logger.exception("_protect_positions: failed on %s — continuing with the rest", p.get("symbol"))
        except Exception:
            logger.exception("_protect_positions failed")

    async def _ratchet_trailing_stops(self) -> None:
        """
        "Let it run": widens a long position's resting trailing stop once
        it's actually up by enough to earn more room, instead of leaving it
        pinned at the tight momentum-scaled width it started with (see
        build_exit_plan / TRAILING_STOP_FLOOR_PCT). That starting width is
        sized for the signal's risk AT ENTRY and never adjusted for how the
        trade performed afterward, so a position that took off was cut on
        the same small pullback that would've stopped out a signal that
        went nowhere. This only ever widens a stop (see TRAILING_STOP_RATCHET
        in config.py), never tightens one, and never touches a flat or
        losing position. The position's own hold-period exit
        (_intraday_time_exit_pass), the volume-fade/sell-signal override,
        and the -5% loser-sweep backstop are all untouched and can still
        close it regardless of this.
        """
        if not _is_regular_market_hours():
            # A replacement trailing stop submitted here can't fill outside
            # 9:30-4:00 ET either — same reasoning as every other sell path
            # in this file.
            return
        tiers = _ratchet_tiers()
        if not tiers:
            return
        try:
            positions = await _get_open_positions()
        except Exception:
            logger.exception("_ratchet_trailing_stops: failed to fetch positions")
            return
        if not positions:
            return
        ledger = load_ledger()
        for p in positions:
            symbol = p.get("symbol")
            qty = float(p.get("qty", 0) or 0)
            if not symbol or qty <= 0:
                continue  # long side only for now — shorts aren't covered by this ratchet
            if symbol in _PENDING_SELLS or symbol in _PENDING_BUYS:
                continue
            try:
                plpc = float(p.get("unrealized_plpc", 0) or 0)
            except Exception:
                continue
            entries = ledger.get(symbol, [])
            open_entry = (
                next((e for e in reversed(entries) if e.get("status") == "open"), None)
                if isinstance(entries, list) else None
            )
            if _entry_kind(open_entry) in _LONG_HOLD_KINDS:
                continue  # smarttiq/nexus use a hard stop, not a trailing stop
            meta = (open_entry or {}).get("metadata", {}) or {}
            current_trail = float(meta.get("ratchet_trail_pct") or meta.get("trailing_stop_pct") or 0.0)
            target_trail = current_trail
            for gain_threshold, trail_width in tiers:
                if plpc >= gain_threshold and trail_width > target_trail:
                    target_trail = trail_width
            if target_trail <= current_trail:
                continue  # hasn't earned a wider stop than it already has
            orders = await _get_open_orders_for_symbol(symbol)
            trailing_orders = [
                o for o in orders
                if str(o.get("side", "")).lower() == "sell"
                and str(o.get("type", "")).lower() == "trailing_stop"
                and str(o.get("status", "")).lower() not in ("filled", "canceled", "rejected", "expired")
            ]
            if not trailing_orders:
                # Nothing resting to widen — _protect_positions handles
                # attaching one in the first place.
                continue
            # The resting stop carries its own width. A position with no open
            # ledger entry has nowhere to remember a widening, so without this
            # check it was cancelled and replaced on every pass (~25 s) forever.
            _resting = 0.0
            for o in trailing_orders:
                try:
                    _resting = max(_resting, float(o.get("trail_percent") or 0.0))
                except Exception:
                    pass
            if _resting >= target_trail - 0.01:
                continue
            for o in trailing_orders:
                await _cancel_order_by_id(str(o.get("id", "")))
            await asyncio.sleep(1.0)
            try:
                new_trail_id = await place_trailing_stop_sell(symbol, qty, target_trail)
            except Exception:
                logger.exception("ratchet_widen_exception symbol=%s target=%.2f%%", symbol, target_trail)
                continue
            if new_trail_id:
                if open_entry is not None:
                    open_entry.setdefault("metadata", {})["ratchet_trail_pct"] = target_trail
                    save_ledger(ledger)
                logger.info(
                    "ratchet_widen symbol=%s unrealized_plpc=%.4f %.2f%%->%.2f%% order=%s",
                    symbol, plpc, current_trail, target_trail, new_trail_id,
                )
            else:
                logger.warning(
                    "ratchet_widen_failed symbol=%s unrealized_plpc=%.4f target=%.2f%% — position left on prior stop",
                    symbol, plpc, target_trail,
                )

    async def _volume_fade_exit_pass(self) -> None:
        """
        Exit for "runners": a long that is already up by VOLUME_FADE_MIN_GAIN_PCT
        is sold at market when its volume dries up — the last
        VOLUME_FADE_RECENT_MINUTES of volume running below VOLUME_FADE_RATIO of
        its earlier-session pace, on VOLUME_FADE_CONFIRM_CHECKS checks in a row
        (checks are at least VOLUME_FADE_CHECK_SECONDS apart, so one quiet
        minute can't trigger it). Winners only: losers and flat positions stay
        with their stop and the stagnant exit. The older signal-based
        volume-fade exit skips intraday-signal positions and needs volume
        metadata they never carry, so it never covered these.
        """
        if not bool(getattr(config, "VOLUME_FADE_EXIT_ENABLED", True)):
            return
        if not _is_regular_market_hours():
            return
        now_et = datetime.now(ET)
        if now_et.hour * 60 + now_et.minute >= 15 * 60 + 50:
            return  # the end-of-day sweep owns the close
        recent_min = _cfg_int("VOLUME_FADE_RECENT_MINUTES", 15)
        min_earlier = _cfg_float("VOLUME_FADE_MIN_EARLIER_MINUTES", 30.0)
        open_et = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
        if (now_et - open_et).total_seconds() / 60.0 < recent_min + min_earlier:
            return  # not enough of the session yet to measure a pace
        min_gain = _cfg_float("VOLUME_FADE_MIN_GAIN_PCT", 1.0) / 100.0
        ratio_thr = _cfg_float("VOLUME_FADE_RATIO", 0.5)
        confirm = max(1, _cfg_int("VOLUME_FADE_CONFIRM_CHECKS", 2))
        every = _cfg_float("VOLUME_FADE_CHECK_SECONDS", 120.0)
        min_shares = _cfg_float("VOLUME_FADE_MIN_EARLIER_SHARES", 1000.0)
        try:
            positions = await _get_open_positions()
        except Exception:
            logger.exception("_volume_fade_exit_pass: failed to fetch positions")
            return
        if not positions:
            return
        ledger = load_ledger()
        held = set()
        for p in positions:
            symbol = p.get("symbol")
            try:
                qty = float(p.get("qty", 0) or 0)
                plpc = float(p.get("unrealized_plpc", 0) or 0)
            except Exception:
                continue
            if not symbol or qty <= 0:
                continue  # long side only
            held.add(symbol)
            if plpc < min_gain:
                _VOLUME_FADE_STATE.pop(symbol, None)
                continue  # only runners
            if symbol in _PENDING_SELLS or symbol in _PENDING_BUYS:
                continue
            entries = ledger.get(symbol, [])
            open_entry = (
                next((e for e in reversed(entries) if e.get("status") == "open"), None)
                if isinstance(entries, list) else None
            )
            if open_entry is None or _entry_kind(open_entry) in _LONG_HOLD_KINDS:
                continue
            st = _VOLUME_FADE_STATE.setdefault(symbol, {"strikes": 0.0, "ts": 0.0})
            now_ts = datetime.now().timestamp()
            if now_ts - st["ts"] < every:
                continue
            st["ts"] = now_ts
            try:
                reading = await _volume_fade_reading(symbol, recent_min, now_et)
            except Exception:
                logger.exception("volume_fade_reading failed for %s", symbol)
                continue
            if reading is None:
                continue
            ratio, recent_rate, earlier_rate, earlier_minutes, earlier_shares = reading
            if earlier_minutes < min_earlier or earlier_shares < min_shares:
                st["strikes"] = 0.0
                continue  # not enough volume history to trust the ratio
            if ratio < ratio_thr:
                st["strikes"] += 1
            else:
                st["strikes"] = 0.0
            logger.info(
                "volume_fade_check symbol=%s gain=%.2f%% ratio=%.2f recent=%.1f/min earlier=%.1f/min strikes=%d/%d",
                symbol, plpc * 100.0, ratio, recent_rate, earlier_rate, int(st["strikes"]), confirm,
            )
            if st["strikes"] < confirm:
                continue
            logger.warning(
                "volume_fade_exit symbol=%s gain=%.2f%% ratio=%.2f (threshold %.2f) — selling the runner",
                symbol, plpc * 100.0, ratio, ratio_thr,
            )
            open_entry.setdefault("metadata", {})["volume_fade_ratio"] = round(ratio, 3)
            _PENDING_SELLS.add(symbol)
            try:
                await self._close_position_market(symbol, qty, "runner_volume_fade", ledger)
                save_ledger(ledger)
            finally:
                _PENDING_SELLS.discard(symbol)
            _VOLUME_FADE_STATE.pop(symbol, None)
        for sym in list(_VOLUME_FADE_STATE):
            if sym not in held:
                _VOLUME_FADE_STATE.pop(sym, None)

    async def _pullback_fade_pass(self) -> None:
        """
        Pullback + fading-volume exit for long positions that are NOT runners.
        Backtest (20 sessions, ~970 entries): after a 1.5-2% pullback from the
        high since entry, stocks whose volume had faded (last 15 min of volume
        below ~0.5x their earlier session pace) kept falling, while stocks that
        still had normal/strong volume recovered. Cutting the fading ones
        sooner than the flat trailing stop beat the flat stop in both halves of
        the sample; widening the stop on strong volume added nothing, so it is
        not done here. The resting trailing stop is left alone.
        PULLBACK_FADE_MODE: off (default) | shadow (log only) | on (market sell).
        Env: PULLBACK_FADE_DD_PCT=2.0, PULLBACK_FADE_RATIO=0.5,
        PULLBACK_FADE_CONFIRM_CHECKS=2, PULLBACK_FADE_CHECK_SECONDS=120,
        PULLBACK_FADE_MAX_PLPC_PCT=0.5 (only positions at/below this gain are
        checked, to limit data calls), PULLBACK_FADE_NEWSBUY=false.
        Never raises.
        """
        try:
            import os as _os
            mode = str(_os.environ.get("PULLBACK_FADE_MODE", "off")).strip().lower()
            if mode not in ("shadow", "on"):
                return
            if not _is_regular_market_hours():
                return
            now_et = datetime.now(ET)
            if now_et.hour * 60 + now_et.minute >= 15 * 60 + 50:
                return  # the end-of-day sweep owns the close

            def _ev(name: str, default: float) -> float:
                try:
                    return float(_os.environ.get(name, default))
                except Exception:
                    return float(default)

            recent_min = int(_ev("PULLBACK_FADE_RECENT_MINUTES", 15))
            min_earlier = _ev("PULLBACK_FADE_MIN_EARLIER_MINUTES", 30.0)
            dd_thr = _ev("PULLBACK_FADE_DD_PCT", 2.0)
            ratio_thr = _ev("PULLBACK_FADE_RATIO", 0.5)
            confirm = max(1, int(_ev("PULLBACK_FADE_CONFIRM_CHECKS", 2)))
            every = _ev("PULLBACK_FADE_CHECK_SECONDS", 120.0)
            min_shares = _ev("PULLBACK_FADE_MIN_EARLIER_SHARES", 1000.0)
            max_plpc = _ev("PULLBACK_FADE_MAX_PLPC_PCT", 0.5) / 100.0
            incl_news = str(_os.environ.get("PULLBACK_FADE_NEWSBUY", "")).strip().lower() in ("1", "true", "yes", "on")
            open_et = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
            if (now_et - open_et).total_seconds() / 60.0 < recent_min + min_earlier:
                return  # not enough of the session yet to measure a pace
            positions = await _get_open_positions()
            if not positions:
                return
            ledger = load_ledger()
            held: set[str] = set()
            for p in positions:
                symbol = p.get("symbol")
                try:
                    qty = float(p.get("qty", 0) or 0)
                    plpc = float(p.get("unrealized_plpc", 0) or 0)
                except Exception:
                    continue
                if not symbol or qty <= 0:
                    continue  # long side only
                held.add(symbol)
                if plpc > max_plpc:
                    _PULLBACK_FADE_STATE.pop(symbol, None)
                    continue
                if symbol in _PENDING_SELLS or symbol in _PENDING_BUYS:
                    continue
                entries = ledger.get(symbol, [])
                open_entry = (
                    next((e for e in reversed(entries) if e.get("status") == "open"), None)
                    if isinstance(entries, list) else None
                )
                if open_entry is None or _entry_kind(open_entry) in _LONG_HOLD_KINDS:
                    continue
                if str(open_entry.get("strategy", "")).lower() == "newsbuy" and not incl_news:
                    continue
                st = _PULLBACK_FADE_STATE.setdefault(symbol, {"strikes": 0.0, "ts": 0.0})
                now_ts = datetime.now().timestamp()
                if now_ts - st["ts"] < every:
                    continue
                st["ts"] = now_ts
                try:
                    entry_px = float(open_entry.get("entry_price") or p.get("avg_entry_price") or 0)
                    ct = str(open_entry.get("created_at") or "")
                    entry_dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                    if entry_dt.tzinfo is None:
                        entry_dt = entry_dt.replace(tzinfo=ZoneInfo("UTC"))
                    reading = await _pullback_fade_reading(symbol, recent_min, now_et, entry_dt, entry_px)
                except Exception:
                    logger.exception("pullback_fade_reading failed for %s", symbol)
                    continue
                if reading is None:
                    continue
                if reading["earlier_minutes"] < min_earlier or reading["earlier_shares"] < min_shares:
                    st["strikes"] = 0.0
                    continue  # not enough volume history to trust the ratio
                if reading["dd_pct"] >= dd_thr and reading["ratio"] < ratio_thr:
                    st["strikes"] += 1
                else:
                    st["strikes"] = 0.0
                logger.info(
                    "pullback_fade_check[%s] symbol=%s dd=%.2f%% ratio=%.2f gain=%.2f%% strikes=%d/%d",
                    mode, symbol, reading["dd_pct"], reading["ratio"], plpc * 100.0, int(st["strikes"]), confirm,
                )
                if st["strikes"] < confirm:
                    continue
                md = open_entry.setdefault("metadata", {})
                if "pullback_fade_px" not in md:
                    md["pullback_fade_px"] = round(reading["last"], 4)
                    md["pullback_fade_ratio"] = round(reading["ratio"], 3)
                    md["pullback_fade_dd_pct"] = round(reading["dd_pct"], 3)
                    md["pullback_fade_at"] = now_et.isoformat()
                    md["pullback_fade_mode"] = mode
                    try:
                        with open(_DATA_DIR / "pullback_fade.jsonl", "a", encoding="utf-8") as fh:
                            fh.write(json.dumps({
                                "day": now_et.date().isoformat(), "at": now_et.isoformat(), "sym": symbol, "mode": mode,
                                "price": reading["last"], "high": reading["high"], "dd": round(reading["dd_pct"], 3),
                                "ratio": round(reading["ratio"], 3), "entry": entry_px, "qty": qty, "gain_pct": round(plpc * 100.0, 3),
                                "agent": str(open_entry.get("strategy", "")),
                            }, separators=(",", ":")) + "\n")
                    except Exception:
                        logger.exception("pullback_fade log write failed")
                    save_ledger(ledger)
                if mode != "on":
                    logger.warning(
                        "pullback_fade[shadow] symbol=%s dd=%.2f%% ratio=%.2f gain=%.2f%% - WOULD SELL (shadow, no order)",
                        symbol, reading["dd_pct"], reading["ratio"], plpc * 100.0,
                    )
                    st["strikes"] = float(confirm)  # stay armed; the metadata/log above are written once
                    continue
                logger.warning(
                    "pullback_fade_exit symbol=%s dd=%.2f%% ratio=%.2f (threshold %.2f) gain=%.2f%% - selling",
                    symbol, reading["dd_pct"], reading["ratio"], ratio_thr, plpc * 100.0,
                )
                _PENDING_SELLS.add(symbol)
                try:
                    await self._close_position_market(symbol, qty, "pullback_volume_fade", ledger)
                    save_ledger(ledger)
                finally:
                    _PENDING_SELLS.discard(symbol)
                st["strikes"] = 0.0  # keep the check timestamp so a just-sold name is not re-sent within the interval
            for sym in list(_PULLBACK_FADE_STATE):
                if sym not in held:
                    _PULLBACK_FADE_STATE.pop(sym, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("_pullback_fade_pass failed")

    def _count_trading_days(self, start: datetime, end: datetime) -> int:
        count = 0
        current = start.date()
        end_date = end.date()
        while current < end_date:
            if current.weekday() < 5:
                count += 1
            current += timedelta(days=1)
        return count

    async def _close_short_market(self, qty: float, symbol: str, ledger: Any) -> None:
        try:
            from backend.execution import place_market_cover
            order_id = await place_market_cover(symbol, qty)
            if order_id:
                close_entry(ledger, symbol=symbol, order_id=order_id, exit_price=None, reason="time_exit_cover", cooldown_minutes=self.cooldown_minutes)
                _BOUGHT_THIS_SESSION.add(symbol)
                logger.info("Short time exit cover: %s qty=%.0f", symbol, qty)
        except Exception:
            logger.exception("_close_short_market failed symbol=%s", symbol)

    # EXIT-TIMER BEGIN -- runs the stagnant/time exits on their own clock instead of
    # only when a full-universe scan cycle ends (a cycle can end 30+ minutes after the
    # open, which is how winners faded before they were sold). Off unless
    # EXIT_PASS_INTERVAL_SECONDS > 0 is set in the environment.
    async def _intraday_time_exit_pass(self, ledger: Any) -> None:
        """Serialised entry point: a pass already running (timer or cycle end) makes
        a second caller skip instead of double-selling."""
        lock = self.__dict__.setdefault("_exit_pass_lock", asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            await self._intraday_time_exit_pass_inner(ledger)

    async def _exit_timer_loop(self, interval: float) -> None:
        logger.info("exit_timer started — stagnant/time exits every %.0fs in regular hours (from 09:31 ET)", interval)
        while True:
            await asyncio.sleep(interval)
            try:
                _n = datetime.now(ET)
                if not _is_regular_market_hours() or (_n.hour * 60 + _n.minute) < 9 * 60 + 31:
                    continue
                _seq0 = _CLOSE_SEQ[0]
                await self._intraday_time_exit_pass(load_ledger())
                await self._eod_sell_winners_pass()
                await self._eod_red_open_pass()
                await self._eod_short_cover_pass()
                if _CLOSE_SEQ[0] != _seq0:
                    # Persist the closes on a fresh read of the ledger (no awaits
                    # between the read and the write, so nothing can interleave).
                    save_ledger(load_ledger())
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("exit_timer pass failed")
    # EXIT-TIMER END

    # EOD-SELL-WINNERS BEGIN -- a name bought TODAY that is green late in the day
    # is the group that gives the money back overnight (history: up at 15:50 ->
    # next-day average about -1.4%, most of them fall). Sell those, keep everything
    # else. Off unless EOD_SELL_WINNERS=true. Window 15:50-15:57 ET (env
    # EOD_SELL_START_MIN / EOD_SELL_END_MIN as minutes after midnight), gain
    # threshold EOD_SELL_MIN_GAIN_PCT (default 0.3 = +0.3%). Only positions whose
    # open ledger entries were ALL created today (ET) and that are not smarttiq/
    # nexus long-holds. Laggards, flat names and older carries are left alone.
    async def _eod_sell_winners_pass(self) -> None:
        import os as _os
        if str(_os.environ.get("EOD_SELL_WINNERS", "")).strip().lower() not in ("1", "true", "yes", "on"):
            return
        try:
            _start = int(float(_os.environ.get("EOD_SELL_START_MIN", "950") or 950))
            _end = int(float(_os.environ.get("EOD_SELL_END_MIN", "957") or 957))
            _thr = float(_os.environ.get("EOD_SELL_MIN_GAIN_PCT", "0.3") or 0.3) / 100.0
            _short_thr = _thr  # only names sold at/above this feed the EOD-short experiment
            # EOD_SELL_ALL=true: flatten EVERY name bought today (losers too) instead of
            # carrying red ones overnight. Backtest: carrying losers overnight is the biggest leak.
            if str(_os.environ.get("EOD_SELL_ALL", "")).strip().lower() in ("1", "true", "yes", "on"):
                _thr = -1.0
            _max_tries = int(float(_os.environ.get("EOD_SELL_MAX_TRIES", "3") or 3))
            _per_tick = int(float(_os.environ.get("EOD_SELL_MAX_PER_TICK", "12") or 12))
            _flat_news = str(_os.environ.get("EOD_FLATTEN_NEWSBUY", "")).strip().lower() in ("1", "true", "yes", "on")
        except Exception:
            return
        now = datetime.now(ET)
        mins = now.hour * 60 + now.minute
        if mins < _start or mins > _end or now.weekday() >= 5:
            return
        if not _is_regular_market_hours():
            return
        st = self.__dict__.setdefault("_eod_state", {"date": None, "tries": {}})
        if st["date"] != now.date():
            st["date"] = now.date()
            st["tries"] = {}
        lock = self.__dict__.setdefault("_exit_pass_lock", asyncio.Lock())
        if lock.locked():
            return  # the normal exit pass is mid-flight; next tick retries
        async with lock:
            try:
                positions = await _get_open_positions()
                if not positions:
                    return
                ledger = load_ledger()
                cands: list[tuple[float, str, float]] = []
                for p in positions:
                    symbol = p.get("symbol")
                    try:
                        qty = float(p.get("qty", 0) or 0)
                        plpc = float(p.get("unrealized_plpc", 0) or 0)
                    except Exception:
                        continue
                    if not symbol or qty <= 0:
                        continue
                    if symbol in _PENDING_SELLS or symbol in _PENDING_BUYS:
                        continue
                    if st["tries"].get(symbol, 0) >= _max_tries:
                        continue
                    if plpc < _thr:
                        continue
                    entries = ledger.get(symbol, [])
                    opens = [e for e in entries if isinstance(e, dict) and e.get("status") == "open"] if isinstance(entries, list) else []
                    if not opens:
                        continue
                    if any(_entry_kind(e) in _LONG_HOLD_KINDS for e in opens):
                        continue
                    # news-buys keep their own exits (trailing stop, stale/volume fade, news watch):
                    # they are never force-flattened red. A winner is still sold as before.
                    if plpc < _short_thr and not _flat_news and any(str(e.get("strategy", "")).lower() == "newsbuy" for e in opens):
                        continue
                    fresh = True
                    for e in opens:
                        dt = _from_iso(e.get("created_at"))
                        if dt is None or dt.astimezone(ET).date() != now.date():
                            fresh = False
                            break
                    if not fresh:
                        continue
                    cands.append((plpc, symbol, qty))
                if not cands:
                    return
                cands.sort(reverse=True)
                _sold_now: list = []
                for plpc, symbol, qty in cands[:_per_tick]:
                    st["tries"][symbol] = st["tries"].get(symbol, 0) + 1
                    _reason = "eod_sell_winner" if plpc >= _short_thr else "eod_flatten"
                    logger.warning(
                        "%s symbol=%s gain=%.2f%% qty=%s try=%d — selling before the close instead of carrying overnight",
                        _reason, symbol, plpc * 100.0, qty, st["tries"][symbol],
                    )
                    _PENDING_SELLS.add(symbol)
                    try:
                        await self._close_position_market(symbol, qty, _reason, ledger)
                        _sold_now.append((symbol, qty, plpc))
                        save_ledger(ledger)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("eod_sell_winner failed symbol=%s", symbol)
                    finally:
                        _PENDING_SELLS.discard(symbol)
                    await asyncio.sleep(0.4)
                for _sym, _q, _pl in _sold_now:
                    if _pl < _short_thr:
                        continue  # flattened losers never feed the short experiment
                    try:
                        await self._eod_short_after_sale(_sym, _q, _pl, ledger)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("eod_short hook failed symbol=%s", _sym)
                if _sold_now:
                    save_ledger(ledger)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("_eod_sell_winners_pass failed")
    # EOD-SELL-WINNERS END

    # EOD-RED-OPEN BEGIN -- a position bought on the PREVIOUS trading day that was not
    # sold at 15:50 (i.e. it was flat/red) is exited right after the next open instead
    # of being carried into the day. History (paper, 10 weeks): these names drift +0.1%
    # to the open and then lose ~0.4% more over the following days; selling at ~9:32
    # beat what the bot actually did by ~$4.6k, positive in both halves. Off unless
    # EOD_RED_OPEN_SELL=true. Window 9:31-9:40 ET (EOD_RED_START_MIN / EOD_RED_END_MIN,
    # minutes after midnight). Only positions whose open ledger entries were ALL created
    # on the previous trading day between 9:30 and 15:40 ET; smarttiq/nexus excluded;
    # older carries are left to the normal exits.
    async def _eod_red_open_pass(self) -> None:
        import os as _os
        if str(_os.environ.get("EOD_RED_OPEN_SELL", "")).strip().lower() not in ("1", "true", "yes", "on"):
            return
        try:
            _start = int(float(_os.environ.get("EOD_RED_START_MIN", "571") or 571))
            _end = int(float(_os.environ.get("EOD_RED_END_MIN", "580") or 580))
            _max_tries = int(float(_os.environ.get("EOD_RED_MAX_TRIES", "3") or 3))
            _per_tick = int(float(_os.environ.get("EOD_RED_MAX_PER_TICK", "12") or 12))
        except Exception:
            return
        now = datetime.now(ET)
        mins = now.hour * 60 + now.minute
        if mins < _start or mins > _end or now.weekday() >= 5:
            return
        if not _is_regular_market_hours():
            return
        st = self.__dict__.setdefault("_eod_red_state", {"date": None, "tries": {}})
        if st["date"] != now.date():
            st["date"] = now.date()
            st["tries"] = {}
        lock = self.__dict__.setdefault("_exit_pass_lock", asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            try:
                positions = await _get_open_positions()
                if not positions:
                    return
                ledger = load_ledger()
                cands: list[tuple[float, str, float]] = []
                for p in positions:
                    symbol = p.get("symbol")
                    try:
                        qty = float(p.get("qty", 0) or 0)
                        plpc = float(p.get("unrealized_plpc", 0) or 0)
                    except Exception:
                        continue
                    if not symbol or qty <= 0:
                        continue
                    if symbol in _PENDING_SELLS or symbol in _PENDING_BUYS:
                        continue
                    if st["tries"].get(symbol, 0) >= _max_tries:
                        continue
                    entries = ledger.get(symbol, [])
                    opens = [e for e in entries if isinstance(e, dict) and e.get("status") == "open"] if isinstance(entries, list) else []
                    if not opens:
                        continue
                    if any(_entry_kind(e) in _LONG_HOLD_KINDS for e in opens):
                        continue
                    ok = True
                    for e in opens:
                        dt = _from_iso(e.get("created_at"))
                        if dt is None:
                            ok = False
                            break
                        dte = dt.astimezone(ET)
                        age = self._count_trading_days(dte, now)
                        em = dte.hour * 60 + dte.minute
                        if age != 1 or em < 9 * 60 + 30 or em > 15 * 60 + 40:
                            ok = False
                            break
                    if not ok:
                        continue
                    cands.append((plpc, symbol, qty))
                if not cands:
                    return
                cands.sort()  # worst first
                for plpc, symbol, qty in cands[:_per_tick]:
                    st["tries"][symbol] = st["tries"].get(symbol, 0) + 1
                    logger.warning(
                        "eod_red_open symbol=%s pnl=%.2f%% qty=%s try=%d — exiting yesterday's carry right after the open",
                        symbol, plpc * 100.0, qty, st["tries"][symbol],
                    )
                    _PENDING_SELLS.add(symbol)
                    try:
                        await self._close_position_market(symbol, qty, "eod_red_open", ledger)
                        save_ledger(ledger)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("eod_red_open failed symbol=%s", symbol)
                    finally:
                        _PENDING_SELLS.discard(symbol)
                    await asyncio.sleep(0.4)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("_eod_red_open_pass failed")
    # EOD-RED-OPEN END

    # EOD-SHORT BEGIN -- EXPERIMENT (paper only): after the 15:50 pass SELLS a green
    # winner, flip into a short on the same name with a trailing buy-stop, and hold it
    # with the stop for up to EOD_SHORT_MAX_DAYS trading days (cover at 15:55 ET on the
    # last day). History (paper, 10 weeks, simulated): +$3k..+$5.5k, positive in both
    # halves but carried by a minority of big winners; paper ignores borrow limits/fees.
    # Off unless EOD_SHORT_ENABLED=true. Independent of ENABLE_SHORTS (which keeps the
    # old scan-driven shorts off). Ledger strategy "eodshort" so results can be measured.
    #   EOD_SHORT_USD=1000  EOD_SHORT_TRAIL_PCT=4  EOD_SHORT_MAX_DAYS=3  EOD_SHORT_MAX_PER_DAY=8
    async def _eod_short_after_sale(self, symbol: str, long_qty: float, plpc: float, ledger: Any) -> None:
        import os as _os
        from backend.execution import place_market_short
        if str(_os.environ.get("EOD_SHORT_ENABLED", "")).strip().lower() not in ("1", "true", "yes", "on"):
            return
        usd = float(_os.environ.get("EOD_SHORT_USD", "1000") or 1000)
        trail = float(_os.environ.get("EOD_SHORT_TRAIL_PCT", "4") or 4)
        max_days = int(float(_os.environ.get("EOD_SHORT_MAX_DAYS", "3") or 3))
        max_day = int(float(_os.environ.get("EOD_SHORT_MAX_PER_DAY", "8") or 8))
        now = datetime.now(ET)
        if now.hour * 60 + now.minute > 15 * 60 + 58:
            return
        st = self.__dict__.setdefault("_eod_short_state", {"date": None, "count": 0})
        if st["date"] != now.date():
            st["date"] = now.date()
            st["count"] = 0
        if st["count"] >= max_day:
            return
        if symbol.upper() in _entry_blocklist():
            return
        # 1) wait until the long is really gone (an Alpaca account cannot flip long->short in one order)
        gone = False
        for _ in range(10):
            await asyncio.sleep(1.5)
            pos = await _get_open_positions()
            mine = next((p for p in pos if p.get("symbol") == symbol), None)
            if mine is None:
                gone = True
                break
        if not gone:
            logger.info("eod_short skipped %s — long position still open after the sale", symbol)
            return
        price = await get_latest_price(symbol)
        if not price or price < 10.0:
            logger.info("eod_short skipped %s — price %s below the $10 short minimum", symbol, price)
            return
        notional = min(usd, float(price) * float(long_qty))
        sqty = int(notional // float(price))
        if sqty < 1:
            return
        _PENDING_BUYS.add(symbol)
        try:
            order_id, fill_price = await place_market_short(symbol, sqty, override=True)
        finally:
            _PENDING_BUYS.discard(symbol)
        if not order_id:
            logger.warning("eod_short %s — short order not placed (not shortable / risk check / rejected)", symbol)
            return
        st["count"] += 1
        # 2) confirm the short exists, then attach the trailing buy-stop
        short_qty = 0.0
        entry_px = fill_price
        for _ in range(12):
            await asyncio.sleep(1.5)
            pos = await _get_open_positions()
            mine = next((p for p in pos if p.get("symbol") == symbol), None)
            if mine is not None and float(mine.get("qty", 0) or 0) < 0:
                short_qty = abs(float(mine.get("qty", 0)))
                try:
                    entry_px = float(mine.get("avg_entry_price") or 0) or fill_price
                except Exception:
                    pass
                break
        if short_qty <= 0:
            logger.warning("eod_short %s — order %s not filled within 18s; protect pass will cover any late fill", symbol, order_id)
            return
        stop_id = await place_trailing_stop_buy(symbol, short_qty, trail)
        if not stop_id:
            logger.error("eod_short %s — trailing buy-stop NOT placed (protect pass will retry)", symbol)
        add_entry(
            ledger,
            symbol=symbol,
            side="short",
            qty=short_qty,
            entry_price=entry_px or price,
            order_id=order_id,
            strategy="eodshort",
            cooldown_minutes=self.cooldown_minutes,
            metadata={
                "short": True,
                "eod_short": True,
                "trailing_stop_pct": trail,
                "max_hold_days": max_days,
                "source_gain_pct": round(plpc * 100.0, 3),
                "signal_direction": "sell",
            },
        )
        _BOUGHT_THIS_SESSION.add(symbol)
        logger.warning(
            "eod_short opened symbol=%s qty=%s entry=%s trail=%.1f%% (flipped after selling a +%.2f%% winner)",
            symbol, short_qty, entry_px, trail, plpc * 100.0,
        )

    async def _eod_short_cover_pass(self) -> None:
        import os as _os
        from backend.execution import place_market_cover
        if str(_os.environ.get("EOD_SHORT_ENABLED", "")).strip().lower() not in ("1", "true", "yes", "on"):
            return
        try:
            _start = int(float(_os.environ.get("EOD_SHORT_COVER_START_MIN", "955") or 955))
            _end = int(float(_os.environ.get("EOD_SHORT_COVER_END_MIN", "958") or 958))
            _max_tries = int(float(_os.environ.get("EOD_SHORT_MAX_TRIES", "3") or 3))
        except Exception:
            return
        now = datetime.now(ET)
        mins = now.hour * 60 + now.minute
        if mins < _start or mins > _end or now.weekday() >= 5 or not _is_regular_market_hours():
            return
        st = self.__dict__.setdefault("_eod_short_cover_state", {"date": None, "tries": {}})
        if st["date"] != now.date():
            st["date"] = now.date()
            st["tries"] = {}
        lock = self.__dict__.setdefault("_exit_pass_lock", asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            try:
                positions = await _get_open_positions()
                ledger = load_ledger()
                for p in positions:
                    symbol = p.get("symbol")
                    try:
                        qty = float(p.get("qty", 0) or 0)
                    except Exception:
                        continue
                    if not symbol or qty >= 0 or symbol in _PENDING_SELLS or symbol in _PENDING_BUYS:
                        continue
                    if st["tries"].get(symbol, 0) >= _max_tries:
                        continue
                    entries = ledger.get(symbol, [])
                    e = next((x for x in reversed(entries) if isinstance(x, dict) and x.get("status") == "open" and x.get("strategy") == "eodshort"), None) if isinstance(entries, list) else None
                    if not e:
                        continue
                    dt = _from_iso(e.get("created_at"))
                    if dt is None:
                        continue
                    try:
                        limit_days = int((e.get("metadata") or {}).get("max_hold_days") or 3)
                    except Exception:
                        limit_days = 3
                    if self._count_trading_days(dt.astimezone(ET), now) < limit_days:
                        continue
                    st["tries"][symbol] = st["tries"].get(symbol, 0) + 1
                    logger.warning("eod_short_cover symbol=%s qty=%s — time limit (%d trading days) reached", symbol, qty, limit_days)
                    _PENDING_SELLS.add(symbol)
                    try:
                        order_id = await place_market_cover(symbol, abs(qty))
                        if order_id:
                            close_entry(ledger, symbol=symbol, order_id=order_id, exit_price=None, reason="eodshort_time", cooldown_minutes=self.cooldown_minutes)
                            save_ledger(ledger)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("eod_short_cover failed symbol=%s", symbol)
                    finally:
                        _PENDING_SELLS.discard(symbol)
                    await asyncio.sleep(0.4)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("_eod_short_cover_pass failed")
    # EOD-SHORT END

    async def _intraday_time_exit_pass_inner(self, ledger: Any) -> None:
        if not _is_regular_market_hours():
            # Same reasoning as the loser sweep: every exit below cancels
            # the position's resting protective order and replaces it with
            # a market sell that can't fill outside 9:30-4:00 ET. Firing
            # near/after close would strip working protection and leave the
            # position unprotected overnight instead of actually closing it.
            # Skip the whole pass; stagnant/time-exit positions are caught
            # again the moment regular hours resume.
            return
        try:
            positions = await _get_open_positions()
            pos_map = {p.get("symbol"): p for p in positions}
            now = datetime.now(ET)
            for symbol, entries in ledger.items():
                if not isinstance(entries, list):
                    continue
                open_entry = next(
                    (e for e in reversed(entries)
                     if e.get("status") == "open"
                     and str(e.get("strategy", "")).lower() in ("intraday", "wave", "ares", "tradetiq", "smarttiq", "nexus")),
                    None,
                )
                if not open_entry:
                    continue
                created_at = _from_iso(open_entry.get("created_at"))
                if not created_at:
                    pos_check = pos_map.get(symbol)
                    if pos_check:
                        opened_at_str = pos_check.get("opened_at") or pos_check.get("created_at")
                        if opened_at_str:
                            created_at = _from_iso(str(opened_at_str))
                    if not created_at:
                        continue
                trading_days = self._count_trading_days(created_at, now)
                strategy = _entry_kind(open_entry)
                if strategy == "nexus":
                    hold_days = 35
                elif strategy in ("ares", "tradetiq", "smarttiq"):
                    hold_days = 21
                else:
                    hold_days = 5

                # Stagnant exit — exit flat positions based on signal type
                _stagnant_days = 1 if strategy == "intraday" else 3 if strategy == "ares" else 2
                if trading_days >= _stagnant_days and strategy not in ("smarttiq", "nexus"):
                    pos_check = pos_map.get(symbol)
                    if pos_check:
                        entry_price_check = float(open_entry.get("entry_price", 0) or 0)
                        current_price_check = float(pos_check.get("current_price", 0) or 0)
                        if entry_price_check > 0 and current_price_check > 0:
                            gain_pct_check = (current_price_check - entry_price_check) / entry_price_check
                            if -0.02 <= gain_pct_check <= 0.02:
                                qty_check = float(pos_check.get("qty", 0))
                                if qty_check != 0:
                                    logger.info(
                                        "Stagnant exit: %s held %d days, gain=%.1f%% — freeing slot",
                                        symbol, trading_days, gain_pct_check * 100,
                                    )
                                    if qty_check < 0:
                                        await self._close_short_market(abs(qty_check), symbol, ledger)
                                    else:
                                        await self._close_position_market(symbol, qty_check, "stagnant_exit", ledger)
                                    continue

                if trading_days < hold_days:
                    continue
                pos = pos_map.get(symbol)
                if not pos:
                    continue
                qty = float(pos.get("qty", 0))
                if qty == 0:
                    continue
                entry_price = float(open_entry.get("entry_price", 0) or 0)
                current_price = float(pos.get("current_price", 0) or 0)
                if entry_price > 0 and current_price > 0:
                    gain_pct = (current_price - entry_price) / entry_price
                    if strategy == "nexus":
                        threshold = 0.40
                    elif strategy in ("ares", "tradetiq", "smarttiq"):
                        threshold = 0.30
                    else:
                        threshold = 0.15
                    if gain_pct > threshold:
                        logger.info(
                            "Time exit skipped for %s -- up %.1f%% (>%.0f%% threshold), letting trailing stop run",
                            symbol, gain_pct * 100, threshold * 100,
                        )
                        continue
                logger.info("Time exit: %s held %d trading days (hold_days=%d)", symbol, trading_days, hold_days)
                if qty < 0:
                    await self._close_short_market(abs(qty), symbol, ledger)
                else:
                    await self._close_position_market(symbol, qty, "intraday_time_exit", ledger)
            # Second pass — positions not in ledger
            ledger_symbols = set(ledger.keys())
            for p in positions:
                symbol = p.get("symbol")
                if not symbol or symbol in ledger_symbols:
                    continue
                qty = float(p.get("qty", 0))
                if qty == 0:
                    continue
                opened_at_str = p.get("opened_at") or p.get("created_at")
                if not opened_at_str:
                    continue
                created_at = _from_iso(str(opened_at_str))
                if not created_at:
                    continue
                trading_days = self._count_trading_days(created_at, now)
                if trading_days < 5:
                    continue
                entry_price = float(p.get("avg_entry_price", 0) or 0)
                current_price = float(p.get("current_price", 0) or 0)
                if entry_price > 0 and current_price > 0:
                    gain_pct = (current_price - entry_price) / entry_price
                    if gain_pct > 0.15:
                        logger.info(
                            "Time exit skipped for %s (no ledger) -- up %.1f%% (>15%% threshold)",
                            symbol, gain_pct * 100,
                        )
                        continue
                logger.info("Time exit (no ledger): %s held %d trading days", symbol, trading_days)
                if qty < 0:
                    await self._close_short_market(abs(qty), symbol, ledger)
                else:
                    await self._close_position_market(symbol, qty, "intraday_time_exit", ledger)
        except Exception:
            logger.exception("_intraday_time_exit_pass failed")

    async def _handle_signals(self, signals: list[dict[str, Any]]) -> None:
        global HALT_ENTRIES
        ledger = load_ledger()
        open_positions = self._load_open_positions()
        _now_et = datetime.now(ET)
        _market_open = _now_et.replace(hour=9, minute=30, second=0, microsecond=0)
        _entry_cutoff = _now_et.replace(hour=16, minute=0, second=0, microsecond=0)
        _allow_new_entries = _market_open <= _now_et <= _entry_cutoff
        # Fetch SPY trend once per cycle
        spy_trend_up = True
        try:
            spy_bars = await get_bars("SPY", timeframe="5Min", limit=12)
            if spy_bars and len(spy_bars) >= 2:
                spy_trend_up = float(spy_bars[-1].get("c", 0)) > float(spy_bars[0].get("c", 0))
                logger.debug(
                    "SPY trend: %s (%.2f -> %.2f)",
                    "UP" if spy_trend_up else "DOWN",
                    float(spy_bars[0].get("c", 0)),
                    float(spy_bars[-1].get("c", 0)),
                )
        except Exception:
            logger.debug("SPY trend fetch failed — defaulting to uptrend")
        logger.debug("handle_signals_start signals=%d open_positions=%d", len(signals), len(open_positions))
        await self._liquidate_loser_sweep(ledger)
        await self._intraday_time_exit_pass(ledger)
        # _session_exit_pass (90-minute same-day timer) and _end_of_day_sweep
        # (force-flatten anything opened today by close) are intentionally not
        # called here. Both forced same-day exits regardless of signal type,
        # which fought the actual hold-period design: each signal already gets
        # its own hold window (5/21/35 trading days depending on
        # ripple/wave / ares/tradetiq/smarttiq / nexus) via
        # _intraday_time_exit_pass, protected the whole time by its resting
        # trailing-stop/take-profit/stop-loss, with the stagnant-exit sub-rule
        # (1-3 days depending on strategy) as the early-out for flat positions.
        # The loser sweep above remains as the -5% hard backstop. The two
        # functions are left defined below, unused, rather than deleted, in
        # case they're wanted again.
        if not under_position_limit(self.trading_client):
            logger.info("handle_signals_stop reason=position_limit")
            save_ledger(ledger)
            return
        if HALT_ENTRIES:
            logger.info("Entries halted — daily loss limit reached")
            save_ledger(ledger)
            return
        if not await self._market_allows_longs():
            logger.info("handle_signals_stop reason=market_filter")
            save_ledger(ledger)
            return
        self.order_size_multiplier = self._vix_session_multiplier()
        candidates: list[dict[str, Any]] = []
        short_candidates: list[dict[str, Any]] = []
        _skips: dict[str, int] = {}

        def _skip(reason: str) -> None:
            _skips[reason] = _skips.get(reason, 0) + 1

        # Build per-symbol volume data lookup from volume agent signals
        symbol_volume_data: dict[str, dict] = {}
        for signal in signals:
            if str(signal.get("agent", "")).lower() == "volume":
                sym = signal.get("symbol", "")
                if sym:
                    meta = signal.get("metadata", {}) or {}
                    symbol_volume_data[sym] = {
                        "volume_ratio": float(meta.get("volume_ratio", 0.0) or 0.0),
                        "volume_acceleration": float(meta.get("volume_acceleration", 0.0) or 0.0),
                        "volume_slope": float(meta.get("volume_slope", 0.0) or 0.0),
                        "average_volume": float(meta.get("average_volume", 1.0) or 1.0),
                        "breakout": bool(meta.get("breakout", False)),
                    }

        for signal in signals:
            symbol = signal.get("symbol")
            direction = str(signal.get("direction", "hold"))
            score = float(signal.get("score", 0.5) or 0.5)
            confidence = self._effective_signal_confidence(signal)
            metadata = signal.get("metadata", {}) or {}
            if not symbol:
                continue
            if symbol in BLACKLIST:
                logger.info("Skipping %s — blacklisted", symbol)
                continue
            if symbol in _PENDING_BUYS:
                _skip("pending_buy")
                continue
            if symbol in _BOUGHT_THIS_SESSION:
                _skip("already_bought_this_session")
                continue
            _vol_data = symbol_volume_data.get(symbol, {})
            volume_ratio = float(_vol_data.get("volume_ratio") or metadata.get("volume_ratio", 0.0) or 0.0)
            volume_acceleration = float(_vol_data.get("volume_acceleration") or metadata.get("volume_acceleration", 0.0) or 0.0)
            volume_slope = float(_vol_data.get("volume_slope") or metadata.get("volume_slope", 0.0) or 0.0)
            breakout = bool(_vol_data.get("breakout") or metadata.get("breakout", False))
            in_cooldown, _ = is_in_cooldown(ledger, symbol)
            if in_cooldown:
                _skip("cooldown")
                continue
            open_qty = 0.0
            if symbol in open_positions:
                open_qty = float(open_positions.get(symbol, 0.0) or 0.0)
            if open_qty > 0:
                _held_entries = ledger.get(symbol, [])
                _held_open = (
                    next((e for e in reversed(_held_entries) if e.get("status") == "open"), None)
                    if isinstance(_held_entries, list) else None
                )
                if _entry_kind(_held_open) in _LONG_HOLD_KINDS:
                    continue
                exit_reason = None
                _is_intraday = str(signal.get("agent", "")).lower() == "intraday"
                _has_volume_data = bool(_vol_data) or "volume_ratio" in metadata
                if not _is_intraday and _has_volume_data and volume_slope < 0:
                    exit_reason = "volume_slope_negative"
                elif not _is_intraday and _has_volume_data and volume_ratio < self.volume_ratio_exit:
                    exit_reason = "volume_ratio_fade"
                elif direction == "sell" and confidence >= 0.5:
                    exit_reason = "sell_signal"
                if exit_reason and symbol not in _PENDING_SELLS:
                    existing_orders = await _get_open_orders_for_symbol(symbol)
                    active_exits = [
                        o for o in existing_orders
                        if str(o.get("side", "")).lower() == "sell"
                        and str(o.get("status", "")).lower() in ("new", "held", "accepted")
                        and str(o.get("type", "")).lower() in ("trailing_stop", "stop", "limit")
                    ]
                    if active_exits:
                        # A genuine momentum/volume-fade signal overrides the standing
                        # stop-loss / trailing-stop instead of waiting for price to reach
                        # it — cancel it and sell at market now. Same cancel-then-sell
                        # pattern _close_position_market already uses for the stagnant
                        # and intraday time exits, which were never blocked by this check.
                        logger.info(
                            "Momentum exit for %s (%s) overriding active %s order",
                            symbol, exit_reason, active_exits[0].get("type"),
                        )
                        for o in active_exits:
                            await _cancel_order_by_id(str(o.get("id", "")))
                        await asyncio.sleep(1.0)
                    _PENDING_SELLS.add(symbol)
                    try:
                        order_id = await place_market_sell(symbol, open_qty)
                        if order_id:
                            close_entry(
                                ledger,
                                symbol=symbol,
                                order_id=order_id,
                                exit_price=None,
                                reason="volume_fade_exit" if exit_reason != "sell_signal" else "signal_exit",
                                cooldown_minutes=self.cooldown_minutes,
                            )
                    finally:
                        _PENDING_SELLS.discard(symbol)
                continue
            if open_qty < 0:
                # Mirror of the open_qty > 0 block above, for shorts. The
                # volume-fade checks are direction-agnostic as-is — fading
                # volume means the move's conviction is drying up whichever
                # way it's been running, same reason to cover a short as to
                # exit a long. Only the signal-reversal check flips: a BUY
                # signal is the reversal that matters against a short, not
                # another sell.
                _held_entries = ledger.get(symbol, [])
                _held_open = (
                    next((e for e in reversed(_held_entries) if e.get("status") == "open"), None)
                    if isinstance(_held_entries, list) else None
                )
                if _entry_kind(_held_open) in _LONG_HOLD_KINDS:
                    continue
                exit_reason = None
                _is_intraday = str(signal.get("agent", "")).lower() == "intraday"
                _has_volume_data = bool(_vol_data) or "volume_ratio" in metadata
                if not _is_intraday and _has_volume_data and volume_slope < 0:
                    exit_reason = "volume_slope_negative"
                elif not _is_intraday and _has_volume_data and volume_ratio < self.volume_ratio_exit:
                    exit_reason = "volume_ratio_fade"
                elif direction == "buy" and confidence >= 0.5:
                    exit_reason = "buy_signal"
                if exit_reason and symbol not in _PENDING_SELLS:
                    existing_orders = await _get_open_orders_for_symbol(symbol)
                    active_exits = [
                        o for o in existing_orders
                        if str(o.get("side", "")).lower() == "buy"
                        and str(o.get("status", "")).lower() in ("new", "held", "accepted")
                        and str(o.get("type", "")).lower() in ("trailing_stop", "stop", "limit")
                    ]
                    if active_exits:
                        logger.info(
                            "Momentum cover for %s (%s) overriding active %s order",
                            symbol, exit_reason, active_exits[0].get("type"),
                        )
                        for o in active_exits:
                            await _cancel_order_by_id(str(o.get("id", "")))
                        await asyncio.sleep(1.0)
                    _PENDING_SELLS.add(symbol)
                    try:
                        from backend.execution import place_market_cover
                        order_id = await place_market_cover(symbol, abs(open_qty))
                        if order_id:
                            close_entry(
                                ledger,
                                symbol=symbol,
                                order_id=order_id,
                                exit_price=None,
                                reason="volume_fade_exit" if exit_reason != "buy_signal" else "signal_exit",
                                cooldown_minutes=self.cooldown_minutes,
                            )
                    finally:
                        _PENDING_SELLS.discard(symbol)
                continue
            if direction == "buy":
                if score < max(0.62, self.early_entry_threshold):
                    _skip("score_below_threshold")
                    continue
                if confidence < 0.25:
                    _skip("confidence<0.25")
                    continue
                _is_intraday = str(signal.get("agent", "")).lower() == "intraday"
                _intraday_active = bool(metadata.get("intraday_active", False))
                _is_tradetiq = str(signal.get("agent", "")).lower() == "tradetiq"
                if not _is_intraday and not _is_tradetiq and not (volume_ratio >= self.volume_ratio_entry or breakout or volume_acceleration >= 0.95):
                    _skip("volume_filter")
                    continue
                if not spy_trend_up and score < 0.72:
                    _skip("spy_downtrend_score<0.72")
                    continue
                # Skip low momentum signals (non-tradetiq)
                if not _is_tradetiq:
                    momentum_score_check = compute_momentum_score(signal)
                    if momentum_score_check < 0.20:
                        _skip("momentum<0.20")
                        continue
                # For tradetiq signals, prefer Low risk tag only
                if _is_tradetiq:
                    risk_tag = str(metadata.get("risk_tag", "")).lower()
                    if risk_tag and risk_tag != "low":
                        _skip(f"tradetiq_risk_tag={risk_tag}")
                        continue
                # Live position check — only for symbols that passed all filters
                if already_have_position(self.trading_client, symbol):
                    _skip("position_already_open")
                    continue
                logger.info(
                    "CANDIDATE %s | score=%.2f | agent=%s | momentum=%.3f",
                    symbol, score, signal.get("agent", ""), compute_momentum_score(signal),
                )
                candidates.append({
                    "signal": signal,
                    "symbol": symbol,
                    "score": score,
                    "confidence": confidence,
                    "priority": trade_priority(signal),
                    # THIS candidate's own volume readings. The buy loop used to write
                    # whatever volume_ratio/acceleration/slope the signal loop had left
                    # over from the LAST symbol it processed into every ledger entry.
                    "vol": {
                        "volume_ratio": float(volume_ratio or metadata.get("relative_volume") or 0.0),
                        "volume_acceleration": float(volume_acceleration or 0.0),
                        "volume_slope": float(volume_slope or 0.0),
                    },
                })
            elif direction == "sell" and open_qty == 0:
                if not getattr(config, "ENABLE_SHORTS", False):
                    continue
                if score < 0.75:
                    continue
                if confidence < 0.65:
                    continue
                if symbol in _SHORT_BLACKLIST:
                    logger.debug("Skipping short %s — bond/low-vol ETF blacklist", symbol)
                    continue
                if symbol in _BOUGHT_THIS_SESSION:
                    logger.debug("Skipping short %s — already traded this session", symbol)
                    continue
                current_shorts = sum(
                    1 for v in open_positions.values()
                    if float(v) < 0
                ) if isinstance(open_positions, dict) else 0
                if current_shorts >= 10:
                    logger.debug("Skipping short %s — max 10 shorts reached", symbol)
                    continue
                if spy_trend_up and score < 0.65:
                    logger.debug("Skipping short %s — SPY uptrend, score %.2f below 0.65", symbol, score)
                    continue
                if symbol in BLACKLIST:
                    continue
                if symbol in _PENDING_BUYS:
                    continue
                short_candidates.append({
                    "signal": signal,
                    "symbol": symbol,
                    "score": score,
                    "confidence": confidence,
                    "priority": trade_priority(signal),
                })

        _dirs: dict[str, int] = {}
        for _s in signals:
            _d = str(_s.get("direction", "hold"))
            _dirs[_d] = _dirs.get(_d, 0) + 1
        logger.info(
            "Signal summary: signals=%d directions=%s candidates=%d short_candidates=%d spy_up=%s skips=%s",
            len(signals), _dirs, len(candidates), len(short_candidates), spy_trend_up, _skips or "{}",
        )

        # Rank candidates best-first by trade_priority (the momentum/
        # confidence/score/volume composite computed above) instead of
        # executing them in whatever order the scanner happened to reach
        # them in. This score was computed per-candidate all along but never
        # used to order the buy loop below, so a weak signal scanned early
        # could claim a slot a stronger signal scanned later never got a
        # chance at.
        candidates.sort(key=lambda c: float(c.get("priority", 0.0) or 0.0), reverse=True)

        # Running count of open positions, checked before every buy below
        # instead of only once at the top of _handle_signals. Previously
        # only the one under_position_limit() check at the very start gated
        # entries, so nothing stopped this loop from blowing well past
        # MAX_POSITIONS within a single cycle (observed: 41 open positions
        # against a 25 cap). Once the cap is hit, _rotate_weakest_position
        # can still free a slot for a clearly better-ranked candidate.
        _max_positions = int(getattr(config, "MAX_POSITIONS", 25) or 25)
        try:
            _open_position_count = len(self.trading_client.get_all_positions())
        except Exception:
            _open_position_count = len(open_positions)
        _new_entries_this_pass = 0
        _entries_today_base = _entries_opened_today(ledger)
        _rotations_this_cycle = 0
        _max_rotations_per_cycle = _cfg_int("MAX_ROTATIONS_PER_CYCLE", 2)
        _rotation_margin = _cfg_float("ROTATION_PRIORITY_MARGIN", 0.15)

        # Process long candidates, best priority first — only during entry hours
        for item in candidates:
            _now_check = datetime.now(ET)
            _allow_new_entries = _now_check.replace(hour=9, minute=30) <= _now_check <= _now_check.replace(hour=16, minute=0)
            if not _allow_new_entries:
                logger.info("Skipping remaining buys — passed 4:00 PM ET cutoff")
                break
            signal = item["signal"]
            symbol = item["symbol"]
            score = float(item["score"])
            confidence = float(item["confidence"])
            priority = float(item.get("priority", 0.0) or 0.0)
            metadata = signal.get("metadata", {}) or {}
            _cv = item.get("vol") or {}
            _is_tradetiq_buy = str(signal.get("agent", "")).lower() == "tradetiq"
            _tradetiq_category = str(metadata.get("category", "")).lower() or (
                "provisional" if str(metadata.get("signal_type", "")).lower().endswith("_provisional") else "eod"
            )
            if _is_tradetiq_buy:
                _this_n = _TRADETIQ_CATEGORY_COUNTS.get(_tradetiq_category, 0)
                _other_category = "provisional" if _tradetiq_category == "eod" else "eod"
                _other_n = _TRADETIQ_CATEGORY_COUNTS.get(_other_category, 0)
                # After 3:30 PM ET stop enforcing the balance — don't let an
                # imbalance (e.g. one category having no candidates all day)
                # leave capital uninvested near the close.
                _near_close = _now_check >= _now_check.replace(hour=15, minute=30, second=0, microsecond=0)
                if _this_n > _other_n and not _near_close:
                    logger.info(
                        "Deferring tradetiq %s buy for %s — category balance eod=%d provisional=%d",
                        _tradetiq_category, symbol, _TRADETIQ_CATEGORY_COUNTS["eod"], _TRADETIQ_CATEGORY_COUNTS["provisional"],
                    )
                    continue
            price = await get_latest_price(symbol)
            if not price:
                logger.info("Candidate %s dropped — no price", symbol)
                continue
            min_price = float(getattr(config, "MIN_PRICE", 4.0))
            if price < min_price:
                logger.info("Candidate %s dropped — price %.2f below $%.2f minimum", symbol, price, min_price)
                continue
            buying_power = float(get_account_buying_power() or 0.0)
            min_cash_reserve = float(getattr(config, "MIN_CASH_RESERVE", 0.0))
            _raw_bp = buying_power
            buying_power = max(0.0, buying_power - min_cash_reserve)
            if buying_power <= 0:
                logger.info(
                    "Candidate %s dropped — no buying power after reserve (bp=%.2f reserve=%.2f)",
                    symbol, _raw_bp, min_cash_reserve,
                )
                continue
            max_position_usd = _cfg_any_float("MAX_POSITION_SIZE_USD", "MAX_POSITION_SIZE", default=10000.0)
            position_pct = _cfg_float("POSITION_SIZE_PCT", 0.10)
            buy_power_cap = float(getattr(self, "buy_power_cap", 1.0) or 1.0)
            allowed_dollars = min(
                max_position_usd,
                buying_power * buy_power_cap * position_pct,
                buying_power * buy_power_cap,
            )
            momentum_score = compute_momentum_score(signal)
            mult = min(size_multiplier(momentum_score), 2.0)
            allowed_dollars = min(allowed_dollars * mult, max_position_usd)
            qty = int(allowed_dollars // float(price))
            if qty < 1:
                logger.info(
                    "Candidate %s dropped — qty<1 (allowed=$%.2f price=$%.2f)", symbol, allowed_dollars, float(price),
                )
                continue
            # Entry filters. These run BEFORE the position-cap/rotation block on
            # purpose: a candidate that fails a filter must never cause an
            # existing holding to be rotated out. Tradetiq buys are curated
            # upstream and keep their own category balance, so they skip them.
            if not _is_tradetiq_buy:
                _blocked = _entry_blocklist()
                if symbol.upper() in _blocked:
                    logger.info("Candidate %s dropped — in ENTRY_BLOCKLIST (decaying/volatility product)", symbol)
                    continue
                _reentry_h = _cfg_float("REENTRY_COOLDOWN_HOURS", 36.0)
                if _reentry_h > 0 and _closed_within_hours(ledger, symbol, _reentry_h):
                    logger.info(
                        "Candidate %s dropped — closed within the last %.0fh (REENTRY_COOLDOWN_HOURS)",
                        symbol, _reentry_h,
                    )
                    continue
                _max_day = _cfg_int_zero_ok("MAX_NEW_ENTRIES_PER_DAY", 15)
                if _max_day > 0 and (_entries_today_base + _new_entries_this_pass) >= _max_day:
                    logger.info(
                        "Daily entry cap: %d new entries today (MAX_NEW_ENTRIES_PER_DAY=%d) — skipping the rest",
                        _entries_today_base + _new_entries_this_pass, _max_day,
                    )
                    break
                _max_new = _cfg_int_zero_ok("MAX_NEW_ENTRIES_PER_CYCLE", 8)
                if _max_new > 0 and _new_entries_this_pass >= _max_new:
                    logger.info(
                        "Entry cap: %d new entries this cycle (MAX_NEW_ENTRIES_PER_CYCLE) — "
                        "skipping the remaining lower-priority candidates",
                        _new_entries_this_pass,
                    )
                    break
                _min_prio = _cfg_float("MIN_ENTRY_PRIORITY", 0.0)
                if _min_prio > 0 and priority < _min_prio:
                    logger.info(
                        "Candidate %s dropped — priority %.3f below MIN_ENTRY_PRIORITY %.3f",
                        symbol, priority, _min_prio,
                    )
                    continue
                _min_range = _cfg_float("MIN_DAILY_RANGE_PCT", 0.012)
                if _min_range > 0:
                    _rng = await _avg_daily_range_pct(symbol)
                    if _rng is not None and _rng < _min_range:
                        logger.info(
                            "Candidate %s dropped — avg daily range %.2f%% below %.2f%% floor (too quiet to reach a target)",
                            symbol, _rng * 100, _min_range * 100,
                        )
                        continue
            # CHASE-FILTER: skip buys on stocks that already made their move (ENTRY_CHASE_FILTER=shadow|on)
            if str(signal.get("agent", "")).lower() not in ("tradetiq", "smarttiq", "nexus"):
                try:
                    from backend.chase_filter import should_skip as _chase_skip
                    if await _chase_skip(symbol, float(price), qty, str(signal.get("agent", "")), score):
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("chase_filter failed for %s (buy allowed)", symbol)
            if _open_position_count >= _max_positions:
                if _rotations_this_cycle >= _max_rotations_per_cycle:
                    logger.info(
                        "Candidate %s dropped — position cap reached (%d/%d) and rotation limit hit this cycle",
                        symbol, _open_position_count, _max_positions,
                    )
                    continue
                rotated_symbol = await self._rotate_weakest_position(ledger, priority, _rotation_margin)
                if not rotated_symbol:
                    logger.info(
                        "Candidate %s dropped — position cap reached (%d/%d), no weaker holding to rotate out",
                        symbol, _open_position_count, _max_positions,
                    )
                    continue
                _rotations_this_cycle += 1
                _open_position_count -= 1
                logger.info(
                    "Rotated out %s to make room for higher-priority candidate %s (priority %.3f)",
                    rotated_symbol, symbol, priority,
                )
            exit_plan = build_exit_plan(signal)
            _PENDING_BUYS.add(symbol)
            _BOUGHT_THIS_SESSION.add(symbol)
            try:
                order_id, fill_price = await self.submit_order(
                    symbol=symbol,
                    qty=qty,
                    take_profit_pct=exit_plan["take_profit_pct"],
                    stop_loss_pct=exit_plan["stop_loss_pct"],
                    use_trailing=exit_plan["use_trailing"],
                    trailing_stop_pct=exit_plan["trailing_stop_pct"],
                )
            finally:
                _PENDING_BUYS.discard(symbol)
            if order_id:
                add_entry(
                    ledger,
                    symbol=symbol,
                    side="long",
                    qty=qty,
                    entry_price=fill_price or price,
                    order_id=order_id,
                    strategy=str(signal.get("agent", "unknown")),
                    cooldown_minutes=self.cooldown_minutes,
                    metadata={
                        "score": score,
                        "priority": priority,
                        "momentum_score": momentum_score,
                        "size_multiplier": mult,
                        "confidence": confidence,
                        "buying_power": buying_power,
                        "buy_power_cap": buy_power_cap,
                        "max_position_usd": max_position_usd,
                        "allowed_dollars": allowed_dollars,
                        "order_value": qty * float(price),
                        "exit_take_profit_pct": exit_plan["take_profit_pct"],
                        "exit_stop_loss_pct": exit_plan["stop_loss_pct"],
                        "use_trailing": exit_plan["use_trailing"],
                        "trailing_stop_pct": exit_plan["trailing_stop_pct"],
                        "volume_ratio": float(_cv.get("volume_ratio", 0.0) or 0.0),
                        "volume_acceleration": float(_cv.get("volume_acceleration", 0.0) or 0.0),
                        "volume_slope": float(_cv.get("volume_slope", 0.0) or 0.0),
                        "agent": str(signal.get("agent", "unknown")),
                        "signal_direction": str(signal.get("direction", "")),
                        "news_confidence": float(metadata.get("news_confidence", 0.0) or 0.0),
                        "news_spike": bool(metadata.get("news_spike", False)),
                        "velocity_score": float(metadata.get("velocity_score", 0.0) or 0.0),
                        "velocity_ratio": float(metadata.get("velocity_ratio", 1.0) or 1.0),
                        "social_score": float(metadata.get("social_score", 0.5) or 0.5),
                        "insider_adjustment": float(metadata.get("insider_adjustment", 0.0) or 0.0),
                        "spy_trend_up": spy_trend_up,
                        "news_label": str(metadata.get("news_label", "neutral")),
                        "breakout": bool(metadata.get("breakout", False)),
                        # how far the price moved between the scan and our fill (signal lateness)
                        "ent_scan_price": float(metadata.get("current_price", 0.0) or 0.0),
                        "ent_order_price": float(price),
                        "ent_slip_pct": round(
                            ((float(fill_price or price) / float(metadata.get("current_price") or price)) - 1.0) * 100.0, 3
                        ) if float(metadata.get("current_price") or 0.0) > 0 else None,
                        **metadata,
                    },
                )
                logger.info("Long entry: %s qty=%d price=%.2f score=%.3f", symbol, qty, fill_price or price, score)
                _open_position_count += 1
                _new_entries_this_pass += 1
                if _is_tradetiq_buy:
                    _TRADETIQ_CATEGORY_COUNTS[_tradetiq_category] = _TRADETIQ_CATEGORY_COUNTS.get(_tradetiq_category, 0) + 1
                from backend.health_check import record_buy
                record_buy()

        # Process short candidates — only during entry hours
        for item in short_candidates:
            if not _allow_new_entries:
                logger.debug("Skipping all shorts — outside entry hours")
                break
            signal = item["signal"]
            symbol = item["symbol"]
            score = float(item["score"])
            confidence = float(item["confidence"])
            metadata = signal.get("metadata", {}) or {}
            price = await get_latest_price(symbol)
            if not price:
                continue
            if price < 10.0:
                logger.debug("Skipping short %s — price %.2f below $10 minimum", symbol, price)
                continue
            if already_have_position(self.trading_client, symbol):
                logger.debug("Skipping short %s — already have long position", symbol)
                continue
            if symbol in _PENDING_BUYS or symbol in _BOUGHT_THIS_SESSION:
                continue
            if symbol.upper() in _entry_blocklist():
                continue
            _reentry_h = _cfg_float("REENTRY_COOLDOWN_HOURS", 36.0)
            if _reentry_h > 0 and _closed_within_hours(ledger, symbol, _reentry_h):
                continue
            _max_day = _cfg_int_zero_ok("MAX_NEW_ENTRIES_PER_DAY", 15)
            if _max_day > 0 and (_entries_today_base + _new_entries_this_pass) >= _max_day:
                logger.info(
                    "Daily entry cap: %d new entries today (MAX_NEW_ENTRIES_PER_DAY=%d) — skipping remaining shorts",
                    _entries_today_base + _new_entries_this_pass, _max_day,
                )
                break
            _max_new = _cfg_int_zero_ok("MAX_NEW_ENTRIES_PER_CYCLE", 8)
            if _max_new > 0 and _new_entries_this_pass >= _max_new:
                logger.info(
                    "Entry cap: %d new entries this cycle (MAX_NEW_ENTRIES_PER_CYCLE) — skipping remaining shorts",
                    _new_entries_this_pass,
                )
                break
            _min_range = _cfg_float("MIN_DAILY_RANGE_PCT", 0.012)
            if _min_range > 0:
                _rng = await _avg_daily_range_pct(symbol)
                if _rng is not None and _rng < _min_range:
                    logger.info(
                        "Short candidate %s dropped — avg daily range %.2f%% below %.2f%% floor",
                        symbol, _rng * 100, _min_range * 100,
                    )
                    continue
            buying_power = float(get_account_buying_power() or 0.0)
            min_cash_reserve = float(getattr(config, "MIN_CASH_RESERVE", 0.0))
            buying_power = max(0.0, buying_power - min_cash_reserve)
            if buying_power <= 0:
                continue
            max_position_usd = _cfg_any_float("MAX_POSITION_SIZE_USD", "MAX_POSITION_SIZE", default=10000.0)
            position_pct = _cfg_float("POSITION_SIZE_PCT", 0.10)
            buy_power_cap = float(getattr(self, "buy_power_cap", 1.0) or 1.0)
            allowed_dollars = min(
                max_position_usd,
                buying_power * buy_power_cap * position_pct,
                buying_power * buy_power_cap,
            )
            momentum_score = compute_short_score(signal)
            mult = min(size_multiplier(momentum_score), 2.0)
            allowed_dollars = min(allowed_dollars * mult, max_position_usd)
            qty = int(allowed_dollars // float(price))
            if qty < 1:
                continue
            _PENDING_BUYS.add(symbol)
            _BOUGHT_THIS_SESSION.add(symbol)
            try:
                _short_stop_loss_pct = 0.010
                order_id, fill_price = await execution_place_bracket_short(
                    symbol=symbol,
                    qty=qty,
                    take_profit_pct=0.018,
                    stop_loss_pct=_short_stop_loss_pct,
                    use_trailing=True,
                    # trail matches this trade's own stop_loss_pct (1.0%), not
                    # a flat 4% — same fix as the long side in build_exit_plan.
                    trailing_stop_pct=round(_short_stop_loss_pct * 100, 3),
                )
            finally:
                _PENDING_BUYS.discard(symbol)
            if order_id:
                add_entry(
                    ledger,
                    symbol=symbol,
                    side="short",
                    qty=qty,
                    entry_price=fill_price or price,
                    order_id=order_id,
                    strategy=str(signal.get("agent", "unknown")),
                    cooldown_minutes=self.cooldown_minutes,
                    metadata={
                        "score": score,
                        "momentum_score": momentum_score,
                        "confidence": confidence,
                        "short": True,
                        "trailing_stop_pct": round(_short_stop_loss_pct * 100, 3),
                        "spy_trend_up": spy_trend_up,
                        "signal_direction": "sell",
                        **metadata,
                    },
                )
                logger.info("Short entry: %s qty=%d price=%.2f score=%.3f", symbol, qty, fill_price or price, score)
                _new_entries_this_pass += 1
        save_ledger(ledger)
        if _new_entries_this_pass > 0:
            # The scan-loop protect pass skips positions younger than
            # _PROTECT_GRACE_SECONDS and then doesn't run again for a long
            # time (every 20 batches / end of the cycle), so a stop that failed
            # to attach right after a buy burst could stay missing for hours.
            # Re-check right after this burst, once the grace window has passed.
            try:
                await asyncio.sleep(_PROTECT_GRACE_SECONDS + 5)
                await self._protect_positions()
            except Exception:
                logger.exception("post-buy protect pass failed")

    async def _prefilter_symbols(self, symbols: list[str]) -> list[str]:
        """Drop symbols that cannot signal today before any bar request is made
        (see services/snapshot_prefilter.py). Fails open: any problem returns the
        full list unchanged."""
        try:
            if not bool(getattr(config, "SCAN_PREFILTER_ENABLED", True)):
                return symbols
            if bool(getattr(config, "USE_DEFAULT_AGENTS", True)):
                logger.warning(
                    "Scan prefilter bypassed: USE_DEFAULT_AGENTS=true (those agents also trade up-moves)"
                )
                return symbols
            _n = datetime.now(ET)
            if _n.weekday() >= 5 or not (
                _n.replace(hour=9, minute=30, second=0, microsecond=0)
                <= _n
                <= _n.replace(hour=16, minute=0, second=0, microsecond=0)
            ):
                return symbols
            keep: set[str] = set()
            try:
                keep |= {str(s).upper() for s in (self._load_open_positions() or {}).keys()}
            except Exception:
                pass
            if bool(getattr(config, "USE_TRADETIQ_AGENT", False)):
                try:
                    from backend.agents import tradetiq_agent as _ta
                    await _ta._ensure_cache_fresh()
                    keep |= {str(s).upper() for s in (_ta._CACHE.get("symbol_map") or {}).keys()}
                except Exception:
                    logger.exception("prefilter: could not read Tradetiq symbols")
            from backend.services.snapshot_prefilter import prefilter_symbols
            return await prefilter_symbols(symbols, always_keep=keep)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scan prefilter failed — scanning the full list")
            return symbols

    async def run_once(self, paper_only: bool = True) -> dict[str, Any]:
        self._reset_cycle_cache()
        if not getattr(self, "_exit_timer_started", False):  # EXIT-TIMER
            self._exit_timer_started = True
            try:
                import os as _os
                _iv = float(_os.environ.get("EXIT_PASS_INTERVAL_SECONDS", "0") or 0)
            except Exception:
                _iv = 0.0
            if _iv > 0:
                self._exit_timer_task = asyncio.create_task(self._exit_timer_loop(max(_iv, 15.0)))
        self._open_positions_cache = None
        _now = datetime.now(ET)
        if self._session_date is None or self._session_date != _now.date():
            self._session_date = _now.date()
            _BOUGHT_THIS_SESSION.clear()
            _TRADETIQ_CATEGORY_COUNTS["eod"] = 0
            _TRADETIQ_CATEGORY_COUNTS["provisional"] = 0
            logger.info("New trading day — cleared bought-this-session cache")
            from backend.health_check import reset_daily_counts
            reset_daily_counts()
        all_signals: list[dict[str, Any]] = []
        errors = 0
        from backend import scouttiq as _sq  # SCOUTTIQ: with SCOUTTIQ_ONLY the other agents do not scan at all
        symbols = [] if _sq.only_mode() else await self._prefilter_symbols(list(self.symbols))
        import random
        random.shuffle(symbols)
        symbols = symbols[:2000]
        for i in range(0, len(symbols), self.batch_size):
            batch = symbols[i: i + self.batch_size]
            try:
                batch_signals = await self._scan_batch(batch)
                all_signals.extend(batch_signals)
            except asyncio.CancelledError:
                raise
            except Exception:
                errors += 1
                logger.exception("batch_failed start=%s size=%s", i, len(batch))
            if i > 0 and (i // self.batch_size) % 20 == 0:
                await self._protect_positions()
                await self._ratchet_trailing_stops()
                await self._volume_fade_exit_pass()
                await self._pullback_fade_pass()
        _now_et = datetime.now(ET)
        _market_open = _now_et.replace(hour=9, minute=30, second=0, microsecond=0)
        _entry_cutoff = _now_et.replace(hour=16, minute=0, second=0, microsecond=0)
        _within_hours = _market_open <= _now_et <= _entry_cutoff
        if all_signals and _within_hours:
            try:
                await self._handle_signals(all_signals)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("handle_signals_failed")
        elif all_signals and not _within_hours:
            logger.info("Skipping signal processing — outside market hours (%s ET)", _now_et.strftime("%H:%M"))
        await self._protect_positions()
        await self._ratchet_trailing_stops()
        await self._volume_fade_exit_pass()
        await self._pullback_fade_pass()
        return {
            "paper_only": paper_only,
            "signals": all_signals,
            "count": len(all_signals),
            "errors": errors,
            "symbols": symbols,
            "batch_size": self.batch_size,
            "max_concurrent_symbols": self.max_concurrent_symbols,
            "buy_power_cap": self.buy_power_cap,
            "early_entry_threshold": self.early_entry_threshold,
            "volume_ratio_entry": self.volume_ratio_entry,
            "volume_ratio_exit": self.volume_ratio_exit,
        }