from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import os

SYMBOLS = ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"]
HOUR = 3600000
COST = float(os.getenv("COST_RATE", "0.002"))
if not 0 < COST < 0.1:
    raise ValueError("Invalid COST_RATE")


@dataclass
class Bar:
    time: int
    open: float
    high: float
    low: float
    close: float

    @classmethod
    def parse(cls, row):
        return cls(int(row[0]), *map(float, row[1:5]))


class Trend:
    def __init__(self, entry=20, exit_period=10, vegas=True):
        self.entry = entry
        self.exit_period = exit_period
        self.vegas = vegas
        self.history = []
        self.atr = 0
        self.count = 0
        self.last_exit = {1: -1, -1: -1}

    def update(self, bar):
        if self.history and bar.time != self.history[-1].time + HOUR:
            raise ValueError("Missing or duplicate hourly candle")
        if not self.history:
            self.fast = self.slow = bar.close
        self.fast += 2 / 145 * (bar.close - self.fast)
        self.slow += 2 / 170 * (bar.close - self.slow)
        previous = self.history[-1].close if self.history else bar.open
        span = max(bar.high, previous) - min(bar.low, previous)
        self.count += 1
        self.atr += (span - self.atr) / min(self.count, 20)
        self.signal = self.exit_side = 0
        if self.count >= 600:
            entry = self.history[-self.entry:]
            recent = self.history[-self.exit_period:]
            if bar.close > max(b.high for b in entry):
                if not self.vegas or bar.close > self.fast > self.slow:
                    self.signal = 1
            if bar.close < min(b.low for b in entry):
                if not self.vegas or bar.close < self.fast < self.slow:
                    self.signal = -1
            if bar.close < min(b.low for b in recent):
                self.exit_side = 1
            if bar.close > max(b.high for b in recent):
                self.exit_side = -1
        if self.exit_side:
            self.last_exit[self.exit_side] = bar.time
        self.history.append(bar)
        self.history = self.history[-self.entry:]


def risk(equity, peak):
    for limit, rate in [(0.92, 0), (0.93, .0015), (0.95, .0025), (0.97, .0035)]:
        if equity <= peak * limit:
            return rate
    return .005


def plan(spec, price, side, atr, equity, peak):
    tick, lot, minimum, value = (Decimal(spec[k]) for k in ("tickSz", "lotSz", "minSz", "ctVal"))
    rounding = ROUND_DOWN if side == 1 else ROUND_UP
    stop = (Decimal(str(price - side * 2 * atr)) / tick).to_integral_value(rounding=rounding) * tick
    if stop <= 0 or atr <= 0:
        return None
    budget = equity * risk(equity, peak)
    units = min(budget / (abs(price - float(stop)) + price * COST), equity / price)
    size = (Decimal(str(units)) / value / lot).to_integral_value(rounding=ROUND_DOWN) * lot
    if size < minimum or size > Decimal(spec["maxMktSz"]):
        return None
    return format(size, "f"), format(stop, "f")
