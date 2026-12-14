import argparse
import time
from okx import instrument, request
from strategy import Bar, HOUR, SYMBOLS, Trend, COST, plan


def load(symbol, end, count):
    data = {}
    cursor = end
    while len(data) < count:
        rows = request("market/history-candles", instId=symbol, bar="1H", after=cursor, limit=300)
        if not rows or min(int(r[0]) for r in rows) >= cursor:
            raise ValueError("Insufficient history")
        cursor = min(int(r[0]) for r in rows)
        data.update({int(r[0]): Bar.parse(r) for r in rows if r[8] == "1"})
        time.sleep(.15)
    return [data[t] for t in range(end - count * HOUR, end, HOUR)]


def simulate(data, specs, days, settings):
    trends = {s: Trend(*settings) for s in SYMBOLS}
    cash = peak = 680.
    worst = 0
    holding = None
    paused = False
    results = []
    for index in range(600 + days * 24):
        bars = {s: data[s][index] for s in SYMBOLS}
        if index >= 600:
            exit_price = None
            if holding:
                if trends[holding].exit_side == side:
                    exit_price = bars[holding].open
            elif not paused:
                for symbol, trend in trends.items():
                    if not trend.signal:
                        continue
                    entry = bars[symbol].open
                    side = trend.signal
                    order = plan(specs[symbol], entry, side, trend.atr, cash, peak)
                    if order:
                        holding = symbol
                        units = float(order[0]) * float(specs[symbol]["ctVal"])
                        stop = float(order[1])
                        break
            equity = cash
            if holding:
                bar = bars[holding]
                if exit_price is None:
                    if side == 1 and bar.low <= stop:
                        exit_price = min(bar.open, stop)
                    if side == -1 and bar.high >= stop:
                        exit_price = max(bar.open, stop)
                if index == 599 + days * 24 and exit_price is None:
                    exit_price = bar.close
                pnl = units * (side * ((exit_price or bar.close) - entry) - entry * COST)
                equity += pnl
                if exit_price is not None:
                    results.append(pnl)
                    cash = equity
                    holding = None
            peak = max(peak, equity)
            worst = max(worst, 1 - equity / peak)
            paused |= equity <= peak * .92
        for symbol in SYMBOLS:
            trends[symbol].update(bars[symbol])
    wins = [p for p in results if p > 0]
    losses = -sum(p for p in results if p < 0)
    print(settings, f"trades={len(results)} weekly={len(results)*7/days:.2f} equity={cash:.2f}"
          f" DD={worst:.2%} win={len(wins)/max(1,len(results)):.2%}"
          f" PF={sum(wins)/losses if losses else float('nan'):.2f} paused={paused}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=90)
    days = parser.parse_args().days
    end = int(request("public/time")[0]["ts"]) // HOUR * HOUR
    print("end UTC", time.strftime("%F %T", time.gmtime(end / 1000)), "days", days, "cost", COST)
    specs = {s: instrument(s) for s in SYMBOLS}
    data = {s: load(s, end, 600 + days * 24) for s in SYMBOLS}
    for settings in [(20,10,False), (20,10,True), (55,20,True), (15,7,True)]:
        simulate(data, specs, days, settings)
