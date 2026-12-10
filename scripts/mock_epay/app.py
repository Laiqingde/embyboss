"""
模拟易支付 V1 网关（只用于测试环境联调，不能用于生产）。

实现：
- POST /mapi.php：API 下单（表单参数，验签），返回 code=1、trade_no 和 payurl / qrcode / urlscheme 之一；
- GET  /api.php?act=order：查单（校验 pid + key），返回 status 0/1、money、pid 等；
- 测试接口（/_mock/*）：模拟付款并按协议回调商户 notify_url，切换下单返回类型、查单是否返回 pid，查看订单和回调记录。

签名规则（与 bot/payments/epay_gateway.py 一致，但这里独立实现、不 import 被测代码，用于交叉验证）：
去掉 sign、sign_type 和空值参数，按参数名 ASCII 升序拼成 a=b&c=d（不 URL 编码），末尾直接拼商户 key，取 MD5 小写十六进制。

环境变量：
- MOCK_PID、MOCK_KEY：商户号和密钥（必填，由运行脚本随机生成，不写进仓库）；
- MOCK_PUBLIC_BASE：payurl 使用的基础地址（默认 http://mock-epay.invalid）；
- MOCK_NOTIFY_REWRITE：回调地址改写，形如 "https://pay-notify.e2e/=http://pay-e2e-bot:8838/"。Bot 拼的回调地址固定为
  https://<notify_domain>/pay/notify，测试网络里没有 TLS 反向代理，这里模拟反向代理的 TLS 终止，把前缀改写成 Bot 的内网 HTTP 地址；
- MOCK_CREATE_KIND：默认下单返回类型 payurl / qrcode / urlscheme（默认 payurl）；
- MOCK_QUERY_PID：查单返回 pid 的方式 same（默认）/ omit（不返回）/ wrong（返回别的 pid）。
"""
import asyncio
import hashlib
import os
import secrets
import time
from datetime import datetime
from typing import Dict, List, Optional

import aiohttp
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

PID = os.environ["MOCK_PID"]
KEY = os.environ["MOCK_KEY"]
PUBLIC_BASE = os.environ.get("MOCK_PUBLIC_BASE", "http://mock-epay.invalid").rstrip("/")
CREATE_KINDS = ("payurl", "qrcode", "urlscheme")
QUERY_PID_MODES = ("same", "omit", "wrong")
NOTIFY_MODES = ("normal", "none", "duplicate", "tamper_resign", "tamper_nosign", "badsign", "wrong_pid", "delay")

STATE = {
    "create_kind": os.environ.get("MOCK_CREATE_KIND", "payurl"),
    "query_pid": os.environ.get("MOCK_QUERY_PID", "same"),
    "create_fail": False,
}
ORDERS: Dict[str, dict] = {}
CREATE_LOG: List[dict] = []
_bg_tasks: set = set()

app = FastAPI(title="mock-epay")


