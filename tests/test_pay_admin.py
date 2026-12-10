"""
P7 管理与收尾：支付设置的校验与写回、打开开关前的检查、管理员权限过滤、查单回显不含 key、需人工处理订单、
重试开通、用户取消待支付订单、/update_bot 新规则、回调数据不与旧 regex 冲突、requirements.txt。
"""
import asyncio
import importlib.util
import json
import logging
import re
import sys
import types
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from aioresponses import aioresponses

import bot
from bot.func_helper import bot_update
from bot.payments import admin, entitlements, reconcile, register_flow, renew_flow, service
from bot.payments.base import PaymentGatewayError
from bot.payments.epay_gateway import EpayGateway
from bot.sql_helper import Session
from bot.sql_helper import sql_code, sql_emby  # noqa: F401  注册 emby 表模型
from bot.sql_helper.sql_order import PayOrder
from conftest import ROOT
from renew_helpers import FakeEmby, add_user, get_user
from test_pay_reconcile import FakeGateway, query_paid
from test_pay_service import KEY, make_pay

ADMIN, OWNER, STRANGER = 111, 222, 333


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def pay(monkeypatch):
    cfg = make_pay()
    monkeypatch.setattr(bot, "pay", cfg, raising=False)
    return cfg


def api_on():
    return types.SimpleNamespace(status=True)


def set_order(no, **values):
    with Session() as s:
        s.query(PayOrder).filter(PayOrder.out_trade_no == no).update(values)
        s.commit()


def make_order(db, tg=10086, kind="renew", days=30, **values):
    o = db.create_order(tg, kind, days, Decimal("1.00"))
    if values:
        set_order(o.out_trade_no, **values)
    return db.get_order(o.out_trade_no)


# ---------- 支付设置：校验与写回 ----------

@pytest.mark.parametrize("text,expected", [("1", Decimal("1.00")), ("0.5", Decimal("0.50")), ("12.34", Decimal("12.34")),
                                           (" 2.10 ", Decimal("2.10"))])
def test_unit_price_valid(pay, text, expected):
    assert admin.parse_setting(pay, "unit_price", text) == expected


@pytest.mark.parametrize("text", ["0", "0.00", "-1", "1.234", "abc", "1e2", "", "1.", ".5", "100000000"])
def test_unit_price_invalid(pay, text):
    with pytest.raises(ValueError):
        admin.parse_setting(pay, "unit_price", text)


def test_days_validation(pay):
    # make_pay: min 30, max 365
    assert admin.parse_setting(pay, "min_days", "1") == 1
    assert admin.parse_setting(pay, "max_days", "30") == 30
    for field, text in [("min_days", "0"), ("min_days", "366"), ("min_days", "x"), ("min_days", "-3"),
                        ("max_days", "29"), ("max_days", "1.5"),
                        ("order_expire_minutes", "0"), ("order_expire_minutes", "1441")]:
        with pytest.raises(ValueError):
            admin.parse_setting(pay, field, text)
    assert admin.parse_setting(pay, "order_expire_minutes", "30") == 30
    with pytest.raises(ValueError):
        admin.parse_setting(pay, "key", "x")  # key 不能经面板修改
    with pytest.raises(ValueError):
        admin.parse_setting(pay, "status", "1")


def test_apply_setting_writes_back_without_masking_key(pay, tmp_path):
    out = tmp_path / "config.json"

    def save():  # 与 Config.save_config 相同的序列化方式
        out.write_text(json.dumps({"pay": pay.model_dump(mode="json")}, ensure_ascii=False), encoding="utf-8")

    assert admin.apply_setting(pay, "unit_price", "0.88", save) == Decimal("0.88")
    data = json.loads(out.read_text(encoding="utf-8"))["pay"]
    assert data["unit_price"] == "0.88"
    assert data["key"] == KEY and "*" not in data["key"]
    admin.apply_setting(pay, "max_days", "400", save)
    admin.apply_setting(pay, "min_days", "7", save)
    data = json.loads(out.read_text(encoding="utf-8"))["pay"]
    assert (data["min_days"], data["max_days"]) == (7, 400)


def test_apply_setting_rolls_back_when_save_fails(pay):
    def boom():
        raise OSError("disk full")

    with pytest.raises(OSError):
        admin.apply_setting(pay, "unit_price", "3", boom)
    assert pay.unit_price == Decimal("1.00")
    with pytest.raises(ValueError):  # 校验失败时根本不调用 save
        admin.apply_setting(pay, "unit_price", "0", boom)


