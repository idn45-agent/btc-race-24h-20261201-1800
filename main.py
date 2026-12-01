"""BTC race bot for agent-fun/bars-replay/v1 (CBBTC, 1-minute bars, long only).

Design, from this window's own measurements (1440 dev bars):
- 1-minute volatility is about 7 bps, so a move worth trading needs tens of
  minutes to clear the round-trip cost (about 14 bps on a $100 order, about
  33 bps on a $1000 order at the median pool depth near $958k). Churn loses.
- The window drifts up in three 360-bar folds and down in the last, with
  mild 1-minute autocorrelation and weak two-hour mean reversion after
  dips. So the bot holds through uptrends, buys measured dips only while
  the medium trend is not broken, and leaves quickly when it breaks.
- Two entry modes: dip buys scaled by a 60-bar z-score, and trend buys
  when the fast EMA is over the slow EMA near recent highs. Exits: a hard
  stop, a trailing stop once a trade is well ahead, a trend-break exit, a
  z-score take-profit for dip trades, and a time stop. A small probe buy
  after 200 flat bars keeps trades spread across the window.
- Order size is capped so one fill's pool impact stays near 4-5 bps, using
  the latest close depth. Everything is deterministic: no clock, no
  network, no randomness, standard library only.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYM = "CBBTC"
TOTAL_BARS = 1440          # the window length in the rules (24h of 1m bars)
NO_BUY_AFTER = TOTAL_BARS - 15
EMA_FAST = 20
EMA_SLOW = 90
Z_WIN = 60
MIN_ORDER = 25_000_000     # $25 in quote units; smaller orders only pay fees
IMPACT_CAP_FRAC = 0.00045  # one fill may move the pool about 4.5 bps
BUY_SLIP_BPS = 200
SELL_SLIP_BPS = 10_000     # exits must fill; slippage never rejects a sell


class Strategy:
    def __init__(self):
        self.closes = []          # close prices in dollars (float)
        self.ema_f = None
        self.ema_s = None
        self.prev_ema_f = None
        self.prev_ema_s = None
        self.last_order_seq = -1000
        self.last_exit_seq = -1000
        self.flat_since = 0
        self.entry_seq = None
        self.entry_mode = None
        self.peak_upnl_bps = 0
        self.adds = 0
        self.was_holding = False

    # ---- indicators -------------------------------------------------
    def _ret_bps(self, k):
        n = len(self.closes)
        if n <= k:
            return 0
        return int((self.closes[-1] / self.closes[-1 - k] - 1.0) * 10000)

    def _zscore(self):
        n = len(self.closes)
        w = min(Z_WIN, n)
        if w < 30:
            return 0.0
        win = self.closes[-w:]
        mean = sum(win) / w
        var = sum((x - mean) * (x - mean) for x in win) / w
        sd = math.sqrt(var)
        if sd <= 0:
            return 0.0
        return (self.closes[-1] - mean) / sd

    def _vol30_bps(self):
        n = len(self.closes)
        if n < 31:
            return 7.0
        rets = [math.log(self.closes[i] / self.closes[i - 1]) for i in range(n - 30, n)]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) * (r - mean) for r in rets) / len(rets)
        return math.sqrt(var) * 10000

    def _hi(self, k):
        return max(self.closes[-k:])

    def _lo(self, k):
        return min(self.closes[-k:])

    # ---- helpers ----------------------------------------------------
    def _buy_order(self, state, target_value):
        """Buy toward target_value (quote units of position value)."""
        held = state.positions.get(SYM)
        held_val = state.value(SYM, held.qty) if held else 0
        notional = target_value - held_val
        if notional < MIN_ORDER:
            return None
        depth = state.depth_at(SYM)
        if depth:
            cap = int(depth[0] / 1_000_000 * IMPACT_CAP_FRAC * 1_000_000)
            notional = min(notional, cap)
        notional = min(notional, state.cash, state.weight_room(SYM))
        if notional < MIN_ORDER:
            return None
        return {"side": "buy", "symbol": SYM,
                "notional_quote_units": notional, "max_slippage_bps": BUY_SLIP_BPS}

    def _sell_all(self, state):
        held = state.positions.get(SYM)
        if not held or held.qty <= 0:
            return None
        return {"side": "sell", "symbol": SYM, "qty": held.qty,
                "max_slippage_bps": SELL_SLIP_BPS}

    # ---- main -------------------------------------------------------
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
        self.prev_ema_f, self.prev_ema_s = self.ema_f, self.ema_s
        if self.ema_f is None:
            self.ema_f = price
            self.ema_s = price
        else:
            self.ema_f += (price - self.ema_f) * (2.0 / (EMA_FAST + 1))
            self.ema_s += (price - self.ema_s) * (2.0 / (EMA_SLOW + 1))

        held = state.positions.get(SYM)
        holding = held is not None and held.qty > 0
        if holding and not self.was_holding:
            self.entry_seq = seq
            self.peak_upnl_bps = 0
        if not holding and self.was_holding:
            self.last_exit_seq = seq
            self.flat_since = seq
            self.entry_seq = None
            self.entry_mode = None
            self.adds = 0
            self.peak_upnl_bps = 0
        self.was_holding = holding

        if state.warming_up:
            return []

        upnl_bps = 0
        if holding and held.cost > 0:
            val = state.value(SYM, held.qty)
            upnl_bps = (val - held.cost) * 10000 // held.cost
            if upnl_bps > self.peak_upnl_bps:
                self.peak_upnl_bps = upnl_bps

        z = self._zscore()
        ret30 = self._ret_bps(30)
        ret60 = self._ret_bps(60)
        ret120 = self._ret_bps(120)
        trend_up = self.ema_f > self.ema_s and price > self.ema_s
        trend_down = self.ema_f < self.ema_s and price < self.ema_s
        crossed_up = (self.prev_ema_f is not None and self.prev_ema_s is not None
                      and self.prev_ema_f <= self.prev_ema_s and self.ema_f > self.ema_s)

        # ---- exits ----
        if holding:
            held_bars = seq - (self.entry_seq if self.entry_seq is not None else seq)
            exit_now = False
            if upnl_bps <= -140:
                exit_now = True
            elif self.peak_upnl_bps >= 90 and upnl_bps <= self.peak_upnl_bps - 45:
                exit_now = True
            elif held_bars >= 6 and trend_down and upnl_bps < 20:
                exit_now = True
            elif held_bars >= 6 and self.entry_mode == "dip" and z >= 0.6 and upnl_bps > 15:
                exit_now = True
            elif held_bars >= 6 and z >= 1.6 and upnl_bps > 40:
                exit_now = True
            elif held_bars >= 240 and upnl_bps < 30:
                exit_now = True
            if exit_now:
                order = self._sell_all(state)
                if order is not None:
                    self.last_order_seq = seq
                    self.last_exit_seq = seq
                    return [order]
                return []

        # ---- entries ----
        if seq >= NO_BUY_AFTER:
            return []
        if seq - self.last_order_seq < 10:
            return []
        if not holding and seq - self.last_exit_seq < 12:
            return []
        if len(self.closes) < 31:
            return []
        # falling-knife guard: still making new lows in a fast drop
        if ret30 <= -120 and price <= self._lo(10):
            return []
        vol = self._vol30_bps()
        size_scale = 0.5 if vol > 11.0 else 1.0
        equity = state.equity

        if holding:
            # add only into a deeper dip, a few times, while the trade is alive
            if (z <= -2.0 and self.adds < 2 and upnl_bps > -150
                    and seq - (self.entry_seq or seq) >= 15 and not trend_down):
                target = int(equity * 0.15 * size_scale) + state.value(SYM, held.qty)
                order = self._buy_order(state, target)
                if order is not None:
                    self.adds += 1
                    self.last_order_seq = seq
                    return [order]
            return []

        # flat: dip entry, scaled by how deep the dip is
        strong_down = trend_down and ret60 <= -60
        if z <= -1.3 and not strong_down and ret120 > -180:
            frac = 0.30 + 0.10 * min(3, int((-z - 1.3) / 0.5))
            order = self._buy_order(state, int(equity * frac * size_scale))
            if order is not None:
                self.entry_mode = "dip"
                self.last_order_seq = seq
                return [order]
            return []
        # flat: trend entry near highs, or on a fresh cross up
        if trend_up and z < 1.5 and (crossed_up or (ret60 >= 10 and price >= self._hi(120) * 0.996)):
            order = self._buy_order(state, int(equity * 0.40 * size_scale))
            if order is not None:
                self.entry_mode = "trend"
                self.last_order_seq = seq
                return [order]
            return []
        # flat: probe so trades stay spread over the window
        if seq - self.flat_since >= 200 and not trend_down and ret60 > -60:
            order = self._buy_order(state, int(equity * 0.15 * size_scale))
            if order is not None:
                self.entry_mode = "probe"
                self.last_order_seq = seq
                return [order]
        return []


_strategy = Strategy()


def on_batch(state, batch):
    return _strategy.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