def md5_sign(params: dict, key: str) -> str:
    pairs = sorted((str(k), str(v)) for k, v in params.items()
                   if k not in ("sign", "sign_type") and v is not None and str(v) != "")
    raw = "&".join(f"{k}={v}" for k, v in pairs) + key
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _rewrite(url: str) -> str:
    rule = os.environ.get("MOCK_NOTIFY_REWRITE", "")
    if "=" in rule:
        src, dst = rule.split("=", 1)
        if url.startswith(src):
            return dst + url[len(src):]
    return url


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.post("/mapi.php")
async def create(request: Request):
    form = dict((await request.form()).items())
    entry = {"at": _now(), "params": {k: v for k, v in form.items() if k != "sign"}, "result": None}
    CREATE_LOG.append(entry)

    def fail(msg: str):
        entry["result"] = msg
        return JSONResponse({"code": -1, "msg": msg})

    if form.get("sign_type") != "MD5":
        return fail("sign_type 必须为 MD5")
    if not form.get("sign") or form.get("sign") != md5_sign(form, KEY):
        return fail("签名校验失败")
    if form.get("pid") != PID:
        return fail("商户不存在")
    for field in ("type", "out_trade_no", "notify_url", "name", "money", "clientip"):
        if not form.get(field):
            return fail(f"缺少参数 {field}")
    if form["type"] not in ("alipay", "wxpay"):
        return fail("不支持的支付方式")
    if STATE["create_fail"]:
        return fail("模拟下单失败")
    no = form["out_trade_no"]
    if no in ORDERS:
        return fail("订单号已存在")
    trade_no = datetime.now().strftime("%Y%m%d%H%M%S") + secrets.token_hex(4)
    kind = STATE["create_kind"]
    value = {
        "payurl": f"{PUBLIC_BASE}/pay/{trade_no}",
        "qrcode": f"weixin://wxpay/bizpayurl?pr={trade_no}",
        "urlscheme": f"alipays://platformapi/startapp?saId=10000007&qrcode={trade_no}",
    }[kind]
    ORDERS[no] = {
        "trade_no": trade_no, "out_trade_no": no, "type": form["type"], "name": form["name"],
        "money": form["money"], "notify_url": form["notify_url"], "clientip": form["clientip"],
        "status": 0, "addtime": _now(), "endtime": None, "kind": kind, "notifies": [],
    }
    entry["result"] = "ok"
    return JSONResponse({"code": 1, "msg": "success", "trade_no": trade_no, kind: value})


@app.get("/api.php")
async def query(act: str = "", pid: str = "", key: str = "", out_trade_no: str = ""):
    if act != "order":
        return JSONResponse({"code": -1, "msg": "不支持的 act"})
    if pid != PID or key != KEY:
        return JSONResponse({"code": -1, "msg": "商户号或密钥错误"})
    order = ORDERS.get(out_trade_no)
    if order is None:
        return JSONResponse({"code": -1, "msg": "订单号不存在"})
    data = {
        "code": 1, "msg": "查询订单号成功！", "trade_no": order["trade_no"], "out_trade_no": order["out_trade_no"],
        "api_trade_no": "API" + order["trade_no"], "type": order["type"], "addtime": order["addtime"],
        "endtime": order["endtime"] or "", "name": order["name"], "money": order["money"],
        "status": order["status"], "param": "", "buyer": "",
    }
    mode = STATE["query_pid"]
    if mode == "same":
        data["pid"] = PID
    elif mode == "wrong":
        data["pid"] = str(int(PID) + 1) if PID.isdigit() else PID + "x"
    return JSONResponse(data)


def _notify_params(order: dict, money: Optional[str] = None, pid: Optional[str] = None,
                   trade_status: str = "TRADE_SUCCESS") -> dict:
    params = {
        "pid": pid or PID, "trade_no": order["trade_no"], "out_trade_no": order["out_trade_no"],
        "type": order["type"], "name": order["name"], "money": money or order["money"],
        "trade_status": trade_status,
    }
    params["sign"] = md5_sign(params, KEY)
    params["sign_type"] = "MD5"
    return params


async def _send_notify(order: dict, params: dict, label: str) -> dict:
    url = _rewrite(order["notify_url"])
    started = time.monotonic()
    record = {"at": _now(), "label": label, "money": params.get("money"), "pid": params.get("pid")}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.get(url, params=params, allow_redirects=False) as resp:
                record.update(status=resp.status, body=(await resp.text())[:100])
    except Exception as e:  # noqa: BLE001
        record.update(status=None, body=f"{type(e).__name__}")
    record["ms"] = int((time.monotonic() - started) * 1000)
    order["notifies"].append(record)
    return record


def _tamper_money(money: str) -> str:
    cents = int(round(float(money) * 100)) + 1
    return f"{cents // 100}.{cents % 100:02d}"


