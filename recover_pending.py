"""Offline service recovery. Exchange access is read-only."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time

from okx import MODE, account, trade


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def main():
    parser = argparse.ArgumentParser()
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("client", nargs="?")
    selection.add_argument("--rejected-50123", action="store_true")
    parser.add_argument("--archive", action="store_true")
    args = parser.parse_args()
    root = Path(os.environ["STATE_DIR"]) / MODE
    path = root / "state.json"
    with (root / "lock").open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(path.read_bytes())
        order = state["pending"] or {}
        if args.rejected_50123:
            require("code=50123" in order.get("submit_error", "").split()
                    and state.get("paused") and not state.get("verify_flat"),
                    "未找到已暂停且明确被 50123 拒绝的待确认单，停止")
            args.client = order.get("client")
        require(args.client and args.client.startswith("vt") and args.client[2:].isdigit(),
                "订单编号异常，停止")
        require(order.get("client") == args.client and order.get("stop")
                and not state["position"], "待确认开仓单不匹配，停止")
        require(300 < time.time() - int(args.client[2:]) / 1e9 < 6 * 86400,
                "订单不在核查时间窗口内，停止")
        require(account("config")[0]["uid"] == state["uid"], "账户不匹配")
        symbol = order["symbol"]
        try:
            trade("order", instId=symbol, clOrdId=args.client)
        except RuntimeError as error:
            if not str(error).startswith("OKX /api/v5/trade/order 51603 "):
                raise
        else:
            raise SystemExit("查到订单，停止")
        for endpoint in ("orders-history", "fills-history"):
            begin = int(args.client[2:]) // 1000000 - 300000
            rows = trade(endpoint, instType="SWAP", instId=symbol, begin=str(begin), limit=100)
            require(not rows, "有历史订单或成交，请人工复核")
        require(not trade("orders-pending"), "存在挂单")
        require(not trade("orders-algo-pending", ordType="conditional"), "存在条件单")
        require(not any(float(p["pos"]) for p in account("positions")), "存在持仓")
        print(MODE, symbol, args.client, "核查通过")
        if not args.archive:
            return
        backup = root / ("state.before-" + args.client + ".json")
        info = path.stat()
        with backup.open("xb") as copy:
            copy.write(path.read_bytes())
            copy.flush()
            os.fsync(copy.fileno())
        state.update(pending=None, paused=True, pause_reason="已归档异常订单，等待人工恢复")
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as out:
            os.fchown(out.fileno(), info.st_uid, info.st_gid)
            out.write(json.dumps(state).encode())
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, path)
        print("已备份至", backup, "已清除本地待确认项，保持暂停开仓")


if __name__ == "__main__":
    main()
