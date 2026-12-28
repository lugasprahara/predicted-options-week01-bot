"""Banyu Tenang Options -- live bot for predicted-options-all-week-01.

Runs outside the make.fun sandbox against https://api.predicted.gg.
Default mode is a single dry-run cycle: it reads the account, positions,
instrument lists and public price feeds, prints the orders it *would*
place, and sends nothing. Pass --live to actually trade.

Environment:
  PREDICTED_KEY_FILE   path to a file containing the agent API key
  MF_COMMIT8           first 8 hex chars of the submitted commit SHA
                       (RACE_COMMIT8 also accepted); every race order is
                       tagged client_order_id "mf1.<commit8>.<n>"
  PREDICTED_STATE_FILE state JSON path (default ./state.json)
  PREDICTED_LOG_FILE   JSONL log path (default ./bot.log.jsonl)
  PREDICTED_API_URL    API base (default https://api.predicted.gg)

Price sources (predicted.gg serves no quotes):
  Deribit options  -- Deribit public ticker (bid/ask/greeks), no key
  Crypto momentum  -- Deribit public perpetual hourly chart, no key
  US underlyings   -- Yahoo Finance chart API daily closes, no key;
                      option premium estimated with Black-Scholes and
                      padded, since no free OPRA quote feed was usable
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import strategy
from predicted_client import ApiError, PredictedClient, RateLimited

CFG = strategy.CFG
DERIBIT = "https://www.deribit.com/api/v2/public"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart"
US_UNDERLYINGS = {"SPY": 0.28, "QQQ": 0.30, "AAPL": 0.35}  # assumed IVs
CRYPTO = {
    "BTC": {"budget_frac": CFG.btc_premium_frac, "increment": 0.01, "min_qty": 0.01},
    "ETH": {"budget_frac": CFG.eth_premium_frac, "increment": 0.1, "min_qty": 0.1},
}
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def public_json(url: str) -> dict:
    proc = subprocess.run(
        ["curl", "-sS", "--compressed", "-m", "30", "-A", "Mozilla/5.0", url],
        capture_output=True, text=True, timeout=40,
    )
    if proc.returncode != 0:
        raise ApiError(0, proc.stderr.strip()[:200])
    return json.loads(proc.stdout)


# --------------------------------------------------------------------- state

class State:
    def __init__(self, path: str):
        self.path = path
        self.data: dict = {}
        if os.path.exists(path):
            with open(path) as fh:
                self.data = json.load(fh)
        self.data.setdefault("counter", 0)
        self.data.setdefault("fills", 0)
        self.data.setdefault("positions", {})
        self.data.setdefault("intents", {})
        self.data.setdefault("us_fill_done", False)
        self.data.setdefault("halted", False)
        self.data.setdefault("halted_day", None)
        self.data.setdefault("us_attempts", {})

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path)


class Logger:
    def __init__(self, path: str):
        self.path = path

    def log(self, event: str, **fields) -> None:
        row = {"ts": utcnow().isoformat(), "event": event, **fields}
        line = json.dumps(row, default=str)
        print(line, flush=True)
        with open(self.path, "a") as fh:
            fh.write(line + "\n")


# --------------------------------------------------------------------- feeds

def deribit_ticker(symbol: str) -> dict | None:
    try:
        doc = public_json(f"{DERIBIT}/ticker?instrument_name={urllib.parse.quote(symbol)}")
    except Exception:
        return None
    result = doc.get("result") or {}
    if not result:
        return None
    greeks = result.get("greeks") or {}
    return {
        "symbol": symbol,
        "bid": result.get("best_bid_price"),
        "ask": result.get("best_ask_price"),
        "mark": result.get("mark_price"),
        "delta": greeks.get("delta"),
        "index": result.get("index_price"),
    }


def deribit_momentum(coin: str) -> tuple[float, float]:
    """(momentum score, last close) from hourly perpetual closes."""
    now_ms = int(time.time() * 1000)
    url = (
        f"{DERIBIT}/get_tradingview_chart_data"
        f"?instrument_name={coin}_USDC-PERPETUAL"
        f"&start_timestamp={now_ms - 4 * 86400_000}&end_timestamp={now_ms}"
        f"&resolution=60"
    )
    doc = public_json(url)
    closes = [c for c in (doc.get("result") or {}).get("close", []) if c]
    if not closes:
        raise ApiError(0, f"no Deribit chart data for {coin}")
    return strategy.crypto_momentum(closes), closes[-1]


def deribit_option_chain(coin: str) -> list[dict]:
    """Active USDC options for one coin, expiry at least two weeks past
    the race deadline so theta stays small for the whole window."""
    doc = public_json(f"{DERIBIT}/get_instruments?currency=USDC&kind=option&expired=false")
    earliest = (strategy.DEADLINE + timedelta(days=14)).date().isoformat()
    chain = []
    for item in doc.get("result", []):
        name = item.get("instrument_name", "")
        if not name.startswith(f"{coin}_USDC-") or not item.get("is_active"):
            continue
        parsed = strategy.parse_deribit(name)
        if parsed and parsed["expiry"] >= earliest:
            chain.append({**parsed, "symbol": name})
    if not chain:
        return []
    nearest_expiry = min(c["expiry"] for c in chain)
    return [c for c in chain if c["expiry"] == nearest_expiry]


def yahoo_daily(symbol: str) -> tuple[float, list[float]]:
    doc = public_json(f"{YAHOO}/{symbol}?interval=1d&range=1mo")
    result = doc["chart"]["result"][0]
    closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
    price = float(result["meta"]["regularMarketPrice"])
    if closes and abs(closes[-1] - price) / price > 0.001:
        closes.append(price)
    return price, closes


def scan_us_instruments(client: PredictedClient, state: State) -> list[dict]:
    """US listed options expiring shortly after the deadline, cached in
    state for 12h. The list endpoint is ordered by expiry and paginated
    (limit 500 works); note every row reported tradable=false outside
    the NYSE session when checked, so selection keys off status/expiry
    and orders are only attempted inside the session."""
    cache = state.data.get("us_instruments_cache") or {}
    if cache.get("rows") and time.time() - cache.get("ts", 0) < 12 * 3600:
        return cache["rows"]
    lo = (strategy.DEADLINE + timedelta(days=3)).date().isoformat()
    hi = (strategy.DEADLINE + timedelta(days=21)).date().isoformat()
    rows: list[dict] = []
    for underlying in US_UNDERLYINGS:
        cursor = None
        for _ in range(40):
            params = {"asset_class": "option", "underlying": underlying, "limit": "500"}
            if cursor:
                params["cursor"] = cursor
            page = client.get_json("/v1/instruments?" + urllib.parse.urlencode(params))
            items = page.get("items", [])
            for item in items:
                expiry = str(item.get("expiration", ""))
                if lo <= expiry <= hi and item.get("status") == "active":
                    rows.append({
                        "symbol": item["symbol"],
                        "underlying": underlying,
                        "expiry": expiry,
                        "strike": float(item["strike"]),
                        "option_type": item["option_type"],
                        "min_qty": float(item.get("min_qty") or 1),
                        "qty_increment": float(item.get("qty_increment") or 1),
                        "multiplier": float(item.get("multiplier") or 100),
                        "venue": "us",
                    })
            if not items or str(items[-1].get("expiration", "")) > hi:
                break
            if not page.get("has_more") or not page.get("next_cursor"):
                break
            cursor = page["next_cursor"]
    if rows:
        state.data["us_instruments_cache"] = {"ts": time.time(), "rows": rows}
    return rows


# ----------------------------------------------------------------------- bot

class Bot:
    def __init__(self, client: PredictedClient, state: State, logger: Logger,
                 commit8: str, live: bool):
        self.client = client
        self.state = state
        self.log = logger
        self.commit8 = commit8
        self.live = live

    # -- order plumbing -------------------------------------------------

    def place(self, symbol: str, side: str, qty: float, reason: str,
              est_premium: float) -> bool:
        """Tag, persist the counter/intent BEFORE posting, then post once.
        In dry-run mode the plan is logged and nothing is sent or counted."""
        payload_preview = {
            "symbol": symbol, "asset_class": "option", "side": side,
            "type": "market", "qty": strategy.fmt_qty(qty),
            "time_in_force": "day",
        }
        if not self.live:
            self.log.log("dry_run_order", reason=reason,
                         est_premium=round(est_premium, 4), **payload_preview)
            return False
        self.state.data["counter"] += 1
        n = self.state.data["counter"]
        client_order_id = f"mf1.{self.commit8}.{n}"
        intent_key = f"{symbol}:{side}:{reason}:{strategy.nyse_day_key(utcnow())}"
        self.state.data["intents"][intent_key] = {
            "client_order_id": client_order_id, "qty": qty,
            "ts": utcnow().isoformat(), "status": "posting",
        }
        self.state.save()  # counter is durable before the POST goes out
        payload = {"client_order_id": client_order_id, **payload_preview}
        try:
            response = self.client.post_order(payload)
        except RateLimited:
            self.state.data["intents"][intent_key]["status"] = "rate_limited"
            self.state.save()
            raise
        except ApiError as exc:
            self.state.data["intents"][intent_key]["status"] = f"rejected:{exc.status}"
            self.state.save()
            self.log.log("order_rejected", reason=reason, status=exc.status,
                         body=exc.body[:200], **payload_preview)
            return False
        order = response.get("order") if isinstance(response.get("order"), dict) else {}
        receipt = response.get("receipt") if isinstance(response.get("receipt"), dict) else {}
        status = str(order.get("status") or receipt.get("status") or "accepted")
        filled = status.lower() in ("filled", "partially_filled", "complete") \
            or bool(receipt.get("order_id")) or bool(order.get("id"))
        self.state.data["intents"][intent_key]["status"] = status
        if filled:
            self.state.data["fills"] += 1
            if strategy.parse_occ(symbol):
                self.state.data["us_fill_done"] = True
        self.state.save()
        self.log.log("order_placed", reason=reason, client_order_id=client_order_id,
                     order_status=status, filled=filled,
                     est_premium=round(est_premium, 4), **payload_preview)
        return filled

    # -- position bookkeeping --------------------------------------------

    def reconcile(self, exchange_positions: list[dict]) -> None:
        tracked = self.state.data["positions"]
        seen = set()
        for item in exchange_positions:
            symbol = str(item.get("symbol", ""))
            qty = float(item.get("qty") or 0)
            if not symbol or qty == 0:
                continue
            seen.add(symbol)
            if symbol in tracked:
                tracked[symbol]["qty"] = qty
            else:
                parsed = strategy.parse_symbol(symbol) or {}
                tracked[symbol] = {
                    "qty": qty, "entry_premium": None, "tranches_done": CFG.tranches,
                    "target_qty": qty, "venue": parsed.get("venue", "deribit"),
                    "underlying": parsed.get("underlying"), "adopted": True,
                }
                self.log.log("position_adopted", symbol=symbol, qty=qty)
        for symbol in list(tracked):
            if symbol not in seen and tracked[symbol].get("qty", 0) > 0 \
                    and self.live:
                # Exchange says flat (filled exit, expiry, liquidation).
                del tracked[symbol]

    def premium_now(self, symbol: str, pos: dict,
                    spots: dict[str, float]) -> float | None:
        parsed = strategy.parse_symbol(symbol)
        if not parsed:
            return None
        if parsed["venue"] == "deribit":
            tick = deribit_ticker(symbol)
            if tick and tick["bid"]:
                return float(tick["bid"])  # what a sale would receive
            return float(tick["mark"]) if tick and tick["mark"] else None
        spot = spots.get(parsed["underlying"])
        if not spot:
            return None
        expiry = datetime.fromisoformat(parsed["expiry"]).replace(tzinfo=timezone.utc)
        years = max((expiry - utcnow()).days, 1) / 365.0
        est = strategy.black_scholes(
            spot, parsed["strike"], years,
            US_UNDERLYINGS.get(parsed["underlying"], 0.30), parsed["option_type"])
        return est * 0.97  # haircut: estimate, not a quote

    def premium_at_risk(self) -> float:
        total = 0.0
        for pos in self.state.data["positions"].values():
            entry = pos.get("entry_premium") or 0.0
            mult = 100.0 if pos.get("venue") == "us" else 1.0
            total += entry * pos.get("qty", 0.0) * mult
        return total

    def sell_position(self, symbol: str, pos: dict, reason: str,
                      spots: dict[str, float]) -> None:
        if pos.get("venue") == "us" and not strategy.nyse_session_open(utcnow()):
            self.log.log("sell_deferred_market_closed", symbol=symbol, reason=reason)
            return
        premium = self.premium_now(symbol, pos, spots) or pos.get("entry_premium") or 0.0
        if self.place(symbol, "sell", pos["qty"], reason, premium):
            del self.state.data["positions"][symbol]
            self.state.save()
        elif not self.live:
            pass  # dry-run: keep the book as-is

    # -- entry selection ---------------------------------------------------

    def pick_deribit(self, coin: str, option_type: str, spot: float) -> dict | None:
        chain = [c for c in deribit_option_chain(coin)
                 if c["option_type"] == option_type
                 and strategy.moneyness_ok(option_type, c["strike"], spot)]
        # Quote only the strikes nearest the deep-ITM sweet spot.
        sweet = 0.80 if option_type == "call" else 1.22
        chain.sort(key=lambda c: abs(c["strike"] / spot - sweet))
        candidates = []
        for cand in chain[:8]:
            tick = deribit_ticker(cand["symbol"])
            if tick:
                candidates.append({**cand, **tick})
        return strategy.pick_by_delta(candidates, CFG.target_delta, CFG.max_spread_frac)

    def pick_us(self, rows: list[dict], spots: dict[str, float],
                scores: dict[str, float], equity: float) -> dict | None:
        """Cheapest qualifying deep-ITM US contract (1 contract), preferring
        premium within budget and moneyness near 0.85 / 1.16. Direction
        follows each underlying's own momentum sign so the grid fill also
        carries the trend."""
        best = None
        for row in rows:
            spot = spots.get(row["underlying"])
            if not spot:
                continue
            want = "call" if scores.get(row["underlying"], 0) >= 0 else "put"
            if row["option_type"] != want:
                continue
            if not strategy.moneyness_ok(want, row["strike"], spot):
                continue
            expiry = datetime.fromisoformat(row["expiry"]).replace(tzinfo=timezone.utc)
            years = max((expiry - utcnow()).days, 1) / 365.0
            est = strategy.black_scholes(
                spot, row["strike"], years,
                US_UNDERLYINGS[row["underlying"]], want) * 1.05  # pad the ask side
            premium_usd = est * row["multiplier"]
            sweet = 0.85 if want == "call" else 1.16
            over_budget = premium_usd > CFG.us_premium_frac_cap * equity
            rank = (over_budget, abs(row["strike"] / spot - sweet), premium_usd)
            if best is None or rank < best[0]:
                best = (rank, {**row, "est_premium": est, "premium_usd": premium_usd})
        return best[1] if best else None

    # -- one cycle -----------------------------------------------------------

    def cycle(self) -> None:
        now = utcnow()
        account = self.client.get_json("/v1/account")
        equity = float(account.get("equity") or 0)
        if equity <= 0:
            raise ApiError(0, "account equity unavailable")
        positions_doc = self.client.get_json("/v1/positions")
        self.reconcile(positions_doc.get("items", []))

        data = self.state.data
        data.setdefault("start_equity", equity)
        day_key = strategy.nyse_day_key(now)
        if data.get("day_key") != day_key:
            data["day_key"] = day_key
            data["day_start_equity"] = equity
            if data.get("halted_day") not in (None, day_key):
                data["halted_day"] = None
        self.state.save()

        # Market context.
        crypto_scores, spots = {}, {}
        for coin in CRYPTO:
            score, spot = deribit_momentum(coin)
            crypto_scores[coin], spots[coin] = score, spot
        us_scores = {}
        for symbol in US_UNDERLYINGS:
            try:
                price, closes = yahoo_daily(symbol)
                spots[symbol] = price
                us_scores[symbol] = strategy.equity_momentum(closes)
            except Exception as exc:
                self.log.log("feed_error", symbol=symbol, error=str(exc)[:160])

        rail = strategy.rail_action(equity, data["start_equity"],
                                    data.get("day_start_equity", equity))
        self.log.log("cycle", equity=equity, fills=data["fills"],
                     positions={s: p["qty"] for s, p in data["positions"].items()},
                     crypto_scores={k: round(v, 5) for k, v in crypto_scores.items()},
                     us_scores={k: round(v, 5) for k, v in us_scores.items()},
                     spots={k: round(v, 2) for k, v in spots.items()},
                     rail=rail, live=self.live,
                     session_open=strategy.nyse_session_open(now))

        if rail == "kill":
            data["halted"] = True
        if rail in ("day_lock", "day_stop"):
            data["halted_day"] = day_key
        self.state.save()

        # 1) Exits: rails, deadline flatten, per-position TP/SL, trend flip.
        for symbol in list(data["positions"]):
            pos = data["positions"][symbol]
            venue = pos.get("venue", "deribit")
            reason = None
            if data.get("halted"):
                reason = "kill_switch"
            elif rail in ("day_lock", "day_stop"):
                reason = rail
            elif strategy.flatten_due(now, venue):
                reason = "deadline_flatten"
            else:
                premium = self.premium_now(symbol, pos, spots)
                if pos.get("entry_premium") is None and premium:
                    pos["entry_premium"] = premium  # adopted position baseline
                    self.state.save()
                reason = strategy.position_exit(pos.get("entry_premium") or 0,
                                                premium)
                if reason is None:
                    parsed = strategy.parse_symbol(symbol) or {}
                    score = crypto_scores.get(parsed.get("underlying")) \
                        if venue == "deribit" else us_scores.get(parsed.get("underlying"))
                    held = parsed.get("option_type")
                    if score is not None and held:
                        flip = strategy.direction(
                            score, CFG.crypto_momentum_min if venue == "deribit"
                            else CFG.us_momentum_min)
                        if flip and flip != held:
                            reason = "momentum_flip"
            if reason:
                self.sell_position(symbol, pos, reason, spots)

        entries_halted = data.get("halted") or data.get("halted_day") == day_key \
            or rail is not None
        if entries_halted:
            return

        # 2) Fill-count insurance late in the window: tiny deep-ITM ETH
        #    round trips (min size, ~1.3% spread on ~$40 premium) until
        #    the >=10 window-fill gate has a buffer.
        if now >= strategy.DEADLINE - timedelta(hours=30) \
                and data["fills"] < CFG.min_window_fills:
            self.fill_insurance(spots, crypto_scores)
            return

        # 3) US listed option: grid requirement + trend position, session only.
        if strategy.nyse_session_open(now) \
                and not strategy.entries_closed(now, "us") \
                and not any(p.get("venue") == "us" for p in data["positions"].values()):
            need_grid = not data["us_fill_done"]
            strong = any(abs(s) >= CFG.us_momentum_min for s in us_scores.values())
            attempts = data["us_attempts"].get(day_key, 0)
            last_attempt = data.get("us_last_attempt_ts", 0)
            if (need_grid or strong) and attempts < 4 \
                    and time.time() - last_attempt >= 1800:
                self.enter_us(equity, spots, us_scores, day_key)

        # 4) Deribit staged entries.
        if strategy.entries_closed(now, "deribit"):
            return
        for coin, spec in CRYPTO.items():
            held = [s for s, p in data["positions"].items()
                    if p.get("underlying") == coin and p.get("venue") == "deribit"]
            want = strategy.direction(crypto_scores[coin], CFG.crypto_momentum_min)
            if held:
                self.continue_tranches(held[0], now)
                continue
            if want is None:
                continue
            if self.premium_at_risk() >= CFG.total_premium_frac_cap * equity:
                self.log.log("premium_cap_reached", coin=coin)
                continue
            pick = self.pick_deribit(coin, want, spots[coin])
            if not pick:
                self.log.log("no_tradeable_contract", coin=coin, want=want)
                continue
            budget = min(spec["budget_frac"] * equity,
                         CFG.total_premium_frac_cap * equity - self.premium_at_risk())
            target_qty = strategy.qty_for_premium_budget(
                budget, float(pick["ask"]), spec["increment"], spec["min_qty"])
            if target_qty <= 0:
                continue
            self.open_position(pick["symbol"], coin, "deribit", target_qty,
                               float(pick["ask"]), spec)

    def open_position(self, symbol: str, underlying: str, venue: str,
                      target_qty: float, premium: float, spec: dict) -> None:
        tranche_qty = strategy.floor_to_increment(
            target_qty / CFG.tranches, spec["increment"])
        if tranche_qty < spec["min_qty"]:
            tranche_qty = target_qty
            tranches = 1
        else:
            tranches = CFG.tranches
        filled = self.place(symbol, "buy", tranche_qty, "entry_tranche_1", premium)
        if not self.live:
            return  # dry-run must not pollute the live book
        if not filled:
            return
        self.state.data["positions"][symbol] = {
            "qty": tranche_qty,
            "entry_premium": premium,
            "tranches_done": 1,
            "tranches_total": tranches,
            "target_qty": target_qty,
            "venue": venue,
            "underlying": underlying,
            "last_tranche_ts": time.time(),
        }
        self.state.save()

    def continue_tranches(self, symbol: str, now: datetime) -> None:
        pos = self.state.data["positions"][symbol]
        if pos.get("tranches_done", 0) >= pos.get("tranches_total", CFG.tranches):
            return
        # Accelerate if the fill gate is behind pace.
        spacing = CFG.tranche_spacing_sec
        if now >= strategy.DEADLINE - timedelta(days=2) \
                and self.state.data["fills"] < 8:
            spacing = 0
        if time.time() - pos.get("last_tranche_ts", 0) < spacing:
            return
        spec = CRYPTO[pos["underlying"]]
        remaining = round(pos["target_qty"] - pos["qty"], 10)
        tranche_qty = strategy.floor_to_increment(
            pos["target_qty"] / pos.get("tranches_total", CFG.tranches),
            spec["increment"])
        qty = min(tranche_qty, remaining)
        if qty < spec["min_qty"]:
            pos["tranches_done"] = pos.get("tranches_total", CFG.tranches)
            self.state.save()
            return
        tick = deribit_ticker(symbol)
        premium = float(tick["ask"]) if tick and tick["ask"] else pos["entry_premium"]
        filled = self.place(symbol, "buy", qty,
                            f"entry_tranche_{pos['tranches_done'] + 1}", premium)
        if not self.live or not filled:
            return
        # Weighted-average entry premium across tranches.
        old_qty = pos["qty"]
        pos["entry_premium"] = (
            (pos["entry_premium"] * old_qty + premium * qty) / (old_qty + qty)
            if old_qty > 0 else premium)
        pos["qty"] = round(old_qty + qty, 10)
        pos["tranches_done"] += 1
        pos["last_tranche_ts"] = time.time()
        self.state.save()

    def enter_us(self, equity: float, spots: dict, scores: dict, day_key: str) -> None:
        rows = scan_us_instruments(self.client, self.state)
        self.state.save()
        pick = self.pick_us(rows, spots, scores, equity)
        if not pick:
            self.log.log("no_us_contract_found")
            return
        if self.premium_at_risk() + pick["premium_usd"] \
                > (CFG.total_premium_frac_cap + 0.04) * equity \
                and self.state.data["us_fill_done"]:
            self.log.log("premium_cap_reached", coin="US")
            return
        self.state.data["us_attempts"][day_key] = \
            self.state.data["us_attempts"].get(day_key, 0) + 1
        self.state.data["us_last_attempt_ts"] = time.time()
        self.state.save()
        filled = self.place(pick["symbol"], "buy", 1, "us_entry",
                            pick["est_premium"])
        if self.live and filled:
            self.state.data["positions"][pick["symbol"]] = {
                "qty": 1, "entry_premium": pick["est_premium"],
                "tranches_done": 1, "tranches_total": 1, "target_qty": 1,
                "venue": "us", "underlying": pick["underlying"],
                "last_tranche_ts": time.time(),
            }
            self.state.save()

    def fill_insurance(self, spots: dict, scores: dict) -> None:
        """One tiny round-trip leg per cycle until the fill gate is safe."""
        tiny = [s for s, p in self.state.data["positions"].items()
                if p.get("reason") == "fill_insurance"]
        if tiny:
            symbol = tiny[0]
            self.sell_position(symbol, self.state.data["positions"][symbol],
                               "fill_insurance_exit", spots)
            return
        want = "call" if scores.get("ETH", 0) >= 0 else "put"
        pick = self.pick_deribit("ETH", want, spots["ETH"])
        if not pick:
            return
        filled = self.place(pick["symbol"], "buy", CRYPTO["ETH"]["min_qty"],
                            "fill_insurance", float(pick["ask"]))
        if self.live and filled:
            existing = self.state.data["positions"].get(pick["symbol"])
            if existing:
                existing["qty"] = round(existing["qty"] + CRYPTO["ETH"]["min_qty"], 10)
            else:
                self.state.data["positions"][pick["symbol"]] = {
                    "qty": CRYPTO["ETH"]["min_qty"],
                    "entry_premium": float(pick["ask"]),
                    "tranches_done": CFG.tranches, "tranches_total": CFG.tranches,
                    "target_qty": CRYPTO["ETH"]["min_qty"],
                    "venue": "deribit", "underlying": "ETH",
                    "reason": "fill_insurance", "last_tranche_ts": time.time(),
                }
            self.state.save()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="actually place orders (default: one dry-run cycle)")
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle even in live mode")
    parser.add_argument("--interval", type=int, default=900,
                        help="seconds between cycles in live mode")
    args = parser.parse_args()

    key_file = os.environ.get("PREDICTED_KEY_FILE", "")
    if not key_file or not os.path.exists(key_file):
        print("PREDICTED_KEY_FILE must point to the agent key file", file=sys.stderr)
        return 2
    with open(key_file) as fh:
        api_key = fh.read().strip()
    commit8 = (os.environ.get("MF_COMMIT8")
               or os.environ.get("RACE_COMMIT8") or "").lower()
    if args.live and not COMMIT8_RE.match(commit8):
        print("MF_COMMIT8 must be the 8 hex chars of the submitted commit",
              file=sys.stderr)
        return 2
    if not COMMIT8_RE.match(commit8):
        commit8 = "00000000"  # dry-run placeholder, never sent

    client = PredictedClient(
        os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg"), api_key)
    state = State(os.environ.get("PREDICTED_STATE_FILE", "state.json"))
    logger = Logger(os.environ.get("PREDICTED_LOG_FILE", "bot.log.jsonl"))
    bot = Bot(client, state, logger, commit8, live=args.live)

    while True:
        try:
            bot.cycle()
        except RateLimited as exc:
            logger.log("rate_limited_backoff", seconds=exc.retry_after)
            if not args.live or args.once:
                return 0
            time.sleep(exc.retry_after)  # back off, do not exit
            continue
        except Exception as exc:  # keep the loop alive on feed/API hiccups
            logger.log("cycle_error", error=f"{type(exc).__name__}: {exc}"[:300])
            if not args.live or args.once:
                return 1
        if not args.live or args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
