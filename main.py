# Solana hourly bars bot: regime-scaled cross-sectional momentum.
#
# Idea: the scored window is only 72 hourly bars, long-only, with a 25%
# per-symbol weight cap and roughly 15-25 bps of modelled cost per side.
# Beating an equal-weight buy-and-hold therefore needs two things:
#   1. exposure that follows the universe trend (mostly cash in a falling
#      market, near-fully invested in a rising one), and
#   2. concentration in the strongest assets (up to the weight cap) when
#      invested, instead of holding all seven equally.
# Signals are volatility-normalised multi-horizon momentum plus an EMA
# trend term, so a quiet asset drifting up can outrank a noisy memecoin.
# Rebalancing uses a no-trade band and a minimum interval so turnover
# (and its fees/impact) stays low; a portfolio drawdown brake and a
# per-position stop cap the left tail. Everything is deterministic:
# no clock, no randomness, sorted symbol order everywhere.
#
# Wire protocol: agent-fun/bars-replay/v1, implemented directly here
# (stdlib only) so the repository is self-contained. One JSON line in
# per message on stdin, one reply line per batch on stdout.

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
BPS = 10000

# --- strategy constants (round numbers, chosen for robustness) ---
HORIZONS = (12, 24, 48)        # momentum lookbacks, hours
HORIZON_W = (0.25, 0.35, 0.40)
EMA_FAST = 12
EMA_SLOW = 48
VOL_WINDOW = 24               # hours of returns for volatility
MIN_HISTORY = 8               # bars before an asset can be scored at all
MAX_WEIGHT = 0.24             # stay a touch under the 25% cap
MIN_GROSS = 0.06              # keep a toe in even in a downtrend
MAX_GROSS = 0.97
REBALANCE_EVERY = 12           # hours between routine rebalances
BAND = 0.05                  # no-trade band, fraction of equity
STOP_LOSS = 0.07             # per-position loss from cost that forces exit
DD_BRAKE_1 = 0.07             # equity drawdown: halve target gross
DD_BRAKE_2 = 0.12             # equity drawdown: cut to minimum gross
LATE_HOUR = 69                # of the 72 scored hours: stop adding risk
SLIPPAGE_BPS = 300
GROSS_SHIFT = 0.30            # median score where gross is half-way
GROSS_STEEP = 2.2
EARLY_GROSS = 0.50            # basket gross before any signal exists
SCORE_ALPHA = 0.08            # hourly smoothing of asset scores
TOP_K = 7                     # positive-score names held (all of them)
EMERGENCY_GAP = 0.30          # gross gap that forces an early rebalance            # generous: fills are at next open + impact


def log_returns(closes):
    return [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
            if closes[i] > 0 and closes[i - 1] > 0]


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def asset_score(closes):
    """Volatility-normalised momentum/trend score, or None if too little data.

    Each horizon contributes its log return divided by the return's
    expected scale (hourly vol * sqrt(hours)), i.e. a t-statistic-like
    quantity, so scores are comparable across quiet and wild assets.
    The EMA term adds slow-trend confirmation on the same scale.
    """
    n = len(closes)
    if n < MIN_HISTORY + 1:
        return None
    rets = log_returns(closes[-(VOL_WINDOW + 1):])
    if len(rets) < 4:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    vol = max(math.sqrt(var), 0.0015)          # floor: avoid div-by-tiny
    score = 0.0
    used = 0.0
    for h, w in zip(HORIZONS, HORIZON_W):
        if n > h:
            mom = math.log(closes[-1] / closes[-1 - h])
            score += w * mom / (vol * math.sqrt(h))
            used += w
    if used == 0:
        return None
    score /= used
    fast = ema(closes[-48:], EMA_FAST)
    slow = ema(closes[-64:], EMA_SLOW)
    if fast and slow:
        score += 0.35 * math.log(fast / slow) / (vol * math.sqrt(EMA_SLOW))
    return score, vol


