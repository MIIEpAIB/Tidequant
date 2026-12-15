"""Causal, minute-by-minute experiments. No exchange order client."""
from collections import defaultdict, deque
from dataclasses import asdict
from statistics import fmean
import json
import math
import sqlite3

from markets import Bar, Market, BTC
from engine import score

MODELS = dict(A="即时突破", B="缩量回踩", C="二次加速", D="失败反转", E="资金流确认", F="动态止损")
HORIZONS = (1,3,5,15,30,60,240,720,1440)
COST = .002
CAPITAL = 680
LIMIT = 20


def connect(path):
    db = sqlite3.connect(path,timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS frames(t INTEGER,code TEXT,o REAL,h REAL,l REAL,c REAL,v REAL,meta TEXT,
        PRIMARY KEY(t,code)) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS by_code ON frames(code,t);
    CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY, t INTEGER, data TEXT);
    CREATE TABLE IF NOT EXISTS events(t INTEGER,code TEXT,side INTEGER,kind TEXT,details TEXT,
        PRIMARY KEY(t,code,kind));
    CREATE TABLE IF NOT EXISTS trials(model TEXT,signal INTEGER,code TEXT,side INTEGER,
        opened INTEGER,entry REAL,closed INTEGER,exit REAL,units REAL,cost REAL,pnl REAL,
        reason TEXT,mfe REAL,mae REAL,funding REAL,PRIMARY KEY(model,opened));
    CREATE TABLE IF NOT EXISTS forward(t INTEGER,code TEXT,horizon INTEGER,ret REAL,mfe REAL,mae REAL,
        PRIMARY KEY(t,code,horizon));
    CREATE TABLE IF NOT EXISTS board(code TEXT PRIMARY KEY,t INTEGER,details TEXT);
    CREATE TABLE IF NOT EXISTS health(t INTEGER PRIMARY KEY,coverage INTEGER,total INTEGER,lag REAL);
    """)
    return db


def write(db,code,b,meta):
    db.execute("INSERT OR IGNORE INTO frames VALUES(?,?,?,?,?,?,?,?)",
               (b.minute,code,b.open,b.high,b.low,b.close,b.volume,json.dumps(meta)))


def read(db,start,end):
    for r in db.execute("SELECT * FROM frames WHERE t>=? AND t<? ORDER BY t,code",(start,end)):
        yield r[1],Bar(r[0],*r[2:7]),json.loads(r[7])


def atr(bars,n):
    return fmean(max(b.high,a.close)-min(b.low,a.close) for a,b in zip(bars[-n-1:-1],bars[-n:]))


def factors(code,history,btc,micro,breadth):
    bars=[history[i] for i in range(-120,0)]
    s=score(Market(code,code.split("-")[0],"swap",0),bars,btc)
    if not s:
        return None
    side=s["side"]
    b=bars[-1]
    base=bars[-25:-5]
    edge=max(x.high for x in base) if side>0 else min(x.low for x in base)
    fast=atr(bars,5)
    slow=atr(bars,60)
    wick=(b.high-b.close if side>0 else b.close-b.low)/max(b.high-b.low,1e-15)
    stretch=max(0,side*(b.close-edge)/s["atr"])
    ranges={}
    if s["entry_signal"] or s["score"]>=50:
        for n in (1440,4320):
            if len(history)>=n:
                window=list(history)[-n:]
                lo=min(x.low for x in window)
                hi=max(x.high for x in window)
                ranges[str(n)]=(b.close-lo)/max(hi-lo,1e-15)
    oi=micro.get("oi1h")
    flow=micro.get("imbalance")
    funding=micro.get("funding")
    flow_ok=(oi is not None and oi>0 and flow is not None and side*flow>0
             and funding is not None and side*funding<.001)
    risk=min(100,10*stretch+35*wick+10*fast/max(slow,1e-15))
    s.update(edge=edge,fast=fast,slow=slow,wick=wick,stretch=stretch,ranges=ranges,
             risk=round(risk,2),structure=round(max(0,100-50*wick-8*stretch),2),
             flow_score=None if flow is None else round(50+50*side*flow,2),
             flow_ok=flow_ok,breadth=breadth,micro=micro)
    return s


def transition(state,t,b,signal):
    """A single event owns its next 15 bars. Levels are frozen at ignition."""
    if state and t>state["until"]:
        state=None
    if not state and signal and signal["entry_signal"]:
        state=dict(start=t,until=t+30,side=signal["side"],edge=signal["edge"],
                   atr=signal["atr"],high=b.high,low=b.low,volume=signal["rvol"],
                   price=b.close,touched=False,used=[],stage="首次点火",seed=signal)
        return state,["A","F"]+(["E"] if signal["flow_ok"] else [])
    if not state:
        return None,[]
    age=t-state["start"]
    if age>15:
        state["stage"]="冷却"
        return state,[]
    side=state["side"]
    level=state["edge"]
    width=state["atr"]
    gap=side*(b.close-level)
    extreme=state["high"] if side==1 else state["low"]
    near=b.low if side==1 else b.high
    choices=[]
    if state["stage"]=="突破失败":
        return state,[]
    if gap < -width*.5:
        state["stage"]="突破失败"
        choices.append("D")
    elif signal and side==signal["side"] and signal["wick"]>.65 and signal["rvol"]>=3:
        state["stage"]="衰竭观察"
    elif gap>0 and state["touched"] and side*(b.close-state["previous"])>width*.5:
        state["stage"]="回踩确认"
        choices.append("B")
    elif (age>=2 and side*(b.close-extreme)>0 and signal and signal["rvol"]>=2
          and side*signal["r5"]>0 and b.volume>state.get("last_volume",0)):
        state["stage"]="二次加速"
        choices.append("C")
    elif (gap>=0 and side*(near-level)<=width and b.volume<state["seed"]["micro"]["volume"]):
        state["touched"]=True
        state["stage"]="缩量回踩"
    else:
        state["stage"]="趋势延续" if gap>0 else "等待确认"
    state.update(previous=b.close,last_volume=b.volume,high=max(state["high"],b.high),low=min(state["low"],b.low))
    fresh=[k for k in choices if k not in state["used"]]
    state["used"].extend(fresh)
    return state,fresh


class Lab:
    def __init__(self,db,live_models=()):
        self.db=db
        self.live_models=live_models
        self.candidates=[]
        self.bars=defaultdict(lambda:deque(maxlen=4320))
        self.oi=defaultdict(dict)
        row=db.execute("SELECT t,data FROM checkpoint").fetchone()
        self.t=row[0] if row else -1
        self.s=json.loads(row[1]) if row else dict(states={},pending={},positions={},watch=[],cash={},peaks={},paused=[])
        if row:
            for code,b,m in read(db,self.t-4319,self.t+1):
                self.append(code,b,m)

    def append(self,code,b,m):
        history=self.bars[code]
        if history and history[-1].minute!=b.minute-1:
            history.clear()
            self.s["states"].pop(code,None)
        history.append(b)
        oi=self.oi[code]
        if m.get("oi") and oi.get(b.minute-60):
            m["oi1h"]=m["oi"]/oi[b.minute-60]-1
        oi[b.minute]=m.get("oi")
        oi.pop(b.minute-61,None)

    def event(self,t,code,side,kind,details):
        self.db.execute("INSERT OR REPLACE INTO events VALUES(?,?,?,?,?)",
                        (t,code,side,kind,json.dumps(details,ensure_ascii=False)))

    def mark(self,t,frame):
        for k,p in list(self.s["pending"].items()):
            if t<p["due"]:
                continue
            del self.s["pending"][k]
            code=p["code"]
            d=p["side"]
            if code not in frame or t!=p["due"] or not frame[code][1].get("member",True):
                self.event(t,code,d,k,"错过计划成交时间")
                continue
            b,m=frame[code]
            price=b.open
            dist=max(price*.01,2*p["atr"])
            if dist>price*.08 or abs(price/p["price"]-1)>.01:
                self.event(t,code,d,k,"距离或跳空超限")
                continue
            cash=self.s["cash"].get(k,CAPITAL)
            units=min(LIMIT/price,cash*.005/(dist+price*COST),cash/price)
            p.update(opened=t,entry=price,units=units,stop=price-d*dist,dist=dist,mfe=0,mae=0,funding=0)
            self.s["positions"][k]=p
        for k,p in list(self.s["positions"].items()):
            code=p["code"]
            d=p["side"]
            if code not in frame:
                self.s["paused"].append(k)
                self.event(t,code,d,k,"持仓行情缺口，实验冻结")
                del self.s["positions"][k]
                continue
            b,m=frame[code]
            entry=p["entry"]
            bad=b.low if d==1 else b.high
            good=b.high if d==1 else b.low
            p["mfe"]=max(p["mfe"],d*(good/entry-1))
            p["mae"]=min(p["mae"],d*(bad/entry-1))
            if t>p["opened"]:
                p["funding"]+=m.get("settlement",0)*d*entry*p["units"]
            hit=d*(bad-p["stop"])<=0
            price=d*min(d*b.open,d*p["stop"]) if hit else b.close
            fee=entry*p["units"]*COST
            pnl=p["units"]*d*(price-entry)-fee-p["funding"]
            equity=self.s["cash"].get(k,CAPITAL)+pnl
            peak=max(self.s["peaks"].get(k,CAPITAL),equity)
            self.s["peaks"][k]=peak
            if equity<=peak*.92:
                self.s["paused"].append(k)
            if hit or t-p["opened"]>=359 or k in self.s["paused"]:
                why="止损" if hit else ("回撤" if k in self.s["paused"] else "到期")
                self.db.execute("INSERT INTO trials VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (k,p["signal"],code,d,p["opened"],entry,t,price,p["units"],fee,pnl,why,p["mfe"],p["mae"],p["funding"]))
                self.s["cash"][k]=equity
                del self.s["positions"][k]
            else:
                p["stop"]=d*max(d*p["stop"],d*b.close-2*p["dist"])

    def step(self,t,frame,total,lag=0):
        self.candidates=[]
        if t<=self.t:
            return
        if self.t!=-1 and t!=self.t+1:
            self.s["states"].clear()
            self.s["watch"].clear()
            if not self.live_models:
                self.mark(t,{})
        for k,p in list(self.s["pending"].items()):
            if t<p["due"] and (p["code"] not in frame or lag>=60):
                self.event(t,p["code"],p["side"],k,"等待期间缺数据或迟到")
                del self.s["pending"][k]
        self.t=t
        for code,(b,m) in frame.items():
            self.append(code,b,m)
        if not self.live_models:
            self.mark(t,frame)
        active={c for c in frame if len(self.bars[c])>=120 and frame[c][1].get("member",True)}
        for c in set(self.s["states"])-active:
            self.s["states"].pop(c,None)
        btc=list(self.bars[BTC])[-120:] if BTC in frame else []
        ready=len(btc)==120 and len(active)>=.8*total
        breadth=sum(self.bars[c][-1].close>self.bars[c][-16].close for c in active)/max(len(active),1)
        self.db.execute("INSERT INTO health VALUES(?,?,?,?)",(t,len(active),total,lag))
        choices=[]
        for code in sorted(active):
            if len(btc)<120:
                break
            b,m=frame[code]
            m["volume"]=b.volume
            s=factors(code,self.bars[code],btc,m,breadth)
            state,models=transition(self.s["states"].get(code),t,b,s)
            if state:
                self.s["states"][code]=state
            else:
                self.s["states"].pop(code,None)
            stage=state["stage"] if state else ("异常放量" if s and s["rvol"]>=2 else "平静")
            if s:
                s.update(stage=stage,lag=lag)
                self.db.execute("INSERT OR REPLACE INTO board VALUES(?,?,?)",(code,t,json.dumps(s,ensure_ascii=False)))
            if "A" in models:
                self.event(t,code,s["side"],"signal",s)
                self.s["watch"].append(dict(t=t,code=code,price=b.close,d=s["side"],hi=0,lo=0))
            for k in models:
                seed=state["seed"]
                choices.append((-seed["score"],code,k,seed,s,b,m))
        for _,code,k,seed,s,b,m in sorted(choices):
            d=seed["side"]*(-1 if k=="D" else 1)
            width=seed["atr"] if k!="F" else max(seed["atr"],seed["fast"],seed["slow"])
            if self.live_models:
                if k not in self.live_models:
                    continue
                reason="实盘候选，等待核验"
                if not ready or lag>=60 or m.get("repair") or frame[BTC][1].get("repair"):
                    reason="跳过，行情补录、迟到或覆盖不足"
                elif m.get("spread",1)>.003 or m.get("depth",0)<LIMIT:
                    reason="跳过，盘口缺失或流动性不足"
                else:
                    self.candidates.append(dict(code=code,venue="swap",entry_signal=True,
                        minute=t,side=d,price=b.close,atr=width,model=k,score=seed["score"],
                        ignition=seed["minute"],depth=m["depth"]))
                self.event(t,code,d,k,reason)
                continue
            why=None
            if not ready or lag>=60:
                why="迟到或覆盖不足"
            elif k in self.s["paused"] or k in self.s["positions"] or k in self.s["pending"]:
                why="暂停或已有计划/持仓"
            elif m.get("spread",0)>.003 or m.get("depth",LIMIT)<LIMIT:
                why="流动性不足"
            if not why:
                self.s["pending"][k]=dict(signal=seed["minute"],code=code,side=d,price=b.close,
                                          atr=width,due=t+2)
            self.event(t,code,d,k,why or "等待下一完整分钟开盘")
        keep=[]
        for w in self.s["watch"]:
            age=t-w["t"]
            if w["code"] not in frame:
                continue
            if age:
                b=frame[w["code"]][0]
                extremes=[w["d"]*(x/w["price"]-1) for x in (b.high,b.low)]
                w["hi"]=max(w["hi"],*extremes)
                w["lo"]=min(w["lo"],*extremes)
                if age in HORIZONS:
                    self.db.execute("INSERT INTO forward VALUES(?,?,?,?,?,?)",
                        (w["t"],w["code"],age,w["d"]*(b.close/w["price"]-1),w["hi"],w["lo"]))
            if age<1440:
                keep.append(w)
        self.s["watch"]=keep

    def checkpoint(self):
        self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?,?)",(self.t,json.dumps(self.s)))