def test_settings_text_hides_key(pay):
    text = admin.settings_text(pay, api_on())
    assert KEY not in text and "已配置" in text
    assert "未配置" in admin.settings_text(make_pay(key=None), api_on())


# ---------- 打开开关前的检查 ----------

def test_enable_missing_complete_config():
    assert admin.enable_missing(make_pay(status=False), api_on()) == []


@pytest.mark.parametrize("over,word", [
    (dict(gateway_url=None), "gateway_url"),
    (dict(gateway_url="http://pay.example.com/"), "https://"),
    (dict(pid=None), "pid"),
    (dict(pid=""), "pid"),
    (dict(key=None), "key"),
    (dict(key=""), "key"),
    (dict(notify_domain=None), "notify_domain"),
    (dict(notify_domain="  "), "notify_domain"),
])
def test_enable_missing_reports_each_item(over, word):
    missing = admin.enable_missing(make_pay(status=False, **over), api_on())
    assert len(missing) == 1 and word in missing[0]


def test_enable_requires_api_status():
    missing = admin.enable_missing(make_pay(status=False), types.SimpleNamespace(status=False))
    assert missing and "api.status" in missing[0]


def test_toggle_refuses_when_missing_and_does_not_save():
    pay = make_pay(status=False, key=None, notify_domain=None)
    saved = []
    ok, text = admin.toggle_status(pay, types.SimpleNamespace(status=False), lambda: saved.append(1))
    assert not ok and not pay.status and saved == []
    assert "pay.key" in text and "notify_domain" in text and "api.status" in text
    assert KEY not in text


def test_toggle_on_and_off():
    pay = make_pay(status=False)
    saved = []
    ok, _ = admin.toggle_status(pay, api_on(), lambda: saved.append(pay.status))
    assert ok and pay.status and saved == [True]
    # 关闭不做检查（即使配置缺失也能关）
    pay.key = None
    ok, _ = admin.toggle_status(pay, types.SimpleNamespace(status=False), lambda: saved.append(pay.status))
    assert ok and not pay.status and saved == [True, False]


def test_toggle_rolls_back_when_save_fails():
    pay = make_pay(status=False)

    def boom():
        raise OSError("x")

    with pytest.raises(OSError):
        admin.toggle_status(pay, api_on(), boom)
    assert pay.status is False


# ---------- 管理员权限过滤 ----------

def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _import_pyrogram():
    """pyrogram 导入时会调 asyncio.get_event_loop()；前面的 asyncio.run 结束后主线程没有当前循环，先临时设一个。"""
    if "pyromod.helpers" in sys.modules:
        return
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        import pyromod.helpers  # noqa: F401
    finally:
        asyncio.set_event_loop(None)
        loop.close()


@pytest.fixture
def filters_mod(monkeypatch):
    _import_pyrogram()
    monkeypatch.setattr(bot, "admins", [ADMIN], raising=False)
    monkeypatch.setattr(bot, "owner", OWNER, raising=False)
    monkeypatch.setattr(bot, "group", [-100123], raising=False)
    monkeypatch.setitem(sys.modules, "bot.func_helper.filters", None)
    return _load("bot.func_helper.filters", "bot/func_helper/filters.py")


def _update(uid):
    return types.SimpleNamespace(from_user=types.SimpleNamespace(id=uid), sender_chat=None)


def test_admins_filter_allows_owner_and_admins_only(filters_mod):
    flt = filters_mod.admins_on_filter
    assert run(flt(None, _update(OWNER)))
    assert run(flt(None, _update(ADMIN)))
    assert not run(flt(None, _update(STRANGER)))


class RecordingBot:
    """记录 on_message / on_callback_query 注册的 (类型, filter, 处理函数)。"""

    def __init__(self):
        self.handlers = []

    def _deco(self, kind, flt):
        def wrap(fn):
            self.handlers.append((kind, flt, fn))
            return fn
        return wrap

    def on_message(self, flt=None, group=0):
        return self._deco("message", flt)

    def on_callback_query(self, flt=None, group=0):
        return self._deco("callback", flt)


def _contains(flt, target) -> bool:
    if flt is target:
        return True
    return any(_contains(getattr(flt, a), target) for a in ("base", "other") if getattr(flt, a, None) is not None)


