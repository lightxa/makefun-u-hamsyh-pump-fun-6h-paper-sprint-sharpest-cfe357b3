"""Sharpest launch-momentum bot for the Pump.fun 6h paper sprint (agent-fun/replay/v2).

Two sleeves share one 10 SOL paper account, at most five open positions:

CORE (where the money is made). A coin that pulls at least 19 SOL of real
reserve into its bonding curve within its first 10 slots, from at least five
distinct non-creator buyers, with almost no selling against the flow
(sells at most 10% of buys), a creator who has not sold and whose own
create-slot buy was at most 2.5 SOL, is showing the strongest launch demand
this market produces. The bot buys the largest size the harness allows
(1% of real reserve, so roughly 0.20-0.30 SOL), then adds one more tranche
of the same size at least two slots later if the price is at or above the
first decision price and the creator still has not sold. Exits are
mechanical: take profit at +20% over all-in cost, stop loss at -9%,
a hard time stop 10 slots after the fill, or immediately if the creator
sells. One entry per coin, ever; no averaging down, no re-entry.

PROBES (guardrail insurance, kept tiny). Qualifying needs round trips of at
least 0.01 SOL on at least 20 distinct coins, and core launches are rare
(a handful per 6 hours), so the bot also places 0.012 SOL probes on young
coins that show live buy flow, paced by elapsed time so roughly 26
distinct coins are attempted by hour five. Probes never take the last two
position slots (those stay free for core launches), at most two probes are
open at once, and they exit at +10%, -7%, after 8 slots, or on a creator
sell. A probe that goes nowhere costs about the round-trip fees on
0.012 SOL; the sleeve exists so a quiet window cannot disqualify the core.

Everything is a pure function of the batches received: no clock, no
network, no randomness. Prices are the curve ratio virtual_quote /
virtual_token; position value is what selling the whole holding against
the latest reserves would pay after the 125 bps curve fee, minus tx fee.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000
CURVE_FEE_BPS = 125  # 95 protocol + 30 creator

P = {
    # core entry
    "core_min_rq": 19 * SOL,
    "core_max_rq": 30 * SOL,
    "core_max_age": 10,          # slots since create
    "core_min_buyers": 5,        # distinct non-creator buyers
    "core_max_dev_buy": 25 * SOL // 10,
    "core_max_sell_ratio_bps": 1_000,   # sells <= 10% of buys
    "core_stake": 1 * SOL,       # still capped at 1% of real reserve
    "core_buy_slip_bps": 2_000,
    # core add: one tranche, price at/above first decision, creator unsold
    "add_delay": 2,
    "add_stake": 1 * SOL,
    # core exit
    "core_tp_bps": 2_000,
    "core_sl_bps": 900,
    "core_max_hold": 10,         # slots after the fill
    # probes
    "probe_stake": 12 * SOL // 1_000,   # 0.012 SOL, above the 0.01 floor
    "probe_min_age": 3,
    "probe_max_age": 240,
    "probe_min_rq": 3 * SOL,
    "probe_max_rq": 70 * SOL,
    "probe_min_buyers": 8,
    "probe_max_sell_ratio_bps": 2_500,
    "probe_flow_window": 20,     # slots
    "probe_min_flow": SOL // 2,  # net bought over the flow window
    "probe_tp_bps": 1_000,
    "probe_sl_bps": 700,
    "probe_max_hold": 8,
    "probe_max_open": 2,
    # pacing: distinct coins attempted grows with elapsed wall time so the
    # 20-coin guardrail is met inside a 6-hour final window with buffer.
    "pace_base": 6,
    "pace_per_hour": 4,
    "pace_cap": 26,
    "min_buy": SOL // 200,       # 0.005 SOL: below this the tx fee dominates
}


class Coin:
    __slots__ = (
        "mint", "created", "creator", "dev_buy", "buyers", "bought",
        "sold_others", "dev_sold", "last_trade_slot", "recent",
        "buys_sent", "kind", "last_buy_slot", "last_buy_vq", "last_buy_vt",
        "done",
    )

    def __init__(self, mint, created, creator):
        self.mint = mint
        self.created = created
        self.creator = creator
        self.dev_buy = 0
        self.buyers = set()
        self.bought = 0
        self.sold_others = 0
        self.dev_sold = False
        self.last_trade_slot = created
        self.recent = []        # (slot, signed lamports) inside flow window
        self.buys_sent = 0
        self.kind = None        # "core" or "probe" once bought
        self.last_buy_slot = -10**9
        self.last_buy_vq = 0
        self.last_buy_vt = 1
        self.done = False


class Held:
    __slots__ = ("opened_slot", "tx_paid", "dev_sold_at_open")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.dev_sold_at_open = dev_sold_at_open


coins = {}
held = {}
selling = set()
counted = set()       # mints with a filled buy of at least 0.01 SOL
first_time = None
now_time = 0


def sell_value(tokens, vq, vt):
    """Lamports selling `tokens` against (vq, vt) pays after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = tokens * vq // (vt + tokens)
    return q - (q * CURVE_FEE_BPS + BPS - 1) // BPS


