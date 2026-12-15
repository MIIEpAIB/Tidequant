"""Explicit live execution or isolated offline research."""
import argparse
from collections import defaultdict
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import urlencode
from urllib.request import urlopen

import feed
import markets
from research import Lab, connect, read, write, MODELS, CAPITAL


def replay(source,target,start,end,expected=0,warmup=4320):
    lab=Lab(target)
    if lab.t!=-1:
        raise ValueError("回放需要独立空库")
    t0=start-warmup
    group={}
    last=None

    def process(t,frame):
        for c,(b,m) in frame.items():
            write(target,c,b,m)
        if t<start:
            for c,(b,m) in frame.items():
                lab.append(c,b,m)
            return
        health=source.execute("SELECT total,lag FROM health WHERE t=?",(t,)).fetchone()
        n,lag=health if health else (expected or len(frame),0)
        lab.step(t,frame,n,lag)
    with target:
        for code,b,m in read(source,t0,end):
            if last is not None and b.minute!=last:
                process(last,group)
                group={}
            last=b.minute
            group[code]=(b,m)
        if group:
            process(last,group)
        lab.checkpoint()


def stats(db,start=0,end=10**12):
    results=[]
    for model,label in MODELS.items():
        rows=list(db.execute("SELECT pnl,cost FROM trials WHERE model=? AND signal>=? AND closed<? ORDER BY closed",
                             (model,start,end)))
        net=[r[0] for r in rows]
        def pf(values):
            loss=-sum(x for x in values if x<0)
            return round(sum(x for x in values if x>0)/loss,3) if loss else None
        cash=peak=CAPITAL
        dd=0
        for p in net:
            cash+=p
            peak=max(peak,cash)
            dd=max(dd,1-cash/peak)
        results.append(dict(model=model,label=label,n=len(net),net=round(sum(net),4),
                            win=round(sum(x>0 for x in net)/len(net)*100,1) if net else None,
                            pf=pf(net),stress=pf([p-fee for p,fee in rows]),dd=round(100*dd,3)))
    return results


def rolling(db,first,last,span):
    """Predeclared selection using only completed trades in earlier windows."""
    for cut in range(first+2*span,last+1,span):
        train=stats(db,cut-2*span,cut-span)
        validation=stats(db,cut-span,cut)
        eligible=[v for a,v in zip(train,validation)
                  if min(a["n"],v["n"])>=10 and a["net"]>0 and (v["stress"] or 0)>1]
        selected=max(eligible,key=lambda v:v["net"])["model"] if eligible else None
        test=stats(db,cut,cut+span)
        yield dict(start=cut,selected=selected,
                   unseen=next((s for s in test if s["model"]==selected),None))


def summary(db,live=False):
    last=db.execute("SELECT * FROM health ORDER BY t DESC LIMIT 1").fetchone()
    if not last and live:
        from live_v3 import snapshot
        return dict(live=snapshot(db),board=[],events=[],forward=[])
    if not last:
        return {"status":"正在预热"}
    t=last["t"]
    state=json.loads(db.execute("SELECT data FROM checkpoint").fetchone()[0])
    board=[json.loads(r[0]) for r in db.execute("SELECT details FROM board WHERE t=?",(t,))]
    board.sort(key=lambda s:-s["score"])
    for s in board:
        s["line"]=[r[0] for r in db.execute("SELECT c FROM frames WHERE code=? AND t>? AND t<=? ORDER BY t",
                                            (s["code"],t-60,t))]
    events=[dict(r) for r in db.execute("SELECT * FROM events ORDER BY t DESC LIMIT 40")]
    for e in events:
        details=json.loads(e["details"])
        e["details"]=details["stage"] if isinstance(details,dict) else details
    if live:
        from live_v3 import snapshot
        return dict(last=dict(last),live=snapshot(db),board=board,events=events,forward=[])
    return dict(last=dict(last),models=stats(db),board=board,events=events,positions=state["positions"],
                paused=state["paused"],forward=[dict(r) for r in db.execute(
                    "SELECT horizon,count(*) n,avg(ret) ret,avg(mfe) mfe,avg(mae) mae FROM forward GROUP BY horizon ORDER BY horizon")])