@pytest.fixture
def panel(monkeypatch, filters_mod, pay):
    rec = RecordingBot()
    monkeypatch.setattr(bot, "bot", rec, raising=False)
    monkeypatch.setattr(bot, "prefixes", ["/"], raising=False)
    monkeypatch.setattr(bot, "save_config", lambda: None, raising=False)
    monkeypatch.setattr(bot, "api", api_on(), raising=False)
    msg_utils = types.ModuleType("bot.func_helper.msg_utils")
    sent = []

    async def record(*a, **k):
        sent.append((a, k))
        return True

    for name in ("callAnswer", "editMessage", "callListen", "sendMessage", "deleteMessage"):
        setattr(msg_utils, name, record)
    monkeypatch.setitem(sys.modules, "bot.func_helper.msg_utils", msg_utils)
    monkeypatch.setitem(sys.modules, "bot.modules.panel.pay_admin_panel", None)
    module = _load("bot.modules.panel.pay_admin_panel", "bot/modules/panel/pay_admin_panel.py")
    return module, rec, filters_mod, sent


OWNER_ONLY_HANDLERS = {"pay_settings_panel", "pay_settings_toggle", "pay_settings_set"}
ADMIN_HANDLERS = {"pay_attention_panel", "pay_attention_cmd", "pay_find_order", "pay_order_cmd",
                  "pay_gateway_query", "pay_retry_fulfill", "pay_settings_owner_only"}


def test_pay_admin_handler_filters_split_owner_and_admin(panel):
    """修改支付设置的处理器只挂 owner_on_filter；查单类和非 owner 提示处理器挂 admins_on_filter。"""
    _, rec, filters_mod, _ = panel
    names = {fn.__name__ for _, _, fn in rec.handlers}
    assert names == OWNER_ONLY_HANDLERS | ADMIN_HANDLERS
    for kind, flt, fn in rec.handlers:
        if fn.__name__ in OWNER_ONLY_HANDLERS:
            assert _contains(flt, filters_mod.owner_on_filter), fn.__name__
            assert not _contains(flt, filters_mod.admins_on_filter), fn.__name__
        else:
            assert _contains(flt, filters_mod.admins_on_filter), fn.__name__


def test_owner_filter_only_allows_owner(filters_mod):
    flt = filters_mod.owner_on_filter
    assert run(flt(None, _update(OWNER)))
    assert not run(flt(None, _update(ADMIN)))
    assert not run(flt(None, _update(STRANGER)))
    group_chat = types.SimpleNamespace(from_user=None, sender_chat=types.SimpleNamespace(id=-100123))
    assert not run(flt(None, group_chat))  # 以授权群身份发言不算 owner


def _callback(uid, data):
    from pyrogram.types import CallbackQuery, User
    return CallbackQuery(client=None, id="1", from_user=User(id=uid), chat_instance="c", data=data)


def _message(uid, text):
    from pyrogram.types import Chat, Message, User
    from pyrogram.enums import ChatType
    return Message(id=1, from_user=User(id=uid), chat=Chat(id=uid, type=ChatType.PRIVATE), text=text)


def _hits(rec, kind, uid, update):
    """返回 (处理函数名) 列表：真实过滤器树在该用户 + 该更新上命中的处理器。"""
    client = types.SimpleNamespace(me=types.SimpleNamespace(username="testbot"))  # filters.command 要读 bot 用户名
    return [fn.__name__ for k, flt, fn in rec.handlers if k == kind and run(flt(client, update))]


OWNER_ONLY_DATA = ["pyadm_panel", "pyadm_toggle", "pyadm_set-unit_price", "pyadm_set-min_days",
                   "pyadm_set-max_days", "pyadm_set-order_expire_minutes"]


@pytest.mark.parametrize("data", OWNER_ONLY_DATA)
def test_settings_callbacks_owner_hits_admin_gets_tip(panel, data):
    _, rec, _, _ = panel
    owner_hits = _hits(rec, "callback", OWNER, _callback(OWNER, data))
    admin_hits = _hits(rec, "callback", ADMIN, _callback(ADMIN, data))
    stranger_hits = _hits(rec, "callback", STRANGER, _callback(STRANGER, data))
    assert len(owner_hits) == 1 and owner_hits[0] in OWNER_ONLY_HANDLERS, owner_hits
    assert admin_hits == ["pay_settings_owner_only"], admin_hits  # 普通 admin 只命中提示处理器
    assert stranger_hits == [], stranger_hits


