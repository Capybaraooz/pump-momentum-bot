import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000
STAKE_LAMPORTS = LAMPORTS_PER_SOL * 3 // 100  # 0.03 SOL per entry
MIN_BUY_LAMPORTS = LAMPORTS_PER_SOL // 200  # 0.005 SOL
MAX_SLIPPAGE_BPS = 1500
MAX_POSITIONS = 8
DECIDE_WINDOW_BATCHES = 40
MIN_TRADES = 3
MIN_MOMENTUM = 1.15  # price at least 15% above first observed price
TAKE_PROFIT = 1.60
STOP_LOSS = 0.65
TRAIL_ARM = 1.30
TRAIL_DROP = 0.75


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.batch_no = 0
        self.curves = {}  # mint -> dict of reserves/trades/complete/first_price/born_batch
        self.positions = {}  # mint -> (token_amount, cost_lamports)
        self.pending_buys = set()
        self.decided = set()
        self.peak_ratio = {}
        self.order_counter = 0

    def next_id(self):
        self.order_counter += 1
        return f"o{self.order_counter}"

    @staticmethod
    def price(curve):
        vt = curve["virtual_token_reserves"]
        if vt <= 0:
            return None
        return curve["virtual_quote_reserves"] / vt

    def max_buy(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve["complete"]:
            return 0
        return curve["real_quote_reserves"] * self.caps["max_order_bps_of_real_reserve"] // 10_000

    def apply_batch(self, batch):
        self.batch_no += 1
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = (tokens, int(p["cost_lamports"]))
                self.pending_buys.discard(p["mint"])
        for f in batch["fills"]:
            self.pending_buys.discard(f.get("mint", ""))
        for m in batch["marks"]:
            self._update_curve(m["mint"], m)
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                curve = self._update_curve(e["mint"], e)
                curve["born_batch"] = self.batch_no
                curve["real_quote_reserves"] = 0
            elif kind == "TradeEvent":
                curve = self._update_curve(e["mint"], e)
                curve["trades"] += 1
            else:
                curve = self._update_curve(e["mint"], e)
                curve["complete"] = True

    def _update_curve(self, mint, src):
        curve = self.curves.get(mint)
        if curve is None:
            curve = {
                "virtual_token_reserves": 0,
                "virtual_quote_reserves": 0,
                "real_token_reserves": 0,
                "real_quote_reserves": 0,
                "trades": 0,
                "complete": False,
                "born_batch": self.batch_no,
                "first_price": None,
            }
            self.curves[mint] = curve
        for key in (
            "virtual_token_reserves",
            "virtual_quote_reserves",
            "real_token_reserves",
            "real_quote_reserves",
        ):
            if key in src:
                curve[key] = int(src[key])
        p = self.price(curve)
        if p is not None and curve["first_price"] is None:
            curve["first_price"] = p
        return curve

    def decide(self):
        orders = []
        max_orders = self.caps["max_orders_per_batch"]
        # exits first
        for mint, (tokens, cost) in list(self.positions.items()):
            curve = self.curves.get(mint)
            if curve is None or curve["complete"] or cost <= 0:
                continue
            p = self.price(curve)
            if p is None:
                continue
            ratio = tokens * p / cost
            peak = max(self.peak_ratio.get(mint, ratio), ratio)
            self.peak_ratio[mint] = peak
            sell = ratio >= TAKE_PROFIT or ratio <= STOP_LOSS
            if peak >= TRAIL_ARM and ratio <= peak * TRAIL_DROP:
                sell = True
            if sell and len(orders) < max_orders:
                orders.append(
                    {
                        "side": "sell",
                        "client_id": self.next_id(),
                        "mint": mint,
                        "token_amount": str(tokens),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                self.peak_ratio.pop(mint, None)
        # entries
        open_count = len(set(self.positions) | self.pending_buys)
        free = self.cash - self.tx_fee * len(self.pending_buys)
        for mint, curve in self.curves.items():
            if len(orders) >= max_orders or open_count >= min(MAX_POSITIONS, self.caps["max_open_positions"]):
                break
            if mint in self.decided or mint in self.positions or mint in self.pending_buys:
                continue
            if curve["complete"]:
                self.decided.add(mint)
                continue
            if self.batch_no - curve["born_batch"] > DECIDE_WINDOW_BATCHES:
                self.decided.add(mint)
                continue
            if curve["trades"] < MIN_TRADES:
                continue
            p = self.price(curve)
            first = curve["first_price"]
            if p is None or not first:
                continue
            if p < first * MIN_MOMENTUM or p > first * 3.0:
                continue
            if curve["real_quote_reserves"] < LAMPORTS_PER_SOL:
                continue
            cap = self.max_buy(mint)
            if cap < MIN_BUY_LAMPORTS:
                continue
            amount = min(cap, STAKE_LAMPORTS)
            if free < amount + self.tx_fee:
                continue
            orders.append(
                {
                    "side": "buy",
                    "client_id": self.next_id(),
                    "mint": mint,
                    "quote_lamports": str(amount),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            self.pending_buys.add(mint)
            self.decided.add(mint)
            free -= amount + self.tx_fee
            open_count += 1
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(msg)
            orders = bot.decide()
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