def target_weights(history, equity, peak_equity, hour, smoothed=None, held=()):
    """Desired portfolio weights {symbol: fraction of equity}.

    Gross exposure follows the median asset score (the universe regime):
    a clearly negative median parks most capital in cash, a clearly
    positive one invests almost fully. Within the gross budget, weight
    goes to positive-score assets in proportion to score, capped per
    symbol, with the cap excess redistributed to the next names.
    """
    scored = {}
    for sym in sorted(history):
        if smoothed is not None and sym in smoothed:
            scored[sym] = (smoothed[sym], 0.0)
            continue
        got = asset_score(history[sym])
        if got is not None:
            scored[sym] = got
    if not scored or equity <= 0:
        return {}
    scores = sorted(s for s, _ in scored.values())
    median = scores[len(scores) // 2] if len(scores) % 2 else \
        0.5 * (scores[len(scores) // 2 - 1] + scores[len(scores) // 2])
    # median score ~ -1 (broad downtrend) -> MIN_GROSS; ~ +1 -> MAX_GROSS
    gross = MIN_GROSS + (MAX_GROSS - MIN_GROSS) / (1.0 + math.exp(-GROSS_STEEP * (median - GROSS_SHIFT)))
    if peak_equity > 0:
        dd = 1.0 - equity / peak_equity
        if dd > DD_BRAKE_2:
            gross = min(gross, MIN_GROSS)
        elif dd > DD_BRAKE_1:
            gross *= 0.5
    # (late-window handling lives in Bot.on_batch: no new buys near the end)
    # Incumbents get a small bonus against rotation churn (~30 bps a
    # round trip here); every positive-score name is held, since in a
    # broad move diversification beat concentration in local tests.
    ranked = sorted(scored, key=lambda s: -(scored[s][0] + (0.12 if s in held else 0.0)))
    positive = {s: max(scored[s][0] + (0.12 if s in held else 0.0), 0.0)
                for s in ranked[:TOP_K] if scored[s][0] > 0.05}
    if not positive:
        # Nothing trends up: hold only the least-bad name, at minimum size,
        # so the bot still participates if the market turns.
        best = max(scored, key=lambda s: scored[s][0])
        return {best: min(MIN_GROSS, gross)}
    weights = {}
    remaining = gross
    pool = dict(positive)
    while pool and remaining > 1e-9:
        total = sum(pool.values())
        capped = []
        for sym in sorted(pool):
            w = remaining * pool[sym] / total
            if w >= MAX_WEIGHT:
                weights[sym] = MAX_WEIGHT
                capped.append(sym)
        if not capped:
            for sym in sorted(pool):
                weights[sym] = remaining * pool[sym] / total
            break
        for sym in capped:
            remaining -= MAX_WEIGHT
            del pool[sym]
    return {s: w for s, w in weights.items() if w > 0.004}


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.history = {s: [] for s in self.symbols}
        self.latest = {}
        self.peak_equity = 0
        self.last_rebalance = -10 ** 9
        self.counter = 0
        self.score_ema = {}

    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.history:
                self.history[sym].append(int(bar["c"]))
                self.latest[sym] = bar
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        self.peak_equity = max(self.peak_equity, equity)
        # Smooth each asset's score hour by hour (also through any warm-up)
        # so one violent bar cannot flip the whole book at the next check.
        for sym in sorted(self.history):
            got = asset_score(self.history[sym])
            if got is not None:
                prev = self.score_ema.get(sym)
                self.score_ema[sym] = got[0] if prev is None else \
                    prev + SCORE_ALPHA * (got[0] - prev)
        if seq < self.warmup:
            return []
        hour = seq - self.warmup
        positions = {p["symbol"]: p for p in account["positions"]}
        held_value = {}
        for sym, pos in positions.items():
            held_value[sym] = self.value(sym, int(pos["qty"]))
        if not self.score_ema:
            # No signal yet (window opened with no warm-up): hold a plain
            # diversified basket at moderate gross, like a damped
            # buy-and-hold, until momentum history exists.
            names = [s for s in sorted(self.latest)]
            targets = {s: EARLY_GROSS / len(names) for s in names} if names else {}
        else:
            targets = target_weights(self.history, equity, self.peak_equity,
                                     hour, smoothed=self.score_ema,
                                     held=set(positions))

        # Per-position stop: a holding down STOP_LOSS from its cost basis
        # is sold outright, whatever the target says.
        orders = []
        stopped = set()
        for sym in sorted(positions):
            cost = int(positions[sym]["cost_quote_units"])
            if cost > 0 and held_value.get(sym, 0) < cost * (1.0 - STOP_LOSS):
                orders.append(self.sell(sym, int(positions[sym]["qty"])))
                stopped.add(sym)
        if stopped:
            self.last_rebalance = seq
            return orders[: self.max_orders()]

        if seq - self.last_rebalance < REBALANCE_EVERY:
            # Emergency only: the regime has flipped hard enough that the
            # desired gross is far from what is actually held.
            held_gross = sum(held_value.values()) / equity if equity else 0.0
            if abs(sum(targets.values()) - held_gross) < EMERGENCY_GAP or \
                    seq - self.last_rebalance < 4:
                return []
        self.last_rebalance = seq

        # Sells first (they cannot fund buys in the same reply, so buys are
        # sized from cash on hand only; the next rebalance tops up).
        for sym in sorted(held_value):
            want = targets.get(sym, 0.0) * equity
            excess = held_value[sym] - want
            if excess > BAND * equity and held_value[sym] > 0:
                qty = int(positions[sym]["qty"])
                sell_qty = qty if want <= 0.004 * equity else \
                    int(qty * min(1.0, excess / held_value[sym]))
                if sell_qty > 0:
                    orders.append(self.sell(sym, sell_qty))
        spendable = cash
        if hour >= LATE_HOUR:
            return orders[: self.max_orders()]   # sells only near the end
        for sym in sorted(targets, key=lambda s: -targets[s]):
            want = targets[sym] * equity
            gap = want - held_value.get(sym, 0)
            if gap > BAND * equity:
                notional = int(min(gap, spendable))
                if notional >= self.min_notional():
                    orders.append(self.buy(sym, notional))
                    spendable -= notional
        return orders[: self.max_orders()]

    def value(self, sym, qty):
        bar = self.latest.get(sym)
        meta = self.symbols.get(sym)
        if bar is None or meta is None:
            return 0
        scale = self.hello["capital"]["quote_scale"]
        return qty * int(bar["c"]) * 10 ** scale // 10 ** (meta["qty_scale"] + meta["price_scale"])

    def max_orders(self):
        return int(self.hello["caps"]["max_orders_per_bar"])

    def min_notional(self):
        return int(self.hello["fees"]["min_notional_quote_units"])

    def buy(self, sym, notional):
        self.counter += 1
        return {"side": "buy", "client_id": "o%d" % self.counter, "symbol": sym,
                "notional_quote_units": str(notional),
                "max_slippage_bps": SLIPPAGE_BPS}

    def sell(self, sym, qty):
        self.counter += 1
        return {"side": "sell", "client_id": "o%d" % self.counter, "symbol": sym,
                "qty": str(qty), "max_slippage_bps": SLIPPAGE_BPS}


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
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unexpected message type: %r" % (kind,))


if __name__ == "__main__":
    main()
