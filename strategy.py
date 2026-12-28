"""Pure strategy helpers for Banyu Tenang Options.

Design, in one paragraph: the race is scored on MPPM with gamma=10 over
five NYSE day splits, which punishes variance far more than it rewards
raw profit, so this bot buys *deep in-the-money* long premium (delta
roughly 0.85-0.92, small theta, loss capped at the premium paid) in the
direction of underlying momentum, sizes each position as a small slice
of equity, stages entries in tranches, and locks each day with a profit
target and a stop. At least one US listed option is traded so the window
is signed on the 252-day NYSE grid instead of the 365-day UTC grid.

Everything in this module is side-effect free and unit-tested.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
NY = ZoneInfo("America/New_York")

# NYSE full-day holidays inside/near the race window.
NYSE_HOLIDAYS = {"2026-12-25", "2027-01-01", "2027-01-18"}


@dataclass(frozen=True)
class Config:
    # Premium budgets as fractions of equity. Deep-ITM premium is mostly
    # intrinsic value, so these also bound the delta notional.
    btc_premium_frac: float = 0.06
    eth_premium_frac: float = 0.04
    us_premium_frac_cap: float = 0.09
    total_premium_frac_cap: float = 0.16
    tranches: int = 3
    tranche_spacing_sec: int = 20 * 60
    # Per-position exits, as fractions of entry premium.
    take_profit_frac: float = 0.18
    stop_loss_frac: float = 0.12
    # Day rails, as fractions of day-start equity.
    daily_profit_lock_frac: float = 0.008
    daily_stop_frac: float = 0.007
    # Whole-race kill switch, fraction of starting equity.
    kill_equity_frac: float = 0.97
    # Momentum entry thresholds (weighted return).
    crypto_momentum_min: float = 0.004
    us_momentum_min: float = 0.003
    target_delta: float = 0.88
    max_spread_frac: float = 0.04
    min_window_fills: int = 12  # gate is 10; keep a buffer


CFG = Config()


# ---------------------------------------------------------------- momentum

def _ret(closes: list[float], bars_back: int) -> float:
    if len(closes) <= bars_back or closes[-1 - bars_back] <= 0:
        return 0.0
    return closes[-1] / closes[-1 - bars_back] - 1.0


def crypto_momentum(hourly_closes: list[float]) -> float:
    """Weighted 6h/24h/72h return from hourly perpetual closes."""
    return (
        0.50 * _ret(hourly_closes, 6)
        + 0.35 * _ret(hourly_closes, 24)
        + 0.15 * _ret(hourly_closes, 72)
    )


def equity_momentum(daily_closes: list[float]) -> float:
    """Weighted 1d/5d return from daily closes."""
    return 0.40 * _ret(daily_closes, 1) + 0.60 * _ret(daily_closes, 5)


def direction(score: float, minimum: float) -> str | None:
    if score >= minimum:
        return "call"
    if score <= -minimum:
        return "put"
    return None


# ------------------------------------------------------------------- sizing

def floor_to_increment(qty: float, increment: float) -> float:
    if increment <= 0:
        return qty
    steps = math.floor(qty / increment + 1e-9)
    # Round to a sane precision so 0.30000000004 never reaches the wire.
    return round(steps * increment, 10)


def qty_for_premium_budget(budget_usd: float, premium: float,
                           increment: float, min_qty: float) -> float:
    if premium <= 0 or budget_usd <= 0:
        return 0.0
    qty = floor_to_increment(budget_usd / premium, increment)
    return qty if qty >= min_qty else 0.0


def fmt_qty(qty: float) -> str:
    text = f"{qty:.10f}".rstrip("0").rstrip(".")
    return text if text else "0"


# ------------------------------------------------------------- option maths

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes(spot: float, strike: float, years: float, vol: float,
                  option_type: str, rate: float = 0.04) -> float:
    """European premium estimate. Used only to size US listed options,
    where no free quote feed is available; a market order pays the real
    ask regardless, so the estimate is padded by the caller."""
    if spot <= 0 or strike <= 0 or years <= 0 or vol <= 0:
        intrinsic = max(spot - strike, 0.0) if option_type == "call" \
            else max(strike - spot, 0.0)
        return intrinsic
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * years) \
        / (vol * math.sqrt(years))
    d2 = d1 - vol * math.sqrt(years)
    disc = math.exp(-rate * years)
    if option_type == "call":
        return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


OCC_RE = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")
DERIBIT_RE = re.compile(r"^(BTC|ETH)_USDC-(\d{1,2}[A-Z]{3}\d{2})-([0-9d]+)-([CP])$")


def parse_occ(symbol: str) -> dict | None:
    m = OCC_RE.match(symbol.upper())
    if not m:
        return None
    underlying, ymd, cp, strike_raw = m.groups()
    expiry = datetime.strptime(ymd, "%y%m%d").date()
    return {
        "underlying": underlying,
        "expiry": expiry.isoformat(),
        "option_type": "call" if cp == "C" else "put",
        "strike": int(strike_raw) / 1000.0,
        "venue": "us",
    }


def parse_deribit(symbol: str) -> dict | None:
    m = DERIBIT_RE.match(symbol.upper())
    if not m:
        return None
    coin, expiry_raw, strike_raw, cp = m.groups()
    expiry = datetime.strptime(expiry_raw, "%d%b%y").date()
    return {
        "underlying": coin,
        "expiry": expiry.isoformat(),
        "option_type": "call" if cp == "C" else "put",
        "strike": float(strike_raw.replace("d", ".")),
        "venue": "deribit",
    }


def parse_symbol(symbol: str) -> dict | None:
    return parse_deribit(symbol) or parse_occ(symbol)


def moneyness_ok(option_type: str, strike: float, spot: float) -> bool:
    """Deep-ITM band: calls struck well below spot, puts well above."""
    if spot <= 0:
        return False
    ratio = strike / spot
    if option_type == "call":
        return 0.68 <= ratio <= 0.92
    return 1.08 <= ratio <= 1.45


def pick_by_delta(candidates: list[dict], target_delta: float,
                  max_spread_frac: float) -> dict | None:
    """candidates: dicts with symbol, bid, ask, delta. Best delta match
    among tight-spread quotes; None if nothing is tradeable."""
    best = None
    for cand in candidates:
        bid, ask, delta = cand.get("bid"), cand.get("ask"), cand.get("delta")
        if not bid or not ask or delta is None or ask <= 0 or bid <= 0:
            continue
        mid = 0.5 * (bid + ask)
        if (ask - bid) / mid > max_spread_frac:
            continue
        score = abs(abs(delta) - target_delta)
        if best is None or score < best[0]:
            best = (score, cand)
    return best[1] if best else None


# ------------------------------------------------------------------ session

def nyse_session_open(now_utc: datetime) -> bool:
    local = now_utc.astimezone(NY)
    if local.weekday() >= 5:
        return False
    if local.date().isoformat() in NYSE_HOLIDAYS:
        return False
    return time(9, 30) <= local.time() < time(16, 0)


def nyse_day_key(now_utc: datetime) -> str:
    return now_utc.astimezone(NY).date().isoformat()


def flatten_due(now_utc: datetime, venue: str) -> bool:
    """US options must be sold inside the final session (ends 21:00Z on
    deadline day); Deribit trades around the clock, so it can run closer
    to the deadline but still finishes an hour early."""
    if venue == "us":
        return now_utc >= DEADLINE - timedelta(hours=1, minutes=30)
    return now_utc >= DEADLINE - timedelta(hours=1)


def entries_closed(now_utc: datetime, venue: str) -> bool:
    if venue == "us":
        return now_utc >= DEADLINE - timedelta(hours=3, minutes=30)
    return now_utc >= DEADLINE - timedelta(hours=24)


# --------------------------------------------------------------------- rails

def rail_action(equity: float, start_equity: float,
                day_start_equity: float, cfg: Config = CFG) -> str | None:
    """Returns 'kill', 'day_lock', 'day_stop' or None."""
    if start_equity > 0 and equity <= cfg.kill_equity_frac * start_equity:
        return "kill"
    if day_start_equity > 0:
        day_ret = equity / day_start_equity - 1.0
        if day_ret >= cfg.daily_profit_lock_frac:
            return "day_lock"
        if day_ret <= -cfg.daily_stop_frac:
            return "day_stop"
    return None


def position_exit(entry_premium: float, current_premium: float,
                  cfg: Config = CFG) -> str | None:
    if entry_premium <= 0 or current_premium is None:
        return None
    change = current_premium / entry_premium - 1.0
    if change >= cfg.take_profit_frac:
        return "take_profit"
    if change <= -cfg.stop_loss_frac:
        return "stop_loss"
    return None