def dashboard_page(live):
    html=Path(__file__).with_name("dashboard.html").read_text(encoding="utf8")
    if live:
        before,after=html.split("</footer>",1)
        html=before.split("<footer>",1)[0].replace("研究模拟　·　无真实下单","OKX 实盘　·　真实资金").replace(
            "六组实验 · 已平仓净值","OKX 委托与成交 · 最近 40 条").replace(
            "首次点火后 · 顺信号方向毛收益","实盘执行日志")
        html+="<footer>实盘账本 · 以 OKX 成交和账单为准</footer>"+after
    return html.encode()


def dashboard(path,port,live=False):
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    html=dashboard_page(live)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path=="/":
                body,mime=html,"text/html"
            elif self.path=="/api":
                db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
                db.row_factory=sqlite3.Row
                try:
                    db.execute("BEGIN")
                    body=json.dumps(summary(db,live),allow_nan=False).encode()
                    mime="application/json"
                finally:
                    db.close()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type",mime+"; charset=utf-8")
            self.send_header("Cache-Control","no-store")
            self.end_headers()
            self.wfile.write(body)
        def log_message(self,*args):
            pass
    ThreadingHTTPServer(("127.0.0.1",port),Handler).serve_forever()


def export(db,path):
    html=Path(__file__).with_name("dashboard.html").read_text(encoding="utf8")
    data=json.dumps(summary(db),allow_nan=False).replace("<","\\u003c")
    html=html.replace("await (await fetch('/api')).json()",data)
    html=html.replace("update();setInterval(update,10000)","update()")
    html=html.replace("每 10 秒刷新","历史回放快照").replace("数据滞后","历史快照")
    with open(path,"x",encoding="utf8") as output:
        output.write(html)


def notify(body):
    token=os.getenv("TG_TOKEN")
    chat=os.getenv("TG_CHAT_ID")
    if not token or not chat:
        return
    try:
        with urlopen("https://api.telegram.org/bot"+token+"/sendMessage",
                     urlencode(dict(chat_id=chat,text="[V3 研究模拟] "+body[:3000])).encode(),timeout=6) as r:
            if not json.load(r)["ok"]:
                logging.warning("Telegram 未确认")
    except Exception:
        logging.warning("Telegram 发送失败")


def announce(db,t):
    lines=[]
    for r in db.execute("SELECT * FROM events WHERE t=?",(t,)):
        if r["kind"]=="signal":
            s=json.loads(r["details"])
            lines.append(f"{r['code']} 首次点火 {r['side']:+} 评分 {s['score']} 量比 {s['rvol']:.1f}")
        else:
            lines.append(f"{r['code']} {r['kind']} {json.loads(r['details'])}")
    for r in db.execute("SELECT * FROM trials WHERE closed=?",(t,)):
        lines.append(f"{r['model']} {r['code']} {r['reason']} 净 {r['pnl']:+.4f} U")
    if (t+1)%60==0:
        lines.append("整点 "+str(dict(db.execute("SELECT * FROM health WHERE t=?",(t,)).fetchone())))
    if lines:
        threading.Thread(target=notify,args=("\n".join(lines),),daemon=True).start()


def run(db,args,execution=None):
    lab=Lab(db,execution.models if execution else ())
    db.execute("CREATE TABLE IF NOT EXISTS seconds(code TEXT,t INTEGER,data TEXT,PRIMARY KEY(t,code))")
    if args.port:
        threading.Thread(target=dashboard,args=(args.db,args.port,bool(execution)),daemon=True).start()
    try:
        collect(db,args,execution,lab)
    finally:
        if getattr(args,"stream",None):
            args.stream.stop.set()


