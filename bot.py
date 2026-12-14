import argparse
import json
import logging
import os
from pathlib import Path
import time
import socket
from decimal import Decimal
from contextlib import nullcontext

from okx import MODE, CryptoPermissionDenied, account, instrument, request, telegram, trade
from strategy import Bar, COST, HOUR, SYMBOLS, Trend, plan, risk

ROOT = Path(os.getenv("STATE_DIR", "state")) / MODE
FILE = ROOT / "state.json"
CONTROL = ROOT / "control.sock"


def save(state):
    temp = FILE.with_suffix(".tmp")
    with temp.open("w") as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(FILE)


def event(state, message):
    logging.info(message)
    state["alerts"].append(message)
    with (ROOT / "events.log").open("a") as stream:
        stream.write(f"{time.time():.0f} {message}\n")
    save(state)


def flush(state):
    for _ in range(min(3, len(state["alerts"]))):
        try:
            telegram(state["alerts"][0])
        except Exception:
            logging.warning("Telegram unavailable, retrying later")
            break
        state["alerts"].pop(0)
        save(state)


def snapshot():
    details = account("balance", ccy="USDT")[0]["details"]
    balance = next(row for row in details if row["ccy"] == "USDT")
    equity = float(balance["eq"])
    if not equity > 0:
        raise ValueError("USDT equity must be positive")
    positions = [p for p in account("positions") if float(p["pos"])]
    return equity, positions


def trends(hour, symbols=SYMBOLS):
    result = {}
    for symbol in symbols:
        before = hour
        bars = []
        for _ in range(3):
            rows = request("market/history-candles", instId=symbol, bar="1H", after=before, limit=300)
            before = min(int(row[0]) for row in rows)
            bars.extend(Bar.parse(row) for row in rows if row[8] == "1")
        trend = Trend()
        for bar in sorted(bars, key=lambda b: b.time):
            trend.update(bar)
        if trend.count < 600 or trend.history[-1].time != hour - HOUR:
            raise RuntimeError("Waiting for confirmed candles " + symbol)
        result[symbol] = trend
    return result


def submit(state, symbol, side, size, stop=None, manual=None):
    client = "vt" + str(time.time_ns())
    params = dict(instId=symbol, tdMode="isolated", side="buy" if side == 1 else "sell",
                  ordType="market", sz=size, clOrdId=client)
    if stop:
        params["attachAlgoOrds"] = [dict(slTriggerPx=stop, slOrdPx="-1",
                                         slTriggerPxType="last", attachAlgoClOrdId=client+"s")]
    else:
        params["reduceOnly"] = True
    state["pending"] = dict(symbol=symbol, client=client, side=side, stop=stop, size=size)
    if manual:
        state["pending"]["manual"] = manual
    save(state)
    try:
        response = trade("order", post=True, **params)[0]
    except CryptoPermissionDenied as exc:
        state["paused"] = True
        state["pause_reason"] = f"{symbol} 50123 API Key 无对应币种交易权限"
        state["pending"]["submit_error"] = str(exc)
        if stop:
            state["last_rejected"] = state["pending"]
            state["pending"] = None
        save(state)
        if stop:
            raise EntryBlocked(state["pause_reason"]) from exc
        raise RuntimeError(f"{symbol} 平仓被拒 50123，请立即核查实盘持仓和保护单") from exc
    except RuntimeError as exc:
        if "HTTP 401 " in str(exc):
            state["paused"] = True
            state["pause_reason"] = "下单认证失败 401"
            state["pending"]["submit_error"] = str(exc)
            save(state)
        raise
    event(state, f"订单已提交 {symbol} {params['side']} {size} 张 止损 {stop} ID {response['ordId']}")


