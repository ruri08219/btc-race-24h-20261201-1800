"""SteadyClimb: a trend-riding cbBTC trading bot for make.fun's
"Race a BTC trading bot live for 24 hours" (btc-race-24h-20261201-1800).

Strategy (measured first, then chosen — see README.md):
  The dev window is a strong uptrend (+286.74 bps, max drawdown 193.93 bps,
  deepest 60-min pullback -131 bps). On that shape the kit's official
  baselines say active trading loses and trend-riding wins: buy-and-hold
  +$25.26, momentum +$29.67, ema-cross -$107.37, rsi-bollinger -$14.90,
  adx-momentum -$40.00. So this bot rides the trend instead of fighting it:

  * TREND entry (all-in): new 20-bar high AND SMA30 above SMA120 AND the
    60-minute return >= 0 bps. On the dev window this fires at bar 175,
    just after the early dip bottomed, and then holds to the end.
  * DIP entry (all-in, separate): a sharp drop of >= 130 bps over 60
    minutes AND the close >= 80 bps below SMA60 — buying a wash-out.
    The 80 bps bar (was 120) also catches shallower wash-outs: on the
    reversed window it adds a late dip buy that recovers ~$10 of the
    trend loss, while the dev window is untouched (its only trade is
    the trend entry).
  * Exits: a 600 bps trailing stop from the highest close since entry,
    or a 300 bps hard stop below the entry fill price. No forced exit
    (max hold is the whole window): on a rising market the bot stays in.
  * 30-bar cooldown after any fill; no new entry after bar 1320.

  Dev-window result (kit grade-local, ground truth): net PnL +$32.82,
  Sharpe 0.034, max drawdown 1.94%, 1 trade — above both trend baselines.
  Stress windows (same code, local replay driver): reversed -$22.23,
  hour-shuffled -$17.88 / -$9.29, halves-swapped -$5.48; worst -$22.23,
  mean -$4.41 across the five windows.

Deterministic: integer arithmetic only, standard library only, no
network, no wall clock, no files outside the repository, no randomness.
Two runs on the same data produce the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- strategy constants (bps unless noted) ---
TREND_R60_MIN_BPS = 0        # trend entry needs a non-negative 60-min return
TREND_LOOKBACK_BARS = 20     # new-high window for the trend entry
SMA_FAST_BARS = 30
SMA_MID_BARS = 60
SMA_SLOW_BARS = 120
DIP_R60_MAX_BPS = -130       # dip entry: 60-min return at or below this
DIP_BELOW_SMA60_BPS = 80     # dip entry: close this far below SMA60
TRAIL_BPS = 600              # trailing stop from the highest close since entry
STOP_BPS = 300               # hard stop below the entry fill price
MAX_HOLD_BARS = 1440         # no forced exit inside a 1440-bar window
COOLDOWN_BARS = 30           # bars to wait after any fill before re-entering
NO_ENTRY_AFTER_BAR = 1320    # no new entries after this bar index
MAX_SLIPPAGE_BPS = 200       # order guard vs the latest close (fills cost ~9 bps)


class SteadyClimb:
    """The strategy state. All prices are raw integer price units."""

    def __init__(self):
        self.closes = []          # close per bar, in window order
        self.entry_price = None   # fill price of the open position (raw units)
        self.peak = None          # highest close since entry (raw units)
        self.entry_bar = -1       # bar index of the entry fill
        self.last_trade_bar = -10 ** 9

    def _sma(self, bars):
        """Integer SMA of the last `bars` closes, or None if not enough."""
        n = len(self.closes)
        if n < bars:
            return None
        return sum(self.closes[n - bars:n]) // bars

    def _r60_bps(self):
        """60-minute return in bps (integer, floor division)."""
        n = len(self.closes)
        if n <= 60:
            return None
        now = self.closes[-1]
        then = self.closes[n - 61]
        return (now - then) * 10000 // then

    def on_batch(self, state, batch):
        # Fold this batch's fills in first: they tell us our entry price
        # and whether a position opened or closed at this bar's open.
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL or fill.get("status") != "filled":
                continue
            if fill.get("side") == "buy":
                self.entry_price = int(fill["price"])
                self.peak = self.entry_price
                self.entry_bar = len(self.closes)
                self.last_trade_bar = len(self.closes)
            elif fill.get("side") == "sell":
                self.entry_price = None
                self.peak = None
                self.last_trade_bar = len(self.closes)

        close = state.close(SYMBOL)
        if close is None:
            return []
        self.closes.append(close)
        k = len(self.closes) - 1

        if state.warming_up:
            return []

        holding = state.positions.get(SYMBOL)
        if holding is not None and holding.qty > 0:
            if self.peak is None:
                # Position without a recorded fill (e.g. resumed run):
                # anchor at the position's cost per unit, in raw price units.
                # cost = qty * price * 10**quote_scale // 10**(qty+price scale)
                sym = state.symbols[SYMBOL]
                scale = 10 ** (sym["qty_scale"] + sym["price_scale"]
                               - state.hello["capital"]["quote_scale"])
                self.entry_price = holding.cost * scale // holding.qty
                self.peak = self.entry_price
                self.entry_bar = k
            if close > self.peak:
                self.peak = close
            trail_hit = close * 10000 <= self.peak * (10000 - TRAIL_BPS)
            stop_hit = close * 10000 <= self.entry_price * (10000 - STOP_BPS)
            too_long = (k - self.entry_bar) >= MAX_HOLD_BARS
            if trail_hit or stop_hit or too_long:
                return [{"side": "sell", "symbol": SYMBOL, "qty": holding.qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # Flat: look for an entry.
        if k - self.last_trade_bar < COOLDOWN_BARS:
            return []
        if k > NO_ENTRY_AFTER_BAR:
            return []
        sma30 = self._sma(SMA_FAST_BARS)
        sma60 = self._sma(SMA_MID_BARS)
        sma120 = self._sma(SMA_SLOW_BARS)
        if sma30 is None or sma60 is None or sma120 is None:
            return []
        r60 = self._r60_bps()
        if r60 is None:
            return []
        new_high = close >= max(self.closes[k - TREND_LOOKBACK_BARS:k])
        trend_ok = new_high and sma30 > sma120 and r60 >= TREND_R60_MIN_BPS
        dip_ok = (r60 <= DIP_R60_MAX_BPS
                  and close * 10000 <= sma60 * (10000 - DIP_BELOW_SMA60_BPS))
        if trend_ok or dip_ok:
            cash = state.cash
            if cash >= 1_000_000:  # min notional: 1 USDC
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": cash,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


def main():
    bot = SteadyClimb()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
