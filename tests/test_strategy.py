"""Synthetic-tick tests for the strategy in main.py (no harness needed).

Run: python3 tests/test_strategy.py   (from the repository root)
"""

import importlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "vendor"))

import makefun_bot  # noqa: E402
import main  # noqa: E402

SOL = 1_000_000_000
MINT = "A" * 40
CREATOR = "B" * 40
VT = 1_000_000_000_000  # virtual token reserves; price = vq / VT


def hello():
    return {
        "type": "hello", "protocol": "agent-fun/replay/v2", "seed": "1",
        "capital": {"lamports": str(10 * SOL)},
        "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                 "max_orders_per_batch": 16, "shorts": False, "leverage": False},
        "latency_slots": 2,
        "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                 "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
                 "failed_tx_bps": 200},
    }


def create(slot=0, mint=MINT):
    return {"event": "CreateEvent", "mint": mint, "slot": slot, "creator": CREATOR,
            "user": CREATOR, "virtual_token_reserves": str(VT),
            "virtual_quote_reserves": str(40 * SOL), "real_token_reserves": str(VT // 2)}


def trade(slot, is_buy, sol, user, vq_sol, rq_sol=10.0, mint=MINT):
    return {"event": "TradeEvent", "mint": mint, "slot": slot, "is_buy": is_buy,
            "user": user, "sol_amount": str(int(sol * SOL)),
            "virtual_token_reserves": str(VT),
            "virtual_quote_reserves": str(int(vq_sol * SOL)),
            "real_token_reserves": str(VT // 2),
            "real_quote_reserves": str(int(rq_sol * SOL))}


def batch(seq, slot, events, positions=(), cash=10 * SOL, fills=()):
    return {"type": "batch", "seq": seq, "slot": slot, "events": events, "marks": [],
            "fills": list(fills),
            "account": {"cash_lamports": str(cash),
                        "positions": [{"mint": m, "token_amount": str(t),
                                       "cost_lamports": str(c)} for m, t, c in positions]}}


def run_batches(batches):
    importlib.reload(main)
    state = makefun_bot.BotState(hello())
    replies = []
    for b in batches:
        state.apply_batch(b)
        orders = main.on_batch(state, b)
        replies.append(state.to_orders(orders))  # validates wire format
        state.record_orders(replies[-1])
    return replies


def momentum_tape(end_vq=48.0, creator_sells=False):
    """Age-310 coin, 5 distinct buyers, net +0.9 SOL, price 40 -> end_vq (+20% default)."""
    events = [create()]
    replies = run_batches([batch(0, 0, events)])
    trades = [trade(260, True, 0.05, "C" * 40, 40.0)]
    users = ["D", "E", "F", "G", "H"]
    for i, u in enumerate(users):
        vq = 40.0 + (end_vq - 40.0) * (i + 1) / len(users)
        trades.append(trade(280 + i * 6, True, 0.2, u * 40, vq))
    trades.append(trade(308, False, 0.1, "J" * 40, end_vq))
    if creator_sells:
        trades.append(trade(309, False, 0.05, CREATOR, end_vq))
    return trades


def test_momentum_entry():
    trades = momentum_tape()
    importlib.reload(main)
    state = makefun_bot.BotState(hello())
    b0 = batch(0, 0, [create()])
    state.apply_batch(b0)
    assert main.on_batch(state, b0) == []
    b1 = batch(1, 310, trades)
    state.apply_batch(b1)
    orders = main.on_batch(state, b1)
    assert len(orders) == 1 and orders[0]["side"] == "buy", orders
    assert orders[0]["quote_lamports"] == int(0.10 * SOL), orders  # capped at 1% of 10 SOL
    state.to_orders(orders)


def test_no_chasing_vertical():
    trades = momentum_tape(end_vq=120.0)  # +200% inside the window
    replies = run_batches([batch(0, 0, [create()]), batch(1, 310, trades)])
    assert replies[1] == [], replies


def test_creator_sold_blocks_entry():
    trades = momentum_tape(creator_sells=True)
    replies = run_batches([batch(0, 0, [create()]), batch(1, 310, trades)])
    assert replies[1] == [], replies


def test_thin_liquidity_blocks_entry():
    trades = momentum_tape()
    for t in trades:
        t["real_quote_reserves"] = str(1 * SOL)  # below the 3 SOL floor
    replies = run_batches([batch(0, 0, [create()]), batch(1, 310, trades)])
    assert replies[1] == [], replies


def held_batch(vq_sol, slot=500):
    """Position costing 0.1 SOL; value ~0.1 SOL at vq=40, scales with vq."""
    tokens = 2_500_000_000
    events = [trade(slot, True, 0.01, "D" * 40, vq_sol)]
    return batch(1, slot, events, positions=[(MINT, tokens, int(0.1 * SOL))],
                 cash=int(9.9 * SOL))


def test_stop_loss_exit():
    importlib.reload(main)
    state = makefun_bot.BotState(hello())
    b0 = batch(0, 0, [create()])
    state.apply_batch(b0)
    main.on_batch(state, b0)
    main.book(MINT).entry_slot = 400
    main.book(MINT).committed = int(0.1 * SOL)
    b1 = held_batch(32.0)  # value ~0.08 SOL = -20% vs cost
    state.apply_batch(b1)
    orders = main.on_batch(state, b1)
    assert len(orders) == 1 and orders[0]["side"] == "sell", orders
    assert orders[0]["token_amount"] == 2_500_000_000


def test_take_profit_exit():
    importlib.reload(main)
    state = makefun_bot.BotState(hello())
    b0 = batch(0, 0, [create()])
    state.apply_batch(b0)
    main.on_batch(state, b0)
    main.book(MINT).entry_slot = 400
    main.book(MINT).committed = int(0.1 * SOL)
    b1 = held_batch(62.0)  # value ~0.155 SOL = +55% vs cost
    state.apply_batch(b1)
    orders = main.on_batch(state, b1)
    assert len(orders) == 1 and orders[0]["side"] == "sell", orders


def test_hold_when_flat():
    importlib.reload(main)
    state = makefun_bot.BotState(hello())
    b0 = batch(0, 0, [create()])
    state.apply_batch(b0)
    main.on_batch(state, b0)
    main.book(MINT).entry_slot = 400
    main.book(MINT).committed = int(0.1 * SOL)
    main.book(MINT).last_buy_slot = 495  # no add yet (delay), price flat
    main.book(MINT).last_buy_price = 40 * SOL / VT
    b1 = held_batch(40.0)
    state.apply_batch(b1)
    assert main.on_batch(state, b1) == []


def test_probe_when_behind_pace():
    # First batch at slot 0, then slot 20000 with a calm liquid coin and
    # zero coins bought: pace target ~11, so a 0.015 SOL probe must fire.
    trades = [trade(19990, True, 0.05, "D" * 40, 40.0),
              trade(19999, True, 0.05, "E" * 40, 40.5)]
    replies = run_batches([batch(0, 0, [create()]), batch(1, 20000, trades)])
    assert len(replies[1]) == 1, replies
    assert replies[1][0]["side"] == "buy"
    assert replies[1][0]["quote_lamports"] == str(int(0.015 * SOL))


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print(f"ok {name}")
    print(f"{len(tests)} tests passed")
