"""Steady momentum / vol-target live bot for predicted-crypto-race-02.

Strategy A (conservative, MPPM gamma=10):
  * Long-only BTC/ETH/SOL. Cash in a downtrend -- no shorts, no leverage,
    so liquidation (scored -100) is structurally impossible.
  * Signal = EMA trend (30m vs 2h on 5m candles) + 1h/4h momentum.
  * Sizing = per-symbol cap x signal strength x volatility scalar
    (target ~2.5% daily vol per name), gross exposure capped at 35% of
    equity. Gamma=10 penalises variance at (gamma/2)*sigma^2, so small,
    steady exposure beats lottery variance.
  * Kill switch: >=3% drawdown from peak equity (or <=97% of starting
    equity) flattens everything and halts new risk. Per-symbol stop at
    -2.5% from average entry. Drawdown >1% halves targets, >2% quarters.
  * Flatten into the deadline: targets halved from T-40m, full exit from
    T-20m, no orders at/after the deadline.
  * Fill assurance: the race needs >=10 window fills. Natural rebalances
    usually cover this; a paced micro round-trip (0.4% of equity,
    alternating buy/sell on BTC) tops the count up to a 12-fill target
    spread over the window, with an emergency catch-up from T-75m.
    Every order -- rebalance, exit, or micro -- is tagged
    client_order_id "mf1.<commit8>.<n>", so tagged share is 100% (>=80%).
  * Prices: predicted.gg serves no quotes, so use public feeds --
    Coinbase Exchange ticker + candles, cross-checked against Bitstamp/Binance
    public tickers (Binance klines as candle fallback) (divergence >1.5% skips the symbol that tick),
    then Coinbase spot, REFERENCE_PRICES, and position mark price.

Runs outside the sandbox on the entrant's machine, stdlib only.

Required environment (never commit keys):
  CT_API_KEY            API key for the bound predicted.gg agent
  RACE_COMMIT8          First 8 hex chars of the submitted commit SHA
                        (or a COMMIT8 / commit8.txt file at the repo root)
Optional:
  PREDICTED_API_URL / CT_API_URL   API base (default https://api.predicted.gg)
  TRADE_SYMBOLS         Default "BTC-USD,ETH-USD,SOL-USD"
  POLL_INTERVAL_SEC     Default 120
  RACE_DEADLINE_UTC     Default 2026-12-22T21:15:00Z (04:15 WIB 23 Dec)
  STATE_FILE            Default <repo>/.bot_state.json (seq/fills/peak)
  REFERENCE_PRICES      "BTC-USD=90000,..." or JSON map (last-resort price)
  DRY_RUN=1             Log orders instead of POSTing them
  ONCE=1                Run one cycle and exit
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
DEFAULT_DEADLINE = "2026-12-22T21:15:00Z"
USER_AGENT = "predicted-crypto-race-02-steady/1.0"

# --- strategy constants (conservative by design; see module docstring) ---
SYMBOL_CAPS = {"BTC-USD": 0.16, "ETH-USD": 0.13, "SOL-USD": 0.09}
DEFAULT_CAP = 0.08
GROSS_CAP = 0.35
TARGET_DAILY_VOL = 0.025
REBALANCE_BAND_FRAC = 0.012      # ignore deltas < 1.2% of equity
TRADE_COOLDOWN_SEC = 900         # 15 min between normal trades per symbol
MICRO_COOLDOWN_SEC = 600         # 10 min between fill-assurance micros
STOP_LOSS_FRAC = 0.025           # per-symbol exit at -2.5% from entry
STOP_COOLDOWN_SEC = 1800         # 30 min before rebuying a stopped symbol
KILL_DRAWDOWN_FRAC = 0.03        # flatten + halt at 3% peak drawdown
MIN_FILLS_TARGET = 12            # buffer over the >=10 fill requirement
MICRO_FRAC = 0.004               # fill-assurance size: 0.4% of equity
FLATTEN_HALVE_MIN = 40.0
FLATTEN_FULL_MIN = 20.0
EMERGENCY_FILLS_MIN = 75.0


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


# --------------------------------------------------------------------------
# commit8 / config
# --------------------------------------------------------------------------

def resolve_commit8() -> str:
    """Tagging commit8 from env, else a COMMIT8/commit8.txt file near the repo."""
    env = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if env:
        if not COMMIT8_RE.match(env):
            raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters")
        return env
    here = Path(__file__).resolve()
    for candidate in (
        here.parent.parent / "COMMIT8",
        here.parent.parent / "commit8.txt",
        here.parent / "COMMIT8",
        Path.cwd() / "COMMIT8",
        Path.cwd() / "commit8.txt",
    ):
        try:
            text = candidate.read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        token = text.split()[0] if text.split() else ""
        if COMMIT8_RE.match(token):
            return token
        if len(token) >= 8 and COMMIT8_RE.match(token[:8]):
            return token[:8]
    raise RuntimeError(
        "No commit8: set RACE_COMMIT8 or write the submitted commit SHA "
        "to a COMMIT8 file at the repo root (tagging is mandatory)"
    )


def parse_deadline(raw: str) -> datetime:
    text = raw.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_reference_prices() -> dict[str, float]:
    out: dict[str, float] = {}
    raw = os.environ.get("REFERENCE_PRICES", "").strip()
    if not raw:
        return out
    try:
        if raw.startswith("{"):
            for key, val in json.loads(raw).items():
                num = float(val)
                if math.isfinite(num) and num > 0:
                    out[str(key).strip()] = num
            return out
        for pair in raw.split(","):
            if "=" in pair:
                sym, val = pair.split("=", 1)
                num = float(val.strip())
                if sym.strip() and math.isfinite(num) and num > 0:
                    out[sym.strip()] = num
    except (ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Bad REFERENCE_PRICES: {exc}") from exc
    return out


# --------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# --------------------------------------------------------------------------

def api_json(base_url: str, api_key: str, path: str,
             payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = Request(
        url, data=data, method="GET" if payload is None else "POST",
        headers={"Accept": "application/json", "Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}", "User-Agent": USER_AGENT},
    )
    try:
        with urlopen(req, timeout=30) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
            return doc if isinstance(doc, dict) else {"items": doc}
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def public_json(url: str) -> Any:
    req = Request(url, method="GET",
                  headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _positive(value: Any) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num > 0 else None


def coinbase_ticker(symbol: str) -> float | None:
    doc = public_json(
        f"https://api.exchange.coinbase.com/products/{quote(symbol, safe='')}/ticker")
    return _positive(doc.get("price")) if isinstance(doc, dict) else None


def binance_ticker(symbol: str) -> float | None:
    pair = symbol.replace("-USD", "USDT").replace("-", "")
    doc = public_json(
        f"https://api.binance.com/api/v3/ticker/price?symbol={quote(pair, safe='')}")
    return _positive(doc.get("price")) if isinstance(doc, dict) else None


def bitstamp_ticker(symbol: str) -> float | None:
    pair = symbol.replace("-", "").lower()  # BTC-USD -> btcusd
    doc = public_json(f"https://www.bitstamp.net/api/v2/ticker/{quote(pair, safe='')}/")
    return _positive(doc.get("last")) if isinstance(doc, dict) else None


def coinbase_spot(symbol: str) -> float | None:
    doc = public_json(
        f"https://api.coinbase.com/v2/prices/{quote(symbol, safe='')}/spot")
    if isinstance(doc, dict) and isinstance(doc.get("data"), dict):
        return _positive(doc["data"].get("amount"))
    return None


def coinbase_candles(symbol: str, granularity: int = 300) -> list[float]:
    """5m closes, oldest first. Coinbase returns [time, low, high, open, close, vol]."""
    doc = public_json(
        f"https://api.exchange.coinbase.com/products/{quote(symbol, safe='')}"
        f"/candles?granularity={granularity}")
    rows = []
    if isinstance(doc, list):
        for row in doc:
            if isinstance(row, list) and len(row) >= 5:
                close = _positive(row[4])
                if close is not None:
                    rows.append((float(row[0]), close))
    rows.sort(key=lambda r: r[0])
    return [c for _, c in rows][-80:]


def binance_klines(symbol: str) -> list[float]:
    pair = symbol.replace("-USD", "USDT").replace("-", "")
    doc = public_json(
        f"https://api.binance.com/api/v3/klines?symbol={quote(pair, safe='')}"
        "&interval=5m&limit=80")
    closes = []
    if isinstance(doc, list):
        for row in doc:
            if isinstance(row, list) and len(row) >= 5:
                close = _positive(row[4])
                if close is not None:
                    closes.append(close)
    return closes


# --------------------------------------------------------------------------
# signal / sizing (pure functions -- unit tested offline)
# --------------------------------------------------------------------------

def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def realized_daily_vol(closes: list[float]) -> float | None:
    """Stdev of 5m log returns scaled to a day (288 five-minute bars)."""
    if len(closes) < 13:
        return None
    rets = [math.log(b / a) for a, b in zip(closes[-49:], closes[-48:])
            if a > 0 and b > 0]
    if len(rets) < 12:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(288.0)


def signal_strength(closes: list[float]) -> float:
    """Momentum strength in [-1, 1]; <=0.05 means stay in cash (long-only)."""
    if len(closes) < 25 or closes[-1] <= 0:
        return 0.0
    fast, slow = ema(closes, 6), ema(closes, 24)
    trend = (fast - slow) / slow if slow > 0 else 0.0
    mom_1h = closes[-1] / closes[-13] - 1.0 if closes[-13] > 0 else 0.0
    back = min(len(closes) - 1, 48)
    mom_4h = closes[-1] / closes[-1 - back] - 1.0 if closes[-1 - back] > 0 else 0.0
    return clamp(
        0.5 * clamp(trend / 0.004, -1, 1)
        + 0.3 * clamp(mom_1h / 0.010, -1, 1)
        + 0.2 * clamp(mom_4h / 0.020, -1, 1),
        -1.0, 1.0,
    )


def target_fraction(symbol: str, closes: list[float]) -> float:
    """Equity fraction for one symbol before gross-cap / de-risk scaling."""
    strength = signal_strength(closes)
    scale = clamp((strength - 0.05) / 0.55, 0.0, 1.0)
    if scale <= 0.0:
        return 0.0
    vol = realized_daily_vol(closes)
    vol_scalar = clamp(TARGET_DAILY_VOL / vol, 0.35, 1.15) if vol else 0.6
    return SYMBOL_CAPS.get(symbol, DEFAULT_CAP) * scale * vol_scalar


def compute_targets(closes_by_symbol: dict[str, list[float]],
                    derisk: float = 1.0) -> dict[str, float]:
    """Per-symbol target fractions with the gross cap enforced."""
    targets = {s: target_fraction(s, c) * derisk
               for s, c in closes_by_symbol.items()}
    gross = sum(targets.values())
    if gross > GROSS_CAP:
        targets = {s: t * GROSS_CAP / gross for s, t in targets.items()}
    return targets


def derisk_factor(equity: float, peak: float) -> float:
    if peak <= 0:
        return 1.0
    dd = 1.0 - equity / peak
    if dd > 0.02:
        return 0.25
    if dd > 0.01:
        return 0.5
    return 1.0


# --------------------------------------------------------------------------
# bot state (persisted so seq/fills survive a restart -- never reuse a tag)
# --------------------------------------------------------------------------

@dataclass
class BotState:
    base_url: str
    api_key: str
    commit8: str
    symbols: list[str]
    deadline: datetime
    state_file: Path | None = None
    reference_prices: dict[str, float] = field(default_factory=dict)
    dry_run: bool = False
    seq: int = 0
    fills: int = 0
    initial_equity: float | None = None
    peak_equity: float = 0.0
    start_ts: float | None = None
    halted: bool = False
    last_trade_ts: dict[str, float] = field(default_factory=dict)
    blocked_until: dict[str, float] = field(default_factory=dict)
    entry_price: dict[str, float] = field(default_factory=dict)
    last_micro_ts: float = 0.0
    last_micro_side: str = ""
    last_price: dict[str, float] = field(default_factory=dict)
    candle_cache: dict[str, tuple[float, list[float]]] = field(default_factory=dict)

    def save(self) -> None:
        if self.state_file is None:
            return
        doc = {
            "seq": self.seq, "fills": self.fills,
            "initial_equity": self.initial_equity,
            "peak_equity": self.peak_equity, "start_ts": self.start_ts,
            "halted": self.halted, "last_trade_ts": self.last_trade_ts,
            "blocked_until": self.blocked_until,
            "entry_price": self.entry_price,
            "last_micro_ts": self.last_micro_ts,
            "last_micro_side": self.last_micro_side,
        }
        try:
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.state_file)
        except OSError as exc:
            log(f"state save failed: {exc}")

    def load(self) -> None:
        if self.state_file is None or not self.state_file.exists():
            return
        try:
            doc = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.seq = int(doc.get("seq") or 0)
        self.fills = int(doc.get("fills") or 0)
        self.initial_equity = doc.get("initial_equity")
        self.peak_equity = float(doc.get("peak_equity") or 0.0)
        self.start_ts = doc.get("start_ts")
        self.halted = bool(doc.get("halted"))
        self.last_trade_ts = dict(doc.get("last_trade_ts") or {})
        self.blocked_until = dict(doc.get("blocked_until") or {})
        self.entry_price = dict(doc.get("entry_price") or {})
        self.last_micro_ts = float(doc.get("last_micro_ts") or 0.0)
        self.last_micro_side = str(doc.get("last_micro_side") or "")
        log(f"resumed state: seq={self.seq} fills={self.fills} halted={self.halted}")


# --------------------------------------------------------------------------
# price resolution with cross-checks
# --------------------------------------------------------------------------

def resolve_price(state: BotState, symbol: str,
                  mark_price: float | None) -> float | None:
    prices: list[float] = []
    # Binance geo-blocks some regions (HTTP 451), so Bitstamp is the
    # second cross-check source; any two agreeing feeds are enough.
    for fn in (coinbase_ticker, bitstamp_ticker, binance_ticker):
        if len(prices) >= 2:
            break
        try:
            p = fn(symbol)
        except (HTTPError, URLError, OSError, ValueError):
            p = None
        if p is not None:
            prices.append(p)
    price: float | None = None
    if len(prices) == 2:
        if abs(prices[0] / prices[1] - 1.0) > 0.015:
            log(f"{symbol}: feeds diverge {prices[0]:.2f} vs {prices[1]:.2f}; skipping")
            return None
        price = sum(prices) / 2.0
    elif prices:
        price = prices[0]
    if price is None:
        try:
            price = coinbase_spot(symbol)
        except (HTTPError, URLError, OSError, ValueError):
            price = None
    if price is None:
        price = state.reference_prices.get(symbol) or mark_price
    if price is None or price <= 0:
        return None
    prev = state.last_price.get(symbol)
    if prev and abs(price / prev - 1.0) > 0.10:
        log(f"{symbol}: price jump {prev:.2f} -> {price:.2f} looks like a glitch; skipping")
        return None
    state.last_price[symbol] = price
    return price


def resolve_closes(state: BotState, symbol: str, price: float,
                   now_ts: float) -> list[float]:
    cached = state.candle_cache.get(symbol)
    if cached and now_ts - cached[0] < 240:
        closes = list(cached[1])
    else:
        closes = []
        for fn in (coinbase_candles, binance_klines):
            try:
                closes = fn(symbol)
            except (HTTPError, URLError, OSError, ValueError):
                closes = []
            if len(closes) >= 25:
                break
        if closes:
            state.candle_cache[symbol] = (now_ts, list(closes))
        elif cached:
            closes = list(cached[1])
    if not closes:
        closes = [price]
    elif abs(closes[-1] / price - 1.0) > 0.0001:
        closes = closes + [price]
    return closes[-80:]


# --------------------------------------------------------------------------
# order placement -- every order tagged mf1.<commit8>.<n>
# --------------------------------------------------------------------------

ApiFn = Callable[..., dict[str, Any]]


def place_order(state: BotState, api_fn: ApiFn, symbol: str, side: str,
                price: float, positions: dict[str, float],
                notional: float | None = None, qty: float | None = None,
                reason: str = "") -> bool:
    """Place one tagged market order; update local position + fill count."""
    state.seq += 1
    client_order_id = f"mf1.{state.commit8}.{state.seq}"
    order: dict[str, Any] = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "market",
        "time_in_force": TIME_IN_FORCE,
    }
    if side == "buy":
        assert notional is not None and notional > 0
        order["notional"] = f"{notional:.2f}"
        size_desc = f"${order['notional']}"
        fill_qty = notional / price
    else:
        assert qty is not None and qty > 0
        order["qty"] = f"{qty:.6f}"
        if float(order["qty"]) <= 0:
            log(f"{symbol}: sell qty rounds to zero; skipping")
            state.save()
            return False
        size_desc = order["qty"]
        fill_qty = float(order["qty"])
    state.save()  # persist seq before POST so a crash never reuses a tag

    if state.dry_run:
        log(f"DRY-RUN {side} {size_desc} {symbol} id={client_order_id} ({reason})")
        accepted: dict[str, Any] = {"order": {"status": "filled"}, "receipt": {}}
    else:
        try:
            accepted = api_fn(state.base_url, state.api_key, "/v1/orders",
                              payload=order)
        except Exception as exc:  # keep the loop alive on a venue hiccup
            log(f"order failed {side} {symbol} id={client_order_id}: {exc}")
            return False
    accepted_order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
    status = str(accepted_order.get("status") or "accepted").lower()
    if status in ("rejected", "cancelled", "canceled", "expired"):
        log(f"order {status}: {side} {size_desc} {symbol} id={client_order_id}")
        return False
    state.fills += 1
    state.last_trade_ts[symbol] = time.time()
    if side == "buy":
        old_qty = positions.get(symbol, 0.0)
        old_entry = state.entry_price.get(symbol, price)
        positions[symbol] = old_qty + fill_qty
        state.entry_price[symbol] = (
            (old_qty * old_entry + fill_qty * price) / positions[symbol]
            if positions[symbol] > 0 else price)
    else:
        positions[symbol] = max(0.0, positions.get(symbol, 0.0) - fill_qty)
        if positions[symbol] <= 1e-9:
            state.entry_price.pop(symbol, None)
    state.save()
    log(f"{side} {size_desc} {symbol} @~{price:.2f} id={client_order_id} "
        f"status={status} fills={state.fills} ({reason})")
    return True


def micro_trade(state: BotState, api_fn: ApiFn, equity: float,
                prices: dict[str, float], positions: dict[str, float]) -> bool:
    """One tiny alternating round-trip leg on the most liquid symbol."""
    symbol = next((s for s in state.symbols if s in prices), None)
    if symbol is None:
        return False
    price = prices[symbol]
    notional = clamp(equity * MICRO_FRAC, 1.0, max(1.0, equity * 0.01))
    want_sell = state.last_micro_side == "buy"
    pos_qty = positions.get(symbol, 0.0)
    if want_sell and pos_qty * price >= notional * 0.5:
        ok = place_order(state, api_fn, symbol, "sell", price, positions,
                         qty=min(pos_qty, notional / price),
                         reason="fill-assurance micro")
        side = "sell"
    else:
        ok = place_order(state, api_fn, symbol, "buy", price, positions,
                         notional=notional, reason="fill-assurance micro")
        side = "buy"
    if ok:
        state.last_micro_side = side
        state.last_micro_ts = time.time()
        state.save()
    return ok


# --------------------------------------------------------------------------
# main strategy step (injectable api/prices/clock for offline mock tests)
# --------------------------------------------------------------------------

def _account_equity(account: dict[str, Any]) -> float | None:
    for key in ("equity", "portfolio_value", "cash", "balance"):
        val = _positive(account.get(key))
        if val is not None:
            return val
    return None


def run_step(state: BotState, api_fn: ApiFn = api_json,
             price_fn: Callable[[BotState, str, float | None], float | None] | None = None,
             closes_fn: Callable[[BotState, str, float, float], list[float]] | None = None,
             now: datetime | None = None) -> None:
    price_fn = price_fn or resolve_price
    closes_fn = closes_fn or resolve_closes
    now = now or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    if state.start_ts is None:
        state.start_ts = now_ts
    minutes_left = (state.deadline - now).total_seconds() / 60.0
    if minutes_left <= 0:
        log("past race deadline; no further orders")
        return

    account = api_fn(state.base_url, state.api_key, "/v1/account")
    equity = _account_equity(account)
    if equity is None:
        raise RuntimeError("Account equity unavailable or non-positive")
    if state.initial_equity is None:
        state.initial_equity = equity
    state.peak_equity = max(state.peak_equity, equity)

    pos_doc = api_fn(state.base_url, state.api_key, "/v1/positions")
    items = pos_doc.get("items") or pos_doc.get("positions") or []
    positions: dict[str, float] = {}
    marks: dict[str, float | None] = {}
    for item in items:
        if not isinstance(item, dict) or "symbol" not in item:
            continue
        sym = str(item["symbol"])
        qty = item.get("qty", item.get("quantity", 0.0))
        positions[sym] = float(qty or 0.0)
        marks[sym] = _positive(item.get("mark_price", item.get("price")))

    prices: dict[str, float] = {}
    closes_by_symbol: dict[str, list[float]] = {}
    for symbol in state.symbols:
        price = price_fn(state, symbol, marks.get(symbol))
        if price is None:
            log(f"no external price for {symbol}; skipping this tick")
            continue
        prices[symbol] = price
        closes_by_symbol[symbol] = closes_fn(state, symbol, price, now_ts)

    # --- kill switch -------------------------------------------------------
    drawdown = 1.0 - equity / state.peak_equity if state.peak_equity > 0 else 0.0
    if not state.halted and (drawdown >= KILL_DRAWDOWN_FRAC
                             or equity <= 0.97 * (state.initial_equity or equity)):
        state.halted = True
        log(f"KILL SWITCH: equity={equity:.2f} peak={state.peak_equity:.2f} "
            f"drawdown={drawdown:.2%}; flattening and halting new risk")
        state.save()

    flattening = minutes_left <= FLATTEN_FULL_MIN
    if state.halted or flattening:
        targets = {s: 0.0 for s in closes_by_symbol}
    else:
        derisk = derisk_factor(equity, state.peak_equity)
        if minutes_left <= FLATTEN_HALVE_MIN:
            derisk *= 0.5
        targets = compute_targets(closes_by_symbol, derisk=derisk)

    log(f"equity={equity:.2f} peak={state.peak_equity:.2f} dd={drawdown:.2%} "
        f"fills={state.fills}/{MIN_FILLS_TARGET} halted={state.halted} "
        f"T-{minutes_left:.0f}m targets="
        + ",".join(f"{s}:{targets.get(s, 0):.1%}" for s in state.symbols))

    # --- rebalance ----------------------------------------------------------
    for symbol in state.symbols:
        if symbol not in prices:
            continue
        price = prices[symbol]
        pos_qty = positions.get(symbol, 0.0)
        current_frac = pos_qty * price / equity
        target_frac = targets.get(symbol, 0.0)

        entry = state.entry_price.get(symbol)
        stopped = (pos_qty > 0 and entry and price < entry * (1 - STOP_LOSS_FRAC)
                   and not flattening)
        if stopped:
            log(f"{symbol}: stop-loss {price:.2f} vs entry {entry:.2f}; exiting")
            if place_order(state, api_fn, symbol, "sell", price, positions,
                           qty=pos_qty, reason="stop-loss"):
                state.blocked_until[symbol] = now_ts + STOP_COOLDOWN_SEC
                state.save()
            continue

        delta_frac = target_frac - current_frac
        exiting = target_frac == 0.0 and current_frac > 0.005
        if abs(delta_frac) < REBALANCE_BAND_FRAC and not exiting:
            continue
        if delta_frac > 0:
            if state.halted or flattening:
                continue
            if now_ts < state.blocked_until.get(symbol, 0.0):
                continue
            if now_ts - state.last_trade_ts.get(symbol, 0.0) < TRADE_COOLDOWN_SEC \
                    and pos_qty > 0:
                continue
            notional = delta_frac * equity
            if notional < 1.0:
                continue
            place_order(state, api_fn, symbol, "buy", price, positions,
                        notional=notional,
                        reason=f"momentum target {target_frac:.1%}")
        elif pos_qty > 0:
            sell_qty = pos_qty if target_frac == 0.0 else min(
                pos_qty, abs(delta_frac) * equity / price)
            if sell_qty * price < 1.0 and target_frac != 0.0:
                continue
            place_order(state, api_fn, symbol, "sell", price, positions,
                        qty=sell_qty,
                        reason="flatten" if flattening or state.halted
                        else f"trim to {target_frac:.1%}")

    # --- fill assurance (>=10 fills required; target 12) --------------------
    if not state.halted and state.fills < MIN_FILLS_TARGET and minutes_left > FLATTEN_FULL_MIN + 5:
        window = max(1.0, state.deadline.timestamp() - (state.start_ts or now_ts))
        elapsed_frac = clamp((now_ts - (state.start_ts or now_ts)) / window, 0, 1)
        paced_target = math.ceil(MIN_FILLS_TARGET * elapsed_frac)
        emergency = minutes_left <= EMERGENCY_FILLS_MIN
        if emergency:
            # Catch up now, alternating legs, ending flat-ish; tiny size.
            guard = 0
            while state.fills < MIN_FILLS_TARGET and guard < 8:
                if not micro_trade(state, api_fn, equity, prices, positions):
                    break
                guard += 1
        elif state.fills < paced_target and \
                now_ts - state.last_micro_ts >= MICRO_COOLDOWN_SEC:
            micro_trade(state, api_fn, equity, prices, positions)

    state.save()


def main() -> int:
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing required environment variable: CT_API_KEY")
    commit8 = resolve_commit8()
    symbols = [s.strip() for s in os.environ.get(
        "TRADE_SYMBOLS", "BTC-USD,ETH-USD,SOL-USD").split(",") if s.strip()]
    poll_sec = max(30, int(os.environ.get("POLL_INTERVAL_SEC", "120")))
    deadline = parse_deadline(os.environ.get("RACE_DEADLINE_UTC", DEFAULT_DEADLINE))
    state_file = Path(os.environ.get(
        "STATE_FILE",
        str(Path(__file__).resolve().parent.parent / ".bot_state.json")))
    state = BotState(
        base_url=base_url, api_key=api_key, commit8=commit8, symbols=symbols,
        deadline=deadline, state_file=state_file,
        reference_prices=parse_reference_prices(),
        dry_run=os.environ.get("DRY_RUN", "") == "1",
    )
    state.load()
    log(f"steady bot start symbols={','.join(symbols)} commit8={commit8} "
        f"deadline={deadline.isoformat()} dry_run={state.dry_run}")
    run_once = os.environ.get("ONCE", "") == "1"
    while True:
        try:
            run_step(state)
        except Exception as exc:
            log(f"cycle error: {exc}")
        if run_once or datetime.now(timezone.utc) >= deadline + timedelta(minutes=5):
            break
        time.sleep(poll_sec)
    log(f"done fills={state.fills} seq={state.seq}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
