"""Market Hunter: scoring, forward-only paper execution, durable research ledger."""
from dataclasses import asdict
import json
from statistics import fmean
import sqlite3

HORIZONS = (5,15,30,60,240,720)
COST = .002
MAX_HOLD = 360


def score(market, bars, btc):
    last = bars[-1]
    prior = bars[:-5]
    r5 = last.close/bars[-6].close-1
    r15 = last.close/bars[-16].close-1
    r60 = last.close/bars[-61].close-1
    relative = r15-(btc[-1].close/btc[-16].close-1)
    volume = sum(b.volume for b in bars[-5:])
    typical = fmean(b.volume for b in prior[-60:])*5
    if not typical or volume < 25_000 or not last.volume:
        return None
    rvol = volume/typical
    atr = fmean(max(b.high,a.close)-min(b.low,a.close) for a,b in zip(prior[-21:-1],prior[-20:]))
    if not atr:
        return None
    expansion = fmean(b.high-b.low for b in bars[-5:])/atr
    side = 1 if r5 > 0 else -1
    edge = max(b.high for b in prior[-20:]) if side>0 else min(b.low for b in prior[-20:])
    points = (25*min(abs(r5)/.04,1) + 25*min(rvol/5,1)
              + 20*min(max(0,side*relative)/.05,1) + 15*min(expansion/3,1)
              + 15*min(max(0,side*r60)/.08,1))
    eligible = (points >= 70 and rvol >= 2 and side*r15>0 and side*relative>0
                and side*(last.close-edge)>0 and (side>0 or market.venue=="swap"))
    return dict(**asdict(market), minute=last.minute, score=round(points,3),
                side=side, entry_signal=eligible, price=last.close, atr=atr,
                r5=r5,r15=r15,r60=r60,relative=relative,rvol=rvol,expansion=expansion)


