"""BTC race bot for agent-fun/bars-replay/v1 (CBBTC, 1-minute bars, long only).

Measurements behind this design (the 1,440-bar dev window, analysed from
scratch): one-minute volatility is about 7 bps; the window drifts +2.87%
close to close, up in the first three 360-bar folds and down 1.19% in the
last; pool depth medians near $958k, so a round trip costs roughly 14 bps
on a $100 order and 33 bps on a $1,000 order. A move worth trading
therefore needs tens of minutes, and holding through an uptrend is worth
more than harvesting noise.

Version 1 of this bot bought z-score dips and sold on a fast EMA cross or
a small z-score bounce. It churned: 59 trades, 27 round trips averaging
about 7 bars, $7.26 of fees, net -$5.48 on the dev window. The exits
fired on moves smaller than the round-trip cost, and the fast trend
filter kept selling the drift it was meant to hold.

This revision trades an exposure target instead of flipping positions:

- A slow trend state (EMA 40 over EMA 150 on closes, price over the slow
  EMA, confirmed for several bars) sets the target exposure: full in an
  uptrend, a small neutral stake otherwise, staged down to zero when the
  trend breaks.
- The slow EMA's 120-bar slope is the regime brake: while it falls, buys
  need longer confirmation and exposure is capped, which is what keeps
  the bot out of dead-cat bounces in a downtrend.
- A dip sleeve buys deep 60-bar z-score dips in downtrends only after
  the price stops making new lows, and leaves on a bounce, a stop, or a
  time limit.
- Risk exits are wide on purpose: a hard stop near -260 bps and a
  trailing stop that arms only after +160 bps, so normal pullbacks do
  not shake the position out.
- Rebalancing is slow (a band around the target, minimum gaps between
  orders) and each order is capped from the latest close depth so one
  fill's pool impact stays near 4-5 bps.

Deterministic: no clock, no network, no randomness, standard library
only. Two runs on the same bars produce the same orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYM = "CBBTC"
TOTAL_BARS = 1440            # the window length in the rules (24h of 1m bars)
NO_BUY_AFTER = TOTAL_BARS - 15
WARM_BARS = 60               # bars of history before the first decision
EMA_FAST = 40
EMA_SLOW = 150
CONFIRM_UP = 6               # bars of uptrend before full exposure
CONFIRM_DOWN = 3             # bars of downtrend before the staged exit
SLOPE_WIN = 120              # slow-EMA slope lookback (the regime brake)
SLOPE_CONFIRM = 20           # uptrend confirmation while the slope falls
SLOPE_CAP = 0.45             # exposure cap while the slope falls
SLOPE_HARD_BPS = -15         # slope at or below this caps exposure harder
SLOPE_HARD_CAP = 0.30
STAGE1 = 0.15                # first stage of the trend-break exit
UP_TARGET = 1.0
NEUTRAL_TARGET = 0.30
BAND = 0.15                  # rebalance only when exposure is this far off
BUY_GAP = 25                 # minimum bars between buys
SELL_GAP = 8                 # minimum bars between sells
STOP_BPS = -260
TRAIL_ARM_BPS = 160
TRAIL_GIVE_BPS = 120
DIP_Z = -2.0                 # z-score dip that adds exposure in an uptrend
DIP_ADD = 0.10
SLEEVE_Z = -1.9              # downtrend dip-sleeve entry z-score
SLEEVE_SIZE = 0.30
SLEEVE_TP_BPS = 50
SLEEVE_SL_BPS = -80
SLEEVE_MAX_BARS = 110
SLEEVE_STAB = 0.998          # no fresh 10-bar low below the prior low x this
MIN_ORDER = 25_000_000       # $25 in quote units; smaller orders only pay fees
IMPACT_CAP_FRAC = 0.00045    # one fill may move the pool about 4.5 bps
BUY_SLIP_BPS = 300
SLEEVE_SLIP_BPS = 250
SELL_SLIP_BPS = 10_000       # exits must fill; slippage never rejects a sell


class Strategy:
    def __init__(self):
        self.closes = []          # close prices in dollars (float)
        self.ema_f = None
        self.ema_s = None
        self.ema_s_hist = []
        self.up_run = 0           # consecutive bars in the up state
        self.down_run = 0         # consecutive bars in the down state
        self.last_buy_seq = -1000
        self.last_sell_seq = -1000
        self.peak_upnl_bps = 0
        self.sleeve_entry_seq = None

    def _zscore(self):
        w = min(60, len(self.closes))
        if w < 30:
            return 0.0
        win = self.closes[-w:]
        mean = sum(win) / w
        var = sum((x - mean) * (x - mean) for x in win) / w
        sd = math.sqrt(var)
        if sd <= 0:
            return 0.0
        return (self.closes[-1] - mean) / sd

    def _slope_bps(self):
        if len(self.ema_s_hist) <= SLOPE_WIN:
            return 0
        return int((self.ema_s / self.ema_s_hist[-1 - SLOPE_WIN] - 1.0) * 10000)

    def _order_cap(self, state):
        depth = state.depth_at(SYM)
        if not depth:
            return None
        return int(depth[0] / 1_000_000 * IMPACT_CAP_FRAC * 1_000_000)

    def _buy(self, state, target_value, slip_bps):
        held = state.positions.get(SYM)
        held_val = state.value(SYM, held.qty) if held else 0
        notional = target_value - held_val
        cap = self._order_cap(state)
        if cap is not None:
            notional = min(notional, cap)
        notional = min(notional, state.cash, state.weight_room(SYM))
        if notional < MIN_ORDER:
            return None
        return {"side": "buy", "symbol": SYM,
                "notional_quote_units": notional, "max_slippage_bps": slip_bps}

    def _sell_qty(self, state, qty):
        return {"side": "sell", "symbol": SYM, "qty": qty,
                "max_slippage_bps": SELL_SLIP_BPS}

    def on_batch(self, state, batch):
        seq = state.seq
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYM:
                bar = b
                break
        if bar is None:
            return []
        price = int(bar["c"]) / 100000.0
        self.closes.append(price)
        if self.ema_f is None:
            self.ema_f = price
            self.ema_s = price
        else:
            self.ema_f += (price - self.ema_f) * (2.0 / (EMA_FAST + 1))
            self.ema_s += (price - self.ema_s) * (2.0 / (EMA_SLOW + 1))
        self.ema_s_hist.append(self.ema_s)

        held = state.positions.get(SYM)
        holding = held is not None and held.qty > 0
        upnl_bps = 0
        if holding and held.cost > 0:
            upnl_bps = (state.value(SYM, held.qty) - held.cost) * 10000 // held.cost
            if upnl_bps > self.peak_upnl_bps:
                self.peak_upnl_bps = upnl_bps
        else:
            self.peak_upnl_bps = 0
            self.sleeve_entry_seq = None

        if state.warming_up or len(self.closes) < WARM_BARS:
            return []
        if seq >= TOTAL_BARS - 1:
            return []

        up_state = self.ema_f > self.ema_s and price > self.ema_s
        down_state = self.ema_f < self.ema_s and price < self.ema_s
        self.up_run = self.up_run + 1 if up_state else 0
        self.down_run = self.down_run + 1 if down_state else 0
        z = self._zscore()

        # dip-sleeve exit: bounce, stop, or time limit
        if holding and self.sleeve_entry_seq is not None:
            held_bars = seq - self.sleeve_entry_seq
            if (upnl_bps >= SLEEVE_TP_BPS or (z >= -0.2 and upnl_bps > 10)
                    or upnl_bps <= SLEEVE_SL_BPS or held_bars >= SLEEVE_MAX_BARS):
                self.last_sell_seq = seq
                self.sleeve_entry_seq = None
                self.peak_upnl_bps = 0
                return [self._sell_qty(state, held.qty)]
            return []

        # wide risk exits on the trend position
        if holding and (upnl_bps <= STOP_BPS
                        or (self.peak_upnl_bps >= TRAIL_ARM_BPS
                            and upnl_bps <= self.peak_upnl_bps - TRAIL_GIVE_BPS)):
            self.last_sell_seq = seq
            self.peak_upnl_bps = 0
            return [self._sell_qty(state, held.qty)]

        if seq >= NO_BUY_AFTER and not holding:
            return []

        # target exposure, with the slope brake
        slope_bps = self._slope_bps()
        need_up = SLOPE_CONFIRM if slope_bps < 0 else CONFIRM_UP
        cap = 1.0
        if slope_bps < 0:
            cap = SLOPE_CAP
        if slope_bps <= SLOPE_HARD_BPS:
            cap = SLOPE_HARD_CAP
        if self.up_run >= need_up:
            target = UP_TARGET
        elif self.down_run >= CONFIRM_DOWN:
            target = 0.0 if self.down_run >= 25 else STAGE1
        else:
            target = NEUTRAL_TARGET
        target = min(target, cap)
        if target > 0 and z <= DIP_Z and up_state:
            target = min(cap, target + DIP_ADD)

        equity = state.equity
        cur = state.value(SYM, held.qty) / equity if holding else 0.0

        # dip-sleeve entry: deep dip in a downtrend, price no longer falling
        if (not holding and down_state and z <= SLEEVE_Z
                and seq - self.last_sell_seq >= 15 and seq - self.last_buy_seq >= BUY_GAP):
            lo10 = min(self.closes[-10:])
            lo_prior = min(self.closes[-25:-10]) if len(self.closes) >= 25 else lo10
            if lo10 >= lo_prior * SLEEVE_STAB:
                order = self._buy(state, int(equity * SLEEVE_SIZE), SLEEVE_SLIP_BPS)
                if order is not None:
                    self.last_buy_seq = seq
                    self.sleeve_entry_seq = seq
                    return [order]
            return []

        if abs(target - cur) < BAND:
            return []
        if target > cur:
            if seq - self.last_buy_seq < BUY_GAP:
                return []
            order = self._buy(state, int(equity * target), BUY_SLIP_BPS)
            if order is None:
                return []
            self.last_buy_seq = seq
            return [order]
        if seq - self.last_sell_seq < SELL_GAP:
            return []
        if target == 0.0:
            qty = held.qty
        else:
            sell_val = int(equity * cur) - int(equity * target)
            qty = held.qty * sell_val // max(1, state.value(SYM, held.qty))
        if qty <= 0:
            return []
        if qty != held.qty and state.value(SYM, qty) < 1_000_000:
            return []
        self.last_sell_seq = seq
        return [self._sell_qty(state, qty)]


_strategy = Strategy()


def on_batch(state, batch):
    return _strategy.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
