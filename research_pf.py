"""Offline M1 profit-factor comparison. No trading requests."""
import csv
import json
import sys
from pathlib import Path
from datetime import datetime, timezone

import strategy
from strategy import Bar, HOUR, SYMBOLS, Trend, plan

END = 1797249600000
WINDOW = 90 * 24
START = END - 12 * WINDOW * HOUR
MODELS = {
    "M1": (20, 10),
    "slow": (55, 20),
    "long_exit": (20, 20),
    "momentum": (20, 10),
    "cost_filter": (20, 10),
    "buffer": (20, 10),
    "dual": (20, 10),
    "slow_cost": (55, 20),
    "btc_only": (20, 10),
}


def read_data(root, symbol):
    records = {}
    for path in root.glob(symbol + "-*.json"):
        for row in json.loads(path.read_text()):
            if row[8] == "1":
                records[int(row[0])] = Bar.parse(row)
    return [records[t] for t in range(START - 600 * HOUR, END, HOUR)]


def features(bars, periods):
    trend = Trend(*periods)
    output = []
    for i, bar in enumerate(bars):
        trend.update(bar)
        if i < 599 or i == len(bars) - 1:
            continue
        side = trend.signal
        aligned = all(side * (bar.close - bars[i-k].close) > 0 for k in (24, 72, 168))
        buffered = False
        if side:
            prior = bars[i-periods[0]:i]
            edge = max(b.high for b in prior) if side > 0 else min(b.low for b in prior)
            buffered = side * (bar.close - edge) >= .25 * trend.atr
        output.append((side, trend.exit_side, trend.atr, aligned, buffered,
                       2 * trend.atr >= .02 * bar.close))
    return output


def simulate(start, length, model, signals, bars, specs, cost):
    strategy.COST = cost
    cash = peak = 680.
    dd = 0
    held = None
    paused = False
    pnl = []
    for i in range(start, start + length):
        exit_price = None
        if held:
            if signals[held][i][1] == direction:
                exit_price = bars[held][600+i].open
        elif paused:
            break
        else:
            for symbol in (SYMBOLS[:1] if model == "btc_only" else SYMBOLS):
                side, _, atr, aligned, buffered, liquid = signals[symbol][i]
                if not side or (model in ("momentum","dual") and not aligned):
                    continue
                if model in ("cost_filter","dual","slow_cost") and not liquid:
                    continue
                if model == "buffer" and not buffered:
                    continue
                entry = bars[symbol][600+i].open
                order = plan(specs[symbol], entry, side, atr, cash, peak)
                if order:
                    held, direction = symbol, side
                    units = float(order[0]) * float(specs[held]["ctVal"])
                    stop = float(order[1])
                    break
        if held:
            bar = bars[held][600+i]
            if exit_price is None:
                if direction == 1 and bar.low <= stop:
                    exit_price = min(stop, bar.open)
                elif direction == -1 and bar.high >= stop:
                    exit_price = max(stop, bar.open)
                elif i == start + length - 1:
                    exit_price = bar.close
            change = units * (direction * ((exit_price or bar.close) - entry) - entry * cost)
            equity = cash + change
            if exit_price is not None:
                cash = equity
                pnl.append(change)
                held = None
            peak = max(peak, equity)
            dd = max(dd, 1 - equity / peak)
            paused |= equity <= peak * .92
    return pnl, dd, paused


def summary(model, cost, group, runs, days):
    pnl = [v for values, _, _ in runs for v in values]
    loss = -sum(x for x in pnl if x < 0)
    gain = sum(x for x in pnl if x > 0)
    return dict(model=model, cost=cost, period=group, trades=len(pnl),
                weekly=round(7*len(pnl)/days, 2), net=round(sum(pnl), 2),
                PF=round(gain/loss, 3) if loss else None,
                DD_pct=round(100*max(r[1] for r in runs), 2),
                pauses=sum(r[2] for r in runs),
                profitable_windows=sum(sum(r[0]) > 0 for r in runs),
                PF_ex_best=round((gain-max(pnl, default=0))/loss, 3) if loss else None)


def main(root):
    specs = json.loads((root/"spec.json").read_text())
    bars = {s: read_data(root, s) for s in SYMBOLS}
    cache = {p: {s: features(bars[s], p) for s in SYMBOLS} for p in set(MODELS.values())}
    rows = []
    for name, periods in MODELS.items():
        for cost in (.002, .004, 0):
            args = name, cache[periods], bars, specs, cost
            runs = [simulate(i*WINDOW, WINDOW, *args) for i in range(12)]
            for i, run in enumerate(runs):
                date = datetime.fromtimestamp((START+i*WINDOW*HOUR)/1000, timezone.utc)
                rows.append(summary(name,cost,date.isoformat(),[run],90))
            for group, subset in [("first8",runs[:8]),("next3",runs[8:11]),
                                  ("last4",runs[8:]),("all12",runs)]:
                rows.append(summary(name,cost,group,subset,90*len(subset)))
            continuous = simulate(0, 12*WINDOW, *args)
            rows.append(summary(name,cost,"continuous",[continuous],1080))
    with open("TideQuant-PF.csv","w",newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
