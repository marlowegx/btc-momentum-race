"""Volatility-adaptive 60-bar momentum bot for cbBTC (agent-fun/bars-replay/v1).

Strategy, chosen by measuring the frozen 24h dev window (1,440 1-minute bars):
  * At 1-minute scale the dev window is a near random walk (1-min return
    stdev ~6.8 bps, lag-1 autocorr ~+0.05, ~24% of bars flat) while a full
    round trip costs ~15 bps at $100 size and ~44 bps at $1,000 (fee 4 bps +
    slippage 2 bps + constant-product impact against ~$700k pool depth).
    Directional trading on 1-minute signals is negative-expectancy after
    fees, and every 1-minute mean-reversion variant tested lost money.
  * At the 60-bar horizon there IS structure: the 30-bar past/future return
    correlation is +0.152, and the dev day's big directional hours (up to
    +123 / -148 bps per hour) are what a trend filter catches. So the bot
    trades only 60-bar momentum, and only when the move clears a
    volatility-adaptive bar: enter long when the 60-bar log return exceeds
    max(45 bps, 1.0 x the rolling stdev of 60-bar returns over the last
    240 bars); exit to cash when it falls below the negative of the same
    bar. The 45 bps floor keeps the bot in cash through quiet regimes
    (the dev window's first 12 hours produced zero signals and zero
    trades), which bounds whipsaw losses.
  * Position changes are paced at $100 per bar (at most one order per
    batch), the harness minimum size: each trade pays the least price
    impact the pool charges instead of ~16 bps one-way for a full $1,000
    order, and the pool resets every bar, so pacing is nearly free. The
    bot is long-only, never uses leverage, and holds at most one
    position.
  * Measured on the dev window with the official grade-local: net PnL
    +$17.14, 26 trades, max drawdown 1.3%; buy-and-hold lost -$2.77.
    The pacing and floor were retuned for the race's 20-trade guardrail:
    the original $150 / 50 bps tune earned more (+$22.05) but made only
    16 dev trades, under the bar. At $100 pacing the measured frontier
    is: floor 50 bps +$20.42 / 22 trades, 45 bps +$17.14 / 26 trades,
    42.5 bps +$12.33 / 32 trades, 40 bps +$8.05 / 38 trades — 45 bps is
    where the trade count clears the guardrail with margin while the
    PnL stays well clear of the dev gate.
  * Deterministic: every decision is a pure function of the closes and the
    account the harness reports. No clock, no environment, no randomness,
    no files, no network. Standard library only.

Protocol: newline-delimited JSON on stdin/stdout, one reply per batch
echoing its seq. The wire code lives in vendor/makefun_bars.py, a
byte-for-byte copy of the kit's Python SDK shim.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

LOOKBACK_BARS = 60        # momentum window, in bars (minutes)
SIG_LOOKBACK = 240        # rolling window (bars) for the stdev of 60-bar returns
SIG_FALLBACK_BPS = 52.0   # stdev of 60-bar returns before enough history exists
THR_FLOOR_BPS = 45.0      # minimum entry/exit threshold, in bps
STEP_QUOTE_UNITS = 100_000_000   # $100.00 of notional per bar, in micro-USDC
MIN_NOTIONAL_UNITS = 100_000_000  # $100.00, the harness minimum per buy
MAX_SLIPPAGE_BPS = 100    # dev max close->next-open gap is 25.8 bps; 100 never binds


def _pstdev(values):
    """Population stdev, computed with fsum so it is bit-deterministic."""
    n = len(values)
    mean = math.fsum(values) / n
    return math.sqrt(math.fsum((v - mean) * (v - mean) for v in values) / n)


class MomentumBot:
    def __init__(self, hello):
        sym = hello["symbols"][0]
        self.qty_scale = int(sym["qty_scale"])
        self.price_scale = int(sym["price_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = []        # latest close per batch, in raw price units
        self.r60_history = []   # 60-bar log return (bps) per batch, once defined

    def _qty_for_value(self, value_units, price):
        """Quantity (qty_scale units) worth value_units at price."""
        return (
            value_units * 10 ** (self.qty_scale + self.price_scale)
            // (price * 10 ** self.quote_scale)
        )

    def on_batch(self, state, batch):
        close = state.close(SYMBOL)
        if close is None:
            return []
        self.closes.append(close)
        n = len(self.closes)
        if n > LOOKBACK_BARS:
            r60 = math.log(self.closes[-1] / self.closes[-1 - LOOKBACK_BARS]) * 10000.0
            self.r60_history.append(r60)
        else:
            return []
        if state.warming_up:
            return []
        r60 = self.r60_history[-1]
        recent = self.r60_history[-SIG_LOOKBACK:]
        sigma = _pstdev(recent) if len(recent) > 30 else SIG_FALLBACK_BPS
        threshold = max(THR_FLOOR_BPS, sigma)

        holding = state.positions.get(SYMBOL)
        held_qty = holding.qty if holding is not None else 0
        pos_value = state.value(SYMBOL, held_qty, close)
        weight = pos_value / state.equity if state.equity > 0 else 0.0

        if r60 > threshold:
            target = 1.0
        elif r60 < -threshold:
            target = 0.0
        else:
            return []
        if target > weight + 0.05:
            if state.cash < self.min_notional:
                return []
            spend = min(STEP_QUOTE_UNITS, state.cash)
            return [{
                "side": "buy",
                "symbol": SYMBOL,
                "notional_quote_units": spend,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        if target < weight - 0.05 and held_qty > 0:
            sell_value = min(STEP_QUOTE_UNITS, pos_value)
            if pos_value - sell_value < self.min_notional:
                # Empty the position: send the exact held quantity, never a
                # rounded conversion of its value, so no dust is left behind
                # (a truncated qty_for_value would leave a sub-cent remainder
                # that no later sell could clear).
                qty = held_qty
            else:
                qty = self._qty_for_value(sell_value, close)
            if qty <= 0:
                return []
            return [{
                "side": "sell",
                "symbol": SYMBOL,
                "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        return []


def main():
    bot = None

    def on_hello(state):
        nonlocal bot
        bot = MomentumBot(state.hello)

    def on_batch(state, batch):
        return bot.on_batch(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
