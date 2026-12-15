"""Public, unsigned market data. Timestamps are Unix minutes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import math
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

OKX = "https://www.okx.com/api/v5/"
ALPHA = "https://www.binance.com/bapi/defi/v1/public/"
BTC = "BTC-USDT-SWAP"
_lock = threading.Lock()
_next = {}


@dataclass(frozen=True)
class Market:
    code: str
    token: str
    venue: str
    turnover: float
    contract: str = ""


@dataclass(frozen=True)
class Bar:
    minute: int
    open: float
    high: float
    low: float
    close: float
    volume: float


def public(base, path, **params):
    with _lock:
        now = time.monotonic()
        # Limit requests per host even during warmup.
        start = max(now, _next.get(base, 0))
        _next[base] = start + (.145 if base == OKX else .25)
    time.sleep(max(0, start-time.monotonic()))
    url = base + path + ("?" + urlencode(params) if params else "")
    with urlopen(Request(url, headers={"User-Agent":"TideQuantHunter/1"}), timeout=7) as response:
        payload = json.load(response)
    if str(payload.get("code")) not in ("0","000000"):
        raise ValueError(f"{path} code={payload.get('code')}")
    return payload["data"]


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else 0
    except (ValueError, TypeError):
        return 0


def swaps():
    crypto = {r["instId"] for r in public(OKX,"public/instruments",instType="SWAP")
              if r.get("instCategory")=="1" and r["state"]=="live" and r["ruleType"]=="normal"}
    rows = public(OKX,"market/tickers",instType="SWAP")
    out = []
    for r in rows:
        code = r["instId"]
        ask, bid = number(r.get("askPx")), number(r.get("bidPx"))
        turnover = number(r.get("volCcy24h")) * number(r.get("last"))
        if (code in crypto and code.endswith("-USDT-SWAP") and 0 < bid <= ask <= bid*1.003
                and turnover >= 1_000_000):
            out.append(Market(code,code.split("-")[0],"swap",turnover))
    return out


def spots():
    rows = public(ALPHA,"wallet-direct/buw/wallet/cex/alpha/all/token/list")
    pairs = public(ALPHA,"alpha-trade/get-exchange-info")["symbols"]
    tradable = {s["symbol"] for s in pairs if s["status"]=="TRADING"}
    out = []
    for r in rows:
        code = str(r.get("alphaId"))+"USDT"
        turnover = number(r.get("volume24h"))
        if code in tradable and turnover >= 1_000_000:
            contract = str(r.get("chainName",""))+":"+str(r.get("contractAddress",""))
            out.append(Market(code,r["symbol"].upper(),"alpha",turnover,contract))
    return out


def pool(count, use_alpha=True):
    errors, rows = [], {}
    loaders = {"swap": swaps}
    if use_alpha:
        loaders["alpha"] = spots
    with ThreadPoolExecutor(2) as executor:
        tasks = {key:executor.submit(fn) for key,fn in loaders.items()}
        for key,future in tasks.items():
            try:
                rows[key] = sorted(future.result(),key=lambda m:-m.turnover)
                if not rows[key]:
                    raise ValueError("empty universe")
            except Exception as exc:
                errors.append(f"{key}: {exc}")
    # Prefer half the pool from each venue, one instrument per ticker.
    selected = {}
    spot = rows.get("alpha",[])
    futures = rows.get("swap",[])
    for m in spot[:count//2]+futures+spot[count//2:]:
        selected.setdefault(m.token,m)
        if len(selected) >= count:
            break
    return list(selected.values()), errors


def confirmed(rows):
    bars = {}
    for r in rows:
        if r[8] != "1":
            continue
        minute = int(r[0])//60000
        b = Bar(minute,*map(float,r[1:5]),float(r[7]))
        if not (0 < b.low <= min(b.open,b.close) <= max(b.open,b.close) <= b.high
                and math.isfinite(b.high) and 0 <= b.volume < math.inf):
            raise ValueError("invalid candle")
        bars[minute] = b
    return bars


def history(code, start, end):
    """Page backwards. Never synthesize missing bars."""
    cursor = end
    while cursor > start:
        rows = public(OKX, "market/history-candles", instId=code, bar="1m",
                      after=cursor*60000, limit=min(300,cursor-start))
        batch = confirmed(rows)
        page = [b for t,b in batch.items() if start <= t < cursor]
        if not page:
            return
        yield from page
        cursor = min(b.minute for b in page)


def position_bars(code, checked, end):
    start = max(checked+1,end-120)
    if start>=end:
        return []
    bars = {}
    for delay in (0,.4,1):
        if delay:
            time.sleep(delay)
        bars.update(confirmed(public(OKX,"market/candles",instId=code,bar="1m",limit=end-start+3)))
        missing = [t for t in range(start,end) if t not in bars]
        if not missing:
            break
        if delay:
            bars.update((b.minute,b) for b in history(code,missing[0],missing[-1]+1))
            if all(t in bars for t in missing):
                break
    if any(t not in bars for t in range(start,end)):
        raise ValueError(f"{code} 持仓分钟线缺失，等待重试 {start}..{end-1}")
    return [bars[t] for t in range(start,end)]


def candles(code, end):
    if code.endswith("-SWAP"):
        rows = public(OKX,"market/candles",instId=code,bar="1m",limit=122)
        rows = [r for r in rows if r[8]=="1"]
    else:
        rows = public(ALPHA,"alpha-trade/klines",symbol=code,interval="1m",limit=122)
    bars = {}
    for r in rows:
        minute = int(r[0])//60000
        if minute >= end:
            continue
        b = Bar(minute,*map(number,r[1:5]),number(r[7]))
        if not (0 < b.low <= min(b.open,b.close) <= max(b.open,b.close) <= b.high and b.volume>=0):
            raise ValueError("invalid candle")
        bars[minute] = b
    if any(t not in bars for t in range(end-120,end)):
        raise ValueError("missing/stale candles")
    return [bars[t] for t in range(end-120,end)]