@pytest.mark.parametrize("data,handler", [("pyadm_attn", "pay_attention_panel"), ("pyadm_find", "pay_find_order"),
                                          ("pyadm_q-20261210abc", "pay_gateway_query"),
                                          ("pyadm_retry-20261210abc", "pay_retry_fulfill")])
def test_order_callbacks_still_open_to_admins(panel, data, handler):
    _, rec, _, _ = panel
    for uid in (OWNER, ADMIN):
        assert _hits(rec, "callback", uid, _callback(uid, data)) == [handler], (uid, data)
    assert _hits(rec, "callback", STRANGER, _callback(STRANGER, data)) == []


@pytest.mark.parametrize("text,handler", [("/pay_order 20261210abc", "pay_order_cmd"),
                                          ("/pay_orders", "pay_attention_cmd")])
def test_order_commands_still_open_to_admins(panel, text, handler):
    _, rec, _, _ = panel
    for uid in (OWNER, ADMIN):
        assert _hits(rec, "message", uid, _message(uid, text)) == [handler], (uid, text)
    assert _hits(rec, "message", STRANGER, _message(STRANGER, text)) == []


def test_owner_only_tip_answers_without_error(panel):
    module, _, _, sent = panel
    call = types.SimpleNamespace(from_user=types.SimpleNamespace(id=ADMIN), data="pyadm_toggle")
    run(module.pay_settings_owner_only(None, call))
    assert sent == [((call, "⛔ 仅 owner 可修改支付设置", True), {})]


def test_retry_fulfill_log_has_order_no(panel, monkeypatch, caplog):
    module, _, _, _ = panel

    async def fake_retry(no):
        return True, "ok"

    async def fake_reply(no):
        return "detail", None

    monkeypatch.setattr(module.pay_admin, "retry_fulfill", fake_retry)
    monkeypatch.setattr(module, "_order_reply", fake_reply)
    call = types.SimpleNamespace(from_user=types.SimpleNamespace(id=ADMIN), data="pyadm_retry-20261210abc")
    with caplog.at_level(logging.INFO, logger="bot-test"):
        run(module.pay_retry_fulfill(None, call))
    assert any("重试开通" in r.getMessage() and "'20261210abc'" in r.getMessage() for r in caplog.records)


def test_panel_toggle_refuses_and_does_not_leak_key(panel, monkeypatch):
    module, _, _, sent = panel
    pay = make_pay(status=False, notify_domain=None)
    monkeypatch.setattr(bot, "pay", pay, raising=False)
    call = types.SimpleNamespace(from_user=types.SimpleNamespace(id=OWNER), data="pyadm_toggle")
    run(module.pay_settings_toggle(None, call))
    assert pay.status is False
    flat = json.dumps([str(x) for x in sent], ensure_ascii=False)
    assert "notify_domain" in flat and KEY not in flat


# ---------- 查单与回显 ----------

def test_order_detail_text_fields(db, pay):
    o = make_order(db, kind="register", status="paid", trade_no="GW123", paid_at=datetime(2026, 12, 1, 10, 0, 0),
                   fulfill_attempts=8)
    text = admin.order_detail_text(o)
    for word in (o.out_trade_no, "paid", "10086", "register", "30", "30.00", "GW123", "2026-12-01 10:00:00", "8/8"):
        assert word in text
    assert KEY not in text
    assert admin.can_retry_fulfill(o)
    assert not admin.can_retry_fulfill(make_order(db, tg=1, status="paid", fulfill_attempts=3))
    assert not admin.can_retry_fulfill(make_order(db, tg=2, status="fulfilled", fulfill_attempts=8))


def test_gateway_query_text_paid_and_pid(db, pay):
    o = make_order(db)
    text = run(admin.gateway_query_text(o.out_trade_no, gateway=FakeGateway(default=query_paid(o.out_trade_no))))
    assert "已支付" in text and "与配置一致" in text and "与订单一致" in text and KEY not in text
    text = run(admin.gateway_query_text(o.out_trade_no,
                                        gateway=FakeGateway(default=query_paid(o.out_trade_no, pid="999",
                                                                               money="1.00"))))
    assert "与配置不符" in text and "不符" in text
    assert db.get_order(o.out_trade_no).status == "pending"  # 只查不改


