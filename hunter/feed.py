"""OKX public channels only. Minute keys always refer to the bar's opening time."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import threading
import time

import markets


class Feed:
    def __init__(self):
        self.lock=threading.Lock()
        self.frames={}
        self.data=defaultdict(dict)
        self.seconds=defaultdict(dict)
        self.latest={}
        self.funding_due={}
        self.stop=threading.Event()
        self.values={}

    def message(self,msg):
        if msg.get("event")=="error":
            raise ValueError(str(msg)[:300])
        if not msg.get("data"):
            return
        code=msg["arg"]["instId"]
        ch=msg["arg"]["channel"]
        if ch=="candle1m":
            for t,b in markets.confirmed(msg["data"]).items():
                with self.lock:
                    self.frames[code,t]=b
            return
        with self.lock:
            for r in msg["data"]:
                stamp=int(r.get("ts") or time.time()*1000)//1000
                t=stamp//60
                if ch=="funding-rate":
                    self.latest[code]=dict(funding=float(r["fundingRate"]),at=stamp,
                                           due=int(r["fundingTime"])//60000)
                    self.funding_due[code,self.latest[code]["due"]]=float(r["fundingRate"])
                    continue
                m=self.data[code,t]
                if ch=="open-interest":
                    m["oi"]=float(r["oi"])
                if ch=="trades":
                    volume=float(r["sz"])*float(r["px"])*self.values[code]
                    delta=volume if r["side"]=="buy" else -volume
                    m["delta"]=m.get("delta",0)+delta
                    m["total"]=m.get("total",0)+volume
                    series=self.seconds[code,t]
                    price=float(r["px"])
                    vec=series.setdefault(stamp,[price,price,price,price,0])
                    vec[1]=max(vec[1],price)
                    vec[2]=min(vec[2],price)
                    vec[3]=price
                    vec[4]+=delta
                if ch=="books5" and r["asks"] and r["bids"]:
                    ask,bid=float(r["asks"][0][0]),float(r["bids"][0][0])
                    m.update(ask=ask,bid=bid,spread=ask/bid-1,book_time=stamp,
                        depth=min(sum(float(x[0])*float(x[1])*self.values[code] for x in r[key])
                                  for key in ("asks","bids")))

    def stream(self,endpoint,args):
        from websockets.sync.client import connect
        while not self.stop.is_set():
            try:
                with connect("wss://ws.okx.com:8443/ws/v5/"+endpoint,open_timeout=10,
                             close_timeout=2,ping_interval=None) as ws:
                    for i in range(0,len(args),80):
                        ws.send(json.dumps(dict(op="subscribe",args=args[i:i+80])))
                        time.sleep(.4)
                    while not self.stop.is_set():
                        try:
                            raw=ws.recv(timeout=18)
                        except TimeoutError:
                            ws.send("ping")
                            raw=ws.recv(timeout=8)
                        if raw!="pong":
                            self.message(json.loads(raw))
            except Exception as exc:
                logging.warning("WS %s 重连 %s",endpoint,exc)
                self.stop.wait(5)

    def start(self,codes):
        import websockets.sync.client
        specs=markets.public(markets.OKX,"public/instruments",instType="SWAP")
        self.values={r["instId"]:float(r["ctVal"]) for r in specs
                     if r["instId"] in codes and r["ctValCcy"]==r["instId"].split("-")[0]}
        for endpoint,channels in (("business",["candle1m"]),
                ("public",["books5","trades","open-interest","funding-rate"])):
            args=[dict(instId=c,channel=ch) for c in codes for ch in channels
                  if ch not in ("books5","trades") or c in self.values]
            for i in range(0,len(args),240):
                threading.Thread(target=self.stream,args=(endpoint,args[i:i+240]),daemon=True).start()

    def take(self,codes,t):
        result={}
        with self.lock:
            for c in codes:
                b=self.frames.pop((c,t),None)
                m=self.data.pop((c,t),{})
                seconds=self.seconds.pop((c,t),{})
                f=self.latest.get(c)
                if f and 0<=(t+1)*60-f["at"]<=180:
                    m["funding"]=f["funding"]
                if (c,t) in self.funding_due:
                    m["settlement"]=self.funding_due.pop((c,t))
                if m.get("total") and b and b.volume and .9<=m["total"]/b.volume<=1.1:
                    m["imbalance"]=m["delta"]/m["total"]
                if (t+1)*60-m.get("book_time",0)>5:
                    for k in ("ask","bid","spread","depth"):
                        m.pop(k,None)
                result[c]=(b,m,seconds)
            for store in (self.frames,self.data,self.seconds,self.funding_due):
                for key in list(store):
                    if key[1]<=t:
                        del store[key]
        return result


def fetch(codes,start,end):
    def one(c):
        try:
            if end-start<=280 and end>=int(time.time()//60)-2:
                data=markets.confirmed(markets.public(markets.OKX,"market/candles",instId=c,
                                                       bar="1m",limit=min(300,end-start+6)))
                if end-1 not in data and end-start>1:
                    time.sleep(.8)
                    data.update(markets.confirmed(markets.public(markets.OKX,"market/candles",instId=c,
                                                                  bar="1m",limit=6)))
                if all(t in data for t in range(start,end)):
                    return c,[data[t] for t in range(start,end)]
                data.update((b.minute,b) for b in markets.history(c,start,end))
                return c,[data[t] for t in range(start,end) if t in data]
            return c,list(markets.history(c,start,end))
        except Exception as exc:
            logging.warning("缺失 %s %s",c,exc)
            return c,[]
    with ThreadPoolExecutor(8) as ex:
        return dict(ex.map(one,codes))

