#!/usr/bin/env python3
"""Sharpest sprint bot B: washed-out coins, patient exits.

Speaks agent-fun/replay/v2 over stdio. The harness sends hello, then
batch lines carrying events, marks, fills and the account; each batch
gets exactly one reply line with the orders chosen for that slot.
Dev grading on the sibling sprint showed chasing hot buy flow bleeds
fees, so this desk only buys coins trading well under their first
print once buyers are coming back, and otherwise works the most
liquid names in small size to keep the round-trip bar covered.
"""
import json
import sys
from collections import deque

SOL = 1_000_000_000
SIZE = int(0.05 * SOL)
BAR_SIZE = int(0.04 * SOL)
SLOTS = 5
PROFIT_AT = 1.25
LOSS_AT = 0.88
TRAIL_ON = 1.08
TRAIL_OFF = 0.94
MAX_HOLD = 900
WINDOW = 90
REST = 300


class Token:
    __slots__ = ("mint", "born", "open_price", "price", "reserve",
                 "tape", "buyers", "prints", "graduated")

    def __init__(self, mint, born, price, reserve):
        self.mint = mint
        self.born = born
        self.open_price = price
        self.price = price
        self.reserve = reserve
        self.tape = deque()
        self.buyers = {}
        self.prints = 0
        self.graduated = False

    def print_trade(self, when, sol, is_buy, user, price, reserve):
        self.price = price
        self.reserve = reserve
        self.prints += 1
        self.tape.append((when, sol if is_buy else -sol))
        if is_buy:
            self.buyers[user] = when
        while self.tape and when - self.tape[0][0] > WINDOW:
            self.tape.popleft()

    def tape_sums(self, when):
        inflow = 0.0
        outflow = 0.0
        for stamp, amount in self.tape:
            if when - stamp > WINDOW:
                continue
            if amount > 0:
                inflow += amount
            else:
                outflow -= amount
        return inflow, outflow

    def active_buyers(self, when):
        return sum(1 for stamp in self.buyers.values()
                   if when - stamp <= WINDOW)


