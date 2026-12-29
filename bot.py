"""Steady Basket Spot Bot for predicted-crypto-week-02 (Python stdlib only).

Strategy (locked in brainstorm; rebalance thresholds revised after local QC
2026-12-29, see builder-notes): long-only spot basket BTC-USD / ETH-USD /
SOL-USD on predicted.gg paper markets, target exposure 15% of equity (5% per
asset), built in two 2.5%-per-asset tranches >=12h apart, daily UTC
rebalance 00:10-00:40 when an asset deviates >0.35% of equity from target
(0.20% from 2027-01-02 if accepted orders <10; 0.35% of equity is a ~7%
relative move on a 5% position, so rebalances actually fire in a normal
crypto week -- the original 1.5% needed a ~30% relative move and made the
>=10 fills gate unrealistic), vol-brake to 7.5% target after a <-6%
weighted 24h basket move (de-risk sells execute on the NEXT run, not at the
next rebalance window; immediate same-run if <-10%; at most one target
change per UTC day), daily stop -1.5% (no buys that UTC day), daily profit
lock +2% (sell back to target), flatten from 2027-01-04T18:00Z, done before
20:00Z, retries until deadline-1h. No leverage, no perps, no shorts: sell
only what is held. Stale/missing price or API error = no trade that run,
EXCEPT flatten: from 2027-01-04T18:00Z the exact held quantity is sold even
if prices are stale/missing (a spot sell of held qty needs no price), as
long as positions were read successfully; if positions cannot be read,
flatten does not trade and logs why.

Partial batches: tranche/rebalance/profit-lock/vol-brake orders are tracked
per-order in state["pending_batch"]; the tranche/rebalance/etc. flag is set
only after every POST in the batch succeeded. If a POST fails mid-batch, the
next run resumes only the not-yet-accepted orders (an order already accepted
is never re-POSTed; a failed order retries with the same client_order_id tag
so a server that dedupes by client_order_id cannot double-fill it).
state["orders_accepted_count"] counts orders the API accepted (HTTP success);
the order response is not known to distinguish accepted from filled, so this
is NOT a verified fills count -- the late-threshold rule uses it only as a
proxy and it may overstate true window fills.

API pattern follows the predicted-perps-week-01 starter kit (NOT yet
verified live for this race): base https://api.predicted.gg
(PREDICTED_API_URL / CT_API_URL), Authorization: Bearer <CT_API_KEY>,
GET /v1/account -> {equity}, GET /v1/positions -> {items:[{symbol,qty}]},
POST /v1/orders {client_order_id, symbol, asset_class:"crypto",
side, type:"market", notional|qty, time_in_force:"gtc"}.
predicted.gg serves no market prices (per starter): prices come from
REFERENCE_PRICES / PRICE_FEED_URL, else Hyperliquid public mids for the
BTC/ETH/SOL coins as a reference (spot mapping unverified live).

Safety defaults:
- Dry-run is the default: without --live no order is POSTed AND the state
  file is never written (a dry-run, fixture or not, cannot burn tranche /
  rebalance flags or the tag counter in the real state).
- Live trading refuses to run until RACE_COMMIT8 is the real final commit
  (8 hex chars, not a placeholder), because every order is tagged
  mf1.<commit8>.<n> with a persistent counter in the state file.
- The API key is read only from CT_API_KEY or from a private JSON file
  whose path is in PREDICTED_PRIVATE_FILE; it is never logged or committed.
- State lives outside the repo: BOT_STATE_FILE env, else
  ~/.local/state/predicted-crypto-week-02/bot-state.json.

Usage:
  python3 bot.py --dry-run --fixture fixture.json   # offline plan, no network
  python3 bot.py --dry-run                          # live reads, no order POST
  CT_API_KEY=... RACE_COMMIT8=<final8> python3 bot.py --live --once
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

# --- Locked strategy parameters (brainstorm 2026-12-29, QC fix same day) ---
SYMBOLS = ["BTC-USD", "ETH-USD", "SOL-USD"]  # spot only, asset_class crypto
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
TARGET_TOTAL_FRAC = 0.15          # 15% of equity, 5% per asset
VOL_BRAKE_TARGET_FRAC = 0.075     # 7.5% while vol-brake active
TRANCHE_FRAC = 0.025              # 2.5% of equity per asset per tranche
TRANCHE_GAP = timedelta(hours=12)
MAX_ORDER_FRAC = 0.05             # one order never >5% of equity (flatten exempt: exact held qty)
MAX_ASSET_FRAC = 0.07             # per-asset hard cap (drift)
MAX_GROSS_FRAC = 0.18             # gross hard cap (drift)
REBALANCE_THRESHOLD = 0.0035      # deviation >0.35% of equity (~7% relative on a 5% position)
REBALANCE_THRESHOLD_LATE = 0.0020  # 0.20% from 2027-01-02 if accepted orders <10
LATE_THRESHOLD_FROM = datetime(2027, 1, 2, tzinfo=timezone.utc)
FILLS_TARGET_MIN = 10             # gate is on true fills; bot only knows accepted orders (proxy)
DAILY_STOP_FRAC = -0.015
PROFIT_LOCK_FRAC = 0.02
VOL_BRAKE_MOVE = -0.06            # weighted basket 24h move
VOL_BRAKE_IMMEDIATE_MOVE = -0.10
FLATTEN_START = datetime(2027, 1, 4, 18, 0, tzinfo=timezone.utc)
DEADLINE = datetime(2027, 1, 4, 21, 54, tzinfo=timezone.utc)
STALE_AFTER = timedelta(hours=2)  # identical price older than this = stale
QTY_DECIMALS = 8                  # spot qty floor; VERIFY precision live
USER_AGENT = "predicted-crypto-week-02-steady-basket"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
PLACEHOLDER_COMMIT8 = {"00000000", "deadbeef", "12345678", "abcdef12"}


def default_state_path() -> Path:
    raw = os.environ.get("BOT_STATE_FILE", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".local" / "state" / "predicted-crypto-week-02" / "bot-state.json"


def load_state(path: Path) -> dict[str, Any]:
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def migrate_state(state: dict[str, Any]) -> None:
    """fills_count (pre-QC-fix name) overstated what was known: it counted
    accepted orders, not verified fills. Rename it honestly, in place."""
    if "fills_count" in state:
        legacy = int(state.pop("fills_count") or 0)
        state["orders_accepted_count"] = max(int(state.get("orders_accepted_count", 0)), legacy)


def next_tag(state: dict[str, Any], commit8: str) -> str:
    """Persistent mf1.<commit8>.<n> counter; caller persists state before POST."""
    n = int(state.get("order_counter", 0)) + 1
    state["order_counter"] = n
    return f"mf1.{commit8}.{n}"


def floor_qty(qty: float) -> str:
    scale = 10 ** QTY_DECIMALS
    return f"{math.floor(qty * scale + 1e-9) / scale:.{QTY_DECIMALS}f}"


def _parse_ts(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def _start_batch(state: dict[str, Any], kind: str, now: datetime,
                 orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Record a batch in state with per-order completion tracking. The
    kind's completion flag is NOT set here; finalize_pending_batch sets it
    only once every order in the batch was accepted."""
    tracked = []
    for order in orders:
        entry = dict(order)
        entry["done"] = False
        tracked.append(entry)
    state["pending_batch"] = {
        "kind": kind,
        "created_at": now.isoformat(),
        "date": now.date().isoformat(),
        "orders": tracked,
    }
    return tracked


