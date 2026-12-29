"""Offline tests: planner, partial batches, dry-run safety, bind nonce,
tag counter, sandbox copy. No network."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import bind as bind_mod  # noqa: E402
import bot  # noqa: E402

PRICES = {"BTC-USD": 90000.0, "ETH-USD": 3000.0, "SOL-USD": 200.0}
EQUITY = 10000.0
COMMIT8 = "a1b2c3d4"


def at(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def execute_ok(state, orders, now):
    """Run execute_orders with an always-accepting mock poster."""
    calls = []

    def poster(order, tag):
        calls.append((order["symbol"], tag))
        return {"receipt": {"order_id": f"mock-{len(calls)}"}}

    bot.execute_orders(state, orders, COMMIT8, poster, lambda s: None, now)
    return calls


class PlannerTests(unittest.TestCase):
    def test_tranche1_then_idempotent_then_tranche2(self):
        state: dict = {}
        orders, _ = bot.plan_orders(at("2026-12-29T06:00:00Z"), EQUITY, {}, dict(PRICES), state)
        self.assertEqual([o["symbol"] for o in orders], bot.SYMBOLS)
        self.assertTrue(all(o["side"] == "buy" and o["notional"] == "250.00" for o in orders))
        # Flag is NOT burned at plan time; it is set only after all POSTs succeed.
        self.assertNotIn("tranche1_at", state)
        execute_ok(state, orders, at("2026-12-29T06:00:00Z"))
        self.assertIn("tranche1_at", state)
        self.assertNotIn("pending_batch", state)
        # Same run again: tranche1 done, tranche2 not due -> no orders.
        orders2, _ = bot.plan_orders(at("2026-12-29T06:30:00Z"), EQUITY, {}, dict(PRICES), state)
        self.assertEqual(orders2, [])
        # >=12h later: tranche2 (prices moved slightly; identical prices would be stale).
        moved = {s: p * 1.001 for s, p in PRICES.items()}
        orders3, _ = bot.plan_orders(at("2026-12-29T18:00:00Z"), EQUITY, {}, moved, state)
        self.assertEqual(len(orders3), 3)
        self.assertTrue(all(o["reason"] == "tranche2" for o in orders3))
        self.assertNotIn("tranche2_done", state)  # not before POSTs succeed
        execute_ok(state, orders3, at("2026-12-29T18:00:00Z"))
        self.assertTrue(state["tranche2_done"])

    def test_rebalance_window_sells_overweight(self):
        state = {"tranche1_at": "2026-12-29T06:00:00+00:00", "tranche2_done": True}
        # BTC worth 800 (8% > 5% target, deviation 3% > 0.35% threshold).
        positions = {"BTC-USD": 800 / 90000, "ETH-USD": 500 / 3000, "SOL-USD": 500 / 200}
        orders, _ = bot.plan_orders(at("2026-12-30T00:20:00Z"), EQUITY, positions, dict(PRICES), state)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["symbol"], "BTC-USD")
        self.assertEqual(orders[0]["side"], "sell")
        self.assertAlmostEqual(float(orders[0]["qty"]) * 90000, 300.0, delta=1.0)
        # Date flag not burned until the POST succeeds.
        self.assertNotIn("last_rebalance_date", state)
        execute_ok(state, orders, at("2026-12-30T00:20:00Z"))
        self.assertEqual(state["last_rebalance_date"], "2026-12-30")
        # Idempotent within the same UTC date.
        orders2, _ = bot.plan_orders(at("2026-12-30T00:25:00Z"), EQUITY, positions, dict(PRICES), state)
        self.assertEqual(orders2, [])

    def test_rebalance_threshold_035pct(self):
        base = {"tranche1_at": "2026-12-29T06:00:00+00:00", "tranche2_done": True}
        # BTC 460: deviation 40 = 0.40% of equity > 0.35% -> rebalance buy.
        positions = {"BTC-USD": 460 / 90000, "ETH-USD": 500 / 3000, "SOL-USD": 500 / 200}
        orders, _ = bot.plan_orders(at("2026-12-30T00:20:00Z"), EQUITY, positions,
                                    dict(PRICES), dict(base))
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["side"], "buy")
        self.assertAlmostEqual(float(orders[0]["notional"]), 40.0, delta=0.01)
        # BTC 475: deviation 25 = 0.25% < 0.35% -> no rebalance on a normal day.
        positions2 = {"BTC-USD": 475 / 90000, "ETH-USD": 500 / 3000, "SOL-USD": 500 / 200}
        orders2, _ = bot.plan_orders(at("2026-12-30T00:20:00Z"), EQUITY, positions2,
                                     dict(PRICES), dict(base))
        self.assertEqual(orders2, [])

    def test_late_threshold_when_accepted_low(self):
        base = {"tranche1_at": "2026-12-29T06:00:00+00:00", "tranche2_done": True}
        # BTC 475: deviation 0.25% -- below 0.35%, above late 0.20%.
        positions = {"BTC-USD": 475 / 90000, "ETH-USD": 500 / 3000, "SOL-USD": 500 / 200}
        orders, notes = bot.plan_orders(at("2027-01-02T00:20:00Z"), EQUITY, positions,
                                        dict(PRICES), dict(base), orders_accepted=5)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["side"], "buy")
        self.assertTrue(any("orders_accepted=5" in n for n in notes))
        orders2, _ = bot.plan_orders(at("2027-01-02T00:20:00Z"), EQUITY, positions,
                                     dict(PRICES), dict(base), orders_accepted=12)
        self.assertEqual(orders2, [])

    def test_daily_stop_blocks_buys(self):
        state = {"day_start_equity": {"2026-12-29": 10000.0}}
        orders, notes = bot.plan_orders(at("2026-12-29T06:00:00Z"), 9800.0, {}, dict(PRICES), state)
        self.assertEqual(orders, [])  # -2% day: tranche buys blocked
        self.assertTrue(any("daily stop" in n for n in notes))
        self.assertNotIn("tranche1_at", state)  # retry tomorrow, not burned
        self.assertNotIn("pending_batch", state)

    def test_stale_price_no_trade(self):
        state = {"price_last_change": {s: {"price": PRICES[s],
                                           "since": "2026-12-29T01:00:00+00:00"} for s in bot.SYMBOLS}}
        orders, notes = bot.plan_orders(at("2026-12-29T06:00:00Z"), EQUITY, {}, dict(PRICES), state)
        self.assertEqual(orders, [])
        self.assertTrue(any("stale" in n for n in notes))

    def test_flatten_sells_only_held_exact_qty(self):
        state = {"tranche1_at": "2026-12-29T06:00:00+00:00", "tranche2_done": True}
        positions = {"BTC-USD": 500 / 90000, "ETH-USD": 0.0, "SOL-USD": 500 / 200}
        orders, _ = bot.plan_orders(at("2027-01-04T18:05:00Z"), EQUITY, positions, dict(PRICES), state)
        self.assertEqual([o["symbol"] for o in orders], ["BTC-USD", "SOL-USD"])
        self.assertTrue(all(o["side"] == "sell" and o["reason"] == "flatten" for o in orders))
        self.assertEqual(float(orders[0]["qty"]), positions["BTC-USD"])  # exact held
        self.assertEqual(float(orders[1]["qty"]), positions["SOL-USD"])
        # After deadline-1h: no more orders.
        orders2, _ = bot.plan_orders(at("2027-01-04T21:00:00Z"), EQUITY, positions, dict(PRICES), dict(state))
        self.assertEqual(orders2, [])

    def test_flatten_bypasses_stale_and_missing_prices(self):
        positions = {"BTC-USD": 800 / 90000, "ETH-USD": 500 / 3000, "SOL-USD": 500 / 200}
        # Stale: identical prices unchanged >2h. BTC is 8% of equity (>5% cap):
        # flatten still sells the exact held qty in one order.
        stale_state = {"price_last_change": {s: {"price": PRICES[s],
                                                 "since": "2027-01-04T10:00:00+00:00"}
                                             for s in bot.SYMBOLS}}
        orders, _ = bot.plan_orders(at("2027-01-04T18:05:00Z"), EQUITY, dict(positions),
                                    dict(PRICES), stale_state)
        self.assertEqual([o["symbol"] for o in orders], bot.SYMBOLS)
        for o in orders:
            self.assertEqual(float(o["qty"]), positions[o["symbol"]])
        # Missing prices entirely (feed dead): same exact-held sells.
        orders2, _ = bot.plan_orders(at("2027-01-04T19:00:00Z"), EQUITY, dict(positions), {}, {})
        self.assertEqual([o["symbol"] for o in orders2], bot.SYMBOLS)
        for o in orders2:
            self.assertEqual(float(o["qty"]), positions[o["symbol"]])
        # Equity unreadable too: still sells held.
        orders3, _ = bot.plan_orders(at("2027-01-04T19:30:00Z"), 0.0, dict(positions), {}, {})
        self.assertEqual(len(orders3), 3)

    def test_flatten_positions_unreadable_no_trade(self):
        orders, notes = bot.plan_orders(at("2027-01-04T18:05:00Z"), EQUITY, None, {}, {})
        self.assertEqual(orders, [])
        self.assertTrue(any("positions could not be read" in n for n in notes))
        # Invalid held qty is also unverified: no trade.
        bad = {"BTC-USD": float("nan"), "ETH-USD": 1.0, "SOL-USD": 1.0}
        orders2, notes2 = bot.plan_orders(at("2027-01-04T18:05:00Z"), EQUITY, bad, dict(PRICES), {})
        self.assertEqual(orders2, [])
        self.assertTrue(any("unverified" in n for n in notes2))

    def test_order_never_above_5pct_equity(self):
        state: dict = {}
        orders, _ = bot.plan_orders(at("2026-12-29T06:00:00Z"), EQUITY, {}, dict(PRICES), state)
        for o in orders:
            self.assertLessEqual(float(o["notional"]), 0.05 * EQUITY)


class VolBrakeTests(unittest.TestCase):
    def _state_with_crash_sample(self, trigger_iso: str, move: float = -0.07) -> dict:
        # One sample 24h before the trigger run, prices higher by 1/(1+move).
        from datetime import timedelta
        ref_ts = (at(trigger_iso) - timedelta(hours=24)).isoformat()
        return {
            "tranche1_at": "2026-12-29T06:00:00+00:00",
            "tranche2_done": True,
            "price_samples": [{"ts": ref_ts,
                               "prices": {s: p / (1 + move) for s, p in PRICES.items()}}],
        }

    def test_vol_brake_executes_next_run_not_rebalance_window(self):
        state = self._state_with_crash_sample("2026-12-30T12:00:00Z", move=-0.07)
        positions = {s: 500 / PRICES[s] for s in bot.SYMBOLS}  # at 15% target
        # Trigger run (midday, outside rebalance window): activates, no sell yet.
        orders, notes = bot.plan_orders(at("2026-12-30T12:00:00Z"), EQUITY,
                                        dict(positions), dict(PRICES), state)
        self.assertEqual(orders, [])
        self.assertTrue(state["vol_brake_active"])
        self.assertTrue(state["vol_brake_pending_execution"])
        self.assertEqual(state["target_change_date"], "2026-12-30")
        self.assertTrue(any("next run" in n for n in notes))
        # Next run 30 min later (still outside rebalance window): de-risk sells
        # to 2.5% per asset (7.5% total), ~250 each.
        orders2, _ = bot.plan_orders(at("2026-12-30T12:30:00Z"), EQUITY,
                                     dict(positions), dict(PRICES), state)
        self.assertEqual([o["symbol"] for o in orders2], bot.SYMBOLS)
        self.assertTrue(all(o["side"] == "sell" and o["reason"] == "vol-brake" for o in orders2))
        for o in orders2:
            self.assertAlmostEqual(float(o["qty"]) * PRICES[o["symbol"]], 250.0, delta=1.0)
        execute_ok(state, orders2, at("2026-12-30T12:30:00Z"))
        self.assertEqual(state["vol_brake_executed_date"], "2026-12-30")
        # Following run: no repeat vol-brake sells (positions now at 7.5%).
        halved = {s: 250 / PRICES[s] for s in bot.SYMBOLS}
        orders3, _ = bot.plan_orders(at("2026-12-30T13:00:00Z"), EQUITY,
                                     halved, dict(PRICES), state)
        self.assertEqual(orders3, [])

    def test_vol_brake_immediate_on_crash(self):
        state = self._state_with_crash_sample("2026-12-30T12:00:00Z", move=-0.11)
        positions = {s: 500 / PRICES[s] for s in bot.SYMBOLS}
        orders, _ = bot.plan_orders(at("2026-12-30T12:00:00Z"), EQUITY,
                                    dict(positions), dict(PRICES), state)
        self.assertEqual(len(orders), 3)  # same run, no waiting
        self.assertTrue(all(o["side"] == "sell" for o in orders))

    def test_vol_brake_one_target_change_per_day(self):
        # Target already changed today (e.g. released this morning): a -7%
        # trigger defers activation to the next day.
        state = self._state_with_crash_sample("2026-12-30T12:00:00Z", move=-0.07)
        state["target_change_date"] = "2026-12-30"
        positions = {s: 500 / PRICES[s] for s in bot.SYMBOLS}
        orders, notes = bot.plan_orders(at("2026-12-30T12:00:00Z"), EQUITY,
                                        dict(positions), dict(PRICES), state)
        self.assertEqual(orders, [])
        self.assertFalse(state.get("vol_brake_active"))
        self.assertTrue(state["vol_brake_pending_activation"])
        self.assertTrue(any("one target change" in n or "already changed" in n for n in notes))
        # Next day: activation happens, sells scheduled for the run after.
        moved = {s: p * 1.001 for s, p in PRICES.items()}
        orders2, _ = bot.plan_orders(at("2026-12-31T12:00:00Z"), EQUITY,
                                     dict(positions), moved, state)
        self.assertEqual(orders2, [])
        self.assertTrue(state["vol_brake_active"])
        self.assertEqual(state["target_change_date"], "2026-12-31")
        orders3, _ = bot.plan_orders(at("2026-12-31T12:30:00Z"), EQUITY,
                                     dict(positions), moved, state)
        self.assertEqual(len(orders3), 3)
        self.assertTrue(all(o["reason"] == "vol-brake" for o in orders3))


class PartialBatchTests(unittest.TestCase):
    def test_partial_tranche_failure_resumes_without_duplication(self):
        state: dict = {}
        orders, _ = bot.plan_orders(at("2026-12-29T06:00:00Z"), EQUITY, {}, dict(PRICES), state)
        posted = []

        def flaky_poster(order, tag):
            posted.append((order["symbol"], tag))
            if order["symbol"] == "ETH-USD":
                raise RuntimeError("mock API failure on 2nd POST")
            return {"receipt": {"order_id": "mock"}}

        with self.assertRaises(RuntimeError):
            bot.execute_orders(state, orders, COMMIT8, flaky_poster,
                               lambda s: None, at("2026-12-29T06:00:00Z"))
        # BTC accepted, ETH failed, SOL never attempted. Flag not burned.
        self.assertNotIn("tranche1_at", state)
        done = {o["symbol"]: o["done"] for o in state["pending_batch"]["orders"]}
        self.assertEqual(done, {"BTC-USD": True, "ETH-USD": False, "SOL-USD": False})
        self.assertEqual(state["orders_accepted_count"], 1)
        self.assertNotIn("fills_count", state)
        eth_tag = next(o["tag"] for o in state["pending_batch"]["orders"]
                       if o["symbol"] == "ETH-USD")

        # Next run resumes only the remainder (no BTC duplicate).
        orders2, notes = bot.plan_orders(at("2026-12-29T06:30:00Z"), EQUITY, {},
                                         dict(PRICES), state)
        self.assertEqual([o["symbol"] for o in orders2], ["ETH-USD", "SOL-USD"])
        self.assertTrue(any("resuming pending tranche1" in n for n in notes))
        calls = execute_ok(state, orders2, at("2026-12-29T06:30:00Z"))
        # ETH retries with the SAME client_order_id; BTC is not re-POSTed.
        self.assertEqual([c[0] for c in calls], ["ETH-USD", "SOL-USD"])
        self.assertEqual(calls[0][1], eth_tag)
        self.assertIn("tranche1_at", state)
        self.assertNotIn("pending_batch", state)
        self.assertEqual(state["orders_accepted_count"], 3)
        self.assertEqual(state["order_counter"], 3)  # no tag burned on retry

    def test_partial_rebalance_failure_flag_not_burned(self):
        state = {"tranche1_at": "2026-12-29T06:00:00+00:00", "tranche2_done": True}
        # BTC 800 (sell 300), ETH 200 (buy 300): two-order rebalance batch.
        positions = {"BTC-USD": 800 / 90000, "ETH-USD": 200 / 3000, "SOL-USD": 500 / 200}
        orders, _ = bot.plan_orders(at("2026-12-30T00:20:00Z"), EQUITY,
                                    dict(positions), dict(PRICES), state)
        self.assertEqual(len(orders), 2)

        def failing_poster(order, tag):
            raise RuntimeError("mock API down")

        with self.assertRaises(RuntimeError):
            bot.execute_orders(state, orders, COMMIT8, failing_poster,
                               lambda s: None, at("2026-12-30T00:20:00Z"))
        self.assertNotIn("last_rebalance_date", state)
        self.assertEqual(state.get("orders_accepted_count", 0), 0)
        # Next run is OUTSIDE the rebalance window but still resumes the batch.
        orders2, _ = bot.plan_orders(at("2026-12-30T01:00:00Z"), EQUITY,
                                     dict(positions), dict(PRICES), state)
        self.assertEqual(len(orders2), 2)
        execute_ok(state, orders2, at("2026-12-30T01:00:00Z"))
        self.assertEqual(state["last_rebalance_date"], "2026-12-30")
        self.assertEqual(state["orders_accepted_count"], 2)

    def test_orders_accepted_migrates_legacy_fills_count(self):
        state = {"fills_count": 7}
        bot.migrate_state(state)
        self.assertEqual(state, {"orders_accepted_count": 7})


class DryRunTests(unittest.TestCase):
    def test_dry_run_fixture_never_touches_real_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "bot-state.json"
            real_state = {"tranche1_at": "2026-12-29T06:00:00+00:00",
                          "tranche2_done": True, "order_counter": 7,
                          "orders_accepted_count": 6}
            state_path.write_text(json.dumps(real_state, indent=2) + "\n", encoding="utf-8")
            before = state_path.read_bytes()
            fixture = json.loads((REPO / "tests" / "fixture-tranche1.json").read_text(encoding="utf-8"))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = bot.run_once(live=False, fixture=fixture, state_path=state_path)
            self.assertEqual(rc, 0)
            # State file byte-identical: flags and counter untouched.
            self.assertEqual(state_path.read_bytes(), before)
            doc = json.loads(out.getvalue()[out.getvalue().index("{"):])
            self.assertEqual(len(doc["planned_orders"]), 3)
            self.assertFalse(doc["state_saved"])

    def test_dry_run_does_not_create_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "sub" / "bot-state.json"
            fixture = json.loads((REPO / "tests" / "fixture-tranche1.json").read_text(encoding="utf-8"))
            with redirect_stdout(io.StringIO()):
                rc = bot.run_once(live=False, fixture=fixture, state_path=state_path)
            self.assertEqual(rc, 0)
            self.assertFalse(state_path.exists())


class TagAndNonceTests(unittest.TestCase):
    def test_tag_counter_persistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = bot.load_state(path)
            self.assertEqual(bot.next_tag(state, COMMIT8), "mf1.a1b2c3d4.1")
            bot.save_state(path, state)
            state2 = bot.load_state(path)
            self.assertEqual(bot.next_tag(state2, COMMIT8), "mf1.a1b2c3d4.2")

    def test_bind_nonce_vector(self):
        slug, account, agent = "predicted-crypto-week-02", "acct_test_123", "agt_test_456"
        expected = "mf1:" + base64.b32encode(
            hashlib.sha256(f"makefun predicted bind v1\n{slug}\n{account}\n{agent}".encode()).digest()
        ).decode().rstrip("=").lower()[:40]
        nonce = bind_mod.compute_bind_nonce(slug, account, agent)
        self.assertEqual(nonce, expected)
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(len(nonce), 44)

    def test_placeholder_commit8_refused(self):
        for bad in ["", "placeholder", "00000000", "xyz"]:
            os.environ["RACE_COMMIT8"] = bad
            with self.assertRaises(RuntimeError):
                bot.require_final_commit8()
        os.environ["RACE_COMMIT8"] = COMMIT8
        self.assertEqual(bot.require_final_commit8(), COMMIT8)
        del os.environ["RACE_COMMIT8"]


class MainCopyTests(unittest.TestCase):
    def test_copy_byte_identical_and_file_chmod_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot_dir, out_dir = Path(tmp) / "bot", Path(tmp) / "output"
            bot_dir.mkdir()
            payload = json.dumps({"handle": "example", "order": {}, "receipt": {}}) + "\n"
            (bot_dir / "PREDICTED.json").write_text(payload, encoding="utf-8")
            env = {**os.environ, "MAKEFUN_BOT_DIR": str(bot_dir), "MAKEFUN_OUTPUT_DIR": str(out_dir)}
            for _ in range(2):  # two runs, byte-identical
                proc = subprocess.run([sys.executable, str(REPO / "main.py")],
                                      env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual((out_dir / "PREDICTED.json").read_bytes(), payload.encode())
            self.assertEqual(stat.S_IMODE((out_dir / "PREDICTED.json").stat().st_mode), 0o644)

    def test_missing_predicted_fails_clearly(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "MAKEFUN_BOT_DIR": tmp, "MAKEFUN_OUTPUT_DIR": str(Path(tmp) / "out")}
            # Run a copy of main.py from an empty dir so the beside-file fallback misses too.
            lone = Path(tmp) / "main.py"
            lone.write_text((REPO / "main.py").read_text(encoding="utf-8"), encoding="utf-8")
            proc = subprocess.run([sys.executable, str(lone)], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("could not be copied", proc.stderr)

    def test_no_directory_chmod_in_source(self):
        src = (REPO / "main.py").read_text(encoding="utf-8")
        self.assertIn("os.chmod(dst, 0o644)", src)
        self.assertIsNone(re.search(r"chmod\(\s*(output_dir|bot_dir)", src))


if __name__ == "__main__":
    unittest.main()