class Trader:
    def __init__(self):
        self.tokens = {}
        self.positions = {}
        self.waiting_buy = set()
        self.waiting_sell = set()
        self.last_exit = {}
        self.done_coins = set()
        self.serial = 0
        self.clock_start = None
        self.cash = 10 * SOL

    def tag(self, prefix):
        self.serial += 1
        return "%s-%d" % (prefix, self.serial)

    def token(self, mint, when, price, reserve):
        found = self.tokens.get(mint)
        if found is None:
            found = Token(mint, when, price, reserve)
            self.tokens[mint] = found
        elif found.born == 0 and when:
            found.born = when
            found.open_price = price
        return found

    def absorb(self, batch):
        when = None
        for event in batch.get("events", []):
            stamp = event.get("timestamp")
            if stamp is not None:
                when = int(stamp)
            kind = event.get("event")
            if kind == "CreateEvent":
                vt = int(event["virtual_token_reserves"])
                vs = int(event["virtual_sol_reserves"])
                if vt > 0:
                    self.token(event["mint"], when or 0, vs / vt, 0.0)
            elif kind == "TradeEvent":
                vt = int(event["virtual_token_reserves"])
                vs = int(event["virtual_sol_reserves"])
                if vt <= 0:
                    continue
                reserve = int(event["real_sol_reserves"]) / SOL
                token = self.token(event["mint"], when or 0, vs / vt, reserve)
                token.print_trade(
                    when or 0,
                    int(event["sol_amount"]) / SOL,
                    bool(event["is_buy"]),
                    event.get("user", ""),
                    vs / vt,
                    reserve,
                )
            elif kind == "CompleteEvent":
                token = self.tokens.get(event["mint"])
                if token is not None:
                    token.graduated = True
        for mark in batch.get("marks", []):
            vt = int(mark["virtual_token_reserves"])
            vq = int(mark["virtual_quote_reserves"])
            if vt <= 0:
                continue
            reserve = int(mark["real_quote_reserves"]) / SOL
            token = self.token(mark["mint"], when or 0, vq / vt, reserve)
            token.price = vq / vt
            token.reserve = reserve
        return when

    def reconcile(self, batch, when):
        account = batch.get("account") or {}
        self.cash = int(account.get("cash_lamports", self.cash))
        live = set()
        for row in account.get("positions", []):
            mint = row["mint"]
            tokens = int(row["token_amount"])
            cost = int(row["cost_lamports"])
            if tokens <= 0:
                continue
            live.add(mint)
            basis = cost / tokens
            token = self.tokens.get(mint)
            spot = token.price if token else basis
            if mint in self.positions:
                self.positions[mint]["tokens"] = tokens
                if basis > 0:
                    self.positions[mint]["basis"] = basis
                self.positions[mint]["high"] = max(
                    self.positions[mint]["high"], spot)
            else:
                self.positions[mint] = {
                    "basis": basis or spot,
                    "high": spot,
                    "opened": when or 0,
                    "tokens": tokens,
                }
            self.waiting_buy.discard(mint)
        for mint in list(self.positions):
            if mint not in live and mint not in self.waiting_buy:
                del self.positions[mint]
        for fill in batch.get("fills", []):
            mint = fill.get("mint")
            if fill.get("status") == "filled" and fill.get("side") == "sell":
                self.done_coins.add(mint)
                self.last_exit[mint] = when or 0
                self.positions.pop(mint, None)
            if fill.get("side") == "buy":
                self.waiting_buy.discard(mint)
            if fill.get("side") == "sell":
                self.waiting_sell.discard(mint)

    def sells(self, when):
        orders = []
        for mint, position in list(self.positions.items()):
            if mint in self.waiting_sell:
                continue
            token = self.tokens.get(mint)
            if token is None or position["basis"] <= 0:
                continue
            move = token.price / position["basis"]
            best = position["high"] / position["basis"]
            held_for = when - position["opened"] if when else 0
            inflow, outflow = token.tape_sums(when or 0)
            why = None
            if token.graduated:
                why = "done"
            elif move >= PROFIT_AT:
                why = "gain"
            elif move <= LOSS_AT:
                why = "loss"
            elif best >= TRAIL_ON and token.price <= position["high"] * TRAIL_OFF:
                why = "trail"
            elif held_for >= MAX_HOLD:
                why = "stale"
            elif held_for >= 60 and outflow > inflow * 1.8 and outflow > 0.4:
                why = "flip"
            if why:
                orders.append({
                    "side": "sell",
                    "client_id": self.tag("s-" + why),
                    "mint": mint,
                    "token_amount": str(position["tokens"]),
                    "max_slippage_bps": 900,
                })
                self.waiting_sell.add(mint)
        return orders

    def appeal(self, token, when):
        age = when - token.born
        if token.graduated or age < 45 or age > 9000:
            return -1.0
        if token.mint in self.positions or token.mint in self.waiting_buy:
            return -1.0
        if when - self.last_exit.get(token.mint, -10 ** 9) < REST:
            return -1.0
        if token.reserve < 3.5 or token.reserve > 65.0:
            return -1.0
        if token.open_price <= 0:
            return -1.0
        relative = token.price / token.open_price
        if relative < 0.40 or relative > 0.95:
            return -1.0
        inflow, outflow = token.tape_sums(when)
        if inflow < 0.30 or inflow < outflow * 1.1:
            return -1.0
        if token.active_buyers(when) < 3 or token.prints < 5:
            return -1.0
        return inflow / (1.0 + outflow) * (1.0 - relative)

    def buys(self, when, room):
        orders = []
        ranked = []
        for token in self.tokens.values():
            value = self.appeal(token, when)
            if value > 0:
                ranked.append((value, token))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        for _value, token in ranked[:room]:
            size = min(SIZE, int(token.reserve * SOL * 0.008))
            if size < BAR_SIZE or size > self.cash - SOL // 5:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.tag("b"),
                "mint": token.mint,
                "quote_lamports": str(size),
                "max_slippage_bps": 700,
            })
            self.waiting_buy.add(token.mint)
            self.cash -= size
        return orders

    def bar_buys(self, when, room):
        # The guardrail bar: round trips of 0.01 SOL on 20 coins.
        if self.clock_start is None or when - self.clock_start < 7200:
            return []
        if len(self.done_coins) + len(self.positions) >= 22:
            return []
        orders = []
        liquid = [t for t in self.tokens.values()
                  if not t.graduated and t.reserve >= 8.0
                  and t.mint not in self.positions
                  and t.mint not in self.waiting_buy
                  and t.mint not in self.done_coins]
        liquid.sort(key=lambda t: t.reserve, reverse=True)
        for token in liquid[:room]:
            orders.append({
                "side": "buy",
                "client_id": self.tag("bar"),
                "mint": token.mint,
                "quote_lamports": str(BAR_SIZE),
                "max_slippage_bps": 600,
            })
            self.waiting_buy.add(token.mint)
        return orders

    def act(self, batch):
        when = self.absorb(batch)
        if when is None:
            when = self.clock_start or 0
        if self.clock_start is None:
            self.clock_start = when
        self.reconcile(batch, when)
        orders = self.sells(when)
        room = max(0, SLOTS - len(self.positions) - len(self.waiting_buy))
        if room and len(orders) < 12:
            orders += self.buys(when, room)
            spent = sum(1 for order in orders if order["side"] == "buy")
            if spent < room:
                orders += self.bar_buys(when, room - spent)
        return orders[:16]


def run():
    trader = Trader()
    sink = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            capital = (message.get("capital") or {}).get("lamports")
            if capital:
                trader.cash = int(capital)
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        try:
            orders = trader.act(message)
        except Exception:
            orders = []
        sink.write(json.dumps(
            {"type": "reply", "seq": message.get("seq", 0),
             "orders": orders},
            separators=(",", ":")) + "\n")
        sink.flush()


if __name__ == "__main__":
    run()
