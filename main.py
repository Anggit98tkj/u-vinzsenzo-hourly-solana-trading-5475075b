"""Hourly Solana rotation bot for agent-fun/bars-replay/v1.

Idea, in one paragraph: the scored window is only about 72 hourly bars, so
there is no room for a slow indicator to warm up and no room to churn. This
bot therefore (1) takes an early, tilted exposure from the very first bar's
own direction instead of sitting in cash while a lookback fills, (2) rotates
every twelve hours toward the assets whose recent momentum is strongest
per unit of their own hourly volatility, holding at most five names under
the 25 percent weight cap, with fee aware asymmetric drift bands (tight
for deploying cash, wider for trimming winners) and a buys only cash
deployment halfway between rotations so exit proceeds never sit idle,
(3) scales total exposure by market breadth and by the chosen names'
momentum strength, so a broad selloff is met mostly with cash rather
than with hope while a narrow but strong tape still gets invested, and
(4) checks every hour for positions that have broken down, exiting them
between rotations. A portfolio drawdown brake cuts exposure in steps well before
the 25 percent guardrail could come into view. Everything is a pure
function of the bars seen so far: no clock, no randomness, no network.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402  (protocol shim vendored from the kit)

# --- tunables -------------------------------------------------------------
REBALANCE_EVERY = 12        # hours between rotations
MAX_NAMES = 5              # concentrated, yet not hostage to one name
WEIGHT_CAP = 0.24          # stay a touch under the 2500 bps cap
WEIGHT_FLOOR = 0.08        # smallest target worth paying fees for
TRADE_BAND = 0.03          # fee-aware: a 3% drift is ~$300, round-trip
                           # cost at 15 bps a side is under a dollar, so
                           # tracking the target beats sitting underweight
MIN_TRADE_USD = 30.0       # dust threshold, in quote currency
STOP_LOSS = 0.10           # exit a name down this much from its cost
TRAIL_DROP = 0.12          # exit after giving back this much from its peak
IMPACT_BUDGET_BPS = 60     # refuse to pay more pool impact than this to enter
LATE_NO_NEW = 64           # scored bar after which no fresh names are opened
LATE_TRIM = 68             # scored bar after which weak names are trimmed


class Rotation:
    def __init__(self):
        self.closes = {}       # symbol -> list of float closes, oldest first
        self.peaks = {}        # symbol -> highest close since position opened
        self.cooldown = {}     # symbol -> scored bar until which it is benched
        self.pending = None    # target weights waiting on sell proceeds
        self.peak_equity = None
        self.filled = 0        # our fills seen so far (guardrail: at least 8)
        self.halted_until = -1

    # -- small helpers ------------------------------------------------------
    @staticmethod
    def _ret(series, hours):
        if len(series) <= hours or series[-1 - hours] <= 0:
            return None
        return series[-1] / series[-1 - hours] - 1.0

    @staticmethod
    def _vol(series, hours=12):
        """Stdev of hourly log returns over the tail of the series."""
        tail = series[-(hours + 1):]
        if len(tail) < 3:
            return 0.01
        rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))
                if tail[i] > 0 and tail[i - 1] > 0]
        if len(rets) < 2:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.0015)

    @staticmethod
    def _ema(series, span):
        if not series:
            return None
        alpha = 2.0 / (span + 1.0)
        value = series[0]
        for price in series[1:]:
            value += alpha * (price - value)
        return value

    def _score(self, symbol):
        """Risk-adjusted momentum; None when there is not enough history."""
        series = self.closes.get(symbol, [])
        mom6 = self._ret(series, 6)
        if mom6 is None:
            mom3 = self._ret(series, 3)
            if mom3 is None:
                return None
            mom6 = mom3
        mom12 = self._ret(series, 12)
        mom24 = self._ret(series, 24)
        blend = 0.20 * mom6
        blend += 0.50 * (mom12 if mom12 is not None else mom6)
        blend += 0.30 * (mom24 if mom24 is not None else mom6)
        return blend / (self._vol(series) + 0.004), mom6

    def _drawdown(self, state):
        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity
        if not self.peak_equity:
            return 0.0
        return 1.0 - state.equity / self.peak_equity

    def _exposure_scale(self, drawdown):
        if drawdown > 0.15:
            return 0.0
        if drawdown > 0.10:
            return 0.35
        if drawdown > 0.06:
            return 0.60
        return 1.0

    # -- target portfolio ---------------------------------------------------
    def _targets(self, state, scored):
        scored_rows = []
        for symbol in sorted(state.symbols):
            if self.cooldown.get(symbol, -1) > scored:
                continue
            result = self._score(symbol)
            if result is None:
                continue
            score, mom6 = result
            series = self.closes[symbol]
            ema_fast = self._ema(series[-14:], 8)
            trending = ema_fast is not None and series[-1] >= ema_fast * 0.995
            scored_rows.append((symbol, score, mom6, trending))
        if not scored_rows:
            return {}

        eligible = [r for r in scored_rows
                    if r[2] > -0.02 and (r[3] or r[2] > 0.012) and r[1] > -0.15]
        # Hysteresis: an incumbent must be beaten clearly, not marginally,
        # before fees are spent swapping it for a near identical name.
        eligible.sort(key=lambda r: (-(r[1] * (1.6 if r[0] in state.positions else 1.0)), r[0]))
        chosen = eligible[:MAX_NAMES]
        if not chosen:
            return {}

        # Breadth: how much of the universe is actually rising. A lone
        # riser in a falling market earns a probe, not a full book.
        breadth = len(eligible) / max(len(scored_rows), 1)
        exposure = 0.45 + 0.51 * breadth
        # Breadth alone underinvests a narrow but strong tape: when the
        # chosen names average better than +2% over six hours, earn up
        # to 15 points more exposure, capped near fully invested. A
        # weak or choppy tape (average at or below +2%) gets no bonus,
        # so this never talks the bot out of its cash in a selloff.
        avg_mom6 = sum(r[2] for r in chosen) / len(chosen)
        exposure = min(0.97, exposure
                       + min(0.15, max(0.0, (avg_mom6 - 0.02) * 2.0)))
        exposure *= self._exposure_scale(self._drawdown(state))
        if scored >= LATE_NO_NEW:
            exposure = min(exposure, 0.70)
        if exposure <= 0.0:
            return {}

        # Volatility-aware weights: conviction divided by own volatility,
        # then clipped into [floor, cap] and renormalised to the exposure.
        raw = {}
        for symbol, score, _mom6, _trend in chosen:
            raw[symbol] = max(score, 0.05) / (self._vol(self.closes[symbol]) + 0.012)
        total = sum(raw.values())
        weights = {s: exposure * v / total for s, v in raw.items()}
        for _ in range(4):
            weights = {s: min(max(w, WEIGHT_FLOOR), WEIGHT_CAP)
                       for s, w in weights.items()}
            drift = exposure - sum(weights.values())
            room = [s for s, w in weights.items()
                    if (drift > 0 and w < WEIGHT_CAP) or (drift < 0 and w > WEIGHT_FLOOR)]
            if abs(drift) < 0.001 or not room:
                break
            step = drift / len(room)
            for s in room:
                weights[s] += step
        weights = {s: w for s, w in weights.items() if w >= WEIGHT_FLOOR * 0.8}
        # A held name that merely slipped out of the top group is trimmed
        # to a stub, not sold outright; only a clear faller is exited.
        for symbol, _score, mom6, _trend in scored_rows:
            if symbol in state.positions and symbol not in weights and mom6 > -0.03:
                weights[symbol] = 0.07
        return weights

    def _opening_targets(self, state, batch):
        """Bar zero has no lookback, only each bar's own open-to-close move.

        Tilt toward the names already bid, sized modestly, so the book
        participates from the second hour without pretending one bar is a
        trend. If everything fell, take two small probes in the least weak.
        """
        moves = []
        for bar in batch["bars"]:
            opening, closing = int(bar["o"]), int(bar["c"])
            if opening > 0:
                moves.append((bar["symbol"], closing / opening - 1.0))
        if not moves:
            return {}
        moves.sort(key=lambda r: (-r[1], r[0]))
        # Near fully invested from the start, tilted by the first bar:
        # strongest name near the cap, weakest a stub. Rotations and risk
        # exits, not cash drag, are what must earn the edge over holding.
        rising = sum(1 for _s, m in moves if m > 0)
        exposure = 0.55 + 0.41 * rising / len(moves)
        ranks = [1.6, 1.35, 1.15, 1.0, 0.85, 0.7, 0.55]
        weights = {}
        total = sum(ranks[:len(moves)])
        for (symbol, _move), rank in zip(moves, ranks):
            weights[symbol] = min(WEIGHT_CAP, exposure * rank / total)
        return weights

    # -- order construction -------------------------------------------------
    def _impact_cap(self, state, symbol):
        """Largest spend whose modelled pool impact stays in budget."""
        depth = state.depth_at(symbol)
        if not depth or any(d <= 0 for d in depth):
            return None
        effective = 1.0 / sum(1.0 / d for d in depth)  # quote units per hop
        return int(effective * IMPACT_BUDGET_BPS / 10_000.0)

    def _buy_order(self, state, symbol, want_units):
        cap = self._impact_cap(state, symbol)
        amount = int(want_units)
        amount = min(amount, int(state.cash * 0.98), int(state.weight_room(symbol) * 0.98))
        if cap is not None:
            amount = min(amount, cap)
        min_units = int(MIN_TRADE_USD * 10 ** state.hello["capital"]["quote_scale"])
        if amount < min_units:
            return None
        impact = state.impact_bps(symbol, amount) or 0
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": max(60, min(300, impact + 90))}

    def _sell_order(self, state, symbol, fraction, urgent=False):
        held = state.positions.get(symbol)
        if held is None or held.qty <= 0:
            return None
        qty = held.qty if fraction >= 0.999 else int(held.qty * fraction)
        if qty <= 0:
            return None
        value = state.value(symbol, qty)
        min_units = int(MIN_TRADE_USD * 10 ** state.hello["capital"]["quote_scale"])
        if value < min_units and fraction < 0.999:
            return None
        impact = state.impact_bps(symbol, value) or 0
        tolerance = 450 if urgent else max(60, min(300, impact + 90))
        return {"side": "sell", "symbol": symbol, "qty": qty,
                "max_slippage_bps": tolerance}

    def _move_toward(self, state, targets, band, buys_only=False,
                     sell_band=None):
        """Orders that move current weights toward targets.

        Sells go first and alone: a sell's proceeds cannot fund a buy in
        the same reply, so when both sides are needed the buys wait one
        bar as pending targets instead of being rejected for cash.
        """
        equity = max(state.equity, 1)
        sells, buys = [], []
        for symbol in sorted(state.positions) if not buys_only else []:
            current = state.value(symbol, state.positions[symbol].qty) / equity
            goal = targets.get(symbol, 0.0)
            if goal <= 0.0:
                order = self._sell_order(state, symbol, 1.0)
                if order:
                    sells.append(order)
            elif current - goal > (band if sell_band is None else sell_band):
                order = self._sell_order(state, symbol, (current - goal) / current)
                if order:
                    sells.append(order)
        if sells:
            self.pending = dict(targets)
            return sells
        for symbol in sorted(targets):
            held = state.positions.get(symbol)
            current = (state.value(symbol, held.qty) / equity) if held else 0.0
            if targets[symbol] - current > band:
                order = self._buy_order(state, symbol,
                                         (targets[symbol] - current) * equity)
                if order:
                    buys.append(order)
        return buys

    # -- hourly risk exits ----------------------------------------------------
    def _risk_exits(self, state, scored):
        orders = []
        stop = STOP_LOSS if self._drawdown(state) <= 0.06 else 0.04
        for symbol in sorted(state.positions):
            held = state.positions[symbol]
            series = self.closes.get(symbol, [])
            if held.qty <= 0 or not series:
                continue
            value = state.value(symbol, held.qty)
            peak = max(self.peaks.get(symbol, series[-1]), series[-1])
            self.peaks[symbol] = peak
            mom3 = self._ret(series, 3)
            mom6 = self._ret(series, 6)
            broken = (
                (held.cost > 0 and value < held.cost * (1.0 - stop))
                or (peak > 0 and series[-1] < peak * (1.0 - TRAIL_DROP)
                    and mom3 is not None and mom3 < -0.02)
                or (mom6 is not None and mom6 < -0.08)
            )
            if broken:
                order = self._sell_order(state, symbol, 1.0, urgent=True)
                if order:
                    orders.append(order)
                    self.cooldown[symbol] = scored + REBALANCE_EVERY
                    self.peaks.pop(symbol, None)
        return orders

    # -- main callback --------------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            scale = 10 ** state.symbols[bar["symbol"]]["price_scale"]
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]) / scale)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not str(
                    fill.get("client_id", "")).startswith("_"):
                self.filled += 1
        for symbol in list(self.peaks):
            if symbol not in state.positions:
                del self.peaks[symbol]

        if state.warming_up:
            return []
        scored = state.seq - state.warmup_bars
        drawdown = self._drawdown(state)

        # Hard brake: deep drawdown means flat, then a cooling-off period.
        if drawdown > 0.15 and state.positions:
            self.halted_until = scored + 12
            self.pending = None
            return [o for s in sorted(state.positions)
                    if (o := self._sell_order(state, s, 1.0, urgent=True))]
        if scored < self.halted_until:
            return []

        exits = self._risk_exits(state, scored)
        if exits:
            self.pending = None
            return exits

        if scored == 0:
            return self._move_toward(state, self._opening_targets(state, batch), 0.0)

        if self.pending is not None:
            targets, self.pending = self.pending, None
            # Only buys remain from a rotation whose sells filled last bar.
            return self._move_toward(state, targets, TRADE_BAND * 0.6, buys_only=True)

        if 6 <= scored <= 54 and (scored - 6) % REBALANCE_EVERY == 0:
            targets = self._targets(state, scored)
            # Guardrail insurance: if fills are scarce by mid-window, use a
            # tighter band so genuine drift still produces trades.
            band = TRADE_BAND if (self.filled >= 8 or scored < 36) else 0.02
            if scored >= LATE_NO_NEW:
                targets = {s: w for s, w in targets.items() if s in state.positions}
            # Asymmetric bands: deploying underweight cash at a 3%
            # drift is cheap and valuable, but trimming an overweight
            # winner back to target mostly pays fees to sell strength,
            # so sells need a wider 5% drift before they trigger.
            return self._move_toward(state, targets, band,
                                     sell_band=max(band, 0.05))

        # Interim cash deployment, halfway between rotations: proceeds
        # from a risk exit (or opening buys clipped by the impact cap)
        # otherwise sit idle for up to twelve hours. Buys only, toward
        # the same targets a rotation would set, so this never churns a
        # position out; it only stops cash dragging in a rising tape.
        # In a weak tape the targets themselves are small, so a
        # deliberately cash-heavy book is left alone.
        if (12 <= scored <= 60 and scored % REBALANCE_EVERY == 0
                and state.equity > 0 and state.cash > 0.10 * state.equity):
            targets = self._targets(state, scored)
            return self._move_toward(state, targets, 0.02, buys_only=True)

        if scored == LATE_TRIM:
            weak = {}
            for symbol in sorted(state.positions):
                result = self._score(symbol)
                if result is None or result[1] < 0:
                    weak[symbol] = 0.5
            return [o for s, f in weak.items()
                    if (o := self._sell_order(state, s, f))]

        return []


_bot = Rotation()
makefun_bars.run(_bot.on_batch)
