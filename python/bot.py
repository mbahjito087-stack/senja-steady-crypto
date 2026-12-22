#!/usr/bin/env python3
"""Senja Steady Crypto -- a small, variance-averse bot for predicted.gg.

The race is scored with MPPM at gamma=10, which punishes variance and
drawdowns far more than it rewards raw return, and only pays out for a
positive score.  So this bot is deliberately boring:

* total crypto exposure is capped at about a fifth of equity,
* it only leans into a symbol when short-horizon momentum is positive
  relative to that symbol's own recent volatility,
* positions are built in small slices, with a hard stop and a trailing
  stop per symbol,
* it paces itself to reach at least ten fills during the window
  without churning, and
* it flattens everything as the deadline approaches, so the final
  equity is realised rather than left to a last-minute swing.

Only the Python standard library is used.  The API key comes from the
PREDICTED_API_KEY environment variable and is never printed.  Every
race order carries a client_order_id of the form mf1.<commit8>.<n>,
where commit8 is read from RACE_COMMIT8 (the first eight hex digits of
the submitted commit) and n increases with each order.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

API_BASE = "https://api.predicted.gg"
SYMBOLS = ("BTC-USD", "ETH-USD", "SOL-USD")

# Risk knobs.  With gamma=10 the variance penalty dominates, so these
# are intentionally timid compared with a return-maximising bot.
MAX_TOTAL_EXPOSURE = 0.20      # fraction of equity, all symbols combined
MAX_SYMBOL_EXPOSURE = 0.10     # fraction of equity in any single symbol
PROBE_FRACTION = 0.025         # size of an opening / pacing slice
MIN_REBALANCE_FRACTION = 0.015  # ignore target changes smaller than this
STOP_LOSS = 0.025              # exit a symbol down 2.5% from average cost
TRAILING_STOP = 0.03           # exit a symbol 3% below its peak since entry
TAKE_PROFIT_TRIM = 0.04        # halve a symbol up 4% from average cost
TARGET_MIN_FILLS = 12  # comfortably above the minimum tagged orders
PACING_SLICE = 0.012   # each pacing buy is ~1.2% of equity
FLATTEN_BEFORE_END = timedelta(minutes=45)

COMMIT8_RE = re.compile(r"^[0-9a-fA-F]{8}$")


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def parse_iso(text: str) -> datetime:
    cleaned = text.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    moment = datetime.fromisoformat(cleaned)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def format_qty(value: float) -> str:
    """Render a quantity as a plain decimal string the API accepts."""
    if value <= 0:
        return "0"
    text = f"{value:.8f}".rstrip("0").rstrip(".")
    return text if text else "0"


# ---------------------------------------------------------------------------
# Defensive extraction helpers.
#
# The exact field names in account / position payloads are not something
# this bot should bet its life on, so prices, equity and positions are
# pulled out by scanning for the plausible spellings.  Anything missing
# simply yields None and the strategy degrades to smaller, safer trades
# instead of crashing.
# ---------------------------------------------------------------------------

EQUITY_KEYS = (
    "equity", "portfolio_value", "net_liquidation", "net_liquidation_value",
    "account_value", "balance", "cash", "buying_power", "available_cash",
)
PRICE_KEYS = (
    "price", "last_price", "mark_price", "market_price", "current_price",
    "close", "last", "mid",
)
QTY_KEYS = ("qty", "quantity", "size", "amount", "shares", "units")
AVG_COST_KEYS = ("avg_price", "average_price", "avg_cost", "entry_price",
                 "cost_basis_price")


def as_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def first_number(mapping: dict, keys) -> float | None:
    for key in keys:
        if key in mapping:
            number = as_float(mapping[key])
            if number is not None:
                return number
    return None


def extract_equity(payload) -> float | None:
    if isinstance(payload, dict):
        found = first_number(payload, EQUITY_KEYS)
        if found is not None and found > 0:
            return found
        for value in payload.values():
            found = extract_equity(value)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = extract_equity(item)
            if found is not None:
                return found
    return None


def extract_prices(payload, into: dict[str, float]) -> None:
    """Collect any symbol -> price pairs hiding in a payload."""
    if isinstance(payload, dict):
        symbol = payload.get("symbol") or payload.get("ticker")
        if isinstance(symbol, str) and symbol.upper() in SYMBOLS:
            price = first_number(payload, PRICE_KEYS)
            if price is not None and price > 0:
                into[symbol.upper()] = price
        # Shapes like {"prices": {"BTC-USD": 97000, ...}}.
        for key, value in payload.items():
            if isinstance(key, str) and key.upper() in SYMBOLS:
                price = as_float(value)
                if price is not None and price > 0:
                    into[key.upper()] = price
                elif isinstance(value, dict):
                    nested = first_number(value, PRICE_KEYS)
                    if nested is not None and nested > 0:
                        into[key.upper()] = nested
            else:
                extract_prices(value, into)
    elif isinstance(payload, list):
        for item in payload:
            extract_prices(item, into)


@dataclass
class Position:
    qty: float = 0.0
    avg_cost: float | None = None
    peak_price: float | None = None


def extract_positions(payload) -> dict[str, Position]:
    positions: dict[str, Position] = {}
    rows = payload
    if isinstance(payload, dict):
        for key in ("positions", "data", "items", "results"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
        else:
            rows = [payload]
    if not isinstance(rows, list):
        return positions
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol") or row.get("ticker")
        if not isinstance(symbol, str) or symbol.upper() not in SYMBOLS:
            continue
        qty = first_number(row, QTY_KEYS)
        if qty is None:
            continue
        side = str(row.get("side", "")).lower()
        if side in ("short", "sell") and qty > 0:
            qty = -qty
        positions[symbol.upper()] = Position(
            qty=qty,
            avg_cost=first_number(row, AVG_COST_KEYS),
        )
    return positions


def extract_fill_price(payload) -> float | None:
    if isinstance(payload, dict):
        for key in ("fill_price", "filled_avg_price", "avg_fill_price",
                    "executed_price", "price"):
            price = as_float(payload.get(key))
            if price is not None and price > 0:
                return price
        for value in payload.values():
            price = extract_fill_price(value)
            if price is not None:
                return price
    elif isinstance(payload, list):
        for item in payload:
            price = extract_fill_price(item)
            if price is not None:
                return price
    return None


# ---------------------------------------------------------------------------
# API client (live) and a mock market (dry run)
# ---------------------------------------------------------------------------

class ApiError(RuntimeError):
    pass


class PredictedClient:
    def __init__(self, api_key: str, timeout: float = 20.0):
        self._api_key = api_key
        self._timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None):
        data = None
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            API_BASE + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise ApiError(f"{method} {path} -> HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiError(f"{method} {path} -> network error: {exc}") from None
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise ApiError(f"{method} {path} -> non-JSON response") from None

    def account(self):
        return self._request("GET", "/v1/account")

    def positions(self):
        return self._request("GET", "/v1/positions")

    def place_order(self, payload: dict):
        return self._request("POST", "/v1/orders", payload)


class PublicPriceFeed:
    """Spot prices from public, key-free feeds.

    predicted.gg serves no market quotes, so prices come from outside:
    Binance's public ticker first, CoinGecko's simple-price endpoint as
    a fallback.  Both are plain HTTPS GETs via urllib with no key.  If
    every source fails this returns an empty dict and the caller simply
    skips opening new trades that cycle -- never trade blind, never
    crash because a feed hiccuped.
    """

    BINANCE_PAIRS = {"BTC-USD": "BTCUSDT", "ETH-USD": "ETHUSDT",
                     "SOL-USD": "SOLUSDT"}
    COINGECKO_IDS = {"BTC-USD": "bitcoin", "ETH-USD": "ethereum",
                     "SOL-USD": "solana"}

    def __init__(self, timeout: float = 10.0):
        self._timeout = timeout

    def _get_json(self, url: str):
        request = urllib.request.Request(
            url, headers={"Accept": "application/json",
                          "User-Agent": "senja-steady-crypto/1.0"}
        )
        with urllib.request.urlopen(request, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def _from_binance(self) -> dict[str, float]:
        symbols = json.dumps(list(self.BINANCE_PAIRS.values()))
        query = urllib.parse.urlencode({"symbols": symbols})
        rows = self._get_json(
            f"https://api.binance.com/api/v3/ticker/price?{query}"
        )
        reverse = {pair: sym for sym, pair in self.BINANCE_PAIRS.items()}
        prices: dict[str, float] = {}
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("symbol") in reverse:
                    price = as_float(row.get("price"))
                    if price is not None and price > 0:
                        prices[reverse[row["symbol"]]] = price
        return prices

    def _from_coingecko(self) -> dict[str, float]:
        query = urllib.parse.urlencode({
            "ids": ",".join(self.COINGECKO_IDS.values()),
            "vs_currencies": "usd",
        })
        payload = self._get_json(
            f"https://api.coingecko.com/api/v3/simple/price?{query}"
        )
        prices: dict[str, float] = {}
        if isinstance(payload, dict):
            for symbol, coin_id in self.COINGECKO_IDS.items():
                entry = payload.get(coin_id)
                if isinstance(entry, dict):
                    price = as_float(entry.get("usd"))
                    if price is not None and price > 0:
                        prices[symbol] = price
        return prices

    def fetch(self) -> dict[str, float]:
        for name, source in (("binance", self._from_binance),
                             ("coingecko", self._from_coingecko)):
            try:
                prices = source()
            except Exception as exc:  # feed trouble must not kill the bot
                log(f"price feed {name} failed ({type(exc).__name__}); "
                    "trying next source")
                continue
            if len(prices) == len(SYMBOLS):
                return prices
            if prices:
                log(f"price feed {name} returned only "
                    f"{sorted(prices)}; trying next source")
        log("all price feeds unavailable this cycle; no new trades")
        return {}


class MockMarket:
    """Deterministic pretend market so --dry-run exercises the strategy."""

    START = {"BTC-USD": 97000.0, "ETH-USD": 3400.0, "SOL-USD": 210.0}
    DRIFT = {"BTC-USD": 0.0012, "ETH-USD": 0.0006, "SOL-USD": -0.0008}

    def __init__(self, seed: int = 20261222):
        self.prices = dict(self.START)
        self._rng = random.Random(seed)
        self.tick_count = 0

    def advance(self) -> dict[str, float]:
        self.tick_count += 1
        for symbol in SYMBOLS:
            shock = self._rng.gauss(0.0, 0.004)
            wave = 0.002 * math.sin(self.tick_count / 3.0 + len(symbol))
            self.prices[symbol] *= 1.0 + self.DRIFT[symbol] + wave + shock
        return dict(self.prices)


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------

@dataclass
class Bot:
    commit8: str
    client: PredictedClient | None = None
    feed: PublicPriceFeed = field(default_factory=PublicPriceFeed)
    dry_run: bool = False
    order_counter: int = 0
    fills: int = 0
    history: dict[str, deque] = field(
        default_factory=lambda: {s: deque(maxlen=24) for s in SYMBOLS}
    )
    last_price: dict[str, float] = field(default_factory=dict)
    peaks: dict[str, float] = field(default_factory=dict)
    # Dry-run bookkeeping (live mode re-reads positions from the API).
    mock_equity: float = 10000.0
    mock_positions: dict[str, Position] = field(default_factory=dict)
    mock: MockMarket | None = None

    # -- order plumbing -----------------------------------------------------

    def next_order_id(self) -> str:
        self.order_counter += 1
        return f"mf1.{self.commit8}.{self.order_counter}"

    def send_order(self, symbol: str, side: str, qty: float,
                   price_hint: float | None) -> bool:
        if qty <= 0:
            return False
        order_id = self.next_order_id()
        payload = {
            "client_order_id": order_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "qty": format_qty(qty),
            "time_in_force": "gtc",
        }
        notional = qty * price_hint if price_hint else None
        log(
            f"order {order_id}: {side} {payload['qty']} {symbol}"
            + (f" (~${notional:,.2f})" if notional else "")
            + (" [dry-run]" if self.dry_run else "")
        )
        if self.dry_run:
            self._apply_mock_fill(symbol, side, qty, price_hint)
            self.fills += 1
            return True
        try:
            response = self.client.place_order(payload)
        except ApiError as exc:
            log(f"order {order_id} failed: {exc}")
            return False
        fill_price = extract_fill_price(response)
        if fill_price is not None:
            self.last_price[symbol] = fill_price
            log(f"order {order_id} accepted, fill price {fill_price}")
        else:
            log(f"order {order_id} accepted")
        self.fills += 1
        return True

    def _apply_mock_fill(self, symbol: str, side: str, qty: float,
                         price: float | None) -> None:
        price = price or self.last_price.get(symbol) or MockMarket.START[symbol]
        position = self.mock_positions.setdefault(symbol, Position())
        signed = qty if side == "buy" else -qty
        if side == "buy":
            total_cost = (position.avg_cost or price) * max(position.qty, 0.0)
            new_qty = position.qty + qty
            if new_qty > 0:
                position.avg_cost = (total_cost + price * qty) / new_qty
            position.qty = new_qty
            self.mock_equity -= price * qty
        else:
            position.qty += signed
            self.mock_equity += price * qty
            if position.qty <= 1e-12:
                position.qty = 0.0
                position.avg_cost = None

    # -- signal -------------------------------------------------------------

    def momentum_score(self, symbol: str) -> float:
        """Volatility-normalised momentum; 0 until enough history exists."""
        series = list(self.history[symbol])
        if len(series) < 3:
            return 0.0
        returns = [
            math.log(series[i] / series[i - 1])
            for i in range(1, len(series))
            if series[i - 1] > 0 and series[i] > 0
        ]
        if len(returns) < 2:
            return 0.0
        mean = sum(returns) / len(returns)
        variance = sum((r - mean) ** 2 for r in returns) / len(returns)
        volatility = math.sqrt(variance)
        total_move = math.log(series[-1] / series[0])
        # A choppy symbol needs a much bigger move to earn exposure.
        return total_move / (volatility * math.sqrt(len(returns)) + 1e-9)

    # -- one decision cycle -------------------------------------------------

    def tick(self, now: datetime, end_at: datetime | None) -> None:
        if self.dry_run:
            prices = self.mock.advance()
            equity = self.mock_equity + sum(
                pos.qty * prices.get(sym, 0.0)
                for sym, pos in self.mock_positions.items()
            )
            positions = {s: Position(p.qty, p.avg_cost)
                         for s, p in self.mock_positions.items()}
        else:
            account = self.client.account()
            raw_positions = self.client.positions()
            # predicted.gg has no quotes: external public feed is the
            # price source.  Any price fields in account/position
            # payloads are only a defensive overlay, never required.
            prices = self.feed.fetch()
            extract_prices(account, prices)
            extract_prices(raw_positions, prices)
            equity = extract_equity(account)
            positions = extract_positions(raw_positions)

        for symbol, price in prices.items():
            if price > 0:
                self.last_price[symbol] = price
                self.history[symbol].append(price)
                held = positions.get(symbol)
                if held is not None and held.qty > 0:
                    self.peaks[symbol] = max(self.peaks.get(symbol, price), price)

        if equity is None or equity <= 0:
            log("equity unknown; sitting this cycle out")
            return

        held_value = sum(
            pos.qty * self.last_price.get(sym, 0.0)
            for sym, pos in positions.items()
        )
        log(
            f"equity ${equity:,.2f}, exposure ${held_value:,.2f} "
            f"({held_value / equity:.1%}), fills so far {self.fills}"
        )

        flattening = end_at is not None and now >= end_at - FLATTEN_BEFORE_END
        if flattening:
            self._flatten(positions)
            return

        # 1) Risk exits first: stops and profit trims beat new entries.
        for symbol in SYMBOLS:
            position = positions.get(symbol)
            price = self.last_price.get(symbol)
            if position is None or position.qty <= 0 or not price:
                continue
            avg = position.avg_cost
            peak = self.peaks.get(symbol)
            if avg and price <= avg * (1.0 - STOP_LOSS):
                log(f"{symbol} stop-loss: {price:.4g} vs avg {avg:.4g}")
                if self.send_order(symbol, "sell", position.qty, price):
                    positions[symbol] = Position()
                    self.peaks.pop(symbol, None)
            elif peak and price <= peak * (1.0 - TRAILING_STOP):
                log(f"{symbol} trailing stop: {price:.4g} vs peak {peak:.4g}")
                if self.send_order(symbol, "sell", position.qty, price):
                    positions[symbol] = Position()
                    self.peaks.pop(symbol, None)
            elif avg and price >= avg * (1.0 + TAKE_PROFIT_TRIM):
                log(f"{symbol} profit trim: {price:.4g} vs avg {avg:.4g}")
                half = position.qty / 2.0
                if self.send_order(symbol, "sell", half, price):
                    positions[symbol] = Position(position.qty - half, avg)

        # 2) Desired exposure from momentum, gated by volatility.
        scores = {s: self.momentum_score(s) for s in SYMBOLS}
        positive = {s: max(score, 0.0) for s, score in scores.items()}
        total_score = sum(positive.values())
        targets: dict[str, float] = {}
        if total_score > 0:
            for symbol in SYMBOLS:
                share = positive[symbol] / total_score
                # Even a strong signal only earns exposure gradually:
                # scale by conviction, capped per symbol and in total.
                conviction = min(1.0, positive[symbol] / 1.5)
                targets[symbol] = min(
                    MAX_SYMBOL_EXPOSURE,
                    MAX_TOTAL_EXPOSURE * share * conviction,
                )
        else:
            targets = {s: 0.0 for s in SYMBOLS}

        # 3) Pacing: the race counts tagged orders (the bind order
        # included) and wants far more than a handful, so until we
        # have a dozen fills, place exactly one tiny slice per cycle.
        # Twelve slices of ~1.2% build exposure gradually to ~14% of
        # equity -- inside the cap, diversified across whichever
        # symbol looks least bad that cycle, and each slice is small
        # enough that its variance cost is negligible.  In a broad
        # sell-off the pacing trade flips to trimming a held symbol,
        # which still counts as a fill while reducing risk.  No price
        # from the feed means no pacing trade at all: never trade blind.
        if self.fills < TARGET_MIN_FILLS:
            # Only symbols priced *this* cycle count -- a stale price
            # from an earlier cycle is not a licence to trade.
            priced = [s for s in SYMBOLS if prices.get(s)]
            if priced:
                best = max(priced, key=lambda s: scores[s])
                held_total = sum(
                    positions.get(s, Position()).qty
                    * self.last_price.get(s, 0.0)
                    for s in SYMBOLS
                ) / equity
                if scores[best] < -1.0:
                    held = [s for s in priced
                            if positions.get(s, Position()).qty > 0]
                    if held:
                        symbol = min(held, key=lambda s: scores[s])
                        qty = min(
                            positions[symbol].qty,
                            PACING_SLICE * equity / self.last_price[symbol],
                        )
                        log(f"pacing trim {symbol} (fills {self.fills}/"
                            f"{TARGET_MIN_FILLS})")
                        self.send_order(symbol, "sell", qty,
                                        self.last_price[symbol])
                        return
                room = MAX_TOTAL_EXPOSURE - held_total
                if room > 0.002:
                    slice_fraction = min(PACING_SLICE, room)
                    qty = slice_fraction * equity / self.last_price[best]
                    log(f"pacing slice {best} (fills {self.fills}/"
                        f"{TARGET_MIN_FILLS}, score {scores[best]:.2f})")
                    if self.send_order(best, "buy", qty,
                                       self.last_price[best]):
                        self.peaks[best] = max(
                            self.peaks.get(best, self.last_price[best]),
                            self.last_price[best],
                        )
                    return
            else:
                log("no prices this cycle; skipping pacing trade")

        # 4) Move toward targets in small slices, respecting the cap.
        current_total = sum(
            positions.get(s, Position()).qty * self.last_price.get(s, 0.0)
            for s in SYMBOLS
        ) / equity
        for symbol in SYMBOLS:
            price = self.last_price.get(symbol)
            held_qty = positions.get(symbol, Position()).qty
            held_fraction = (held_qty * price / equity) if price else 0.0
            delta = targets[symbol] - held_fraction
            if abs(delta) < MIN_REBALANCE_FRACTION:
                continue
            if delta > 0:
                room = MAX_TOTAL_EXPOSURE - current_total
                if room <= 0:
                    continue
                delta = min(delta, room, PROBE_FRACTION * 2)
                if not prices.get(symbol):
                    # No fresh quote for this symbol: never trade blind.
                    log(f"{symbol}: no fresh price, skipping buy")
                    continue
                qty = delta * equity / price
                if self.send_order(symbol, "buy", qty, price):
                    current_total += delta
                    if price:
                        self.peaks[symbol] = max(
                            self.peaks.get(symbol, price), price
                        )
            else:
                # Trim toward target, never below zero (no shorting:
                # short crypto adds variance this scoring punishes).
                if price:
                    qty = min(held_qty, abs(delta) * equity / price)
                else:
                    qty = held_qty
                if qty > 0 and self.send_order(symbol, "sell", qty, price):
                    current_total -= abs(delta)

    def _flatten(self, positions: dict[str, Position]) -> None:
        open_positions = {s: p for s, p in positions.items() if p.qty > 0}
        if not open_positions:
            log("flatten window: already flat")
            return
        for symbol, position in open_positions.items():
            price = self.last_price.get(symbol)
            log(f"flattening {symbol}: selling {format_qty(position.qty)}")
            self.send_order(symbol, "sell", position.qty, price)
            self.peaks.pop(symbol, None)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def build_bot(args) -> Bot:
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        if args.dry_run:
            log("RACE_COMMIT8 unset/invalid; dry-run uses placeholder 00000000")
            commit8 = "00000000"
        else:
            raise SystemExit(
                "RACE_COMMIT8 must be set to the first 8 hex digits of "
                "the submitted commit"
            )
    if args.dry_run:
        return Bot(commit8=commit8, dry_run=True, mock=MockMarket())
    api_key = os.environ.get("PREDICTED_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("PREDICTED_API_KEY environment variable is not set")
    return Bot(commit8=commit8, client=PredictedClient(api_key))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Senja Steady Crypto: variance-averse predicted.gg bot"
    )
    parser.add_argument("--end-at", help="race end, ISO 8601 UTC "
                        "(e.g. 2026-12-23T12:00:00Z); positions flatten "
                        "45 minutes before it")
    parser.add_argument("--dry-run", action="store_true",
                        help="simulate against a mock market, no network")
    parser.add_argument("--once", action="store_true",
                        help="run a single decision cycle and exit")
    parser.add_argument("--poll-seconds", type=int, default=600,
                        help="seconds between cycles (default 600)")
    args = parser.parse_args(argv)

    end_at = parse_iso(args.end_at) if args.end_at else None
    bot = build_bot(args)
    poll = max(60, min(args.poll_seconds, 3600))

    if args.dry_run:
        cycles = 1 if args.once else 24
        start = datetime.now(timezone.utc)
        for step in range(cycles):
            # Pretend each simulated cycle is one poll interval, and
            # walk the clock toward the deadline so the flattening
            # behaviour shows up in the final cycles.
            fake_now = start + timedelta(seconds=poll * step)
            if end_at is not None and cycles > 1:
                span = max((end_at - start).total_seconds(), poll * cycles)
                fake_now = start + timedelta(seconds=span * step / (cycles - 1))
            bot.tick(fake_now, end_at)
        log(f"dry-run finished: {bot.fills} simulated fills, "
            f"{bot.order_counter} orders")
        return 0

    backoff = poll
    while True:
        now = datetime.now(timezone.utc)
        try:
            bot.tick(now, end_at)
            backoff = poll
        except ApiError as exc:
            log(f"cycle failed: {exc}; backing off {backoff}s")
            if args.once:
                return 1
            time.sleep(backoff)
            backoff = min(backoff * 2, 1800)
            continue
        if args.once:
            return 0
        if end_at is not None and now >= end_at:
            log("race window over; exiting")
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    sys.exit(main())