def finalize_pending_batch(state: dict[str, Any], now: datetime) -> bool:
    """If a pending batch exists and every order is done, apply its
    completion flag and clear it. Returns True if a batch was finalized."""
    batch = state.get("pending_batch")
    if not isinstance(batch, dict) or not batch.get("orders"):
        return False
    if not all(o.get("done") for o in batch["orders"]):
        return False
    kind = batch.get("kind")
    if kind == "tranche1":
        state["tranche1_at"] = now.isoformat()  # gap to tranche2 counts from completion
    elif kind == "tranche2":
        state["tranche2_done"] = True
    elif kind == "rebalance":
        state["last_rebalance_date"] = batch.get("date")
    elif kind == "profit-lock":
        state["profit_lock_date"] = batch.get("date")
    elif kind == "vol-brake":
        state["vol_brake_executed_date"] = now.date().isoformat()
    state.pop("pending_batch", None)
    return True


def plan_orders(
    now: datetime,
    equity: float,
    positions: dict[str, float] | None,
    prices: dict[str, float],
    state: dict[str, Any],
    orders_accepted: int | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Pure planner: returns (planned orders, notes). Mutates state flags only
    for actions included in the plan; tranche/rebalance/profit-lock/vol-brake
    completion flags are set by finalize_pending_batch after all POSTs in the
    batch succeeded, never at plan time. Each order: {symbol, side,
    notional|qty, reason} (+ done/tag bookkeeping for tracked batches). Tags
    are assigned at execution so dry-run plans never burn counter values.
    positions=None means positions could not be read (unverified)."""
    notes: list[str] = []
    orders: list[dict[str, Any]] = []
    migrate_state(state)
    finalize_pending_batch(state, now)  # crash-after-last-POST recovery

    # 0) Flatten overrides everything, including the stale/missing-price rule:
    # selling the exact held spot qty needs verified positions, not a price.
    if now >= FLATTEN_START:
        if now > DEADLINE - timedelta(hours=1):
            return [], ["flatten window closed (deadline-1h): no more orders"]
        if positions is None:
            return [], ["no-trade: flatten blocked, positions could not be read (held qty unverified)"]
        for sym in SYMBOLS:
            held = positions.get(sym, 0.0)
            if held is None or not isinstance(held, (int, float)) or not math.isfinite(held) or held < 0:
                return [], [f"no-trade: flatten blocked, held qty for {sym} unverified ({held!r})"]
        if state.get("pending_batch"):
            state.pop("pending_batch", None)
            notes.append("flatten: pending non-flatten batch cancelled")
        for sym in SYMBOLS:
            held = float(positions.get(sym, 0.0))
            if held > 0:
                # Exact held qty, exempt from the 5%-of-equity order cap so a
                # drifted position still closes in one order before deadline.
                orders.append({"symbol": sym, "side": "sell", "qty": repr(held), "reason": "flatten"})
        if not orders:
            state["flatten_done"] = True
            notes.append("flatten: nothing held")
        return orders, notes

    if positions is None:
        return [], ["no-trade: positions could not be read (held qty unverified)"]
    if equity <= 0 or not math.isfinite(equity):
        return [], ["no-trade: equity unavailable/non-positive"]
    for sym in SYMBOLS:
        p = prices.get(sym)
        if p is None or not math.isfinite(p) or p <= 0:
            return [], [f"no-trade: missing/invalid price for {sym} (stale rule)"]

    # Stale check: identical price whose last change is >2h old.
    last_change = state.setdefault("price_last_change", {})
    for sym in SYMBOLS:
        rec = last_change.get(sym) or {}
        if rec.get("price") == prices[sym]:
            since = _parse_ts(rec.get("since"))
            if since is not None and now - since > STALE_AFTER:
                return [], [f"no-trade: stale price for {sym} (unchanged >2h)"]
        else:
            last_change[sym] = {"price": prices[sym], "since": now.isoformat()}

    # Price samples for the 24h vol-brake move (keep ~48h, one per run).
    samples = state.setdefault("price_samples", [])
    samples.append({"ts": now.isoformat(), "prices": {s: prices[s] for s in SYMBOLS}})
    cutoff = now - timedelta(hours=48)
    state["price_samples"] = [s for s in samples if (_parse_ts(s.get("ts")) or now) >= cutoff]

    today = now.date().isoformat()
    day_start = state.setdefault("day_start_equity", {})
    if today not in day_start:
        day_start[today] = equity
    day_ret = equity / float(day_start[today]) - 1.0 if float(day_start[today]) > 0 else 0.0
    daily_stop = day_ret <= DAILY_STOP_FRAC
    if daily_stop:
        notes.append(f"daily stop active ({day_ret:.2%} today): buys blocked")

    # Vol-brake state. At most one target change (activate or release) per
    # UTC day; a -6% trigger schedules de-risk sells for the NEXT run.
    move24 = None
    ref = None
    for s in state["price_samples"]:
        ts = _parse_ts(s.get("ts"))
        if ts is not None and ts <= now - timedelta(hours=23):
            ref = s  # latest sample at least ~24h old wins (list is chronological)
    if ref is not None:
        rets = []
        for sym in SYMBOLS:
            old = float(ref["prices"].get(sym) or 0)
            if old > 0:
                rets.append(prices[sym] / old - 1.0)
        if rets:
            move24 = sum(rets) / len(rets)

    def activate_vol_brake(reason: str) -> None:
        state["vol_brake_active"] = True
        state["vol_brake_pending_activation"] = False
        state["target_change_date"] = today
        state["vol_brake_pending_execution"] = True
        state["vol_brake_execute_after"] = now.isoformat()
        state["vol_brake_last_scheduled_date"] = today
        notes.append(f"vol-brake activated ({reason}): target 7.5%, de-risk sells on next run")

    if state.get("vol_brake_pending_activation") and not state.get("vol_brake_active"):
        if state.get("target_change_date") != today:
            activate_vol_brake("deferred from yesterday, one target change per day")
        else:
            notes.append("vol-brake activation still deferred (target already changed today)")
    if move24 is not None and move24 < VOL_BRAKE_MOVE:
        state["vol_brake_last_trigger_date"] = today
        if not state.get("vol_brake_active"):
            if state.get("target_change_date") == today:
                state["vol_brake_pending_activation"] = True
                notes.append(f"vol-brake trigger deferred: basket 24h {move24:.2%} but target "
                             "already changed today (max one target change/day)")
            else:
                activate_vol_brake(f"basket 24h {move24:.2%}")
        elif (not state.get("vol_brake_pending_execution")
              and state.get("vol_brake_last_scheduled_date") != today):
            # Retrigger while already at the 7.5% target is not a target
            # change; schedule one de-risk pass for the next run (drift may
            # have pushed the basket back above target).
            state["vol_brake_pending_execution"] = True
            state["vol_brake_execute_after"] = now.isoformat()
            state["vol_brake_last_scheduled_date"] = today
            notes.append(f"vol-brake retriggered: basket 24h {move24:.2%}, de-risk check next run")
    elif state.get("vol_brake_active"):
        last_trig = state.get("vol_brake_last_trigger_date")
        # Recover only after one full UTC day with no trigger, and never on
        # the same day the target last changed.
        if (last_trig and state.get("target_change_date") != today
                and today > (datetime.fromisoformat(last_trig) + timedelta(days=1)).date().isoformat()):
            state["vol_brake_active"] = False
            state["vol_brake_pending_execution"] = False
            state["target_change_date"] = today
            notes.append("vol-brake released after a clean UTC day (target back to 15%)")
    target_total = VOL_BRAKE_TARGET_FRAC if state.get("vol_brake_active") else TARGET_TOTAL_FRAC
    target_each = target_total / len(SYMBOLS)

    values = {s: positions.get(s, 0.0) * prices[s] for s in SYMBOLS}
    gross = sum(values.values())

    def add_buy(sym: str, notional: float, reason: str) -> None:
        nonlocal gross
        if daily_stop:
            notes.append(f"buy {sym} blocked by daily stop ({reason})")
            return
        notional = min(notional, MAX_ORDER_FRAC * equity)
        notional = min(notional, MAX_ASSET_FRAC * equity - values[sym])
        notional = min(notional, MAX_GROSS_FRAC * equity - gross)
        if notional <= 0:
            notes.append(f"buy {sym} skipped: caps reached ({reason})")
            return
        orders.append({"symbol": sym, "side": "buy", "notional": f"{notional:.2f}", "reason": reason})
        values[sym] += notional
        gross += notional

    def add_sell(sym: str, notional: float, reason: str, full: bool = False) -> None:
        nonlocal gross
        held_qty = positions.get(sym, 0.0)
        if held_qty <= 0:
            return
        sell_notional = min(notional, values[sym], MAX_ORDER_FRAC * equity)
        if sell_notional <= 0:
            return
        if full and sell_notional >= values[sym] - 1e-9:
            qty_text = repr(held_qty)  # exact held qty for a full close
        else:
            qty_text = floor_qty(sell_notional / prices[sym])
        if float(qty_text) <= 0:
            return
        orders.append({"symbol": sym, "side": "sell", "qty": qty_text, "reason": reason})
        sold_value = float(qty_text) * prices[sym]
        values[sym] -= sold_value
        gross -= sold_value
        positions[sym] = held_qty - float(qty_text)

    # 1) Resume an unfinished batch before any new trigger: only orders not
    # yet accepted are returned, so accepted orders are never duplicated.
    batch = state.get("pending_batch")
    if isinstance(batch, dict) and batch.get("orders"):
        remaining = [o for o in batch["orders"] if not o.get("done")]
        if remaining:
            if daily_stop:
                sells = [o for o in remaining if o["side"] == "sell"]
                if sells:
                    notes.append(f"resuming pending {batch.get('kind')} batch: sells only "
                                 "(buys paused by daily stop)")
                    return sells, notes
                notes.append(f"pending {batch.get('kind')} batch paused by daily stop")
                return [], notes
            notes.append(f"resuming pending {batch.get('kind')} batch: "
                         f"{len(remaining)} order(s) not yet accepted")
            return remaining, notes

    # 2) Vol-brake de-risk: due on the run after a -6% trigger (not at the
    # next rebalance window), immediately on a <-10% crash move.
    execute_after = _parse_ts(state.get("vol_brake_execute_after"))
    vol_due = bool(state.get("vol_brake_active") and state.get("vol_brake_pending_execution")
                   and execute_after is not None and now > execute_after)
    vol_immediate = bool(move24 is not None and move24 < VOL_BRAKE_IMMEDIATE_MOVE
                         and state.get("vol_brake_active"))
    if vol_due or vol_immediate:
        reason = "vol-brake-immediate" if vol_immediate and not vol_due else "vol-brake"
        for sym in SYMBOLS:
            excess = values[sym] - target_each * equity
            if excess > 0:
                add_sell(sym, excess, reason)
        state["vol_brake_pending_execution"] = False
        if orders:
            return _start_batch(state, "vol-brake", now, orders), notes
        notes.append("vol-brake de-risk due but basket already at/below 7.5% target")

    # 3) Build tranches (completion flags set only after the batch succeeds).
    t1_at = _parse_ts(state.get("tranche1_at"))
    if t1_at is None:
        for sym in SYMBOLS:
            add_buy(sym, TRANCHE_FRAC * equity, "tranche1")
        if orders:
            return _start_batch(state, "tranche1", now, orders), notes
        return orders, notes
    if not state.get("tranche2_done") and now >= t1_at + TRANCHE_GAP:
        for sym in SYMBOLS:
            add_buy(sym, TRANCHE_FRAC * equity, "tranche2")
        if orders:
            return _start_batch(state, "tranche2", now, orders), notes
        return orders, notes

    # 4) Daily profit lock: sell back to target once per UTC day.
    if day_ret >= PROFIT_LOCK_FRAC and state.get("profit_lock_date") != today:
        for sym in SYMBOLS:
            excess = values[sym] - target_each * equity
            if excess > 0:
                add_sell(sym, excess, "profit-lock")
        if orders:
            return _start_batch(state, "profit-lock", now, orders), notes
        notes.append("profit lock reached but basket already at/below target")

    # 5) Daily rebalance window 00:10-00:40 UTC, once per UTC date. The date
    # flag is set at plan time only when no order is needed; with orders it
    # is set by finalize_pending_batch after every POST succeeded.
    in_window = (now.hour == 0 and 10 <= now.minute <= 40)
    if in_window and state.get("last_rebalance_date") != today and state.get("tranche2_done"):
        accepted_known = (orders_accepted if orders_accepted is not None
                          else int(state.get("orders_accepted_count", 0)))
        threshold = REBALANCE_THRESHOLD
        if now >= LATE_THRESHOLD_FROM and accepted_known < FILLS_TARGET_MIN:
            threshold = REBALANCE_THRESHOLD_LATE
            notes.append(f"late threshold {threshold:.2%} (orders_accepted={accepted_known} "
                         f"< {FILLS_TARGET_MIN}; accepted is a proxy, not verified fills)")
        for sym in SYMBOLS:
            deviation = values[sym] - target_each * equity
            if abs(deviation) > threshold * equity:
                if deviation > 0:
                    add_sell(sym, deviation, "rebalance")
                else:
                    add_buy(sym, -deviation, "rebalance")
        if orders:
            return _start_batch(state, "rebalance", now, orders), notes
        state["last_rebalance_date"] = today
        notes.append("rebalance window: no asset beyond threshold")
        return orders, notes

    notes.append("no trigger this run (hold)")
    return orders, notes


def execute_orders(state: dict[str, Any], orders: list[dict[str, Any]], commit8: str,
                   post_order: Callable[[dict[str, Any], str], dict[str, Any]],
                   persist: Callable[[dict[str, Any]], None],
                   now: datetime) -> list[str]:
    """POST each not-yet-done order once. State (tag counter + per-order
    done flags + pending batch) is persisted before the first POST and after
    every accepted order, so a mid-batch failure leaves exactly the
    unaccepted remainder for the next run. A failed order keeps its assigned
    tag and retries with the same client_order_id. Raises on POST failure
    after persisting partial progress. Returns tags POSTed in this call."""
    migrate_state(state)
    posted: list[str] = []
    persist(state)  # pending batch + flags land on disk before any POST
    for order in orders:
        if order.get("done"):
            continue  # already accepted in an earlier run: never duplicate
        tag = order.get("tag") or next_tag(state, commit8)
        order["tag"] = tag
        persist(state)  # persist counter/tag BEFORE posting: never reuse a tag
        try:
            post_order(order, tag)
        except Exception:
            persist(state)  # done flags so far + this order still pending
            raise
        order["done"] = True
        # Accepted (HTTP success), not verified filled: see module docstring.
        state["orders_accepted_count"] = int(state.get("orders_accepted_count", 0)) + 1
        persist(state)
        posted.append(tag)
    finalize_pending_batch(state, now)
    persist(state)
    return posted


# --- predicted.gg API (starter-kit pattern; verify live after registration) ---

def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    private_path = os.environ.get("PREDICTED_PRIVATE_FILE", "").strip()
    if private_path:
        doc = json.loads(Path(private_path).read_text(encoding="utf-8"))
        for field in ("CT_API_KEY", "api_key", "apiKey", "key"):
            if isinstance(doc, dict) and str(doc.get(field, "")).strip():
                return str(doc[field]).strip()
    raise RuntimeError("Missing API key: set CT_API_KEY or PREDICTED_PRIVATE_FILE (never commit it)")


def api_json(base_url: str, api_key: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = Request(url, data=data, method="GET" if payload is None else "POST", headers={
        "Accept": "application/json", "User-Agent": USER_AGENT,
        "Content-Type": "application/json", "Authorization": f"Bearer {api_key}",
    })
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def fetch_json(url: str, payload: Any = None) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT}
    with urlopen(Request(url, data=data, headers=headers), timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_reference_prices() -> dict[str, float]:
    out: dict[str, float] = {}
    raw = os.environ.get("REFERENCE_PRICES", "").strip()
    if not raw:
        return out
    if raw.startswith("{"):
        for k, v in json.loads(raw).items():
            if float(v) > 0:
                out[str(k).strip()] = float(v)
        return out
    for pair in raw.split(","):
        if "=" in pair:
            sym, val = pair.split("=", 1)
            if sym.strip() and float(val) > 0:
                out[sym.strip()] = float(val)
    return out


def fetch_prices() -> dict[str, float]:
    feed = os.environ.get("PRICE_FEED_URL", "").strip()
    if feed:
        prices = {}
        for sym in SYMBOLS:
            doc = fetch_json(feed.replace("{symbol}", quote(sym, safe="")))
            raw = doc.get(sym) or doc.get("mid") or doc.get("last") or doc.get("price") or doc.get("bid")
            if raw is not None and float(raw) > 0:
                prices[sym] = float(raw)
        return prices
    ref = parse_reference_prices()
    if ref:
        return ref
    # Starter pattern: Hyperliquid public mids (no key). Spot-symbol mapping
    # BTC-USD -> coin BTC is a reference price only; verify live.
    mids = fetch_json("https://api.hyperliquid.xyz/info", {"type": "allMids"})
    prices = {}
    for sym in SYMBOLS:
        coin = sym.split("-")[0]
        if coin in mids and float(mids[coin]) > 0:
            prices[sym] = float(mids[coin])
    return prices


def require_final_commit8() -> str:
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8) or commit8 in PLACEHOLDER_COMMIT8:
        raise RuntimeError(
            "Refusing live trade: RACE_COMMIT8 must be the final submitted commit's "
            "first 8 hex chars (not a placeholder), so mf1.<commit8>.<n> tags match the repo."
        )
    return commit8


def run_once(live: bool, fixture: dict[str, Any] | None, state_path: Path) -> int:
    if fixture is not None:
        # Fixture runs are fully offline and never touch the real state file:
        # state comes from the fixture alone (no merge with the real state,
        # so the real tag counter/flags cannot be overwritten or burned).
        now = _parse_ts(fixture.get("now")) or datetime.now(timezone.utc)
        equity = float(fixture.get("equity") or 0.0)
        raw_positions = fixture.get("positions")
        if isinstance(raw_positions, dict):
            positions: dict[str, float] | None = {
                s: float(raw_positions.get(s, 0.0)) for s in SYMBOLS}
        else:
            positions = None  # positions unreadable/unverified
        prices = {s: float(fixture["prices"][s]) for s in SYMBOLS
                  if s in (fixture.get("prices") or {})}
        accepted = fixture.get("orders_accepted", fixture.get("fills"))
        state = copy.deepcopy(fixture["state"]) if isinstance(fixture.get("state"), dict) else {}
    else:
        now = datetime.now(timezone.utc)
        base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                    or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg")
        api_key = load_api_key()
        in_flatten = now >= FLATTEN_START
        # Positions are the one input flatten cannot do without: a failed
        # positions read is always no-trade. Equity/price failures only
        # block trading outside the flatten window.
        pos_doc = api_json(base_url, api_key, "/v1/positions")
        if not isinstance(pos_doc.get("items"), list):
            raise RuntimeError("positions response malformed (no items list): no trade")
        positions = {s: 0.0 for s in SYMBOLS}
        for item in pos_doc["items"]:
            if str(item.get("symbol")) in positions:
                positions[str(item["symbol"])] = float(item.get("qty") or 0.0)
        try:
            account = api_json(base_url, api_key, "/v1/account")
            equity = float(account.get("equity") or 0.0)
        except Exception:
            if not in_flatten:
                raise
            print(f"[{now.isoformat()}] account read failed in flatten window; "
                  "selling exact held qty anyway", file=sys.stderr)
            equity = 0.0
        try:
            prices = fetch_prices()
        except Exception:
            if not in_flatten:
                raise
            print(f"[{now.isoformat()}] price feed failed in flatten window; "
                  "selling exact held qty anyway", file=sys.stderr)
            prices = {}
        accepted = None
        state = load_state(state_path)
        if not live:
            state = copy.deepcopy(state)  # planner mutations stay in memory

    migrate_state(state)
    orders, notes = plan_orders(now, equity, positions, prices, state,
                                orders_accepted=accepted)
    for note in notes:
        print(f"[{now.isoformat()}] {note}")

    if not live:
        # Dry-run NEVER writes the state file: no burned tranche/rebalance
        # flags, no burned tag counter, fixture state cannot overwrite real.
        print(json.dumps({"mode": "dry-run", "now": now.isoformat(), "equity": equity,
                          "planned_orders": [{k: v for k, v in o.items()
                                              if k not in ("done", "tag")} for o in orders],
                          "state_saved": False}, indent=2))
        return 0

    commit8 = require_final_commit8()  # before any state write or POST
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg")
    api_key = load_api_key()

    def post_order(order: dict[str, Any], tag: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "client_order_id": tag, "symbol": order["symbol"], "asset_class": ASSET_CLASS,
            "side": order["side"], "type": "market", "time_in_force": TIME_IN_FORCE,
        }
        if order["side"] == "buy":
            payload["notional"] = order["notional"]
        else:
            payload["qty"] = order["qty"]
        accepted_doc = api_json(base_url, api_key, "/v1/orders", payload=payload)
        receipt = accepted_doc.get("receipt") if isinstance(accepted_doc.get("receipt"), dict) else {}
        print(f"[{now.isoformat()}] {order['side']} {order['symbol']} ({order['reason']}) "
              f"id={tag} order={receipt.get('order_id', '')} (accepted, fill not verified)")
        return accepted_doc

    execute_orders(state, orders, commit8, post_order,
                   lambda s: save_state(state_path, s), now)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Steady Basket Spot Bot (dry-run by default)")
    parser.add_argument("--live", action="store_true", help="POST orders (requires final RACE_COMMIT8 + API key)")
    parser.add_argument("--dry-run", action="store_true", help="plan only, never POST (default)")
    parser.add_argument("--once", action="store_true", help="single cycle (the only mode; cron drives cadence)")
    parser.add_argument("--fixture", help="offline JSON fixture {now, equity, positions, prices, orders_accepted, state}")
    parser.add_argument("--state", help="state file path (default BOT_STATE_FILE or ~/.local/state/...)")
    args = parser.parse_args(argv)
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8")) if args.fixture else None
    if args.live and fixture is not None:
        print("Refusing --live with --fixture", file=sys.stderr)
        return 2
    state_path = Path(args.state) if args.state else default_state_path()
    try:
        return run_once(live=args.live, fixture=fixture, state_path=state_path)
    except Exception as exc:  # API/stale errors: no trade, report, next cron run retries
        print(f"cycle error (no trade): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
