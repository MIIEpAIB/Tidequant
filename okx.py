import base64
import datetime as dt
import hmac
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE = os.getenv("OKX_BASE", "https://www.okx.com")
MODE = os.getenv("MODE", "demo")
if BASE not in ("https://www.okx.com", "https://eea.okx.com", "https://us.okx.com"):
    raise ValueError("Unsupported OKX host")
if MODE not in ("demo", "live"):
    raise ValueError("Invalid MODE")


AUTH_HINTS = {
    "50101": "确认 MODE 与模拟盘或实盘 API Key 匹配",
    "50102": "检查系统时钟和 NTP 同步",
    "50105": "检查创建 API Key 时设置的 OKX_PASSPHRASE",
    "50110": "检查服务器公网出口 IP 是否在 Key 白名单内",
    "50111": "检查 OKX_KEY 和账户所属区域域名",
    "50112": "检查请求时间戳",
    "50113": "检查 OKX_SECRET 是否与 Key 配套及签名格式",
    "50119": "检查 API Key 是否存在及所属区域域名",
    "50123": "API Key 无对应币种交易权限，请核对密钥的交易范围",
}


class CryptoPermissionDenied(RuntimeError):
    pass


def request(path, private=False, post=False, **params):
    path = "/api/v5/" + path
    if params and not post:
        path += "?" + urlencode(params)
    body = json.dumps(params.get("batch", params), separators=(",", ":")) if post else ""
    headers = {"Content-Type": "application/json", "User-Agent": "TideQuant/1"}
    if MODE == "demo":
        headers["x-simulated-trading"] = "1"
    if private:
        stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        message = stamp + ("POST" if post else "GET") + path + body
        signature = hmac.digest(os.environ["OKX_SECRET"].encode(), message.encode(), "sha256")
        headers.update({"OK-ACCESS-KEY": os.environ["OKX_KEY"],
                        "OK-ACCESS-PASSPHRASE": os.environ["OKX_PASSPHRASE"],
                        "OK-ACCESS-TIMESTAMP": stamp,
                        "OK-ACCESS-SIGN": base64.b64encode(signature).decode()})
    req = Request(BASE + path, body.encode() if post else None, headers)
    try:
        with urlopen(req, timeout=12) as response:
            result = json.load(response)
    except HTTPError as error:
        with error:
            try:
                payload = json.loads(error.read(16384))
            except ValueError:
                payload = {}
        code = str(payload.get("code", "")) if isinstance(payload, dict) else ""
        if not (code.isascii() and code.isdigit() and len(code) == 5):
            code = "unknown"
        hint = AUTH_HINTS.get(code, "请核对 OKX API 域名和官方错误码")
        if code == "50123":
            raise CryptoPermissionDenied(f"OKX HTTP {error.code} code={code} {hint}") from None
        raise RuntimeError(
            f"OKX {path.split('?')[0]} HTTP {error.code} code={code} MODE={MODE} {hint}"
        ) from None
    if str(result["code"]) == "50123":
        raise CryptoPermissionDenied("OKX 50123 " + AUTH_HINTS["50123"])
    if result["code"] != "0":
        raise RuntimeError(f"OKX {path.split('?')[0]} {result['code']} {result.get('msg')}")
    return result["data"]


def account(path, **params):
    return request("account/" + path, private=True, **params)


def trade(path, post=False, **params):
    return request("trade/" + path, private=True, post=post, **params)


def instrument(symbol):
    spec = request("public/instruments", instType="SWAP", instId=symbol)[0]
    if (spec["state"] != "live" or spec["ctType"] != "linear"
            or spec["ctValCcy"] != symbol.split("-")[0] or spec["ctMult"] != "1"):
        raise ValueError("Unsupported contract " + symbol)
    return spec


def telegram(message):
    url = "https://api.telegram.org/bot" + os.environ["TG_TOKEN"] + "/sendMessage"
    body = urlencode({"chat_id": os.environ["TG_CHAT_ID"], "text": f"[TideQuant {MODE}] {message}"}).encode()
    with urlopen(url, body, timeout=10) as response:
        if not json.load(response)["ok"]:
            raise RuntimeError("Telegram rejected message")