def collect(db,args,execution,lab):
    stream=None
    refresh=0
    members=set()
    while True:
        if execution and not execution.worker.is_alive():
            raise SystemExit("交易线程已退出")
        now=int(time.time()//60)
        watch={w["code"] for w in lab.s["watch"]}
        watch.update(p["code"] for key in ("pending","positions") for p in lab.s[key].values())
        if now>=refresh:
            pool,errors=markets.pool(args.limit,False)
            if pool:
                members={m.code for m in pool}
                refresh=now+30
            elif not members:
                raise RuntimeError(str(errors))
            else:
                refresh=now+1
        codes=members|watch|{markets.BTC}
        if stream is None or codes!=subscribed:
            new=feed.Feed()
            new.start(sorted(codes))
            if stream:
                stream.stop.set()
            stream=new
            args.stream=stream
            subscribed=codes
            cold=[c for c in codes if len(lab.bars[c])<119]
            if cold:
                batch=feed.fetch(cold,now-120,now)
                with db:
                    for c,bars in batch.items():
                        for b in sorted(bars,key=lambda x:x.minute):
                            if lab.t<0 or b.minute<=lab.t:
                                write(db,c,b,{"warm":True})
                                if not lab.bars[c] or b.minute>lab.bars[c][-1].minute:
                                    lab.append(c,b,{})
            if lab.t<0:
                lab.t=now-1
        end=int(time.time()//60)
        if lab.t>=end-1 or time.time()%60<1.5:
            time.sleep(.2)
            continue
        start=max(lab.t+1,end-120)
        # Give exchange confirmations a short grace period before REST fan-out.
        while time.time()<end*60+2.6:
            with stream.lock:
                if all((c,end-1) in stream.frames for c in codes):
                    break
            time.sleep(.05)
        latest=stream.take(codes,end-1)
        missing=[c for c in codes if latest[c][0] is None or start<end-1]
        patch=feed.fetch(missing,start,end) if missing else {}
        with stream.lock:
            for c in missing:
                b=stream.frames.pop((c,end-1),None)
                if b:
                    latest[c]=(b,*latest[c][1:])
        by_minute=defaultdict(dict)
        for code,bars in patch.items():
            for b in bars:
                by_minute[b.minute][code]=(b,{"repair":True,"member":code in members})
        with db:
            for code,(b,m,seconds) in latest.items():
                if b:
                    m["member"]=code in members
                    by_minute[end-1][code]=(b,m)
                if seconds:
                    db.execute("INSERT OR REPLACE INTO seconds VALUES(?,?,?)",(code,end-1,json.dumps(seconds)))
            for t in range(start,end):
                frame=by_minute[t]
                for code,(b,m) in frame.items():
                    write(db,code,b,m)
                lag=time.time()-(t+1)*60
                lab.step(t,frame,len(members),lag)
                logging.info("V3 %d/%d lag=%.2fs REST=%d",len(frame),len(codes),lag,len(missing))
            lab.checkpoint()
            if end%60==0:
                db.execute("DELETE FROM seconds WHERE t<?",(end-2880,))
        if execution:
            execution.offer(end-1,lab.candidates)
            import engine
            with db:
                for event in db.execute("SELECT * FROM events WHERE t=? AND kind='signal'",(end-1,)):
                    signal=json.loads(event["details"])
                    engine.note(db,f"观察 {event['code']} 方向 {event['side']:+} 评分 {signal['score']}，非成交")
                if end%60==0:
                    state=json.loads(db.execute("SELECT data FROM broker WHERE id=1").fetchone()[0])
                    engine.note(db,f"整点 行情 {len(frame)}/{len(codes)} 延迟 {lag:.2f}s "
                                f"最近权益 {state.get('equity')} U 暂停 {state['paused']} "
                                f"持仓 {(state['pos'] or {}).get('code','无')} 待核对 {bool(state['pending'])}")
        else:
            announce(db,end-1)
        for code in set(lab.bars)-codes:
            lab.bars.pop(code,None)
            lab.oi.pop(code,None)
            lab.s["states"].pop(code,None)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=["run","report","web","download","replay","export","live","check","resume","status"])
    p.add_argument("--db",default=os.getenv("V3_DB","research.sqlite3"))
    p.add_argument("--limit",type=int,default=132)
    p.add_argument("--port",type=int,default=8787)
    p.add_argument("--symbols",default="ETH,SOL")
    p.add_argument("--days",type=int,default=7)
    p.add_argument("--out")
    p.add_argument("--fold-days",type=int,default=7)
    a=p.parse_args()
    if not 1<=a.limit<=500 or a.days<1 or a.fold_days<1:
        p.error("invalid range")
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(message)s")
    if a.action in ("replay","report","web","export") and not Path(a.db).is_file():
        p.error("找不到研究数据库")
    if a.action in ("live","check","resume","status"):
        a.db+=".live"
        if a.action=="status":
            from live_v3 import snapshot
            db=sqlite3.connect(Path(a.db).resolve().as_uri()+"?mode=ro",uri=True)
            print(json.dumps(snapshot(db),ensure_ascii=False,indent=2))
            return
        import live_v3
        models=live_v3.settings()
        if a.action=="check":
            import engine
            from broker import Broker
            Broker(engine.connect(":memory:",680),"live",True).check()
            print("V3 实盘策略",",".join(models),"仅检查，未下单")
            return
    elif a.action=="run" and os.getenv("HUNTER_MODE")=="live":
        p.error("实盘请使用 live 命令")
    if a.db.endswith(".live") and a.action not in ("live","resume"):
        p.error("实盘库请使用 status")
    if a.action in ("run","download","live","resume") and os.name=="posix":
        import fcntl
        lock=open(a.db+".lock","a")
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    db=connect(a.db)
    if a.action=="live":
        execution=live_v3.Executor(a.db,models)
        while execution.worker.is_alive():
            try:
                run(db,a,execution)
            except Exception:
                db.rollback()
                logging.exception("行情采集异常，保持账户核对并重新连接")
                a.port=0
                time.sleep(10)
        raise SystemExit("交易线程停止")
    elif a.action=="resume":
        from broker import Broker
        import engine
        b=Broker(engine.connect(a.db,680),"live")
        b.check()
        if b.s["pending"] or b.s["pos"] or b.balance()[0]<=b.s["peak"]*.92:
            p.error("存在待确认订单、持仓或回撤超限")
        b.s["paused"]=False
        b.save("人工恢复实盘")
    elif a.action=="run":
        run(db,a)
    elif a.action=="export":
        if not a.out:
            p.error("指定 --out report.html")
        db.execute("BEGIN")
        export(db,a.out)
    elif a.action=="web":
        dashboard(a.db,a.port)
    elif a.action=="download":
        if db.execute("SELECT 1 FROM frames LIMIT 1").fetchone():
            p.error("下载请使用独立新库")
        codes={s.strip().upper()+"-USDT-SWAP" for s in a.symbols.split(",")}|{markets.BTC}
        end=int(time.time()//60)-1
        start=end-a.days*1440
        with db:
            for c in sorted(codes):
                n=0
                for b in markets.history(c,start,end):
                    write(db,c,b,{})
                    n+=1
                print(c,n,"/",end-start)
                if not n:
                    raise RuntimeError("无历史数据 "+c)
            db.executemany("INSERT INTO health VALUES(?,?,?,?)",((t,0,len(codes),0) for t in range(start,end)))
    else:
        if a.action=="replay":
            if not a.out or Path(a.out).exists():
                p.error("指定新的 --out 回放库")
            first,last=db.execute("SELECT min(t),max(t) FROM health").fetchone()
            if first is None:
                p.error("无数据")
            target=connect(a.out)
            replay(db,target,first,last+1)
            db=target
        first,last=db.execute("SELECT min(t),max(t) FROM health").fetchone()
        if first is None:
            p.error("尚无研究结果")
        span=a.fold_days*1440
        for t in range(first,last+1,span):
            print("UTC",time.strftime("%Y-%m-%d %H:%M",time.gmtime(t*60)),json.dumps(stats(db,t,t+span),ensure_ascii=False))
        print("ALL",json.dumps(stats(db),ensure_ascii=False))
        for fold in rolling(db,first,last,span):
            print("WALK_FORWARD",json.dumps(fold,ensure_ascii=False))


if __name__=="__main__":
    main()

