"""
付费购买注册/续期的端到端联调驱动（模拟环境）。在 Bot 进程容器里运行，见 scripts/pay_e2e/run.sh 和 docs/payment.md「模拟环境联调」。

进程里跑的是真实的 Bot 代码：按 main.py 的顺序导入全部模块（面板处理器、调度任务、开通钩子），内置 FastAPI 服务真实监听
0.0.0.0:8838（只在专用 docker 网络内可达），回调由模拟易支付网关发到 /pay/notify；对账用真实的 reconcile_once 和
APScheduler 里注册的 pay_reconcile 任务；Emby 是一次性的真实 Emby 容器；数据库是一次性 MySQL。
只有 Telegram 换成替身（scripts/pay_e2e/fake_telegram.py）：直接调用面板处理器函数，传入真实的 Pyrogram 对象，
记录 Bot 发送/编辑/删除的消息。

E2E_TELEGRAM=real 时不跑场景、不替换客户端：用真实测试 Bot 的凭据生成 config.json 后直接执行 main.py，
由人在 Telegram 上点面板，付款用模拟网关的 POST /_mock/pay（见文档）。该模式尚未实测（没有测试 Bot token）。

输出：每个场景一行 `RESULT <编号> PASS|FAIL <名称> | <细节>`，最后一行 `SUMMARY`；结果 JSON 写到 $E2E_OUT/results.json。
退出码：全部 PASS 为 0，任一项（含 KEY 检查）FAIL 为 1，驱动自身异常为 2。
"""
import asyncio
import importlib
import json
import os
import re
import secrets
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "pay_e2e"))

OWNER = 10000
ADMIN_GROUP = -1001234567890
RUN = secrets.token_hex(2)
ENV = os.environ


def log(text: str) -> None:
    print(f"[e2e] {datetime.now().strftime('%H:%M:%S')} {text}", flush=True)


