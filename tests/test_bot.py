"""Offline mock tests for the steady bot -- no network, no real orders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import math
from pathlib import Path
import re
import sys
import unittest

BOT_PATH = Path(__file__).resolve().parent.parent / "python" / "bot.py"
spec = importlib.util.spec_from_file_location("bot", BOT_PATH)
bot = importlib.util.module_from_spec(spec)
sys.modules["bot"] = bot
spec.loader.exec_module(bot)

DEADLINE = datetime(2026, 12, 22, 21, 15, tzinfo=timezone.utc)
TAG_RE = re.compile(r"^mf1\.abcdef12\.\d+$")


def uptrend(n: int = 80, start: float = 100.0, step: float = 0.0015) -> list[float]:
    return [start * (1 + step) ** i for i in range(n)]


def downtrend(n: int = 80, start: float = 100.0, step: float = 0.0015) -> list[float]:
    return [start * (1 - step) ** i for i in range(n)]


class MockApi:
    """Mock predicted.gg: account, positions, order capture."""

    def __init__(self, equity: float = 10_000.0, positions: list | None = None):
        self.equity = equity
        self.positions = positions or []
        self.orders: list[dict] = []

    def __call__(self, base_url, api_key, path, payload=None):
        if path == "/v1/account":
            return {"equity": self.equity}
        if path == "/v1/positions":
            return {"items": self.positions}
        if path == "/v1/orders":
            self.orders.append(payload)
            return {"order": {"status": "filled"},
                    "receipt": {"order_id": f"ord_{len(self.orders)}"}}
        raise AssertionError(f"unexpected path {path}")


def make_state(**kw) -> bot.BotState:
    defaults = dict(base_url="https://api.predicted.gg", api_key="test",
                    commit8="abcdef12",
                    symbols=["BTC-USD", "ETH-USD", "SOL-USD"],
                    deadline=DEADLINE)
    defaults.update(kw)
    return bot.BotState(**defaults)


PRICES = {"BTC-USD": 90_000.0, "ETH-USD": 3_000.0, "SOL-USD": 140.0}


def price_fn(state, symbol, mark):
    return PRICES[symbol]


def closes_fn_up(state, symbol, price, now_ts):
    return uptrend(start=price / 1.12)


def closes_fn_down(state, symbol, price, now_ts):
    return downtrend(start=price * 1.12)


class SignalAndSizing(unittest.TestCase):
    def test_uptrend_signal_positive_downtrend_cash(self):
        self.assertGreater(bot.signal_strength(uptrend()), 0.3)
        self.assertLess(bot.signal_strength(downtrend()), 0.0)
        self.assertEqual(bot.target_fraction("BTC-USD", downtrend()), 0.0)

    def test_caps_and_gross_cap(self):
        targets = bot.compute_targets(
            {s: uptrend() for s in ("BTC-USD", "ETH-USD", "SOL-USD")})
        self.assertLessEqual(sum(targets.values()), bot.GROSS_CAP + 1e-9)
        for sym, frac in targets.items():
            self.assertLessEqual(frac, bot.SYMBOL_CAPS[sym] * 1.15 + 1e-9)
            self.assertGreater(frac, 0.0)

    def test_high_vol_cuts_size(self):
        calm = uptrend(step=0.001)
        wild = [100.0 * (1.02 if i % 2 else 0.99) ** 1 * (1.001 ** i)
                for i in range(80)]
        self.assertLess(bot.target_fraction("BTC-USD", wild),
                        bot.target_fraction("BTC-USD", calm) + 0.05)

    def test_derisk_ladder(self):
        self.assertEqual(bot.derisk_factor(10_000, 10_000), 1.0)
        self.assertEqual(bot.derisk_factor(9_850, 10_000), 0.5)
        self.assertEqual(bot.derisk_factor(9_750, 10_000), 0.25)


class RunStepMock(unittest.TestCase):
    def test_uptrend_buys_tagged_and_capped(self):
        api = MockApi()
        state = make_state()
        now = DEADLINE - timedelta(hours=6)
        state.start_ts = now.timestamp()
        state.fills = 12  # isolate rebalance behaviour from fill assurance
        bot.run_step(state, api_fn=api, price_fn=price_fn,
                     closes_fn=closes_fn_up, now=now)
        self.assertTrue(api.orders, "expected momentum buys")
        total_notional = 0.0
        for order in api.orders:
            self.assertRegex(order["client_order_id"], TAG_RE)
            self.assertEqual(order["asset_class"], "crypto")
            self.assertEqual(order["time_in_force"], "gtc")
            self.assertEqual(order["side"], "buy")
            total_notional += float(order["notional"])
        self.assertLessEqual(total_notional, 0.35 * 10_000 + 1.0)
        self.assertEqual(state.fills, 12 + len(api.orders))

    def test_downtrend_stays_in_cash(self):
        api = MockApi()
        state = make_state()
        now = DEADLINE - timedelta(hours=6)
        state.start_ts = now.timestamp()
        state.fills = 12
        bot.run_step(state, api_fn=api, price_fn=price_fn,
                     closes_fn=closes_fn_down, now=now)
        self.assertEqual(api.orders, [])

    def test_fill_assurance_emergency_reaches_twelve(self):
        api = MockApi()
        state = make_state()
        now = DEADLINE - timedelta(minutes=70)  # inside T-75 emergency zone
        state.start_ts = (DEADLINE - timedelta(hours=11)).timestamp()
        state.fills = 4
        bot.run_step(state, api_fn=api, price_fn=price_fn,
                     closes_fn=closes_fn_down, now=now)
        self.assertGreaterEqual(state.fills, 12)
        for order in api.orders:
            self.assertRegex(order["client_order_id"], TAG_RE)
            if order["side"] == "buy":
                self.assertLessEqual(float(order["notional"]), 0.01 * 10_000)
        seqs = [int(o["client_order_id"].rsplit(".", 1)[1]) for o in api.orders]
        self.assertEqual(seqs, sorted(set(seqs)), "tags must be unique/increasing")

    def test_kill_switch_flattens_and_halts(self):
        api = MockApi(equity=9_600.0, positions=[
            {"symbol": "BTC-USD", "qty": "0.02", "mark_price": "90000"}])
        state = make_state()
        now = DEADLINE - timedelta(hours=5)
        state.start_ts = now.timestamp()
        state.initial_equity = 10_000.0
        state.peak_equity = 10_000.0
        state.fills = 12
        bot.run_step(state, api_fn=api, price_fn=price_fn,
                     closes_fn=closes_fn_up, now=now)
        self.assertTrue(state.halted)
        self.assertTrue(api.orders)
        self.assertTrue(all(o["side"] == "sell" for o in api.orders))

    def test_deadline_flatten_no_buys(self):
        api = MockApi(positions=[
            {"symbol": "ETH-USD", "qty": "0.5", "mark_price": "3000"}])
        state = make_state()
        now = DEADLINE - timedelta(minutes=10)
        state.start_ts = (DEADLINE - timedelta(hours=11)).timestamp()
        state.fills = 12
        bot.run_step(state, api_fn=api, price_fn=price_fn,
                     closes_fn=closes_fn_up, now=now)
        self.assertTrue(api.orders)
        self.assertTrue(all(o["side"] == "sell" for o in api.orders))

    def test_past_deadline_no_orders(self):
        api = MockApi()
        state = make_state()
        bot.run_step(state, api_fn=api, price_fn=price_fn,
                     closes_fn=closes_fn_up, now=DEADLINE + timedelta(minutes=1))
        self.assertEqual(api.orders, [])


if __name__ == "__main__":
    unittest.main()