def connect(path, capital):
    db = sqlite3.connect(path,timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS wallet(id INTEGER PRIMARY KEY, cash REAL, peak REAL, paused INTEGER);
    CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, code TEXT, side INTEGER,
        opened INTEGER, entry REAL, units REAL, distance REAL, stop REAL, best REAL,
        checked INTEGER, closed INTEGER, exit REAL, pnl REAL, reason TEXT, factors TEXT);
    CREATE UNIQUE INDEX IF NOT EXISTS one_open ON trades((1)) WHERE closed IS NULL;
    CREATE TABLE IF NOT EXISTS scans(minute INTEGER PRIMARY KEY, coverage INTEGER, total INTEGER, ranking TEXT);
    CREATE TABLE IF NOT EXISTS bars(code TEXT,minute INTEGER,high REAL,low REAL,close REAL, PRIMARY KEY(code,minute));
    CREATE TABLE IF NOT EXISTS signals(code TEXT, minute INTEGER, price REAL, side INTEGER,
        factors TEXT, PRIMARY KEY(code,minute));
    CREATE TABLE IF NOT EXISTS outcomes(code TEXT,minute INTEGER,horizon INTEGER,
        ret REAL,mfe REAL,mae REAL,PRIMARY KEY(code,minute,horizon));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, body TEXT, sent INTEGER DEFAULT 0);
    """)
    db.execute("INSERT OR IGNORE INTO wallet VALUES(1,?,?,0)",(capital,capital))
    db.commit()
    return db


def note(db, text):
    db.execute("INSERT INTO messages(body) VALUES(?)",(text,))


def current(db):
    return db.execute("SELECT * FROM trades WHERE closed IS NULL").fetchone()


def enter(db, signal, minute, price, fixed=0):
    cash, peak, paused = db.execute("SELECT cash,peak,paused FROM wallet").fetchone()
    if paused or current(db) or not signal["entry_signal"] or minute != signal["minute"]+1:
        return
    if not price > 0 or abs(price/signal["price"]-1) > .01:
        return
    if signal["venue"]=="alpha" and signal["side"]<0:
        return
    distance = max(2*signal["atr"],price*.01)
    if distance > price*.08:
        return
    recent = db.execute("SELECT 1 FROM trades WHERE code=? AND closed>?",(signal["code"],minute-60))
    if recent.fetchone():
        return
    units = min(cash/price,cash*.005/(distance+price*COST))
    if fixed:
        units = min(fixed,cash)/price
    stop = price-signal["side"]*distance
    db.execute("""INSERT INTO trades(code,side,opened,entry,units,distance,stop,best,checked,factors)
                  VALUES(?,?,?,?,?,?,?,?,?,?)""",
               (signal["code"],signal["side"],minute,price,units,distance,stop,price,minute-1,
                json.dumps(signal)))
    direction = "多" if signal["side"]>0 else "空"
    note(db,f"模拟开{direction} {signal['code']} 评分 {signal['score']} 成交 {price:g} "
            f"名义 {units*price:.2f} U 止损 {stop:g} {signal['contract']}")


def advance(db, bars):
    pos = current(db)
    if not pos:
        return
    side, stop, best = pos["side"],pos["stop"],pos["best"]
    cash, peak, paused = db.execute("SELECT cash,peak,paused FROM wallet").fetchone()
    if bars[0].minute > pos["checked"]+1:
        raise ValueError("持仓行情缺口超过缓存，需补齐分钟线")
    for b in bars:
        if b.minute <= pos["checked"]:
            continue
        reason = None
        price = b.close
        adverse = b.low if side>0 else b.high
        if b.minute == pos["opened"]:
            # High/low may predate our quote. Only the close is observable after entry.
            adverse = b.close
        if side*(adverse-stop) <= 0:
            if b.minute != pos["opened"]:
                price = min(stop,b.open) if side>0 else max(stop,b.open)
            reason = "保护退出"
        elif b.minute-pos["opened"]>=MAX_HOLD:
            reason = "到期退出"
        pnl = pos["units"]*(side*(price-pos["entry"])-COST*pos["entry"])
        equity = cash+pnl
        peak = max(peak,equity)
        if equity <= peak*.92:
            paused = 1
            reason = reason or "回撤暂停"
        db.execute("UPDATE wallet SET peak=?,paused=?",(peak,paused))
        if reason:
            db.execute("UPDATE trades SET closed=?,exit=?,pnl=?,reason=? WHERE id=?",
                       (b.minute,price,pnl,reason,pos["id"]))
            db.execute("UPDATE wallet SET cash=?",(equity,))
            note(db,f"模拟平仓 {pos['code']} {reason} {price:g} 持仓 {b.minute-pos['opened']} 分 "
                    f"净盈亏 {pnl:+.4f} U 权益 {equity:.2f} U")
            return
        # Only move protection after this bar, never use its high to exit on its earlier low.
        best = max(side*best,side*price)*side
        stop = side*max(side*stop,side*best-2*pos["distance"])
        db.execute("UPDATE trades SET checked=?,stop=?,best=? WHERE id=?",
                   (b.minute,stop,best,pos["id"]))


def observe(db, code, bars):
    db.executemany("INSERT OR IGNORE INTO bars VALUES(?,?,?,?,?)",
                   [(code,b.minute,b.high,b.low,b.close) for b in bars])
    end = bars[-1].minute
    for signal in db.execute("SELECT * FROM signals WHERE code=? AND minute BETWEEN ? AND ?",
                             (code,end-839,end-5)):
        t = signal["minute"]
        for h in HORIZONS:
            if t+h > end:
                continue
            if db.execute("SELECT 1 FROM outcomes WHERE code=? AND minute=? AND horizon=?",
                          (code,t,h)).fetchone():
                continue
            rows = db.execute("SELECT high,low,close FROM bars WHERE code=? AND minute>? AND minute<=? ORDER BY minute",
                              (code,t,t+h)).fetchall()
            if len(rows)!=h:
                continue
            price, side = signal["price"],signal["side"]
            extremes = [side*(v/price-1) for v in (max(r[0] for r in rows),min(r[1] for r in rows))]
            db.execute("INSERT INTO outcomes VALUES(?,?,?,?,?,?)",
                       (code,t,h,side*(rows[-1][2]/price-1),max(0,*extremes),min(0,*extremes)))