# 用 config_example.json 生成测试配置（与 scripts/startup_import_check.py 同样的占位替换）。
def write_config(real_bot: bool = False) -> None:
    text = (ROOT / "config_example.json").read_text(encoding="utf-8")
    text = text.replace("-100xxxxxx", str(ADMIN_GROUP))
    text = re.sub(r":\s*xxxxxxx", f": {OWNER}", text)
    cfg = json.loads(text)
    cfg.update(bot_name="pay_e2e_bot", bot_token="123456:FAKE-E2E", owner_api=12345, owner_hash="0" * 32,
               emby_url=ENV["E2E_EMBY_URL"], emby_api=ENV["E2E_EMBY_API_KEY"], emby_line="e2e.line.invalid",
               emby_block=[], extra_emby_libs=[],
               db_host=ENV["E2E_DB_HOST"], db_user=ENV["E2E_DB_USER"], db_pwd=ENV["E2E_DB_PWD"],
               db_name=ENV["E2E_DB_NAME"], db_port=3306, db_is_docker=False)
    if real_bot:
        cfg.update(bot_name=ENV["E2E_BOT_NAME"], bot_token=ENV["E2E_BOT_TOKEN"], owner_api=int(ENV["E2E_API_ID"]),
                   owner_hash=ENV["E2E_API_HASH"], owner=int(ENV["E2E_OWNER"]), group=[int(ENV["E2E_GROUP"])])
    cfg["open"].update(stat=False, all_user=1000, tem=0, open_us=30)
    cfg["schedall"] = {k: False for k in cfg["schedall"]}
    cfg["api"] = {"status": True, "http_url": "0.0.0.0", "http_port": 8838, "allow_origins": ["*"]}
    cfg["auto_update"]["status"] = False
    cfg["pay"].update(status=True, gateway_url=ENV["E2E_GATEWAY_URL"], pid=ENV["E2E_PAY_PID"],
                      key=ENV["E2E_PAY_KEY"], notify_domain=ENV["E2E_NOTIFY_DOMAIN"], unit_price="0.50",
                      min_days=1, max_days=3650, order_expire_minutes=15)
    (ROOT / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


if ENV.get("E2E_TELEGRAM", "fake") == "real":
    write_config(real_bot=True)
    log("E2E_TELEGRAM=real：已生成真实测试 Bot 的 config.json，执行 main.py（人工在 Telegram 上操作）")
    os.execv(sys.executable, [sys.executable, "main.py"])

write_config()

# ---------- 按 main.py 的顺序导入 Bot ----------
from bot import bot  # noqa: E402
from fake_telegram import FakeTelegram  # noqa: E402

fake = FakeTelegram(bot)
fake.install()
for _name in ("bot.modules.panel", "bot.modules.commands", "bot.modules.extra", "bot.modules.callback", "bot.web"):
    importlib.import_module(_name)

import aiohttp  # noqa: E402
from pyrogram import StopPropagation  # noqa: E402
from sqlalchemy import desc  # noqa: E402

import bot as botpkg  # noqa: E402
from bot import _open, ranks  # noqa: E402
from bot.func_helper.emby import emby  # noqa: E402
from bot.func_helper.pay_register_input import awaiting_register_input  # noqa: E402
from bot.func_helper.scheduler import scheduler  # noqa: E402
from bot.modules.panel import member_panel, pay_admin_panel  # noqa: E402
from bot.payments import reconcile, register_flow, renew_flow, service  # noqa: E402
from bot.payments.epay_gateway import sign as bot_sign  # noqa: E402
from bot.sql_helper import Session  # noqa: E402
from bot.sql_helper.sql_code import Code  # noqa: E402
from bot.sql_helper.sql_emby import Emby, sql_add_emby, sql_get_emby, sql_update_emby  # noqa: E402
from bot.sql_helper.sql_order import PayOrder, get_order  # noqa: E402

MOCK = ENV["E2E_MOCK_URL"].rstrip("/")
EMBY_URL = ENV["E2E_EMBY_URL"].rstrip("/")
PAY = botpkg.pay
RESULTS = []
_tg_seq = [7_000_000_000 + int(time.time()) % 100_000 * 1000]


class Fail(AssertionError):
    pass


def check(cond, what: str, notes: list) -> None:
    if not cond:
        raise Fail(what)
    notes.append(what)


def new_tg() -> int:
    _tg_seq[0] += 1
    return _tg_seq[0]


def uname(prefix: str) -> str:
    return f"{prefix}{RUN}{secrets.token_hex(2)}"


# ---------- 外部服务 ----------
async def http(method: str, url: str, **kw):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        async with s.request(method, url, **kw) as r:
            text = await r.text()
            try:
                return r.status, json.loads(text)
            except ValueError:
                return r.status, text


async def mock(path: str, body: dict = None):
    status, data = await http("POST" if body is not None else "GET", MOCK + path, json=body)
    if status != 200:
        raise Fail(f"模拟网关 {path} 返回 {status}: {data}")
    return data


async def mock_pay(no: str, notify: str = "normal", **extra) -> list:
    data = await mock("/_mock/pay", {"out_trade_no": no, "notify": notify, **extra})
    return data["notifies"]


async def emby_login(name: str, pwd: str):
    headers = {"X-Emby-Authorization": 'Emby UserId="", Client="pay-e2e", Device="e2e", DeviceId="e2e-login", '
                                       'Version="1.0"'}
    return await http("POST", f"{EMBY_URL}/emby/Users/AuthenticateByName", json={"Username": name, "Pw": pwd},
                      headers=headers)


async def emby_disabled(embyid: str):
    ok, data = await emby.user(embyid)
    return data.get("Policy", {}).get("IsDisabled") if ok else None


# ---------- 数据库 ----------
def latest_order(tg: int):
    with Session() as s:
        return s.query(PayOrder).filter(PayOrder.tg == tg).order_by(desc(PayOrder.created_at)).first()


def orders_of(tg: int):
    with Session() as s:
        return s.query(PayOrder).filter(PayOrder.tg == tg).all()


async def wait_for(pred, seconds: float = 30, step: float = 0.5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = await asyncio.to_thread(pred)
        if value:
            return value
        await asyncio.sleep(step)
    return None


def approx(a: datetime, b: datetime, seconds: int = 180) -> bool:
    return a is not None and b is not None and abs((a - b).total_seconds()) <= seconds


async def make_member(expired: bool, banned: bool):
    """建一个有真实 Emby 账户的用户。expired=True 时到期时间设在 2 天前；banned=True 时 lv=c 并在 Emby 侧禁用。"""
    tg = new_tg()
    sql_add_emby(tg)
    name = uname("e2er")
    data = await emby.emby_create(name=name, days=30)
    if not data:
        raise Fail("准备数据：Emby 建号失败")
    eid, pwd, _ = data
    ex = datetime.now() - timedelta(days=2) if expired else datetime.now() + timedelta(days=5)
    sql_update_emby(Emby.tg == tg, embyid=eid, name=name, pwd=pwd, pwd2="1111", lv="c" if banned else "b",
                    cr=datetime.now() - timedelta(days=40), ex=ex)
    if banned and not await emby.emby_change_policy(emby_id=eid, disable=True):
        raise Fail("准备数据：Emby 禁用失败")
    return tg, eid, name, ex


# ---------- 面板流程 ----------
async def buy(tg: int, kind: str, days: int, pay_type: str):
    """面板下单：点「购买续期/注册」→ 发天数 → 点支付方式。返回 (订单, 支付消息事件)。"""
    flow = renew_flow if kind == "renew" else register_flow
    start = member_panel.pay_renew_start if kind == "renew" else member_panel.pay_register_start
    go = member_panel.pay_renew_go if kind == "renew" else member_panel.pay_register_go
    fake.script(tg, str(days))
    await start(bot, fake.call(tg, flow.CB_START))
    confirm = fake.last(tg, "确认续期订单" if kind == "renew" else "确认注册订单")
    if confirm is None:
        raise Fail(f"没有收到确认订单消息：{fake.texts(tg)[-3:]}")
    data = flow.go_callback(days, pay_type)
    if data not in [b[1] for b in confirm.buttons]:
        raise Fail(f"确认消息没有支付方式按钮 {data}")
    before = len(fake.events)
    await go(bot, fake.call(tg, data, confirm.message))
    order = latest_order(tg)
    if order is None:
        raise Fail(f"没有生成订单，Bot 回复：{[e.text for e in fake.events[before:]]}")
    pay_event = next((e for e in fake.events[before:] if e.chat_id == tg and e.kind in ("edit", "photo")
                      and order.out_trade_no in e.text), None)
    return order, pay_event, confirm


def payment_checks(order, ev, kind_expected: str, notes: list, mock_order: dict) -> None:
    check(ev is not None, "收到支付消息（含订单号）", notes)
    check(order.status == "pending" and bool(order.trade_no), "订单 pending 且已保存网关 trade_no", notes)
    check(order.pay_kind == kind_expected and mock_order["kind"] == kind_expected, f"网关返回 {kind_expected}", notes)
    check(f"{order.amount}" in ev.text, f"支付消息金额 {order.amount} 元", notes)
    cancel = renew_flow.cancel_callback(order.out_trade_no)
    if kind_expected == "payurl":
        urls = [b[1] for b in ev.buttons if b[0] == "🔗 前往支付"]
        check(ev.kind == "edit" and urls == [order.pay_value], "payurl：消息带「🔗 前往支付」链接按钮", notes)
    else:
        check(ev.kind == "photo" and ev.extra.get("png") and ev.extra.get("bytes", 0) > 200,
              f"{kind_expected}：发送了二维码 PNG（{ev.extra.get('bytes')} 字节）", notes)
        if kind_expected == "urlscheme":
            check(order.pay_value in ev.text, "urlscheme：说明文字里附上了原始链接", notes)
    check(cancel in [b[1] for b in ev.buttons], "支付消息带「❌ 取消订单」", notes)
    check(mock_order["clientip"] == "127.0.0.1", "下单 clientip=127.0.0.1（模拟网关接受）", notes)


async def admin_order_text(no: str) -> str:
    msg = fake.user_message(OWNER, f"/pay_order {no}")
    msg.command = ["pay_order", no]
    await pay_admin_panel.pay_order_cmd(bot, msg)
    ev = fake.last(OWNER, f"{no}")
    return ev.text if ev else ""


async def admin_gateway_query(no: str) -> str:
    before = len(fake.events)
    await pay_admin_panel.pay_gateway_query(bot, fake.call(OWNER, f"{pay_admin_panel.CB_QUERY_PREFIX}{no}"))
    ev = next((e for e in fake.events[before:] if e.kind == "edit"), None)
    return ev.text if ev else ""


def paid_notices(tg: int) -> int:
    return fake.count(tg, "已收到付款")


def renew_notices(tg: int) -> int:
    return fake.count(tg, "✅ 续期成功")


async def reconcile_at(now: datetime = None):
    return await reconcile.reconcile_once(now=now)


# ---------- 场景 ----------
async def renew_with_kind(kind: str, pay_type: str, expired: bool):
    notes = []
    await mock("/_mock/config", {"create_kind": kind})
    tg, eid, name, ex_old = await make_member(expired=expired, banned=expired)
    if expired:
        check(await emby_disabled(eid) is True, "准备：账户已过期且 Emby 侧已禁用", notes)
    order, ev, _ = await buy(tg, "renew", 3, pay_type)
    mo = (await mock(f"/_mock/orders/{order.out_trade_no}"))["order"]
    payment_checks(order, ev, kind, notes, mo)
    results = await mock_pay(order.out_trade_no)
    check(results[0]["status"] == 200 and results[0]["body"] == "success", "模拟付款回调 /pay/notify → 200 success",
          notes)
    o = get_order(order.out_trade_no)
    check(o.status == "fulfilled" and o.paid_at and o.fulfilled_at, "订单 fulfilled", notes)
    u = sql_get_emby(tg)
    expect = (datetime.now() if expired else ex_old) + timedelta(days=3)
    check(approx(u.ex, expect), f"到期时间 {ex_old:%m-%d %H:%M} → {u.ex:%m-%d %H:%M}（{'从现在起算' if expired else '顺延'} 3 天）",
          notes)
    if expired:
        check(u.lv == "b", "lv c → b", notes)
        check(await emby_disabled(eid) is False, "Emby 侧已解封（IsDisabled=False）", notes)
    check(paid_notices(tg) == 1 and renew_notices(tg) == 1, "「已收到付款」「续期成功」各发 1 次", notes)
    return tg, order, notes


async def s01_renew_payurl():
    tg, order, notes = await renew_with_kind("payurl", "alipay", expired=True)
    detail = await admin_order_text(order.out_trade_no)
    check("fulfilled" in detail, "/pay_order 显示 fulfilled", notes)
    q = await admin_gateway_query(order.out_trade_no)
    check("已支付" in q and "与配置一致" in q and "与订单一致" in q, "「向网关查单」：已支付、金额与订单一致、pid 与配置一致", notes)
    before = len(fake.events)
    msg = fake.user_message(OWNER, "/pay_orders")
    await pay_admin_panel.pay_attention_cmd(bot, msg)
    check(any(e.kind == "send" for e in fake.events[before:]), "/pay_orders 能打开", notes)
    return notes


async def s02_renew_qrcode():
    return (await renew_with_kind("qrcode", "wxpay", expired=False))[2]


async def s03_renew_urlscheme():
    return (await renew_with_kind("urlscheme", "alipay", expired=True))[2]


async def s04_register():
    notes = []
    await mock("/_mock/config", {"create_kind": "payurl"})
    tg = new_tg()
    sql_add_emby(tg)
    # 名额检查：名额满时不能购买
    old_tem = _open.tem
    _open.tem = _open.all_user
    try:
        before = len(fake.events)
        await member_panel.pay_register_start(bot, fake.call(tg, register_flow.CB_START))
        full = [e.text for e in fake.events[before:] if e.kind == "answer"]
    finally:
        _open.tem = old_tem
    check(any("名额已满" in t for t in full) and latest_order(tg) is None, "名额已满时拒绝购买、不下单", notes)

    order, ev, _ = await buy(tg, "register", 2, "wxpay")
    mo = (await mock(f"/_mock/orders/{order.out_trade_no}"))["order"]
    payment_checks(order, ev, "payurl", notes, mo)
    res = await mock_pay(order.out_trade_no)
    check(res[0]["status"] == 200, "付款回调 200", notes)
    check(get_order(order.out_trade_no).status == "paid", "订单 paid（等待用户提交开通信息）", notes)
    check(fake.count(tg, "付款成功，请设置你的 Emby 账户") == 1, "私聊提示输入「用户名 密码 安全码」", notes)
    check(register_flow.pending_inputs.get(tg) == order.out_trade_no, "进入待输入状态", notes)

    name, pwd, pwd2 = uname("e2ep"), f"Pw{secrets.token_hex(4)}!", "5931"
    msg = fake.user_message(tg, f"{name} {pwd} {pwd2}")
    check(await awaiting_register_input(None, None, msg) is True, "消息过滤器把这条文本交给开通输入处理器", notes)
    stopped = False
    try:
        await member_panel.pay_register_input(bot, msg)
    except StopPropagation:
        stopped = True
    check(stopped, "处理后停止传播（其他处理器看不到含密码的文本）", notes)
    deleted = [e for e in fake.of(tg, "delete") if msg.id in e.message_ids]
    check(len(deleted) == 1, "含密码的原消息被删除（替身记录到 delete_messages）", notes)
    confirm = fake.last(tg, "请确认开通信息")
    check(confirm is not None, "收到「请确认开通信息」", notes)
    body = confirm.text.replace(order.out_trade_no, "")
    check(name in body and pwd not in body and pwd2 not in body, "确认消息只回显用户名，不含密码和安全码", notes)
    token_data = next((b[1] for b in confirm.buttons if b[0] == "✅ 确认开通"), None)
    check(bool(token_data), "确认消息带「✅ 确认开通」", notes)
    check(not any(pwd in t for t in fake.texts(tg)), "确认前 Bot 发出的所有消息都不含密码", notes)

    await member_panel.pay_register_confirm(bot, fake.call(tg, token_data, confirm.message))
    done = await wait_for(lambda: get_order(order.out_trade_no).status == "fulfilled", 40)
    check(bool(done), "注册队列建号后订单 fulfilled", notes)
    u = sql_get_emby(tg)
    check(bool(u.embyid) and u.name == name and u.lv == "b", "emby 表写入 embyid、用户名、lv=b", notes)
    check(u.pwd is None and u.pwd2 == pwd2, "emby 表 pwd 为空（不保存自设密码），pwd2 已保存", notes)
    check(approx(u.ex, datetime.now() + timedelta(days=2)), "到期时间 = 现在 + 2 天", notes)
    ok, info = await emby.user(u.embyid)
    check(ok and info.get("Name") == name and info.get("Policy", {}).get("IsDisabled") is False,
          "Emby 上真实建出该用户且未禁用", notes)
    status, auth = await emby_login(name, pwd)
    check(status == 200 and auth.get("User", {}).get("Id") == u.embyid, "能用自设密码登录 Emby（AuthenticateByName 200）",
          notes)
    status_wrong, _ = await emby_login(name, pwd + "x")
    check(status_wrong in (401, 403), f"错误密码登录被拒（{status_wrong}）", notes)
    success = fake.last(tg, "创建用户成功")
    check(success is not None and pwd in success.text, "开号成功消息把密码发给用户一次", notes)
    check(sum(pwd in t for t in fake.texts(tg)) == 1, "密码只在开号成功消息里出现一次", notes)
    check(paid_notices(tg) == 1, "「已收到付款」只发 1 次", notes)
    check(register_flow.pending_inputs.get(tg) is None and not register_flow.pending_confirms.has(tg),
          "待输入、待确认状态已清除", notes)
    return notes


async def s05_lost_notify_scheduler():
    notes = []
    await mock("/_mock/config", {"create_kind": "payurl"})
    tg, eid, _, _ = await make_member(expired=False, banned=False)
    order, _, _ = await buy(tg, "renew", 1, "alipay")
    res = await mock_pay(order.out_trade_no, "none")
    check(res == [] and get_order(order.out_trade_no).status == "pending", "模拟回调丢失：网关已付、订单仍 pending", notes)
    job = scheduler.SCHEDULER.get_job("pay_reconcile")
    check(job is not None and job.func.__module__ == "bot.scheduler.pay_reconcile", "APScheduler 里有 pay_reconcile 任务",
          notes)
    # 任务在 main() 里被暂停；设定 next_run_time 即恢复，由 APScheduler 在 1 秒后按正常流程执行
    scheduler.SCHEDULER.modify_job("pay_reconcile", next_run_time=datetime.now(job.trigger.timezone) + timedelta(seconds=1))
    done = await wait_for(lambda: get_order(order.out_trade_no).status == "fulfilled", 30)
    scheduler.SCHEDULER.pause_job("pay_reconcile")
    check(bool(done), "调度器触发真实对账任务：查单确认已付 → paid → fulfilled", notes)
    check(paid_notices(tg) == 1 and renew_notices(tg) == 1, "通知各 1 次", notes)
    raw = json.loads(get_order(order.out_trade_no).notify_raw or "{}")
    check(raw.get("status") == 1 and "key" not in raw, "订单 notify_raw 来自查单结果（status=1，已去掉 key）", notes)
    return notes


async def s06_duplicate_notify():
    notes = []
    tg, _, _, ex_old = await make_member(expired=False, banned=False)
    order, _, _ = await buy(tg, "renew", 4, "alipay")
    res = await mock_pay(order.out_trade_no, "duplicate")
    check(len(res) == 2 and all(r["status"] == 200 and r["body"] == "success" for r in res), "两次回调都返回 success", notes)
    res3 = await mock("/_mock/renotify", {"out_trade_no": order.out_trade_no})
    check(res3["notify"]["body"] == "success", "网关再重推一次仍返回 success（幂等）", notes)
    u = sql_get_emby(tg)
    check(approx(u.ex, ex_old + timedelta(days=4), 5), "天数只加一次（+4 天）", notes)
    check(paid_notices(tg) == 1 and renew_notices(tg) == 1, "通知各 1 次", notes)

    # 并发：网关同时推 3 次回调，同时跑一轮对账（行锁 + 状态检查保证只处理一次）
    tg2, _, _, ex2 = await make_member(expired=False, banned=False)
    order2, _, _ = await buy(tg2, "renew", 5, "wxpay")
    await mock_pay(order2.out_trade_no, "none")
    outs = await asyncio.gather(*[mock("/_mock/renotify", {"out_trade_no": order2.out_trade_no}) for _ in range(3)],
                                reconcile_at())
    bodies = [o["notify"]["body"] for o in outs[:3]]
    check(bodies == ["success"] * 3, "并发 3 次回调 + 1 轮对账：回调都返回 success", notes)
    check(get_order(order2.out_trade_no).status == "fulfilled"
          and approx(sql_get_emby(tg2).ex, ex2 + timedelta(days=5), 5), "并发下天数只加一次（+5 天）", notes)
    check(paid_notices(tg2) == 1 and renew_notices(tg2) == 1, "并发下通知各 1 次", notes)
    return notes


async def s07_amount_tampered():
    notes = []
    tg, _, _, ex_old = await make_member(expired=False, banned=False)
    order, _, _ = await buy(tg, "renew", 2, "alipay")
    r1 = await mock_pay(order.out_trade_no, "tamper_resign")
    check(r1[0]["status"] == 400 and r1[0]["body"] == "fail", f"金额改为 {r1[0]['money']} 且重新签名：400 fail", notes)
    r2 = await mock_pay(order.out_trade_no, "tamper_nosign")
    check(r2[0]["status"] == 400 and r2[0]["body"] == "fail", "金额被改、签名未变：400 fail（验签失败）", notes)
    check(get_order(order.out_trade_no).status == "pending" and paid_notices(tg) == 0, "订单仍 pending，没有任何通知",
          notes)
    stats = await reconcile_at()
    o = get_order(order.out_trade_no)
    check(stats.paid == 1 and o.status == "fulfilled", "对账按网关查单的正确金额补单 → fulfilled", notes)
    check(approx(sql_get_emby(tg).ex, ex_old + timedelta(days=2), 5), "到期时间 +2 天", notes)
    return notes


async def s08_bad_sign():
    notes = []
    tg, _, _, _ = await make_member(expired=False, banned=False)
    order, _, _ = await buy(tg, "renew", 1, "alipay")
    r = await mock_pay(order.out_trade_no, "badsign")
    check(r[0]["status"] == 400 and r[0]["body"] == "fail", "签名错误：400 fail", notes)
    status, body = await http("GET", "http://127.0.0.1:8838/pay/notify")
    check(status == 400 and body == "fail", "无参数请求：400 fail", notes)
    check(get_order(order.out_trade_no).status == "pending", "订单仍 pending", notes)
    r2 = await mock("/_mock/renotify", {"out_trade_no": order.out_trade_no})
    check(r2["notify"]["body"] == "success" and get_order(order.out_trade_no).status == "fulfilled",
          "随后正确签名的重推被接受 → fulfilled", notes)
    return notes


async def s09_pid_mismatch():
    notes = []
    tg, _, _, _ = await make_member(expired=False, banned=False)
    order, _, _ = await buy(tg, "renew", 1, "alipay")
    r = await mock_pay(order.out_trade_no, "wrong_pid")
    check(r[0]["status"] == 400 and r[0]["body"] == "fail", "回调 pid 不符（用正确 key 签名）：400 fail", notes)
    await mock("/_mock/config", {"query_pid": "wrong"})
    try:
        stats = await reconcile_at()
        check(stats.mismatch >= 1 and get_order(order.out_trade_no).status == "pending",
              "查单返回的 pid 不符：对账不改订单（mismatch）", notes)
        q = await admin_gateway_query(order.out_trade_no)
        check("与配置不符" in q, "「向网关查单」显示 pid 与配置不符", notes)
    finally:
        await mock("/_mock/config", {"query_pid": "same"})
    stats = await reconcile_at()
    check(stats.paid == 1 and get_order(order.out_trade_no).status == "fulfilled", "pid 恢复一致后对账补单 → fulfilled",
          notes)
    return notes


async def s10_query_without_pid():
    notes = []
    tg, _, _, _ = await make_member(expired=False, banned=False)
    order, _, _ = await buy(tg, "renew", 1, "alipay")
    await mock("/_mock/config", {"query_pid": "omit"})
    try:
        await mock_pay(order.out_trade_no, "none")
        stats = await reconcile_at()
        check(stats.mismatch >= 1 and stats.paid == 0 and get_order(order.out_trade_no).status == "pending",
              "查单不返回 pid：对账视为 pid 不符，已付订单停在 pending（不会自动补单）", notes)
        q = await admin_gateway_query(order.out_trade_no)
        check("未返回" in q, "「向网关查单」显示 pid 未返回", notes)
        result, _ = await service.cancel_order(tg, order.out_trade_no)
        check(result == service.CANCEL_UNKNOWN, "此时用户点取消：无法确认支付状态，不取消（unknown）", notes)
    finally:
        await mock("/_mock/config", {"query_pid": "same"})
    r = await mock("/_mock/renotify", {"out_trade_no": order.out_trade_no})
    check(r["notify"]["body"] == "success" and get_order(order.out_trade_no).status == "fulfilled",
          "回调不依赖查单的 pid：回调送达即可到账 → fulfilled", notes)
    return notes


async def s11_expired_then_paid_reconcile():
    notes = []
    tg, _, _, _ = await make_member(expired=True, banned=True)
    order, _, _ = await buy(tg, "renew", 1, "alipay")
    t0 = datetime.now()
    stats = await reconcile_at(t0 + timedelta(minutes=16))
    check(stats.expired >= 1 and get_order(order.out_trade_no).status == "expired", "超时未付：对账查单确认未付后置为 expired",
          notes)
    await mock_pay(order.out_trade_no, "none")
    stats2 = await reconcile_at(t0 + timedelta(minutes=19))
    o = get_order(order.out_trade_no)
    check(stats2.paid == 1 and o.status == "fulfilled", "过期后才付款（回调丢失）：过期窗口内对账查单 → expired→paid→fulfilled",
          notes)
    check(paid_notices(tg) == 1 and renew_notices(tg) == 1, "通知各 1 次", notes)
    return notes


async def s12_delayed_notify_after_expiry():
    notes = []
    tg, eid, _, _ = await make_member(expired=True, banned=True)
    order, _, _ = await buy(tg, "renew", 1, "wxpay")
    await reconcile_at(datetime.now() + timedelta(minutes=16))
    check(get_order(order.out_trade_no).status == "expired", "订单先过期", notes)
    await mock_pay(order.out_trade_no, "delay", delay_seconds=2)
    done = await wait_for(lambda: get_order(order.out_trade_no).status == "fulfilled", 20)
    mo = (await mock(f"/_mock/orders/{order.out_trade_no}"))["order"]
    check(bool(done) and mo["notifies"][-1]["label"] == "delay" and mo["notifies"][-1]["body"] == "success",
          "延迟回调在过期后到达：expired→paid→fulfilled，回调返回 success", notes)
    check(await emby_disabled(eid) is False, "Emby 侧已解封", notes)
    return notes


async def s13_user_cancel():
    notes = []
    await mock("/_mock/config", {"create_kind": "qrcode"})
    tg, _, _, ex_old = await make_member(expired=False, banned=False)
    order, ev, _ = await buy(tg, "renew", 1, "alipay")
    cancel = renew_flow.cancel_callback(order.out_trade_no)
    before = len(fake.events)
    await member_panel.pay_cancel_order(bot, fake.call(tg, cancel, ev.message))
    o = get_order(order.out_trade_no)
    cap = next((e for e in fake.events[before:] if e.kind == "caption"), None)
    check(o.status == "expired" and o.expired_at is not None, "点「❌ 取消订单」：查单未付 → 订单 expired", notes)
    check(cap is not None and "订单已取消" in cap.text, "二维码消息的说明改为「订单已取消」", notes)
    before = len(fake.events)
    await member_panel.pay_cancel_order(bot, fake.call(tg, cancel, ev.message))
    again = next((e for e in fake.events[before:] if e.kind == "caption"), None)
    check(again is not None and "已不是待支付状态" in again.text, "再点一次：提示已不是待支付", notes)
    r = await mock_pay(order.out_trade_no)
    check(r[0]["body"] == "success" and get_order(order.out_trade_no).status == "fulfilled",
          "取消后用户仍在支付页付款：回调 expired→paid→fulfilled", notes)
    check(approx(sql_get_emby(tg).ex, ex_old + timedelta(days=1), 5), "到期时间 +1 天", notes)
    await mock("/_mock/config", {"create_kind": "payurl"})
    return notes


async def s14_compensation():
    notes = []
    tg, eid, _, _ = await make_member(expired=True, banned=True)
    order, _, _ = await buy(tg, "renew", 2, "alipay")
    real_url = emby.url
    emby.url = EMBY_URL.rsplit(":", 1)[0] + ":1"   # 同一主机的关闭端口：连接被拒，模拟 Emby 不可用
    try:
        r = await mock_pay(order.out_trade_no)
        check(r[0]["body"] == "success", "Emby 不可用时回调仍返回 success（到账与开通分离）", notes)
        o = get_order(order.out_trade_no)
        check(o.status == "paid" and paid_notices(tg) == 1 and renew_notices(tg) == 0,
              "开通失败：订单保持 paid，只发「已收到付款」", notes)
        check(sql_get_emby(tg).lv == "c", "数据库未改（lv 仍为 c）", notes)
        t0 = datetime.now()
        stats = await reconcile_at(t0 + timedelta(seconds=90))
        o = get_order(order.out_trade_no)
        check(stats.fulfill_failed == 1 and o.status == "paid" and o.fulfill_attempts == 1,
              "Emby 仍不可用：补偿重试第 1 次失败，订单 paid，fulfill_attempts=1", notes)
    finally:
        emby.url = real_url
    stats = await reconcile_at(t0 + timedelta(seconds=90 + 150))
    o = get_order(order.out_trade_no)
    check(stats.fulfill_ok == 1 and o.status == "fulfilled" and o.fulfill_attempts == 2,
          "Emby 恢复后补偿重试第 2 次成功 → fulfilled", notes)
    u = sql_get_emby(tg)
    check(u.lv == "b" and await emby_disabled(eid) is False and approx(u.ex, datetime.now() + timedelta(days=2)),
          "已解封、到期时间 = 现在 + 2 天", notes)
    check(renew_notices(tg) == 1, "「续期成功」发 1 次", notes)
    return notes


async def s15_open_register():
    notes = []
    tg = new_tg()
    sql_add_emby(tg)
    name = uname("e2eo")
    _open.stat = True
    try:
        fake.script(tg, f"{name} 2468")
        await member_panel.create(bot, fake.call(tg, "create"))
        u = await wait_for(lambda: (lambda x: x if x and x.embyid else None)(sql_get_emby(tg)), 40)
    finally:
        _open.stat = False
    check(u is not None and u.name == name, "开放注册：注册队列建号并写库", notes)
    check(bool(u.pwd) and approx(u.ex, datetime.now() + timedelta(days=_open.open_us)),
          f"原行为不变：保存了自动生成的密码，到期 = 现在 + {_open.open_us} 天", notes)
    status, _ = await emby_login(name, u.pwd)
    check(status == 200, "能用 emby 表里的密码登录 Emby", notes)
    check(not orders_of(tg), "没有产生付费订单", notes)
    return notes


async def s16_register_code():
    notes = []
    tg = new_tg()
    sql_add_emby(tg)
    code = f"{ranks.logo}-15-Register_{secrets.token_hex(5)}"
    with Session() as s:
        s.add(Code(code=code, tg=OWNER, us=15))
        s.commit()
    fake.script(tg, code)
    await member_panel.call_exchange(bot, fake.call(tg, "exchange"))
    check(sql_get_emby(tg).us == 15, "使用注册码：获得 15 天注册资格", notes)
    name = uname("e2ec")
    fake.script(tg, f"{name} 1357")
    await member_panel.create(bot, fake.call(tg, "create"))
    u = await wait_for(lambda: (lambda x: x if x and x.embyid else None)(sql_get_emby(tg)), 40)
    check(u is not None and u.name == name and u.us == 0, "注册队列建号，资格清零", notes)
    check(approx(u.ex, datetime.now() + timedelta(days=15)) and bool(u.pwd), "到期 = 现在 + 15 天，保存了密码", notes)
    status, _ = await emby_login(name, u.pwd)
    check(status == 200, "能登录 Emby", notes)
    return notes


async def s17_renew_code():
    notes = []
    tg, eid, _, _ = await make_member(expired=True, banned=True)
    code = f"{ranks.logo}-10-Renew_{secrets.token_hex(5)}"
    with Session() as s:
        s.add(Code(code=code, tg=OWNER, us=10))
        s.commit()
    fake.script(tg, code)
    await member_panel.call_exchange(bot, fake.call(tg, "exchange"))
    u = sql_get_emby(tg)
    check(u.lv == "b" and approx(u.ex, datetime.now() + timedelta(days=10)), "续期码：已过期账户从现在起算 +10 天，lv c→b", notes)
    check(await emby_disabled(eid) is False, "Emby 侧已解封", notes)
    check(fake.count(tg, "已解封账户") == 1, "提示已解封", notes)
    return notes


async def s18_sign_cross_check():
    """模拟网关独立实现的签名与被测代码的 sign() 对同一组参数结果一致（回调能被接受已在 S01 证明，这里再直接比对一次）。"""
    notes = []
    sys.path.insert(0, str(ROOT / "scripts" / "mock_epay"))
    os.environ.setdefault("MOCK_PID", ENV["E2E_PAY_PID"])
    os.environ.setdefault("MOCK_KEY", ENV["E2E_PAY_KEY"])
    from app import md5_sign  # noqa: E402  模拟网关的独立实现
    key = ENV["E2E_PAY_KEY"]
    samples = [
        {"pid": "1001", "type": "alipay", "out_trade_no": "A1", "money": "1.00", "name": "Emby 续期 2 天",
         "notify_url": "https://x/pay/notify", "clientip": "127.0.0.1", "sign_type": "MD5", "return_url": ""},
        {"pid": "1001", "trade_no": "T9", "out_trade_no": "B2", "type": "wxpay", "name": "名字 带空格&符号",
         "money": "0.50", "trade_status": "TRADE_SUCCESS", "param": None},
    ]
    for p in samples:
        check(md5_sign(p, key) == bot_sign(p, key), f"签名一致：{sorted(k for k in p if p[k])}", notes)
    return notes


SCENARIOS = [
    ("S01", "购买续期·payurl·已过期账户解封 + 管理员查单", s01_renew_payurl),
    ("S02", "购买续期·qrcode·未过期账户顺延", s02_renew_qrcode),
    ("S03", "购买续期·urlscheme·已过期账户解封", s03_renew_urlscheme),
    ("S04", "购买注册·名额检查→付款→输入→删除→确认→建号→登录", s04_register),
    ("S05", "回调丢失·调度器触发对账补单", s05_lost_notify_scheduler),
    ("S06", "重复回调只处理一次（含并发回调 + 对账）", s06_duplicate_notify),
    ("S07", "回调金额被篡改被拒", s07_amount_tampered),
    ("S08", "签名错误被拒", s08_bad_sign),
    ("S09", "pid 不符被拒（回调与查单）", s09_pid_mismatch),
    ("S10", "查单不返回 pid 的行为（预演）", s10_query_without_pid),
    ("S11", "过期后才付款·对账补单（expired→paid）", s11_expired_then_paid_reconcile),
    ("S12", "回调延迟到订单过期之后（expired→paid）", s12_delayed_notify_after_expiry),
    ("S13", "用户取消订单（取消后仍付款也能到账）", s13_user_cancel),
    ("S14", "补偿：Emby 临时失败→订单 paid→恢复后重试成功", s14_compensation),
    ("S15", "回归·开放注册", s15_open_register),
    ("S16", "回归·注册码", s16_register_code),
    ("S17", "回归·续期码", s17_renew_code),
    ("S18", "签名交叉验证（模拟网关独立实现 vs 被测代码）", s18_sign_cross_check),
]


async def wait_web():
    for _ in range(60):
        try:
            status, body = await http("GET", "http://127.0.0.1:8838/pay/notify")
            if status in (400, 403):
                return status
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.5)
    raise SystemExit("内置 Web 服务没有启动")


async def main():
    await asyncio.sleep(1)  # 让 Pyrogram add_handler 等导入期任务执行完
    status = await wait_web()
    log(f"内置 Web 服务已在 0.0.0.0:8838 监听（无签名请求 → {status}）")
    scheduler.SCHEDULER.pause_job("pay_reconcile")  # 场景里显式触发，避免与 120 秒的定时轮次交错
    log(f"开通钩子：{sorted(k for k in ('renew', 'register') if service.get_fulfiller(k))}")
    only = {s.strip() for s in ENV.get("E2E_SCENARIOS", "").split(",") if s.strip()}
    for sid, title, fn in SCENARIOS:
        if only and sid not in only:
            continue
        started = time.monotonic()
        try:
            notes = await fn()
            RESULTS.append({"id": sid, "title": title, "result": "PASS", "checks": notes})
            print(f"RESULT {sid} PASS {title} | {'；'.join(notes)}", flush=True)
        except Fail as e:
            RESULTS.append({"id": sid, "title": title, "result": "FAIL", "error": str(e)})
            print(f"RESULT {sid} FAIL {title} | 未通过：{e}", flush=True)
        except Exception as e:  # noqa: BLE001
            RESULTS.append({"id": sid, "title": title, "result": "FAIL", "error": f"{type(e).__name__}: {e}"})
            print(f"RESULT {sid} FAIL {title} | 异常：{type(e).__name__}: {e}", flush=True)
            traceback.print_exc()
        log(f"{sid} 用时 {time.monotonic() - started:.1f}s")
    leaked = ENV["E2E_PAY_KEY"] in fake.all_text()
    RESULTS.append({"id": "KEY", "title": "Bot 发出的消息不含商户 key", "result": "FAIL" if leaked else "PASS"})
    print(f"RESULT KEY {'FAIL' if leaked else 'PASS'} Bot 发出的消息（替身记录的全部文本和按钮）不含商户 key", flush=True)
    passed = sum(r["result"] == "PASS" for r in RESULTS)
    print(f"SUMMARY {passed}/{len(RESULTS)} PASS", flush=True)
    out = ENV.get("E2E_OUT")
    if out:
        Path(out, "results.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    await emby.close()
    return exit_code(RESULTS)


def exit_code(results):
    """全部 PASS（且至少有一项）返回 0，否则 1。"""
    return 0 if results and all(r["result"] == "PASS" for r in results) else 1


if __name__ == "__main__":
    loop = asyncio.get_event_loop()
    try:
        code = loop.run_until_complete(main())
    except BaseException:  # noqa: BLE001
        traceback.print_exc()
        code = 2
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)  # 调度器、uvicorn、注册队列 worker 都在后台，直接退出；os._exit 不会自动刷新缓冲区
