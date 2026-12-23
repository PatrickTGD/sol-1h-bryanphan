"""Solana 1-hour paper sprint bot: trend following with a trailing stop.

Speaks agent-fun/bars-replay/v1 on stdin/stdout: a hello line, then one batch
per hourly bar, answered with one reply of orders. Paper capital only; the
bot reads no clock, no environment, no network, and uses no randomness, so
two replays of the same bars produce identical orders.

Rules:
- Track closes per symbol. A symbol is in an uptrend when its 8-bar average
  close sits above its 24-bar average (with less history, above the average
  of what has arrived) and its latest close is above that long average.
- Every 12 bars, rank uptrending symbols by 24-bar return and hold the best
  four, each near 23% of equity. Held symbols that leave the uptrend set are
  sold whole; new leaders are bought with available cash.
- The first priced batch seeds four equal slices so a 72-bar final window is
  invested from the start instead of waiting a day for averages; the trend
  review then rotates that seed book into whatever is actually rising.
- Trailing stop: remember the highest close seen while a symbol is held;
  a close 10% under that peak sells the position on that bar. A position
  worth 12% under its cost is also sold, bounding drawdown.
- Order sizes respect cash, the per-symbol weight cap, the per-bar order
  cap, and the minimum notional; slippage is capped at 250 bps.
"""
import json
import sys

FAST = 8
SLOW = 24
HOLD_MAX = 4
TARGET_BPS = 2300
REVIEW_EVERY = 12
TRAIL = 0.90
HARD_STOP = 0.88
SLIP_BPS = 250


def average(values):
    return sum(values) / len(values) if values else 0.0


class TrendBot:
    def __init__(self, hello):
        self.hello = hello
        self.order_seq = 0
        self.history = {}
        self.last_bar = {}
        self.peak = {}
        self.started = False
        for entry in hello["symbols"]:
            self.history[entry["symbol"]] = []

    def next_id(self):
        self.order_seq += 1
        return "t%d" % self.order_seq

    def position_value(self, symbol, qty):
        bar = self.last_bar.get(symbol)
        if bar is None:
            return 0
        meta = next(s for s in self.hello["symbols"] if s["symbol"] == symbol)
        scale = 10 ** (meta["qty_scale"] + meta["price_scale"] - self.hello["capital"]["quote_scale"])
        return qty * int(bar["c"]) // scale

    def trend_score(self, symbol):
        closes = self.history[symbol]
        if len(closes) < 3:
            return None
        fast = average(closes[-FAST:])
        slow = average(closes[-SLOW:])
        if not (fast > slow and closes[-1] > slow):
            return None
        ref = closes[-25] if len(closes) > 24 else closes[0]
        return closes[-1] / ref - 1.0 if ref > 0 else None

    def on_batch(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.history:
                self.history[sym].append(float(bar["c"]))
                self.last_bar[sym] = bar
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        held = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                for p in account["positions"]}
        warmup = self.hello.get("warmup_bars", 0) or 0
        if batch["seq"] < warmup:
            return []
        caps = self.hello["caps"]
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        orders = []
        sold = set()

        for sym, (qty, cost) in held.items():
            closes = self.history.get(sym, [])
            if closes:
                self.peak[sym] = max(self.peak.get(sym, closes[-1]), closes[-1])
            trail_hit = closes and self.peak.get(sym, 0) > 0 and closes[-1] <= TRAIL * self.peak[sym]
            hard_hit = cost > 0 and self.position_value(sym, qty) <= HARD_STOP * cost
            if trail_hit or hard_hit:
                sold.add(sym)
        for sym in sorted(sold):
            if len(orders) < caps["max_orders_per_bar"]:
                orders.append({"side": "sell", "client_id": self.next_id(),
                               "symbol": sym, "qty": str(held[sym][0]),
                               "max_slippage_bps": SLIP_BPS})
                self.peak.pop(sym, None)

        if not self.started and not held:
            priced = [s["symbol"] for s in self.hello["symbols"] if s["symbol"] in self.last_bar]
            if priced:
                self.started = True
                count = min(HOLD_MAX, len(priced), caps["max_open_positions"])
                stake = min(cash // count, TARGET_BPS * equity // 10000)
                if stake >= min_notional:
                    for sym in priced[:count]:
                        orders.append({"side": "buy", "client_id": self.next_id(),
                                       "symbol": sym,
                                       "notional_quote_units": str(stake),
                                       "max_slippage_bps": SLIP_BPS})
                return orders

        if (batch["seq"] - warmup) % REVIEW_EVERY != 0:
            return orders

        ranked = []
        for sym in self.history:
            if sym in self.last_bar:
                score = self.trend_score(sym)
                if score is not None and score > 0:
                    ranked.append((score, sym))
        ranked.sort(key=lambda pair: (-pair[0], pair[1]))
        keep = [sym for _, sym in ranked[:HOLD_MAX]]
        keep_set = set(keep)

        for sym in sorted(held):
            if sym not in keep_set and sym not in sold and len(orders) < caps["max_orders_per_bar"]:
                orders.append({"side": "sell", "client_id": self.next_id(),
                               "symbol": sym, "qty": str(held[sym][0]),
                               "max_slippage_bps": SLIP_BPS})
                sold.add(sym)
                self.peak.pop(sym, None)

        target = TARGET_BPS * equity // 10000
        cap_value = caps["max_weight_bps"] * equity // 10000
        cash_left = cash
        slots = caps["max_open_positions"] - len([s for s in held if s not in sold])
        for sym in keep:
            if len(orders) >= caps["max_orders_per_bar"]:
                break
            current = 0
            if sym in held and sym not in sold:
                current = self.position_value(sym, held[sym][0])
            elif slots <= 0:
                continue
            spend = min(min(target, cap_value) - current, cash_left)
            if spend < min_notional:
                continue
            if current > 0 and spend < target // 4:
                continue
            orders.append({"side": "buy", "client_id": self.next_id(),
                           "symbol": sym, "notional_quote_units": str(spend),
                           "max_slippage_bps": SLIP_BPS})
            cash_left -= spend
            if sym not in held or sym in sold:
                slots -= 1
                self.peak.pop(sym, None)
        return orders


def run():
    bot = None
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        message = json.loads(raw)
        if message.get("type") == "hello":
            bot = TrendBot(message)
        elif message.get("type") == "batch":
            reply = {"type": "reply", "seq": message["seq"],
                     "orders": bot.on_batch(message) if bot else []}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif message.get("type") == "done":
            break


if __name__ == "__main__":
    run()