def reconcile(state):
    pending = state["pending"]
    try:
        order = trade("order", instId=pending["symbol"], clOrdId=pending["client"])[0]
    except RuntimeError as exc:
        if " 51603 " not in str(exc):
            raise
        pending["misses"] = pending.get("misses", 0) + 1
        save(state)
        if pending["misses"] < 3:
            return
        if pending["misses"] == 3:
            state["paused"] = True
            state["pause_reason"] = "订单无法确认 51603"
            event(state, f"订单无法确认 {pending['symbol']} {pending['client']}，暂停开仓，请核查成交及止损")
        equity, positions = snapshot()
        state["peak"] = max(state["peak"], equity)
        save(state)
        stops = trade("orders-algo-pending", ordType="conditional")
        raise RuntimeError(f"51603 只读核查中，持仓 {len(positions)}，条件单 {len(stops)}，自动退出暂停，请人工核对") from None
    if order["state"] not in ("filled", "canceled", "mmp_canceled"):
        raise RuntimeError("Order awaiting confirmation " + pending["client"])
    filled = float(order["accFillSz"])
    if filled and pending["stop"]:
        state["position"] = pending
        pending["filled"] = filled
    elif filled:
        own = state["position"]
        own["filled"] = float(Decimal(str(own["filled"])) - Decimal(order["accFillSz"]))
        if own["filled"] == 0:
            if own.get("manual"):
                state["verify_flat"] = own
            state["position"] = None
    state["pending"] = None
    if order["state"] != "filled":
        state["paused"] = True
        state["pause_reason"] = "订单未完全成交"
    event(state, f"{pending['symbol']} {order['state']} 成交 {filled} 张 均价 {order['avgPx']} 手续费 {order['fee']}")


def cancel_residual(own, stops):
    for stop in stops:
        if stop.get("algoClOrdId") == own["client"] + "s" and stop["instId"] == own["symbol"]:
            request("trade/cancel-algos", private=True, post=True,
                    batch=[dict(instId=own["symbol"], algoId=stop["algoId"])])
            return True
    return False


def check_position(state, positions, stops):
    own = state["position"]
    if not positions and own:
        if cancel_residual(own, stops):
            return False
        state["position"] = None
        event(state, f"{own['symbol']} 持仓已结束，请核对交易所止损成交记录")
    if not positions:
        if stops:
            raise RuntimeError("Outstanding conditional orders, entries blocked")
        return True
    pos = positions[0]
    if (len(positions) != 1 or not own or pos["instId"] != own["symbol"]
            or pos["mgnMode"] != "isolated" or float(pos["pos"]) != own["side"] * own["filled"]):
        raise RuntimeError("Position mismatch, manual review required")
    protected = any(s["instId"] == own["symbol"] and s["side"] == ("sell" if own["side"] == 1 else "buy")
                    and float(s.get("slTriggerPx") or 0) == float(own["stop"])
                    and float(s.get("sz") or 0) >= own["filled"] and s["slOrdPx"] == "-1"
                    for s in stops)
    if not protected:
        state["paused"] = True
        state["pause_reason"] = "未确认足额止损"
        event(state, "未确认足额交易所止损，尝试只减仓平仓并暂停开仓")
        submit(state, own["symbol"], -own["side"], str(abs(float(pos["pos"]))))
        return False
    return True


def entry_plan(state, symbol, side, atr, equity):
    leverage = account("leverage-info", instId=symbol, mgnMode="isolated")[0]
    if float(leverage["lever"]) != 2:
        raise RuntimeError("Set isolated leverage to 2x " + symbol)
    spec = instrument(symbol)
    ticker = request("market/ticker", instId=symbol)[0]
    price = float(ticker["askPx" if side == 1 else "bidPx"])
    if not price > 0:
        raise RuntimeError("盘口价格无效")
    return spec, price, plan(spec, price, side, atr, equity, state["peak"])


class EntryBlocked(RuntimeError):
    pass