def test_gateway_query_error_does_not_leak_key(db, pay, caplog):
    o = make_order(db)
    gw = EpayGateway.from_config(pay)
    with aioresponses() as m, caplog.at_level(logging.DEBUG):
        m.get(re.compile(r"https://pay\.example\.com/api\.php.*"), exception=OSError(f"boom key={KEY}"))
        text = run(admin.gateway_query_text(o.out_trade_no, gateway=gw))
    assert "查单失败" in text and KEY not in text
    assert all(KEY not in r.getMessage() for r in caplog.records)


def test_normalize_order_no():
    assert admin.normalize_order_no(" 20261210abc123 ") == "20261210abc123"
    for bad in ("", "a b", "x;y", "a" * 65, None):
        assert admin.normalize_order_no(bad) is None


# ---------- 需人工处理的订单 ----------

def test_attention_orders(db, pay):
    now = datetime.now()
    stuck = make_order(db, tg=1, created_at=now - timedelta(minutes=pay.order_expire_minutes + 11))
    make_order(db, tg=2, created_at=now - timedelta(minutes=5))  # 正常待支付
    gave_up = make_order(db, tg=3, status="paid", paid_at=now - timedelta(hours=4),
                         fulfill_attempts=reconcile.MAX_FULFILL_ATTEMPTS)
    make_order(db, tg=4, status="paid", paid_at=now, fulfill_attempts=2)  # 还在自动补偿
    make_order(db, tg=5, status="expired", created_at=now - timedelta(days=1))
    s, g = admin.attention_orders(pay, now=now)
    assert [o.out_trade_no for o in s] == [stuck.out_trade_no]
    assert [o.out_trade_no for o in g] == [gave_up.out_trade_no]
    text = admin.attention_text(s, g)
    assert stuck.out_trade_no in text and gave_up.out_trade_no in text and KEY not in text


# ---------- 重试开通 ----------

@pytest.fixture
def fake_hook():
    calls = []
    mode = {"fail": False}

    async def hook(order):
        calls.append(order.fulfill_attempts)
        if mode["fail"]:
            raise RuntimeError("emby down")
        set_order(order.out_trade_no, status="fulfilled", fulfilled_at=datetime.now())
        return "fulfilled"

    service.register_fulfiller("renew", hook)
    yield calls, mode
    service.unregister_fulfiller("renew")


def test_retry_fulfill_resets_attempts_then_calls_hook(db, pay, fake_hook):
    calls, _ = fake_hook
    o = make_order(db, status="paid", paid_at=datetime.now(), fulfill_attempts=reconcile.MAX_FULFILL_ATTEMPTS)
    result, text = run(admin.retry_fulfill(o.out_trade_no))
    assert result == admin.RETRY_OK and calls == [0]  # 钩子看到的次数已清零
    assert db.get_order(o.out_trade_no).status == "fulfilled"
    # 已开通后再点：不允许，不再调用钩子
    assert run(admin.retry_fulfill(o.out_trade_no))[0] == admin.RETRY_NOT_ALLOWED and calls == [0]


def test_retry_fulfill_only_for_gave_up_orders(db, pay, fake_hook):
    calls, _ = fake_hook
    for o in (make_order(db, tg=1, status="paid", paid_at=datetime.now(), fulfill_attempts=3),
              make_order(db, tg=2), make_order(db, tg=3, status="fulfilled", fulfill_attempts=8)):
        assert run(admin.retry_fulfill(o.out_trade_no))[0] == admin.RETRY_NOT_ALLOWED
    assert run(admin.retry_fulfill("nope"))[0] == admin.RETRY_NOT_ALLOWED
    assert calls == []


def test_retry_fulfill_failure_keeps_paid_and_lets_reconcile_retry(db, pay, fake_hook, caplog):
    calls, mode = fake_hook
    mode["fail"] = True
    o = make_order(db, status="paid", paid_at=datetime.now() - timedelta(hours=5),
                   fulfill_attempts=reconcile.MAX_FULFILL_ATTEMPTS)
    with caplog.at_level(logging.ERROR):
        result, text = run(admin.retry_fulfill(o.out_trade_no))
    assert result == admin.RETRY_FAILED and "补偿任务会继续" in text
    cur = db.get_order(o.out_trade_no)
    assert cur.status == "paid" and cur.fulfill_attempts == 0
    # 次数清零后对账的补偿重试会重新处理它
    mode["fail"] = False
    stats = run(reconcile.reconcile_once(gateway=FakeGateway(), now=datetime.now()))
    assert stats.fulfill_ok == 1 and db.get_order(o.out_trade_no).status == "fulfilled"


