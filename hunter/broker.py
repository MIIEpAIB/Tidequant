"""UID-bound OKX account. Persist intent before sending any order."""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import json
import logging
import os
from pathlib import Path
import sys
import time
import uuid

import engine
import markets

if not Path(__file__).with_name("okx.py").exists():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import okx


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def plan(spec, price, side, atr, equity, available, cap):
    price, atr, equity, available, cap = map(lambda v:D(str(v)),(price,atr,equity,available,cap))
    tick, lot, value = map(D,(spec["tickSz"],spec["lotSz"],spec["ctVal"]))
    distance = max(2*atr,price/100)
    direction = ROUND_FLOOR if side==1 else ROUND_CEILING
    stop = ((price-side*distance)/tick).to_integral_value(rounding=direction)*tick
    risk = abs(price-stop)
    if risk > price*D(".08") or risk <= 0:
        return
    cost = risk+price*D(".002")
    units = min(equity*D(".005")/cost, min(cap,equity)/price,available/(price/2+cost))
    size = (min(units/value,D(spec["maxMktSz"]))//lot)*lot
    if size>=D(spec["minSz"]) and size>0:
        return format(size,"f"),format(stop,"f")


class Broker:
    def __init__(self, db, mode, check=False):
        self.db = db
        self.read_only = check
        auto = os.getenv("HUNTER_AUTO_LEVERAGE","0")
        require(auto in ("0","1"),"HUNTER_AUTO_LEVERAGE 只能为 0 或 1")
        require(os.getenv("HUNTER_LEVERAGE","2")=="2","当前仓位模型仅支持逐仓 2x")
        self.auto = auto=="1"
        require(mode in ("demo","live") and okx.MODE==mode,"模式不一致")
        for key in ("OKX_KEY","OKX_SECRET","OKX_PASSPHRASE","HUNTER_SYMBOLS","HUNTER_MAX_USDT"):
            require(os.getenv(key),"缺少 "+key)
        if mode=="live" and not check:
            require(os.getenv("LIVE_CONFIRM")=="ENABLE_REAL_ORDERS","实盘未解锁")
        tokens = [s.strip().upper() for s in os.environ["HUNTER_SYMBOLS"].split(",")]
        self.all_swaps = tokens == ["ALL"]
        require(all(tokens) and ("ALL" not in tokens or self.all_swaps),
                "HUNTER_SYMBOLS 请单独填写 ALL 或币种列表，如 ETH,SOL")
        self.codes = set() if self.all_swaps else {s+"-USDT-SWAP" for s in tokens}
        self.cap = D(os.environ["HUNTER_MAX_USDT"])
        require(0<self.cap<=1000000,"名义上限无效")
        cfg = okx.account("config")[0]
        require(cfg.get("uid"),"OKX 未返回账户标识")
        if os.getenv("HUNTER_UID"):
            logging.warning("已忽略旧配置 HUNTER_UID，使用 API Key 所属账户")
        self.account_type = "主账户" if cfg["uid"]==cfg["mainUid"] else "子账户"
        require(cfg["acctLv"]=="2" and cfg["posMode"]=="net_mode" and "trade" in cfg["perm"].split(","),
                "需要合约模式、单向持仓和交易权限")
        db.execute("CREATE TABLE IF NOT EXISTS broker(id INTEGER PRIMARY KEY, data TEXT)")
        db.execute("""CREATE TABLE IF NOT EXISTS execution_log(
            ref TEXT PRIMARY KEY,code TEXT,kind TEXT,observed REAL,details TEXT)""")
        row = db.execute("SELECT data FROM broker WHERE id=1").fetchone()
        self.s = json.loads(row[0]) if row else dict(uid=cfg["uid"],mode=mode,peak=0,paused=False,
                                                     pending=None,pos=None,last=0,cool={})
        require(self.s["uid"]==cfg["uid"] and self.s["mode"]==mode,"账本与账户不匹配")

    def save(self, message=None):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO broker VALUES(1,?)",(json.dumps(self.s),))
            if message:
                logging.info(message)
                engine.note(self.db,message)

    def balance(self):
        row = next(r for r in okx.account("balance",ccy="USDT")[0]["details"] if r["ccy"]=="USDT")
        return float(row["eq"]),float(row["availBal"] or 0)

    def snapshot(self):
        positions = [p for p in okx.account("positions") if D(p["pos"])]
        orders = okx.trade("orders-pending")
        stops = okx.trade("orders-algo-pending",ordType="conditional")
        return positions,orders,stops

    def spec(self,code):
        spec = okx.instrument(code)
        require(spec["instCategory"]=="1" and spec["ruleType"]=="normal",code+" 非普通加密合约")
        return spec

    def leverage(self,code):
        rows=okx.account("leverage-info",instId=code,mgnMode="isolated")
        require(len(rows)==1 and rows[0]["instId"]==code and rows[0]["mgnMode"]=="isolated"
                and rows[0].get("posSide") in ("net","",None),"逐仓杠杆响应不匹配")
        value=D(rows[0]["lever"])
        require(value.is_finite() and value>0,"无效杠杆")
        return value

    def other_algos(self,code):
        return any(okx.trade("orders-algo-pending",ordType=kind,instId=code)
                   for kind in ("oco","trigger","move_order_stop","chase","iceberg","twap","smart_iceberg"))

    def prepare_leverage(self,code,end):
        require(not self.read_only,"只读检查禁止调整杠杆")
        try:
            old=self.leverage(code)
            if old==2:
                return True
            if not self.auto:
                logging.warning("跳过 %s 逐仓杠杆 %sx，要求 2x",code,old)
                return False
            if any(self.snapshot()) or self.other_algos(code) or int(time.time()//60)!=end:
                self.save(f"跳过 {code} 账户非空或信号过期，未调整杠杆")
                return False
            okx.account("set-leverage",post=True,instId=code,mgnMode="isolated",lever="2")
            require(self.leverage(code)==2,"回读未确认逐仓 2x")
        except Exception as exc:
            reason=str(exc)[:160] if isinstance(exc,RuntimeError) else type(exc).__name__
            self.save(f"跳过 {code} 逐仓 2x 未确认，未下单，请核查杠杆 {reason}")
            return False
        self.save(f"{code} 逐仓 {old}x 调整为 2x，回读确认成功")
        return True

    def check(self):
        print("开仓前自动设置逐仓 2x","开启" if self.auto else "关闭","本次只读")
        print(self.account_type,"尾号",self.s["uid"][-4:],"程序白名单",
              "ALL 动态扫描池，合约规格和逐仓 2x 在入场前逐个检查" if self.all_swaps else ",".join(sorted(self.codes)))
        eq,avail = self.balance()
        positions,orders,stops = self.snapshot()
        print(okx.MODE,"USDT权益",eq,"可用",avail,"持仓",len(positions),"挂单",len(orders),"条件单",len(stops))
        require(eq>0 and not (positions or orders or stops),"请核对专用账户余额和仓位")
        for code in sorted(self.codes):
            lev=self.leverage(code)
            print(code,"最小张数",self.spec(code)["minSz"],"当前逐仓杠杆",lev)
            require(self.auto or lev==2,code+" 逐仓杠杆需为 2x")
        print("只读检查完成，未验证实际下单权限范围")

    def send(self,pos,opening):
        require(not self.read_only,"只读检查禁止下单")
        require(not self.s["pending"],"订单待核对")
        cid = "mh"+uuid.uuid4().hex[:26]
        side = pos["side"] if opening else -pos["side"]
        args = dict(instId=pos["code"],tdMode="isolated",ordType="market",sz=pos["size"],
                    side="buy" if side==1 else "sell",clOrdId=cid)
        if opening:
            pos["cid"] = cid
            args["attachAlgoOrds"]=[dict(attachAlgoClOrdId=cid+"s",slOrdPx="-1",
                                         slTriggerPx=pos["stop"],slTriggerPxType="last")]
        else:
            args["reduceOnly"]=True
        self.s["pending"]=dict(cid=cid,opening=opening,pos=pos,sent=time.time())
        model=pos.get("signal",{}).get("model","")
        self.save(f"{model} 准备{'开' if opening else '平'}仓 {pos['code']} {args['side']} {pos['size']}张 止损 {pos['stop']} {cid}")
        try:
            result = okx.trade("order",post=True,**args)[0]
        except okx.CryptoPermissionDenied:
            self.s["paused"]=True
            if opening:
                self.s["pending"]=None
            self.save("50123 币种权限拒绝，暂停开仓，立即核对仓位 "+pos["code"])
            raise
        require(result["sCode"]=="0" and result["ordId"],"下单未确认，请核对 "+cid)
        self.s["pending"]["ordId"]=result["ordId"]
        self.save(f"OKX 已受理 {pos['code']} {result['ordId']}，等待成交核对")

    def record_fill(self,p,order,kind,ref):
        detail={key:order.get(key) for key in ("ordId","avgPx","accFillSz","fee","feeCcy",
                                               "fillTime","side","state","pnl")}
        detail.update(stop=p["stop"],signal=p.get("signal"),quote=p.get("quote"),
                      opened=p["opened"],entry_ref=p.get("cid"))
        self.db.execute("INSERT OR REPLACE INTO execution_log VALUES(?,?,?,?,?)",
                        (ref,p["code"],kind,time.time(),json.dumps(detail)))

    def reconcile(self):
        pending = self.s["pending"]
        p = pending["pos"]
        order = okx.trade("order",instId=p["code"],clOrdId=pending["cid"])[0]
        require(order["clOrdId"]==pending["cid"] and order["instId"]==p["code"],"订单不匹配")
        if order["state"] in ("live","partially_filled") and time.time()-pending.get("sent",0)<10:
            return
        require(order["state"] in ("filled","canceled","mmp_canceled"),"等待订单终态")
        filled = D(order["accFillSz"])
        require(0<=filled<=D(p["size"]),"异常成交量")
        self.record_fill(p,order,"entry" if pending["opening"] else "exit",pending["cid"])
        if filled!=D(p["size"]):
            self.s["paused"]=True
        if pending["opening"] and filled:
            p["size"]=str(filled)
            p["entry"]=order["avgPx"]
            self.s["pos"]=p
        elif not pending["opening"]:
            remaining = D(p["size"])-filled
            self.s["pos"]=dict(p,size=str(remaining)) if remaining else None
            if not remaining:
                self.s["cool"][p["code"]]=time.time()+3600
        self.s["pending"]=None
        self.save(f"{p['code']} {order['state']} 成交 {filled} 张 均价 {order['avgPx']} 手续费 {order['fee']} 暂停 {self.s['paused']}")

    def manage(self):
        if self.s["pending"]:
            self.reconcile()
            if self.s["pending"]:
                return False
        p = self.s["pos"]
        positions,orders,stops = self.snapshot()
        if p and not positions:
            require(not orders and not stops,"空仓仍有委托，请人工核对")
            history=okx.trade("orders-algo-history",ordType="conditional",state="effective",instId=p["code"])
            confirmed=False
            for algo in history:
                if algo.get("algoClOrdId")==p["cid"]+"s" and algo.get("ordId"):
                    fill=okx.trade("order",instId=p["code"],ordId=algo["ordId"])[0]
                    confirmed=(fill["state"]=="filled" and D(fill["accFillSz"])==D(p["size"])
                               and fill["side"]==("sell" if p["side"]==1 else "buy"))
                    break
            if confirmed:
                self.record_fill(p,fill,"stop",algo["ordId"])
            self.s["cool"][p["code"]]=time.time()+3600
            self.s["pos"]=None
            if not confirmed:
                self.s["paused"]=True
            self.save((f"交易所止损已成交 {p['code']} 均价 {fill.get('avgPx')} 订单损益 {fill.get('pnl')} 手续费 {fill.get('fee')}"
                       if confirmed else "持仓已消失，暂停并核对成交 "+p["code"]))
            return False
        if p:
            require(len(positions)==1 and positions[0]["instId"]==p["code"] and
                    positions[0]["mgnMode"]=="isolated" and D(positions[0]["pos"])==p["side"]*D(p["size"]),
                    "持仓不匹配，请立即核查")
            protected = any(r["instId"]==p["code"] and r.get("algoClOrdId")==p["cid"]+"s"
                            and r["side"]==("sell" if p["side"]==1 else "buy")
                            and r.get("slOrdPx")=="-1" and D(r.get("slTriggerPx") or 0)==D(p["stop"])
                            and D(r.get("sz") or 0)>=D(p["size"]) for r in stops)
            if not protected:
                self.s["paused"]=True
                self.save("未核实足额保护单，尝试只减仓退出")
                self.send(p,False)
                return False
        else:
            require(not (positions or orders or stops),"存在非本程序持仓或委托")
        equity,_ = self.balance()
        self.s["peak"]=max(equity,self.s["peak"])
        drawdown = equity<=self.s["peak"]*.92
        if drawdown and not self.s["paused"]:
            self.s["paused"]=True
            self.save("回撤达到8%，暂停开仓")
        self.s["equity"]=equity
        self.save()
        if not p:
            return not self.s["paused"]
        now = int(time.time()//60)
        if drawdown or now-p["opened"]>=engine.MAX_HOLD:
            self.send(p,False)
        elif now-1>p["checked"] and time.time()%60>=2:
            bars = markets.position_bars(p["code"],p["checked"],now)
            direction=p["side"]
            if bars[0].minute>p["checked"]+1:
                self.send(p,False)
                return False
            for b in bars:
                if b.minute<=p["checked"]:
                    continue
                if direction*b.close<=p["trail"]:
                    self.send(p,False)
                    return False
                p["trail"]=max(p["trail"],direction*b.close-2*p["distance"])
                p["checked"]=b.minute
            self.save()
        return False

    def sizing(self,item,spec,quote):
        equity,avail=self.balance()
        require(equity>self.s["peak"]*.92 and not any(self.snapshot()),"入场前资金或持仓异常")
        price=quote(item)
        if not price>0 or abs(price/item["price"]-1)>.01:
            logging.info("跳过 %s 报价无效或偏离超过 1%%",item["code"])
            return None
        params=plan(spec,price,item["side"],item["atr"],equity,avail,self.cap)
        if not params:
            logging.info("跳过 %s 止损距离或可下单张数不符合限制",item["code"])
            return None
        return price,params

    def enter(self,ranking,end,quote):
        require(not self.read_only,"只读检查禁止下单")
        if self.s["paused"] or self.s["pending"] or self.s["pos"] or self.s["last"]>=end:
            return
        for item in ranking:
            code=item["code"]
            if (item["venue"]!="swap" or not code.endswith("-USDT-SWAP") or not item["entry_signal"]
                    or item["minute"]!=end-1 or self.s["cool"].get(code,0)>time.time()):
                continue
            if not self.all_swaps and code not in self.codes:
                logging.info("跳过 %s 不在白名单",code)
                continue
            if int(time.time()//60)!=end:
                return
            try:
                spec=self.spec(code)
            except ValueError as exc:
                if not self.all_swaps or not str(exc).startswith("Unsupported contract "):
                    raise
                logging.warning("跳过 %s 不支持的合约规格",code)
                continue
            if not spec:
                continue
            if self.auto and not self.sizing(item,spec,quote):
                continue
            if not self.prepare_leverage(code,end):
                continue
            final=self.sizing(item,spec,quote)
            if not final:
                continue
            price,params=final
            side=item["side"]
            if int(time.time()//60)!=end:
                return
            size,stop=params
            self.s["last"]=end
            self.send(dict(code=code,side=side,size=size,stop=stop,opened=end,checked=end-1,
                           signal=item,quote=price,
                           trail=side*float(stop),distance=abs(price-float(stop))),True)
            return

