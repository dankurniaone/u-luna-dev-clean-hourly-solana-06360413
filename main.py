"""Clean hourly Solana paper bot, defensive version.

Three days of hourly bars, long only, paper money. The bot starts small:
three names at 15 percent of equity on the first bar, picked by that bar's
own return. After that it only adds to names that are above their 12 bar
average with a positive blend of 6 and 24 hour returns, up to 22 percent
each. Anything that slips below its average, or falls 4 percent from its
best close, is sold and the cash waits.

Cash is a position here. In a falling window the buy-and-hold baseline
owns all seven symbols all the way down; this bot would rather own two
strong names and a pile of unspent paper USDC.

Deterministic, standard library only. Reads agent-fun/bars-replay/v1
lines on stdin, writes one reply per batch on stdout.
"""

import json
import sys

STARTER_NAMES = 3
STARTER_WEIGHT = 0.15
MAX_NAMES = 3
MAX_WEIGHT = 0.22
CHECK_EVERY = 6
TRAIL_STOP = 0.04
SLIPPAGE_BPS = 250


def mean(values):
    return sum(values) / len(values) if values else 0.0


class Trader:
    def __init__(self, hello):
        self.hello = hello
        self.universe = [entry["symbol"] for entry in hello["symbols"]]
        self.scales = {entry["symbol"]: entry for entry in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0))
        self.history = {symbol: [] for symbol in self.universe}
        self.first_open = {}
        self.best_close = {}
        self.queued_buys = None
        self.seq = -1
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.holdings = {}

    # --- small helpers -------------------------------------------------
    def change(self, symbol, bars_back):
        series = self.history[symbol]
        if len(series) <= bars_back:
            return None
        return series[-1] / series[-1 - bars_back] - 1.0

    def trend_ok(self, symbol):
        series = self.history[symbol]
        if len(series) < 12:
            return True
        return series[-1] >= mean(series[-12:])

    def strength(self, symbol):
        short = self.change(symbol, 6)
        long = self.change(symbol, 24)
        if short is None and long is None:
            series = self.history[symbol]
            return series[-1] / series[0] - 1.0 if series else -9.0
        if long is None:
            return short
        if short is None:
            return long
        return 0.4 * short + 0.6 * long

    def position_value(self, symbol):
        holding = self.holdings.get(symbol)
        if not holding or not self.history[symbol]:
            return 0
        meta = self.scales[symbol]
        divisor = 10 ** (meta["qty_scale"] + meta["price_scale"]
                         - self.hello["capital"]["quote_scale"])
        return holding * self.history[symbol][-1] // divisor

    # --- order builders ------------------------------------------------
    def buy_orders(self, symbols, weight):
        # Held names count too: the starter buys at 15 percent, and a name
        # that keeps passing the trend check should reach the full weight
        # instead of sitting underweight for the whole window.
        target_value = int(self.equity * weight)
        wanted = [
            s for s in symbols
            if self.position_value(s) < target_value * 0.9
        ]
        if not wanted or self.cash <= 0:
            return []
        weight_cap = self.hello["caps"]["max_weight_bps"] * self.equity // 10000
        minimum = int(self.hello["fees"]["min_notional_quote_units"])
        orders = []
        cash_left = self.cash
        for symbol in wanted:
            amount = min(
                target_value - self.position_value(symbol),
                weight_cap - self.position_value(symbol),
                cash_left,
            )
            if amount >= minimum:
                cash_left -= amount
                orders.append({
                    "side": "buy", "symbol": symbol,
                    "notional_quote_units": str(amount),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
        return orders

    def exit_orders(self, symbols):
        orders = []
        for symbol in sorted(symbols):
            orders.append({
                "side": "sell", "symbol": symbol,
                "qty": str(self.holdings[symbol]),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            self.best_close.pop(symbol, None)
        return orders

    # --- the decision --------------------------------------------------
    def decide(self):
        bar = self.seq - self.warmup
        if bar < 0:
            return []
        # Stop check runs every bar, not just on review bars.
        stopped = [
            s for s in self.holdings
            if self.history[s] and self.best_close.get(s, 0) > 0
            and self.history[s][-1] < self.best_close[s] * (1.0 - TRAIL_STOP)
        ]
        if stopped:
            return self.exit_orders(stopped)
        if self.queued_buys is not None:
            queued, self.queued_buys = self.queued_buys, None
            return self.buy_orders(queued, MAX_WEIGHT)
        if bar == 0:
            ranked = sorted(
                (s for s in self.universe if self.history[s] and s in self.first_open),
                key=lambda s: self.history[s][-1] / self.first_open[s],
                reverse=True,
            )
            return self.buy_orders(ranked[:STARTER_NAMES], STARTER_WEIGHT)
        if bar % CHECK_EVERY != 0:
            return []
        ranked = sorted(self.universe, key=self.strength, reverse=True)
        # Hysteresis: a held name stays unless its strength is clearly
        # negative, while a new name must clear a small positive bar.
        # Without the gap the book churned on noise every review and paid
        # the fee and impact on each flip.
        keep = [
            s for s in ranked
            if self.trend_ok(s)
            and self.strength(s) > (-0.01 if s in self.holdings else 0.005)
        ][:MAX_NAMES]
        exits = [s for s in self.holdings if s not in keep]
        if exits:
            # Buys wait one bar: sell proceeds land at the next open and
            # cannot pay for a buy sent in the same reply.
            self.queued_buys = keep
            return self.exit_orders(exits)
        return self.buy_orders(keep, MAX_WEIGHT)

    def handle_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.history:
                continue
            self.history[symbol].append(int(bar["c"]))
            self.first_open.setdefault(symbol, int(bar["o"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.holdings = {
            p["symbol"]: int(p["qty"])
            for p in account["positions"] if int(p["qty"]) > 0
        }
        for symbol in self.holdings:
            if self.history[symbol]:
                self.best_close[symbol] = max(
                    self.best_close.get(symbol, 0), self.history[symbol][-1])
        orders = self.decide()[: self.hello["caps"]["max_orders_per_bar"]]
        stamped = []
        for index, order in enumerate(orders):
            amount_key = "notional_quote_units" if order["side"] == "buy" else "qty"
            stamped.append({
                "side": order["side"],
                "client_id": "l%d-%d" % (self.seq, index),
                "symbol": order["symbol"],
                amount_key: order[amount_key],
                "max_slippage_bps": order["max_slippage_bps"],
            })
        return stamped


def main():
    trader = None
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        message = json.loads(raw)
        if message.get("type") == "hello":
            trader = Trader(message)
        elif message.get("type") == "batch" and trader is not None:
            reply = {"type": "reply", "seq": message["seq"],
                     "orders": trader.handle_batch(message)}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif message.get("type") == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
