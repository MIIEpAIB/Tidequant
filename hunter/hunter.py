"""Standalone public scanner. No exchange credentials or order gateway."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
import time
from urllib.parse import urlencode
from urllib.request import urlopen

import engine
import markets

MODE = os.getenv("HUNTER_MODE","paper")


def deliver(db):
    token = os.getenv("TG_TOKEN")
    chat = os.getenv("TG_CHAT_ID")
    if not token or not chat:
        return
    for row in db.execute("SELECT * FROM messages WHERE sent=0 ORDER BY id LIMIT 4").fetchall():
        payload = urlencode(dict(chat_id=chat,text=f"[Hunter {MODE}] "+row["body"])).encode()
        try:
            with urlopen("https://api.telegram.org/bot"+token+"/sendMessage",payload,timeout=5) as r:
                if not json.load(r)["ok"]:
                    return
        except Exception:
            logging.warning("Telegram unavailable, queued")
            return
        with db:
            db.execute("UPDATE messages SET sent=1 WHERE id=?",(row["id"],))


def quote(signal):
    code = signal["code"]
    if signal["venue"]=="swap":
        r = markets.public(markets.OKX,"market/ticker",instId=code)[0]
        bid, ask = float(r["bidPx"]), float(r["askPx"])
        if not 0<bid<=ask<=bid*1.003 or abs(time.time()-int(r["ts"])/1000)>20:
            return 0
        return ask if signal["side"]==1 else bid
    r = markets.public(markets.ALPHA,"alpha-trade/ticker",symbol=code)
    if abs(time.time()-int(r["closeTime"])/1000)>20:
        return 0
    return float(r["lastPrice"])


def report(db):
    if MODE!="paper":
        row = db.execute("SELECT data FROM broker WHERE id=1").fetchone()
        if not row:
            return "尚无交易所快照"
        s=json.loads(row[0])
        return f"{MODE} 最近权益 {s.get('equity')} 暂停 {s['paused']} 持仓 {s['pos']} 待确认 {s['pending']}"
    wallet = dict(db.execute("SELECT * FROM wallet").fetchone())
    pos = engine.current(db)
    trades,wins,losses = db.execute("""SELECT count(*),total(max(pnl,0)),total(max(-pnl,0))
                                        FROM trades WHERE closed IS NOT NULL""").fetchone()
    pf = f"{wins/losses:.3f}" if losses else "NA"
    status = f"已结算 {wallet['cash']:.2f} U 暂停 {bool(wallet['paused'])} 完整交易 {trades} PF {pf}"
    if pos:
        status += f" 持仓 {pos['code']} 方向 {pos['side']} 止损 {pos['stop']:g}"
    last = db.execute("SELECT * FROM scans ORDER BY minute DESC LIMIT 1").fetchone()
    if last:
        stamp = time.strftime("%F %R UTC",time.gmtime(last["minute"]*60))
        ranking = json.loads(last["ranking"])
        status += f"\n{stamp} 扫描 {last['coverage']}/{last['total']} "
        status += " ".join(f"{r['token']} {r['score']:.1f}" for r in ranking[:5])
    for h,n,ret,mfe,mae in db.execute("""SELECT horizon,count(*),avg(ret),avg(mfe),avg(mae)
                                          FROM outcomes GROUP BY horizon ORDER BY horizon"""):
        status += f"\n{h}m n={n} 毛收益 {ret:.2%} MFE {mfe:.2%} MAE {mae:.2%}"
    return status


def scan(db, universe, end, fixed, broker=None):
    if db.execute("SELECT 1 FROM scans WHERE minute=?",(end-1,)).fetchone():
        return
    pos = engine.current(db)
    codes = [pos["code"]] if pos else []
    codes += [markets.BTC] + [m.code for m in universe]
    codes += [r[0] for r in db.execute("SELECT DISTINCT code FROM signals WHERE minute>=?",(end-840,))]
    series = {}
    with ThreadPoolExecutor(10) as executor:
        jobs = {executor.submit(markets.candles,code,end):code for code in dict.fromkeys(codes)}
        for job in as_completed(jobs):
            code = jobs[job]
            try:
                series[code] = job.result()
            except Exception as exc:
                logging.warning("%s %s",code,exc)
    if pos and pos["code"] not in series:
        raise RuntimeError("持仓行情缺失，暂停本轮 "+pos["code"])
    btc = series.get(markets.BTC)
    ranking = []
    coverage = sum(m.code in series for m in universe)
    if btc:
        for m in universe:
            if m.code in series:
                candidate = engine.score(m,series[m.code],btc)
                if candidate:
                    ranking.append(candidate)
    ranking.sort(key=lambda c:-c["score"])
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM scans WHERE minute>=?",(end-1,)).fetchone():
            return
        if pos:
            engine.advance(db,series[pos["code"]])
        db.execute("INSERT INTO scans VALUES(?,?,?,?)",(end-1,coverage,len(universe),json.dumps(ranking[:10])))
        for item in ranking:
            if not item["entry_signal"]:
                continue
            code = item["code"]
            if not db.execute("SELECT 1 FROM signals WHERE code=? AND minute>?",(code,end-31)).fetchone():
                db.execute("INSERT INTO signals VALUES(?,?,?,?,?)",
                           (code,end-1,item["price"],item["side"],json.dumps(item)))
                engine.note(db,f"异动 {code} 方向 {item['side']} 评分 {item['score']} "
                               f"5m {item['r5']:+.2%} RVOL {item['rvol']:.1f} {item['contract']}")
        watched = db.execute("SELECT DISTINCT code FROM signals WHERE minute>=?",(end-840,)).fetchall()
        for row in watched:
            if row[0] in series:
                engine.observe(db,row[0],series[row[0]])
        db.execute("DELETE FROM bars WHERE minute<?",(end-840,))
        db.execute("DELETE FROM scans WHERE minute<?",(end-7*1440,))
        if not btc or coverage < .8*len(universe):
            logging.warning("BTC unavailable or coverage below 80%%, entries blocked")
            if end%15==0:
                engine.note(db,"行情覆盖不足，跳过入场")
        elif broker is None and not pos and not db.execute("SELECT paused FROM wallet").fetchone()[0]:
            for item in ranking:
                if item["entry_signal"] and int(time.time()//60)==end:
                    try:
                        price = quote(item)
                    except Exception as exc:
                        logging.warning("报价失败 %s",exc)
                        break
                    engine.enter(db,item,int(time.time()//60),price,fixed)
                    if engine.current(db):
                        break
        if end%60==0:
            engine.note(db,report(db))
    logging.info("scanned %d/%d, top %s",coverage,len(universe),
                 [(r["token"],r["score"]) for r in ranking[:5]])
    if broker and btc and coverage>=.8*len(universe):
        broker.enter(ranking,end,quote)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action",choices=["run","once","report","history","check","resume"])
    parser.add_argument("--db",default=os.getenv("HUNTER_DB","hunter.sqlite3"))
    parser.add_argument("--limit",type=int,default=int(os.getenv("HUNTER_LIMIT","132")))
    parser.add_argument("--okx-only",action="store_true",default=os.getenv("HUNTER_OKX_ONLY")=="1")
    args = parser.parse_args()
    if MODE not in ("paper","demo","live"):
        parser.error("Invalid HUNTER_MODE")
    if MODE!="paper":
        if args.action=="once":
            parser.error("once 仅支持 paper")
        os.environ["MODE"]=MODE
        args.okx_only=True
        args.db+="."+MODE
    elif args.action in ("check","resume"):
        parser.error("需要 demo 或 live 模式")
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(message)s")
    capital = float(os.getenv("HUNTER_CAPITAL","680"))
    fixed = float(os.getenv("HUNTER_FIXED","0"))
    if not 1<=args.limit<=500 or not 0<capital<=1e9 or not 0<=fixed<=capital:
        parser.error("Invalid pool size or capital")
    if args.action in ("report","history") and not os.path.isfile(args.db):
        parser.error("Database not found")
    if args.action=="check":
        from broker import Broker
        Broker(engine.connect(":memory:",capital),MODE,True).check()
        return
    if os.name=="posix" and args.action in ("once","run","resume") and args.db!=":memory:":
        import fcntl
        lock = open(args.db+".lock","a")
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("Scanner already running for this database")
    db = engine.connect(args.db,capital)
    if args.action=="report":
        print(report(db))
        return
    if args.action=="history":
        if MODE!="paper":
            for row in db.execute("SELECT body FROM messages ORDER BY id DESC LIMIT 30"):
                print(row[0])
            return
        for row in db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 20"):
            print(json.dumps(dict(row),ensure_ascii=False))
        return
    if MODE!="paper":
        from broker import Broker
        broker=Broker(db,MODE)
        if args.action=="resume":
            broker.check()
            require_flat=not broker.s["pending"] and not broker.s["pos"]
            if not require_flat or broker.balance()[0]<=broker.s["peak"]*.92:
                parser.error("存在待核对订单、仓位或回撤限制")
            broker.s["paused"]=False
            broker.save("已人工恢复")
            return
        last_scan=0
        last_delivery=0
        broker.save("启动 OKX "+MODE)
    else:
        broker=None
    universe = []
    refresh = last_warning = 0
    while True:
        try:
            if broker:
                ready=broker.manage()
                now=int(time.time()//60)
                if not ready or last_scan>=now or time.time()%60<3:
                    if not broker.s["pending"] and time.time()-last_delivery>=60:
                        last_delivery=time.time()
                        deliver(db)
                    time.sleep(1 if broker.s["pending"] else 5)
                    continue
                last_scan=now
            if time.time()>=refresh:
                fresh,errors = markets.pool(args.limit,not args.okx_only)
                if errors:
                    logging.warning("%s",errors)
                    with db:
                        engine.note(db,"行情源降级 "+" ".join(errors)[:250])
                universe = fresh or universe
                refresh = time.time()+(1800 if fresh else 60)
            if not universe and not engine.current(db):
                raise RuntimeError("No market data available")
            scan(db,universe,int(time.time()//60),fixed,broker)
            if broker and broker.s["pending"]:
                continue
            deliver(db)
            if args.action=="once":
                print(report(db))
                return
        except Exception as exc:
            logging.exception("scan failed")
            if broker and broker.s["pending"] and not broker.s["paused"]:
                broker.s["paused"]=True
                broker.save("订单状态异常，暂停新开仓并继续核对，请查看 OKX")
            if args.action=="once":
                raise
            if time.time()-last_warning>=300:
                with db:
                    engine.note(db,str(exc)[:250])
                last_warning=time.time()
                deliver(db)
        time.sleep(5 if broker else 63-time.time()%60)


if __name__=="__main__":
    main()
