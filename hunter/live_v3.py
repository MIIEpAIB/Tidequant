"""V3 real account only. Public feed submits fresh candidates to a single order owner."""
import json
import logging
import os
import queue
import sqlite3
import threading
import time
from urllib.parse import urlencode
from urllib.request import urlopen

import engine
from research import MODELS


def settings():
    if os.getenv("HUNTER_MODE")!="live":
        raise SystemExit("需要 HUNTER_MODE=live，未启动交易")
    models=tuple(k.strip().upper() for k in os.getenv("V3_MODELS","").split(","))
    if any(k not in MODELS for k in models) or len(set(models))!=len(models):
        raise SystemExit("请设置 V3_MODELS，例如 A 或 B,C,D")
    os.environ["MODE"]="live"
    return models


def selected(items,models,cap):
    # One candidate per instrument, reject simultaneous opposing instructions.
    groups={}
    for item in items:
        if item["model"] in models and item["depth"]>=cap:
            groups.setdefault(item["code"],[]).append(item)
    result=[]
    for group in groups.values():
        if len({i["side"] for i in group})==1:
            result.append(min(group,key=lambda i:models.index(i["model"])))
    return sorted(result,key=lambda i:(-i["score"],models.index(i["model"]),i["code"]))


def quote(item):
    import okx
    row=okx.request("market/ticker",instId=item["code"])[0]
    bid,ask=float(row["bidPx"]),float(row["askPx"])
    if (row["instId"]!=item["code"] or not 0<bid<=ask<=bid*1.003
            or abs(time.time()-int(row["ts"])/1000)>5):
        return 0
    return ask if item["side"]==1 else bid


def deliver(path):
    token=os.getenv("TG_TOKEN")
    chat=os.getenv("TG_CHAT_ID")
    if not token or not chat:
        return
    db=sqlite3.connect(path,timeout=15)
    while True:
        try:
            row=db.execute("SELECT id,body FROM messages WHERE sent=0 ORDER BY id LIMIT 1").fetchone()
            if row:
                body=urlencode(dict(chat_id=chat,text="[Hunter V3 实盘] "+row[1])).encode()
                with urlopen("https://api.telegram.org/bot"+token+"/sendMessage",body,timeout=6) as r:
                    if not json.load(r).get("ok"):
                        raise RuntimeError()
                with db:
                    db.execute("UPDATE messages SET sent=1 WHERE id=?",(row[0],))
            time.sleep(1)
        except Exception:
            logging.warning("Telegram 未确认，稍后重试")
            time.sleep(20)


def snapshot(db):
    row=db.execute("SELECT data FROM broker WHERE id=1").fetchone()
    if not row:
        return {"status":"等待 OKX 账户核对"}
    s=json.loads(row[0])
    p=s["pos"]
    pending=s["pending"]
    fills=[]
    for r in db.execute("SELECT code,kind,observed,details FROM execution_log ORDER BY observed DESC LIMIT 40"):
        order=json.loads(r[3])
        fills.append(dict(code=r[0],kind=r[1],ts=r[2],model=(order.get("signal") or {}).get("model"),
                          **{key:order.get(key) for key in ("side","state","avgPx","accFillSz","fee","feeCcy","pnl","ordId")}))
    return dict(equity=s.get("equity"),peak=s["peak"],paused=s["paused"],
                position=p,pending=pending,updated=s.get("checked_at",0),models=s.get("models",[]),
                problem=s.get("problem"),fills=fills,
                messages=[r[0] for r in db.execute("SELECT body FROM messages ORDER BY id DESC LIMIT 20")])


def dispatch(b,models,ready,t,items):
    if not items:
        return
    if not ready or b.s["pending"] or b.s["pos"] or b.s["paused"]:
        b.save("跳过本轮候选，存在仓位、待核对订单或暂停")
        return
    if int(time.time()//60)!=t+1:
        b.save("信号已过期，不追单")
        return
    chosen=selected(items,models,float(b.cap))
    if not chosen:
        b.save("候选方向冲突或深度不足，跳过")
        return
    b.enter(chosen,t+1,quote)
    if not b.s["pending"]:
        b.save("本轮未提交订单，请查冷却、白名单、杠杆、价格或张数限制")


class Executor:
    def __init__(self,path,models):
        self.models=models
        self.path=path
        self.inbox=queue.Queue(maxsize=1)
        self.ready=threading.Event()
        self.worker=threading.Thread(target=self.loop,daemon=True)
        self.worker.start()
        if not self.ready.wait(30):
            raise SystemExit("OKX 执行进程初始化失败，请查日志")
        threading.Thread(target=deliver,args=(path,),daemon=True).start()

    def offer(self,t,items):
        if not self.worker.is_alive():
            raise RuntimeError("执行线程已退出")
        if items:
            try:
                self.inbox.get_nowait()
            except queue.Empty:
                pass
            self.inbox.put_nowait((t,items))

    def loop(self):
        from broker import Broker
        db=engine.connect(self.path,680)
        b=Broker(db,"live")
        b.s.update(models=self.models,checked_at=0,problem="等待核对")
        b.save("实盘执行已启动，策略 "+",".join(self.models))
        self.ready.set()
        warning=0
        while True:
            try:
                ready=b.manage()
                b.s.update(problem=None,checked_at=time.time())
                b.save()
                if b.s["pending"]:
                    time.sleep(1)
                    continue
                try:
                    t,items=self.inbox.get(timeout=3)
                except queue.Empty:
                    continue
                dispatch(b,self.models,ready,t,items)
            except sqlite3.Error:
                logging.exception("实盘账本失败")
                os._exit(1)
            except Exception as exc:
                logging.exception("实盘核对异常")
                if b.s["pending"]:
                    b.s["paused"]=True
                b.s["problem"]=str(exc)[:220]
                alert=time.time()-warning>180
                b.save("执行异常 "+b.s["problem"] if alert else None)
                if alert:
                    warning=time.time()
                time.sleep(5)