async def _delayed(order: dict, params: dict, delay: float) -> None:
    await asyncio.sleep(delay)
    await _send_notify(order, params, "delay")


# 模拟付款：把订单标记为已付，按 notify 模式回调商户。返回本次（同步发出的）回调结果。
@app.post("/_mock/pay")
async def mock_pay(request: Request):
    body = await request.json()
    no = body.get("out_trade_no", "")
    notify = body.get("notify", "normal")
    order = ORDERS.get(no)
    if order is None:
        return JSONResponse({"ok": False, "error": "订单不存在"}, status_code=404)
    if notify not in NOTIFY_MODES:
        return JSONResponse({"ok": False, "error": f"notify 只能是 {NOTIFY_MODES}"}, status_code=400)
    if order["status"] != 1:
        order["status"] = 1
        order["endtime"] = _now()
    results = []
    if notify == "normal":
        results.append(await _send_notify(order, _notify_params(order), "normal"))
    elif notify == "duplicate":
        params = _notify_params(order)
        results.append(await _send_notify(order, params, "duplicate-1"))
        results.append(await _send_notify(order, params, "duplicate-2"))
    elif notify == "tamper_resign":   # 金额被改且重新签了名（网关侧数据错误或 key 泄露）
        results.append(await _send_notify(order, _notify_params(order, money=_tamper_money(order["money"])),
                                          "tamper_resign"))
    elif notify == "tamper_nosign":   # 金额被中间人改了、签名还是原来的
        params = _notify_params(order)
        params["money"] = _tamper_money(order["money"])
        results.append(await _send_notify(order, params, "tamper_nosign"))
    elif notify == "badsign":
        params = _notify_params(order)
        params["sign"] = "0" * 32
        results.append(await _send_notify(order, params, "badsign"))
    elif notify == "wrong_pid":       # 用正确的 key 签名，但 pid 不是本商户
        wrong = str(int(PID) + 1) if PID.isdigit() else PID + "x"
        results.append(await _send_notify(order, _notify_params(order, pid=wrong), "wrong_pid"))
    elif notify == "delay":
        task = asyncio.create_task(_delayed(order, _notify_params(order), float(body.get("delay_seconds", 5))))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
    return {"ok": True, "order": dict(order), "notifies": results}


# 重发一次正常回调（模拟网关重推）。
@app.post("/_mock/renotify")
async def mock_renotify(request: Request):
    body = await request.json()
    order = ORDERS.get(body.get("out_trade_no", ""))
    if order is None:
        return JSONResponse({"ok": False, "error": "订单不存在"}, status_code=404)
    return {"ok": True, "notify": await _send_notify(order, _notify_params(order), "renotify")}


@app.post("/_mock/config")
async def mock_config(request: Request):
    body = await request.json()
    if "create_kind" in body:
        if body["create_kind"] not in CREATE_KINDS:
            return JSONResponse({"ok": False, "error": f"create_kind 只能是 {CREATE_KINDS}"}, status_code=400)
        STATE["create_kind"] = body["create_kind"]
    if "query_pid" in body:
        if body["query_pid"] not in QUERY_PID_MODES:
            return JSONResponse({"ok": False, "error": f"query_pid 只能是 {QUERY_PID_MODES}"}, status_code=400)
        STATE["query_pid"] = body["query_pid"]
    if "create_fail" in body:
        STATE["create_fail"] = bool(body["create_fail"])
    return {"ok": True, "state": STATE}


@app.get("/_mock/orders/{no}")
async def mock_order(no: str):
    order = ORDERS.get(no)
    if order is None:
        return JSONResponse({"ok": False}, status_code=404)
    return {"ok": True, "order": dict(order)}


@app.get("/_mock/create_log")
async def mock_create_log():
    return {"ok": True, "log": CREATE_LOG}


@app.get("/pay/{trade_no}", response_class=PlainTextResponse)
async def pay_page(trade_no: str):
    return f"mock pay page for {trade_no}"