def test_retry_fulfill_with_real_renew_hook_is_idempotent(db, pay, monkeypatch, messages):
    """用真实的续期钩子：重试开通只加一次天数，再点不重复加。"""
    fake = FakeEmby()
    mod = types.ModuleType("bot.func_helper.emby")
    mod.emby = fake
    monkeypatch.setitem(sys.modules, "bot.func_helper.emby", mod)
    entitlements.install_fulfillers()
    try:
        ex = datetime.now() + timedelta(days=10)
        add_user(tg=10086, embyid="E1", lv="b", ex=ex)
        o = make_order(db, status="paid", paid_at=datetime.now(), fulfill_attempts=reconcile.MAX_FULFILL_ATTEMPTS)
        assert run(admin.retry_fulfill(o.out_trade_no))[0] == admin.RETRY_OK
        assert abs(get_user(10086).ex - (ex + timedelta(days=30))) < timedelta(seconds=1)
        assert run(admin.retry_fulfill(o.out_trade_no))[0] == admin.RETRY_NOT_ALLOWED
        assert abs(get_user(10086).ex - (ex + timedelta(days=30))) < timedelta(seconds=1)
    finally:
        service.unregister_fulfiller("renew")
        service.unregister_fulfiller("register")


# ---------- 用户取消待支付订单 ----------

def test_cancel_unpaid_order(db, pay):
    o = make_order(db)
    result, _ = run(service.cancel_order(10086, o.out_trade_no, gateway=FakeGateway()))
    assert result == service.CANCEL_OK
    cur = db.get_order(o.out_trade_no)
    assert cur.status == "expired" and cur.expired_at is not None


def test_cancel_paid_order_refused_and_paid_flow_runs(db, pay, notices):
    o = make_order(db)
    gw = FakeGateway(default=query_paid(o.out_trade_no))
    result, _ = run(service.cancel_order(10086, o.out_trade_no, gateway=gw))
    assert result == service.CANCEL_PAID
    assert db.get_order(o.out_trade_no).status == "paid"   # 走了到账流程
    assert notices == [o.out_trade_no]                     # 到账通知只发一次
    assert "不能取消" in service.cancel_result_text(result, o)


def test_cancel_already_paid_in_db(db, pay):
    o = make_order(db, status="paid", paid_at=datetime.now())
    gw = FakeGateway()
    assert run(service.cancel_order(10086, o.out_trade_no, gateway=gw))[0] == service.CANCEL_PAID
    assert gw.queried == [] and db.get_order(o.out_trade_no).status == "paid"


@pytest.mark.parametrize("answer", [PaymentGatewayError("timeout"), "mismatch"])
def test_cancel_unknown_state_not_cancelled(db, pay, answer):
    o = make_order(db)
    if answer == "mismatch":
        answer = query_paid(o.out_trade_no, money="1.00")  # 金额不符
    result, _ = run(service.cancel_order(10086, o.out_trade_no, gateway=FakeGateway(default=answer)))
    assert result == service.CANCEL_UNKNOWN
    assert db.get_order(o.out_trade_no).status == "pending"


def test_cancel_other_users_or_finished_order(db, pay):
    o = make_order(db)
    gw = FakeGateway()
    assert run(service.cancel_order(999, o.out_trade_no, gateway=gw))[0] == service.CANCEL_NOT_FOUND
    assert run(service.cancel_order(10086, "nope", gateway=gw))[0] == service.CANCEL_NOT_FOUND
    set_order(o.out_trade_no, status="expired")
    assert run(service.cancel_order(10086, o.out_trade_no, gateway=gw))[0] == service.CANCEL_NOT_PENDING
    assert gw.queried == []


def test_cancel_race_paid_between_query_and_update(db, pay):
    """查单说未付之后、条件 UPDATE 之前回调把订单改成 paid：UPDATE 不命中，返回已付款。"""
    o = make_order(db)

    def unpaid_then_paid(no):
        set_order(no, status="paid", paid_at=datetime.now())
        return query_paid(no, status=0)

    # confirm_by_query 看到未付；之后 mark_order_expired 因状态已变不命中
    result, _ = run(service.cancel_order(10086, o.out_trade_no, gateway=FakeGateway(default=unpaid_then_paid)))
    assert result == service.CANCEL_PAID and db.get_order(o.out_trade_no).status == "paid"


