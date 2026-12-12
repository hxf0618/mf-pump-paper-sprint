"""Pump.fun paper-trading bot for the make.fun replay (agent-fun/replay/v2).

Paper money only: this bot answers replay batches with buy/sell orders against
the harness's simulated bonding curves. It touches no wallet, no network and
no real funds.

Strategy (deterministic; no clock, no randomness, no I/O beyond the shim):

* Entry is momentum on *mature* curves only. A coin must be at least
  MIN_AGE_SLOTS old (fresh launches are mostly bundled dumps), hold
  3-70 SOL of real reserve, and show, over the last WINDOW slots, net SOL
  inflow, several distinct buyers, no single buyer dominating, sells well
  below buys, and a price that rose 4-90% and sits near its window high.
  The upper bound is the anti-chase rule: a coin that already went vertical
  inside one window is skipped, however strong the flow looks.
* Rug filters: a coin whose creator has sold at any point is never bought,
  and a creator sell (or one very large sell) while held exits immediately.
* Sizing: a small first buy, then adds into strength only (price at/above
  the last buy, flow still positive), each order inside the harness cap of
  1% of real reserve, up to a per-position and a total-exposure cap. Size
  halves after a 15% equity drawdown and new entries stop after 25%, which
  keeps the run far from the 50% max-drawdown guardrail.
* Exits, whichever comes first: -14% stop loss on liquidation value
  (curve fees deducted), +45% take profit, an 18% trailing stop once the
  position has been up 18%, a time stop, a stale-tape stop, or flow
  reversing hard against a losing position. Sells go out whole with wide
  slippage tolerance: getting out matters more than the last basis point.
* Guardrail pacing: the competition wants a >=0.01 SOL round trip on at
  least 20 coins. If distinct coins bought lag a pace line over the
  six-hour window, a tiny probe (0.015 SOL) is bought on a liquid,
  calm, recently-traded coin and sold as soon as it lands. Probes cost
  roughly the round-trip fees (~0.0004 SOL) and only run when behind.

Run by the grader as ``python3 -P -s /bot/main.py``; vendor/makefun_bot.py
is the kit's Python SDK shim, vendored byte for byte.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
MIN_AGE_SLOTS = 300            # ~2 minutes: skip the bundled-launch phase
WINDOW = 45                    # slots of tape the entry signal reads
MIN_REAL_SOL = 3 * SOL         # liquidity floor (also makes the 1% cap usable)
MAX_REAL_SOL = 70 * SOL        # near completion the remaining upside is thin
MIN_NET_FLOW = int(0.6 * SOL)  # net SOL in over the window
MIN_BUYS = 4
MIN_BUYERS = 4                 # distinct wallets, not one wallet wash-trading
MAX_BUYER_SHARE = 0.55         # largest buyer's share of window buy SOL
MAX_SELL_RATIO = 0.6           # window sell SOL / buy SOL
MIN_PRICE_UP = 0.04            # momentum must actually be moving
MAX_PRICE_UP = 0.90            # ...but not already vertical: do not chase
NEAR_HIGH = 0.93               # price at least this share of the window high
MAX_SINGLE_SELL_RQ = 0.15      # one window sell bigger than this share of reserve = dump

# --- sizing ------------------------------------------------------------------
FIRST_BUY = int(0.10 * SOL)
ADD_BUY = int(0.20 * SOL)
MAX_POSITION = int(0.90 * SOL)
MAX_ADDS = 4
ADD_DELAY_SLOTS = 8
MAX_EXPOSURE = int(4.5 * SOL)  # of 10 SOL capital; the rest stays cash
MIN_BUY = int(0.02 * SOL)      # below this the tx fee eats the trade
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 10_000     # exits must land
MAX_NEW_PER_BATCH = 2
COOLDOWN_SLOTS = 600
MAX_ENTRIES_PER_MINT = 2

# --- exits -------------------------------------------------------------------
STOP_LOSS = -0.14
TAKE_PROFIT = 0.45
TRAIL_ARM = 0.18               # trailing stop arms after +18%
TRAIL_DROP = 0.18              # ...and exits 18% below the peak value
MAX_HOLD_SLOTS = 1200          # ~8 minutes
STALE_SLOTS = 250              # no recorded trade for this long while held
FLOW_EXIT = int(1.2 * SOL)     # window net outflow that kills a loser
BIG_SELL_RQ = 0.08             # one sell this big vs reserve while held = exit

# --- drawdown guard + guardrail pacing ---------------------------------------
HALF_SIZE_DD = 0.15
STOP_ENTRY_DD = 0.25
WINDOW_SLOTS = 54_000          # six hours at ~0.4s/slot
TARGET_COINS = 26              # guardrail is 20; pace to 26 for margin
PROBE_BUY = int(0.015 * SOL)   # above the 0.01 SOL round-trip minimum
PROBE_GAP_SLOTS = 150

FEE_BPS = 125                  # protocol 95 + creator 30, for value estimates


class Book:
    """Per-coin tape and position bookkeeping."""

    __slots__ = (
        "created_slot", "creator", "creator_sold", "trades", "last_trade_slot",
        "entries", "cooldown_until", "entry_slot", "committed", "adds",
        "last_buy_slot", "last_buy_price", "peak_gain", "exiting", "is_probe",
    )

    def __init__(self):
        self.created_slot = None
        self.creator = None
        self.creator_sold = False
        self.trades = []          # (slot, is_buy, sol_lamports, user, price)
        self.last_trade_slot = -1
        self.entries = 0
        self.cooldown_until = -1
        self.entry_slot = -1
        self.committed = 0        # lamports sent on buys for the open position
        self.adds = 0
        self.last_buy_slot = -10**9
        self.last_buy_price = 0.0
        self.peak_gain = 0.0
        self.exiting = False
        self.is_probe = False


books = {}
bought_coins = set()              # distinct mints with a filled buy (guardrail count)
first_slot = None
last_probe_slot = -10**9
peak_equity = None


def book(mint):
    b = books.get(mint)
    if b is None:
        b = Book()
        books[mint] = b
    return b


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def liquidation_value(curve, tokens):
    """Lamports selling `tokens` would pay now, curve fees deducted, capped at real reserve."""
    if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    q = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    if q > curve.real_quote_reserves:
        q = curve.real_quote_reserves
    return q - (q * FEE_BPS + 9999) // 10_000


def window_stats(b, now):
    """Tape aggregates over the last WINDOW slots, or None if the tape is thin."""
    from_slot = now - WINDOW
    buy_sol = sell_sol = 0
    buys = 0
    by_user = {}
    start_price = None
    high = 0.0
    last_price = 0.0
    biggest_sell = 0
    for slot, is_buy, sol, user, price in b.trades:
        if slot <= from_slot:
            start_price = price
            continue
        if start_price is None:
            start_price = price
        last_price = price
        if price > high:
            high = price
        if is_buy:
            buy_sol += sol
            buys += 1
            by_user[user] = by_user.get(user, 0) + sol
        else:
            sell_sol += sol
            if sol > biggest_sell:
                biggest_sell = sol
    if start_price is None or start_price <= 0 or last_price <= 0:
        return None
    return {
        "buy_sol": buy_sol,
        "sell_sol": sell_sol,
        "net": buy_sol - sell_sol,
        "buys": buys,
        "buyers": len(by_user),
        "max_buyer_share": (max(by_user.values()) / buy_sol) if buy_sol else 1.0,
        "price_up": last_price / start_price - 1.0,
        "near_high": last_price / high if high > 0 else 0.0,
        "biggest_sell": biggest_sell,
        "last_price": last_price,
    }


def entry_signal(b, curve, now):
    """Score for a fresh entry, or None. Higher is stronger flow per unit of reserve."""
    if curve is None or curve.complete or b.creator_sold:
        return None
    if b.created_slot is None or now - b.created_slot < MIN_AGE_SLOTS:
        return None
    rq = curve.real_quote_reserves
    if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
        return None
    if b.entries >= MAX_ENTRIES_PER_MINT or now < b.cooldown_until:
        return None
    if now - b.last_trade_slot > 10:
        return None
    s = window_stats(b, now)
    if s is None:
        return None
    if s["net"] < MIN_NET_FLOW or s["buys"] < MIN_BUYS or s["buyers"] < MIN_BUYERS:
        return None
    if s["max_buyer_share"] > MAX_BUYER_SHARE:
        return None
    if s["buy_sol"] <= 0 or s["sell_sol"] > MAX_SELL_RATIO * s["buy_sol"]:
        return None
    if not (MIN_PRICE_UP <= s["price_up"] <= MAX_PRICE_UP):
        return None
    if s["near_high"] < NEAR_HIGH:
        return None
    if s["biggest_sell"] > MAX_SINGLE_SELL_RQ * rq:
        return None
    return s["net"] / (rq ** 0.5) + s["buyers"] * 1000.0


def probe_candidate(state, now, pending_mints):
    """A liquid, calm, never-traded coin for a guardrail probe round trip."""
    best = None
    best_rq = -1
    for mint, curve in state.curves.items():
        if mint in bought_coins or mint in pending_mints or mint in state.positions:
            continue
        b = books.get(mint)
        if b is None or b.creator_sold or b.entries > 0:
            continue
        rq = curve.real_quote_reserves
        if curve.complete or rq < MIN_REAL_SOL or rq > 80 * SOL:
            continue
        if now - b.last_trade_slot > 20:
            continue
        s = window_stats(b, now)
        if s is not None and not (-0.15 <= s["price_up"] <= 0.25):
            continue  # not into a vertical move, not into a collapse
        if rq > best_rq or (rq == best_rq and (best is None or mint < best)):
            best, best_rq = mint, rq
    return best


def on_batch(state, batch):
    global first_slot, last_probe_slot, peak_equity
    now = batch["slot"]
    if first_slot is None:
        first_slot = now
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()

    # --- fold this batch's events into the tapes -----------------------------
    touched = []
    big_sell_now = set()
    creator_sell_now = set()
    for e in batch["events"]:
        mint = e["mint"]
        b = book(mint)
        kind = e["event"]
        if kind == "CreateEvent":
            b.created_slot = e["slot"]
            b.creator = e.get("creator") or e.get("user")
        elif kind == "TradeEvent":
            vt = int(e["virtual_token_reserves"])
            price = int(e["virtual_quote_reserves"]) / vt if vt > 0 else 0.0
            sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            b.trades.append((e["slot"], bool(e["is_buy"]), sol, e.get("user"), price))
            if len(b.trades) > 400:
                del b.trades[: len(b.trades) - 400]
            b.last_trade_slot = e["slot"]
            if mint not in touched:
                touched.append(mint)
            if not e["is_buy"]:
                if b.creator is not None and e.get("user") == b.creator:
                    b.creator_sold = True
                    creator_sell_now.add(mint)
                curve = state.curves.get(mint)
                if curve is not None and sol > BIG_SELL_RQ * max(curve.real_quote_reserves, 1):
                    big_sell_now.add(mint)

    # --- fold fills -----------------------------------------------------------
    for f in batch["fills"]:
        b = books.get(f["mint"])
        if b is None:
            continue
        if f["side"] == "buy" and f["status"] == "filled":
            bought_coins.add(f["mint"])
        if f["side"] == "sell":
            b.exiting = False
            if f["mint"] not in state.positions:
                b.committed = 0
                b.adds = 0
                b.entry_slot = -1
                b.peak_gain = 0.0
                b.is_probe = False
                b.cooldown_until = now + COOLDOWN_SLOTS
        elif f["status"] != "filled" and f["mint"] not in state.positions:
            if not any(p.order["mint"] == f["mint"] for p in state.pending.values()):
                b.committed = 0
                b.adds = 0
                b.entry_slot = -1
                b.is_probe = False

    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = []
    free = state.free_cash_lamports()

    # --- equity / drawdown guard ---------------------------------------------
    equity = state.cash + sum(
        liquidation_value(state.curves.get(m), h.token_amount)
        for m, h in state.positions.items()
    )
    if peak_equity is None or equity > peak_equity:
        peak_equity = equity
    drawdown = 1.0 - equity / peak_equity if peak_equity > 0 else 0.0
    size_scale = 0.5 if drawdown >= HALF_SIZE_DD else 1.0
    entries_open = drawdown < STOP_ENTRY_DD

    exposure = sum(book(m).committed for m in state.positions) + sum(
        int(p.order["quote_lamports"]) for p in state.pending.values() if p.order["side"] == "buy"
    )

    # --- exits and adds on held positions (sorted: deterministic) -------------
    for mint in sorted(state.positions):
        if len(orders) >= max_orders:
            break
        holding = state.positions[mint]
        b = book(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete or b.exiting or mint in pending_mints:
            continue
        if b.entry_slot < 0:
            b.entry_slot = now
        value = liquidation_value(curve, holding.token_amount)
        gain = value / holding.cost_lamports - 1.0 if holding.cost_lamports > 0 else 0.0
        if gain > b.peak_gain:
            b.peak_gain = gain
        held_slots = now - b.entry_slot
        s = window_stats(b, now)
        exit_now = (
            b.is_probe  # probes sell as soon as they land
            or mint in creator_sell_now
            or mint in big_sell_now
            or gain <= STOP_LOSS
            or gain >= TAKE_PROFIT
            or (b.peak_gain >= TRAIL_ARM and gain <= (1.0 + b.peak_gain) * (1.0 - TRAIL_DROP) - 1.0)
            or held_slots >= MAX_HOLD_SLOTS
            or now - b.last_trade_slot >= STALE_SLOTS
            or (gain < 0 and s is not None and s["net"] < -FLOW_EXIT)
        )
        if exit_now:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            b.exiting = True
            pending_mints.add(mint)
            continue
        # Add into strength only.
        if (
            entries_open and not b.is_probe and b.adds < MAX_ADDS
            and now - b.last_buy_slot >= ADD_DELAY_SLOTS
            and b.committed < MAX_POSITION
        ):
            price = price_of(curve)
            amount = min(int(ADD_BUY * size_scale), state.max_buy_lamports(mint),
                         MAX_POSITION - b.committed)
            if (
                amount >= MIN_BUY
                and price >= 0.98 * b.last_buy_price
                and s is not None and s["net"] > 0
                and exposure + amount <= MAX_EXPOSURE
                and free >= amount + tx
            ):
                orders.append({
                    "side": "buy", "mint": mint, "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                b.committed += amount
                b.adds += 1
                b.last_buy_slot = now
                b.last_buy_price = price
                free -= amount + tx
                exposure += amount
                pending_mints.add(mint)

    # --- guardrail pacing probe ------------------------------------------------
    elapsed = now - first_slot
    pace_target = TARGET_COINS * min(1.0, elapsed / (WINDOW_SLOTS * 0.85))
    probe_open = any(book(m).is_probe for m in state.positions) or any(
        book(p.order["mint"]).is_probe for p in state.pending.values() if p.order["side"] == "buy"
    )
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if (
        len(bought_coins) < pace_target - 1.5  # only when genuinely behind pace
        and not probe_open
        and now - last_probe_slot >= PROBE_GAP_SLOTS
        and slots_free > 0
        and len(orders) < max_orders
        and free >= PROBE_BUY + tx
    ):
        mint = probe_candidate(state, now, pending_mints)
        if mint is not None and state.max_buy_lamports(mint) >= PROBE_BUY:
            b = book(mint)
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": PROBE_BUY,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            b.is_probe = True
            b.committed = PROBE_BUY
            b.entry_slot = now
            b.last_buy_slot = now
            b.last_buy_price = price_of(state.curves.get(mint))
            last_probe_slot = now
            free -= PROBE_BUY + tx
            slots_free -= 1
            pending_mints.add(mint)

    # --- new momentum entries ---------------------------------------------------
    if entries_open:
        scored = []
        for mint in touched:
            if mint in state.positions or mint in pending_mints:
                continue
            score = entry_signal(book(mint), state.curves.get(mint), now)
            if score is not None:
                scored.append((score, mint))
        scored.sort(key=lambda t: (-t[0], t[1]))
        new_entries = 0
        for _score, mint in scored:
            if new_entries >= MAX_NEW_PER_BATCH or len(orders) >= max_orders or slots_free <= 0:
                break
            b = book(mint)
            amount = min(int(FIRST_BUY * size_scale), state.max_buy_lamports(mint))
            if amount < MIN_BUY or exposure + amount > MAX_EXPOSURE or free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            b.entries += 1
            b.committed = amount
            b.adds = 0
            b.entry_slot = now
            b.peak_gain = 0.0
            b.is_probe = False
            b.last_buy_slot = now
            b.last_buy_price = price_of(state.curves.get(mint))
            free -= amount + tx
            exposure += amount
            slots_free -= 1
            new_entries += 1
            pending_mints.add(mint)

    # --- bound memory: forget long-dead, unheld coins ---------------------------
    if state.seq % 500 == 499:
        dead = [
            m for m, b in books.items()
            if m not in state.positions and m not in pending_mints
            and now - b.last_trade_slot > 3000 and b.committed == 0
        ]
        for m in dead:
            del books[m]
            state.curves.pop(m, None)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