def read_events(batch):
    for e in batch["events"]:
        kind = e["event"]
        if kind == "CreateEvent":
            coins[e["mint"]] = Coin(e["mint"], e["slot"], e["creator"])
        elif kind == "TradeEvent":
            c = coins.get(e["mint"])
            if c is None:
                continue
            sol = int(e["sol_amount"])
            c.last_trade_slot = e["slot"]
            c.recent.append((e["slot"], sol if e["is_buy"] else -sol))
            is_dev = e["user"] == c.creator
            if e["is_buy"]:
                c.bought += sol
                if is_dev:
                    if e["slot"] == c.created:
                        c.dev_buy += sol
                else:
                    c.buyers.add(e["user"])
            elif is_dev:
                c.dev_sold = True
            else:
                c.sold_others += sol
        else:  # CompleteEvent
            c = coins.get(e["mint"])
            if c is not None:
                c.done = True


def recent_flow(c, slot):
    """Net lamports bought over the probe flow window ending at `slot`."""
    cutoff = slot - P["probe_flow_window"]
    drop = 0
    while drop < len(c.recent) and c.recent[drop][0] <= cutoff:
        drop += 1
    if drop:
        del c.recent[:drop]
    return sum(v for _, v in c.recent)


def has_pending(state, mint, side):
    for p in state.pending.values():
        if p.order["mint"] == mint and p.order["side"] == side:
            return True
    return False