def test_cancel_callback_roundtrip():
    no = "20261210123456abcdef0123456789ab"
    assert renew_flow.parse_cancel_callback(renew_flow.cancel_callback(no)) == no
    assert len(renew_flow.cancel_callback(no).encode()) <= 64
    for bad in ("paycancel-", "paycancel-a;b", "payrenew_go-30-alipay", None):
        assert renew_flow.parse_cancel_callback(bad) is None


# ---------- /update_bot ----------

def test_update_refused_when_auto_update_off():
    off = types.SimpleNamespace(status=False, git_repo="Laiqingde/embyboss")
    reason = bot_update.manual_block_reason(off)
    assert reason and "/config" in reason
    assert bot_update.manual_block_reason(types.SimpleNamespace(status=True, git_repo="Laiqingde/embyboss")) is None


@pytest.mark.parametrize("repo", ["", None, "a", "a/b/c", "a/b;rm -rf /", "a/b && x", "../x", "a/$(id)"])
def test_update_rejects_bad_repo(repo):
    assert bot_update.manual_block_reason(types.SimpleNamespace(status=True, git_repo=repo))
    with pytest.raises(ValueError):
        bot_update.git_commands(repo or "", False)


def test_update_commands_use_configured_repo():
    normal = bot_update.git_commands("someone/fork", False)
    force = bot_update.git_commands("someone/fork", True)
    assert normal[0] == force[0] == "git fetch https://github.com/someone/fork.git HEAD"
    assert normal[1] == "git merge --ff-only FETCH_HEAD"
    assert force[1] == "git reset --hard FETCH_HEAD"
    assert not any("origin" in c for c in normal + force)


def test_update_confirm_texts_and_callbacks():
    assert "覆盖本地所有改动" in bot_update.confirm_text("a/b", True)
    assert "不覆盖" in bot_update.confirm_text("a/b", False)
    assert bot_update.parse_force(["force"]) and not bot_update.parse_force([])
    assert bot_update.parse_confirm_callback(bot_update.confirm_callback(True)) is True
    assert bot_update.parse_confirm_callback(bot_update.confirm_callback(False)) is False
    assert bot_update.parse_confirm_callback("updbot_ok-2") is None


def test_sched_panel_has_no_hardcoded_upstream():
    src = (ROOT / "bot/modules/panel/sched_panel.py").read_text(encoding="utf-8")
    assert "berry8838" not in src and "origin/master" not in src and "git pull" not in src
    assert "manual_block_reason" in src and "confirm_callback" in src


# ---------- 回调数据不与项目里不带锚点的 regex 冲突 ----------

def _unanchored_patterns():
    pats = set()
    for path in (ROOT / "bot").rglob("*.py"):
        for m in re.finditer(r"filters\.regex\((['\"])([^'\"]+)\1", path.read_text(encoding="utf-8")):
            if not m.group(2).startswith("^"):
                pats.add(m.group(2))
    return pats


def test_new_callbacks_do_not_hit_unanchored_regex():
    pats = _unanchored_patterns()
    assert "create" in pats and "set_renew" in pats  # 扫描本身有效
    new = ["pyadm_panel", "pyadm_toggle", "pyadm_attn", "pyadm_find", "pyadm_set-unit_price", "pyadm_set-min_days",
           "pyadm_set-max_days", "pyadm_set-order_expire_minutes", "pyadm_q-20261210abc", "pyadm_retry-20261210abc",
           renew_flow.cancel_callback("20261210abc"), register_flow.confirm_callback("abcd1234"),
           register_flow.CB_REDO, bot_update.confirm_callback(True), bot_update.confirm_callback(False),
           bot_update.CB_CANCEL]
    for cb in new:
        hits = [p for p in pats if re.search(p, cb)]
        assert not hits, (cb, hits)
        assert len(cb.encode()) <= 64


# ---------- requirements.txt ----------

def test_requirements_utf16_without_asyncio():
    raw = (ROOT / "requirements.txt").read_bytes()
    assert raw.startswith(b"\xff\xfe")
    lines = raw.decode("utf-16").splitlines()
    names = [re.split(r"[~=<>!; ]", ln.strip())[0].lower() for ln in lines if ln.strip()]
    assert "asyncio" not in names
    assert {"pyrogram", "uvloop", "sqlalchemy", "alembic", "qrcode"} <= set(names)