def entry_status(state, resume=False):
    equity, positions = snapshot()
    peak = max(equity, state["peak"])
    orders = trade("orders-pending")
    stops = trade("orders-algo-pending", ordType="conditional")
    blockers = []
    for key, label in (("pending", "订单待确认"), ("verify_flat", "平仓待核对"),
                       ("position", "本地有持仓记录")):
        if state.get(key):
            blockers.append(label)
    if positions or orders or stops:
        blockers.append(f"OKX 持仓 {len(positions)}，挂单 {len(orders)}，条件单 {len(stops)}")
    if not risk(equity, peak):
        blockers.append("回撤达到 8%")
    if resume and state["paused"] and not blockers:
        config = account("config")[0]
        if (config["uid"] != state["uid"] or config["acctLv"] != "2"
                or config["posMode"] != "net_mode" or "trade" not in config["perm"].split(",")):
            raise EntryBlocked("账户、模式或交易权限不符合要求")
        for symbol in SYMBOLS:
            leverage = account("leverage-info", instId=symbol, mgnMode="isolated")[0]
            if float(leverage["lever"]) != 2:
                raise EntryBlocked(symbol + " 逐仓杠杆不等于 2")
        updated = dict(state, paused=False, peak=peak, hour=int(time.time()*1000)//HOUR*HOUR)
        updated.pop("pause_reason", None)
        save(updated)
        state.update(updated)
        state.pop("pause_reason", None)
        event(state, "已恢复自动和手动开仓，下一整点起评估新信号")
    if state["paused"]:
        blockers.insert(0, "已暂停：" + state.get("pause_reason", "旧版状态未记录原因，请核对恢复记录"))
    summary = (f"{MODE} 权益 {equity:.2f} U，回撤 {1-equity/peak:.2%}，"
               + ("；".join(blockers) if blockers else "开仓未暂停，当前空仓且无普通挂单及条件单"))
    if resume and blockers:
        raise EntryBlocked(summary)
    return summary


def manual_order(state, command):
    action, symbol, direction, sizing, mode = command
    if mode != MODE:
        raise EntryBlocked("环境不匹配")
    if action in ("status", "resume"):
        return entry_status(state, resume=action == "resume")
    if symbol not in SYMBOLS or action not in ("open", "close", "roundtrip"):
        raise ValueError("命令或环境不匹配")
    if state["pending"] or state.get("verify_flat"):
        raise EntryBlocked("上一笔订单尚未核对完成")
    equity, positions = snapshot()
    own = state["position"]
    if action == "close":
        if not own or not own.get("manual") or own["symbol"] != symbol or len(positions) != 1:
            raise RuntimeError("没有匹配的手动仓位")
        pos = positions[0]
        if (pos["instId"] != symbol or pos["mgnMode"] != "isolated"
                or float(pos["pos"]) != own["side"] * own["filled"] or trade("orders-pending")):
            raise RuntimeError("持仓或挂单不匹配")
        submit(state, symbol, -own["side"], str(own["filled"]))
        return "只减仓平仓已提交，请等待成交确认"
    if direction not in ("long", "short") or sizing not in ("minimum", "strategy"):
        raise ValueError("需要选择方向和仓位")
    if state["paused"]:
        raise EntryBlocked("开仓已暂停：" + state.get("pause_reason", "旧版状态未记录原因"))
    if positions:
        raise EntryBlocked(f"OKX 已有 {len(positions)} 个仓位")
    if own:
        raise EntryBlocked("本地持仓记录尚未核销")
    hour = int(time.time() * 1000) // HOUR * HOUR
    atr = trends(hour, [symbol])[symbol].atr
    equity, positions = snapshot()
    state["peak"] = max(equity, state["peak"])
    save(state)
    if positions or trade("orders-pending") or trade("orders-algo-pending", ordType="conditional"):
        raise RuntimeError("账户已有仓位或委托")
    side = 1 if direction == "long" else -1
    spec, price, params = entry_plan(state, symbol, side, atr, equity)
    if not params:
        raise RuntimeError("风控预算不足或超过交易所限制")
    planned, stop = params
    size = planned if sizing == "strategy" else spec["minSz"]
    units = float(size) * float(spec["ctVal"])
    margin = units * price / 2
    exposure = units * (abs(price - float(stop)) + price * COST)
    available = account("balance", ccy="USDT")[0]["details"][0]
    if available["ccy"] != "USDT" or float(available["availBal"]) < margin + exposure:
        raise RuntimeError("可用 USDT 不足")
    message = (f"手动 {action} {symbol} {direction} 权益 {equity:.2f} U "
               f"策略 {planned} 张 本次 {size} 张 预估名义 {margin*2:.3f} U "
               f"保证金 {margin:.3f} U 利用率 {margin/equity:.2%} "
               f"风险 {exposure:.3f}/{equity*risk(equity,state['peak']):.3f} U 止损 {stop}")
    event(state, message)
    state["hour"] = hour
    submit(state, symbol, side, size, stop, dict(action=action, equity=equity))
    return message + "，已提交，等待交易所确认"


def cycle(state):
    if state["pending"]:
        reconcile(state)
        return
    equity, positions = snapshot()
    state["peak"] = max(state["peak"], equity)
    if equity <= state["peak"] * .92 and not state["paused"]:
        state["paused"] = True
        state["pause_reason"] = "回撤达到 8%"
        event(state, f"回撤达到8%，暂停开仓，权益 {equity:.2f}")
    save(state)
    stops = trade("orders-algo-pending", ordType="conditional")
    if state.get("verify_flat"):
        previous = state["verify_flat"]
        if positions or trade("orders-pending"):
            raise RuntimeError("手动平仓后仍有持仓或挂单，请核对")
        if cancel_residual(previous, stops):
            return
        if stops:
            raise RuntimeError("仍有条件单，需人工核查")
        state.pop("verify_flat")
        event(state, f"手动交易核对完成，已空仓，权益 {equity:.4f} U，"
              f"权益变化 {equity-previous['manual']['equity']:+.4f} U")
        return
    if not check_position(state, positions, stops):
        return
    if positions and equity <= state["peak"] * .90:
        own = state["position"]
        submit(state, own["symbol"], -own["side"], str(own["filled"]))
        return
    if positions and state["position"].get("manual"):
        own = state["position"]
        manual = own["manual"]
        if not manual.get("reported"):
            manual["reported"] = True
            margin = positions[0].get("margin")
            usage = f"{float(margin)/equity:.2%}" if margin else "未知"
            event(state, f"手动仓位止损已核对，逐仓保证金 {margin} U，利用率 {usage}")
        if manual["action"] == "roundtrip":
            submit(state, own["symbol"], -own["side"], str(own["filled"]))
            return
    now = int(time.time() * 1000)
    hour = now // HOUR * HOUR
    if state["hour"] >= hour or now - hour < 5000:
        return
    if not positions and (state["paused"] or now - hour > 180000):
        state["hour"] = hour
        if state["paused"]:
            event(state, "暂停开仓，本小时跳过入场扫描：" + state.get("pause_reason", "旧版暂停状态"))
        save(state)
        return
    signals = trends(hour)
    own = state["position"]
    if own:
        trend = signals[own["symbol"]]
        if trend.last_exit[own["side"]] >= state["hour"]:
            state["hour"] = hour
            submit(state, own["symbol"], -own["side"], str(own["filled"]))
    else:
        if trade("orders-pending"):
            raise RuntimeError("Open orders present")
        for symbol, trend in signals.items():
            if not trend.signal:
                continue
            _, _, params = entry_plan(state, symbol, trend.signal, trend.atr, equity)
            if params and time.time() * 1000 - hour <= 180000:
                state["hour"] = hour
                submit(state, symbol, trend.signal, *params)
                return
    state["hour"] = hour
    save(state)
    logging.info("Equity %.2f risk %.4f signals %s", equity, risk(equity, state["peak"]),
                 {s: t.signal for s,t in signals.items()})


def command_client(args):
    if args.manual != "status" and args.confirm != MODE:
        raise SystemExit("请明确指定与服务一致的 --confirm live 或 --confirm demo")
    if args.manual in ("open", "roundtrip") and not args.side:
        raise SystemExit("请指定 --side long 或 --side short")
    symbol = args.symbol + "-USDT-SWAP"
    payload = [time.monotonic(), [args.manual, symbol, args.side, args.size, MODE]]
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(120)
        client.connect(str(CONTROL))
        client.sendall(json.dumps(payload).encode())
        client.shutdown(socket.SHUT_WR)
        response = client.makefile("rb").read(8192)
    if not response:
        raise SystemExit("响应丢失，请查日志，勿重复发单")
    ok, message = json.loads(response)
    if not ok:
        raise SystemExit(message)
    print(message)


def wait_command(server, state, delay):
    server.settimeout(delay)
    try:
        conn, _ = server.accept()
    except TimeoutError:
        return
    with conn:
        conn.settimeout(2)
        try:
            created, command = json.loads(conn.makefile("rb").read(1024))
            if not 0 <= time.monotonic() - created <= 10:
                raise ValueError("请求过期，已拒绝")
            reply = True, manual_order(state, command)
        except EntryBlocked as exc:
            reply = False, f"操作被拦截，未提交新订单：{exc}"
            if isinstance(exc.__cause__, CryptoPermissionDenied):
                reply = False, f"开仓被 OKX 拒绝，已暂停：{exc}"
                event(state, reply[1])
            else:
                logging.warning(reply[1])
        except Exception as exc:
            reply = False, f"手动操作异常：{exc}，请核对订单，勿重复提交"
            event(state, reply[1])
        try:
            conn.sendall(json.dumps(reply).encode())
        except OSError:
            logging.warning("手动命令连接已断开，结果见日志")


def main():
    import fcntl
    parser = argparse.ArgumentParser()
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--check", action="store_true")
    actions.add_argument("--manual", choices=["open", "close", "roundtrip", "status", "resume"])
    parser.add_argument("--symbol", choices=["BTC", "ETH", "SOL"], default="BTC")
    parser.add_argument("--side", choices=["long", "short"])
    parser.add_argument("--size", choices=["minimum", "strategy"], default="minimum")
    parser.add_argument("--confirm", choices=["demo", "live"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if MODE == "live" and os.getenv("LIVE_CONFIRM") != "ENABLE_REAL_ORDERS":
        raise SystemExit("Live mode locked")
    if args.manual:
        try:
            return command_client(args)
        except OSError as exc:
            raise SystemExit(f"控制连接异常 {exc}，请检查服务和订单状态，勿重复发送") from None
    if args.confirm or args.side:
        raise SystemExit("缺少 --manual")
    for key in ["OKX_KEY", "OKX_SECRET", "OKX_PASSPHRASE", "TG_TOKEN", "TG_CHAT_ID"]:
        if not os.getenv(key):
            raise SystemExit("Missing " + key)
    if not args.check:
        ROOT.mkdir(parents=True, exist_ok=True)
    with (nullcontext() if args.check else (ROOT / "lock").open("w")) as lock:
        if lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = account("config")[0]
        if config["posMode"] != "net_mode" or config["acctLv"] != "2":
            raise SystemExit("Use OKX Futures mode, net position mode")
        equity, positions = snapshot()
        if args.check:
            if FILE.exists():
                print(entry_status(json.loads(FILE.read_text())))
            for symbol in SYMBOLS:
                instrument(symbol)
                print(symbol, account("leverage-info", instId=symbol, mgnMode="isolated")[0]["lever"])
            trends(int(time.time() * 1000) // HOUR * HOUR)
            try:
                telegram(f"连接检查成功，USDT权益 {equity:.2f}，持仓 {len(positions)}")
            except Exception:
                raise SystemExit("Telegram check failed") from None
            return
        if FILE.exists():
            state = json.loads(FILE.read_text())
            if state["uid"] != config["uid"]:
                raise SystemExit("Account changed")
        else:
            if positions:
                raise SystemExit("Start with an empty dedicated account")
            state = dict(uid=config["uid"], peak=equity, paused=False, hour=0,
                         pending=None, position=None, alerts=[])
        server = socket.socket(socket.AF_UNIX)
        CONTROL.unlink(missing_ok=True)
        server.bind(str(CONTROL))
        CONTROL.chmod(0o600)
        server.listen(1)
        event(state, f"启动，权益 {equity:.2f}，暂停开仓 {state['paused']}")
        last_error = 0
        while True:
            try:
                cycle(state)
            except Exception as exc:
                logging.error("%s", exc)
                if time.time() - last_error >= 300:
                    event(state, "运行异常 " + str(exc)[:350])
                    last_error = time.time()
            pending = state["pending"]
            manual = (state["position"] or {}).get("manual", {})
            if pending and pending.get("misses", 0) >= 3:
                delay = 60
            elif pending or manual.get("action") == "roundtrip" or state.get("verify_flat"):
                delay = 1
            else:
                delay = 15
            if delay != 1 or (last_error and time.time() - last_error < 5):
                flush(state)
            wait_command(server, state, delay)


if __name__ == "__main__":
    main()