def on_batch(state, batch):
    global first_time, now_time
    read_events(batch)
    for e in batch["events"]:
        t = e.get("block_time")
        if t is None:
            continue
        if first_time is None:
            first_time = t
        if t > now_time:
            now_time = t

    orders = []
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    max_open = state.hello["caps"]["max_open_positions"]
    tx = state.tx_fee_lamports()
    marks = {m["mint"]: (int(m["virtual_quote_reserves"]),
                         int(m["virtual_token_reserves"]))
             for m in batch["marks"]}

    for f in batch["fills"]:
        if f["client_id"].startswith("_"):  # harness close (complete/flatten)
            held.pop(f["mint"], None)
            selling.discard(f["mint"])
            continue
        h = held.get(f["mint"])
        if f["status"] != "rejected" and h is not None:
            h.tx_paid += int(f["tx_fee_lamports"])
        if f["side"] == "buy" and f["status"] == "filled":
            if int(f["quote_lamports"]) >= SOL // 100:
                counted.add(f["mint"])
            if h is None:
                c = coins.get(f["mint"])
                held[f["mint"]] = Held(f["slot"], int(f["tx_fee_lamports"]),
                                       bool(c and c.dev_sold))
    for mint in list(selling):
        if not has_pending(state, mint, "sell"):
            selling.discard(mint)
    for mint in list(held):
        if (mint not in state.positions and mint not in selling
                and not has_pending(state, mint, "buy")):
            del held[mint]

    # ---- exits first -------------------------------------------------
    for mint, pos in state.positions.items():
        if len(orders) >= cap_orders:
            break
        if mint in selling:
            continue
        c = coins.get(mint)
        h = held.get(mint)
        if h is None:
            h = Held(state.slot, tx, bool(c and c.dev_sold))
            held[mint] = h
        mk = marks.get(mint)
        if mk is None:
            curve = state.curves.get(mint)
            if curve is None:
                continue
            mk = (curve.virtual_quote_reserves, curve.virtual_token_reserves)
        value = sell_value(pos.token_amount, mk[0], mk[1]) - tx
        basis = pos.cost_lamports + h.tx_paid
        probe = c is not None and c.kind == "probe"
        tp = P["probe_tp_bps"] if probe else P["core_tp_bps"]
        sl = P["probe_sl_bps"] if probe else P["core_sl_bps"]
        max_hold = P["probe_max_hold"] if probe else P["core_max_hold"]
        exit_now = state.slot - h.opened_slot >= max_hold
        if basis > 0:
            if value * BPS >= basis * (BPS + tp):
                exit_now = True
            if value * BPS <= basis * (BPS - sl):
                exit_now = True
        if c is not None and c.dev_sold and not h.dev_sold_at_open:
            exit_now = True
        if not exit_now:
            continue
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": BPS})
        selling.add(mint)
        if c is not None:
            c.done = True

    free = state.free_cash_lamports() - tx * len(orders)
    open_count = state.committed_position_count()

    def send_buy(c, amount, kind):
        nonlocal free, open_count
        orders.append({"side": "buy", "mint": c.mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": P["core_buy_slip_bps"]})
        free -= amount + tx
        if c.buys_sent == 0:
            open_count += 1
        c.buys_sent += 1
        c.kind = kind
        curve = state.curves[c.mint]
        c.last_buy_slot = state.slot
        c.last_buy_vq = curve.virtual_quote_reserves
        c.last_buy_vt = curve.virtual_token_reserves

    # ---- core adds and entries ---------------------------------------
    for c in coins.values():
        if len(orders) >= cap_orders:
            break
        if c.done:
            continue
        curve = state.curves.get(c.mint)
        if curve is None or curve.complete:
            continue
        age = state.slot - c.created
        if c.buys_sent > 0:
            if c.kind == "probe" and c.buys_sent == 1:
                # A probe coin that turns into a core launch gets upgraded
                # with one core-size tranche instead of being left tiny.
                rq = curve.real_quote_reserves
                if (age <= P["core_max_age"] and not c.dev_sold
                        and P["core_min_rq"] <= rq <= P["core_max_rq"]
                        and c.dev_buy <= P["core_max_dev_buy"]
                        and len(c.buyers) >= P["core_min_buyers"]
                        and not (c.bought > 0 and c.sold_others * BPS
                                 > c.bought * P["core_max_sell_ratio_bps"])
                        and c.mint in state.positions
                        and c.mint not in selling
                        and not has_pending(state, c.mint, "buy")):
                    amount = min(P["add_stake"],
                                 state.max_buy_lamports(c.mint))
                    if amount >= P["min_buy"] and free >= amount + tx:
                        send_buy(c, amount, "core")
                continue
            # One add tranche on a core position that is holding its price.
            if c.kind != "core" or c.buys_sent > 1:
                continue
            if c.mint not in state.positions or c.mint in selling:
                continue
            if has_pending(state, c.mint, "buy") or c.dev_sold:
                continue
            if state.slot - c.last_buy_slot < P["add_delay"]:
                continue
            vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
            if vq * c.last_buy_vt < c.last_buy_vq * vt:
                continue  # price below the first decision price
            amount = min(P["add_stake"], state.max_buy_lamports(c.mint))
            if amount < P["min_buy"] or free < amount + tx:
                continue
            send_buy(c, amount, "core")
            continue
        if age > P["core_max_age"]:
            continue
        if open_count >= max_open or c.dev_sold:
            continue
        rq = curve.real_quote_reserves
        if rq < P["core_min_rq"] or rq > P["core_max_rq"]:
            continue
        if c.dev_buy > P["core_max_dev_buy"]:
            continue
        if len(c.buyers) < P["core_min_buyers"]:
            continue
        if c.bought > 0 and (c.sold_others * BPS
                             > c.bought * P["core_max_sell_ratio_bps"]):
            continue
        amount = min(P["core_stake"], state.max_buy_lamports(c.mint))
        if amount < P["min_buy"] or free < amount + tx:
            continue
        send_buy(c, amount, "core")

    # ---- probes: pace distinct coins toward the guardrail ------------
    if first_time is not None and len(orders) < cap_orders:
        elapsed_h = max(0, now_time - first_time) / 3600.0
        target = min(P["pace_cap"],
                     P["pace_base"] + int(elapsed_h * P["pace_per_hour"]))
        attempted = len(counted)
        probes_open = 0
        for c in coins.values():
            if c.kind == "probe" and (c.mint in state.positions
                                      or has_pending(state, c.mint, "buy")):
                probes_open += 1
            if c.buys_sent > 0 and c.mint not in counted:
                attempted += 1  # in flight or failed: pacing counts the try
        for c in coins.values():
            if len(orders) >= cap_orders or attempted >= target:
                break
            if probes_open >= P["probe_max_open"]:
                break
            if open_count >= max_open - 2:
                break  # keep two slots free for core launches
            if c.done or c.buys_sent > 0 or c.dev_sold:
                continue
            age = state.slot - c.created
            if age < P["probe_min_age"] or age > P["probe_max_age"]:
                continue
            curve = state.curves.get(c.mint)
            if curve is None or curve.complete:
                continue
            rq = curve.real_quote_reserves
            if rq < P["probe_min_rq"] or rq > P["probe_max_rq"]:
                continue
            if len(c.buyers) < P["probe_min_buyers"]:
                continue
            if c.bought > 0 and (c.sold_others * BPS
                                 > c.bought * P["probe_max_sell_ratio_bps"]):
                continue
            if recent_flow(c, state.slot) < P["probe_min_flow"]:
                continue
            amount = min(P["probe_stake"], state.max_buy_lamports(c.mint))
            if amount < SOL // 100 or free < amount + tx:
                continue
            send_buy(c, amount, "probe")
            attempted += 1
            probes_open += 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
