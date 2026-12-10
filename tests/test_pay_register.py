"""
P6 购买注册：emby_create 可选密码、付费注册任务（跳过名额、订单行锁内落库、失败保持 paid、一个订单一个账户）、
输入消息删除与密码不落日志/订单、register 开通钩子与补偿提醒、trade_no 比对、原有注册路径回归。
SQLite + 假 Emby + 假网关 + 假 bot（register_queue / pay_register_input 按文件路径加载，依赖换成桩）。
"""
import asyncio
import importlib.util
import logging
import sys
import types
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

import bot
from bot.payments import entitlements, reconcile, register_flow, renew_flow, service
from bot.sql_helper import Session
from bot.sql_helper import sql_code, sql_emby  # noqa: F401  注册 emby / Rcode 表模型
from bot.sql_helper.sql_order import PayOrder
from conftest import ROOT
from renew_helpers import add_user, get_user
from test_pay_reconcile import FakeGateway as QueryGateway
from test_pay_service import FakeGateway as CreateGateway
from test_pay_service import make_pay

TG = 20001
SECRET = "S3cretPwd!x"
TOL = timedelta(seconds=30)


def run(coro):
    return asyncio.run(coro)


def near(a, b):
    return abs(a - b) < TOL


# ---------- 桩 ----------

class FakeEmby:
    """emby_create / emby_del 的桩。fail_times 次之内建号失败；同名账户第二次创建失败（模拟用户名重复）。"""

    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.created = []   # (name, days, password)
        self.deleted = []
        self._names = set()
        self._n = 0

    async def emby_create(self, name, days, password=None):
        self.created.append((name, days, password))
        await asyncio.sleep(0)
        if self.fail_times > 0:
            self.fail_times -= 1
            return False
        if name in self._names:
            return False
        self._names.add(name)
        self._n += 1
        return f"EID{self._n}", (password if password is not None else "AUTOPWD1"), \
            datetime.now() + timedelta(days=days)

    async def emby_del(self, emby_id):
        self.deleted.append(emby_id)
        return True


class StatusMsg:
    def __init__(self, text=""):
        self.text = text


class FakeBot:
    def __init__(self):
        self.sent = []   # (chat_id, text)

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return StatusMsg(text)


class InputMsg:
    def __init__(self, text, tg=TG, delete_exc=None):
        self.text = text
        self.from_user = types.SimpleNamespace(id=tg)
        self.delete_exc = delete_exc
        self.deleted = False

    async def delete(self):
        if self.delete_exc is not None:
            raise self.delete_exc
        self.deleted = True


class Env:
    def __init__(self, queue_mod, input_mod, emby, fake_bot, open_cfg, edits):
        self.queue_mod = queue_mod
        self.input_mod = input_mod
        self.emby = emby
        self.bot = fake_bot
        self.open = open_cfg
        self.edits = edits      # (message, text)

    def queue(self):
        return self.queue_mod.get_register_queue_manager()

    def texts(self):
        return [t for _, t in self.edits] + [t for _, t in self.bot.sent]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def pay(monkeypatch):
    cfg = make_pay()
    monkeypatch.setattr(bot, "pay", cfg, raising=False)
    return cfg


def _import_pyromod():
    """pyrogram 导入时会调 asyncio.get_event_loop()；前面的用例 asyncio.run 结束后主线程没有当前循环，先临时设一个。"""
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
def env(monkeypatch, db, pay):
    """按路径加载 register_queue 和 pay_register_input，依赖换成桩。"""
    _import_pyromod()
    emby = FakeEmby()
    fake_bot = FakeBot()
    open_cfg = types.SimpleNamespace(tem=0, all_user=10, stat=True, open_us=30,
                                     register_worker_count=2, register_queue_limit=100)
    edits = []
    monkeypatch.setattr(bot, "_open", open_cfg, raising=False)
    monkeypatch.setattr(bot, "emby_line", "LINE", raising=False)
    monkeypatch.setattr(bot, "config", types.SimpleNamespace(activity_check_days=30), raising=False)
    monkeypatch.setattr(bot, "schedall", types.SimpleNamespace(check_ex=True, low_activity=False), raising=False)
    monkeypatch.setattr(bot, "bot", fake_bot, raising=False)

    emby_mod = types.ModuleType("bot.func_helper.emby")
    emby_mod.emby = emby
    monkeypatch.setitem(sys.modules, "bot.func_helper.emby", emby_mod)
    buttons = types.ModuleType("bot.func_helper.fix_bottons")
    buttons.re_create_ikb = None
    monkeypatch.setitem(sys.modules, "bot.func_helper.fix_bottons", buttons)
    msg_utils = types.ModuleType("bot.func_helper.msg_utils")

    async def edit_message(message, text, buttons=None, **kw):
        edits.append((message, text))
        return True

    async def send_message(message, text, buttons=None, **kw):
        edits.append((message, text))
        return True

    msg_utils.editMessage = edit_message
    msg_utils.sendMessage = send_message
    monkeypatch.setitem(sys.modules, "bot.func_helper.msg_utils", msg_utils)
    utils = types.ModuleType("bot.func_helper.utils")

    def tem_adduser():
        open_cfg.tem += 1

    utils.tem_adduser = tem_adduser
    monkeypatch.setitem(sys.modules, "bot.func_helper.utils", utils)

    monkeypatch.setitem(sys.modules, "bot.func_helper.register_queue", None)
    queue_mod = _load("bot.func_helper.register_queue", "bot/func_helper/register_queue.py")
    monkeypatch.setitem(sys.modules, "bot.func_helper.pay_register_input", None)
    input_mod = _load("bot.func_helper.pay_register_input", "bot/func_helper/pay_register_input.py")
    register_flow.pending_inputs.clear()
    register_flow.pending_confirms.clear()
    yield Env(queue_mod, input_mod, emby, fake_bot, open_cfg, edits)
    register_flow.pending_inputs.clear()
    register_flow.pending_confirms.clear()


@pytest.fixture
def hooks():
    entitlements.install_fulfillers()
    yield
    service.unregister_fulfiller("renew")
    service.unregister_fulfiller("register")


def set_order(no, **values):
    with Session() as s:
        s.query(PayOrder).filter(PayOrder.out_trade_no == no).update(values)
        s.commit()


def paid_register_order(db, days=60, tg=TG, paid_minutes_ago=0):
    o = db.create_order(tg, "register", days, Decimal("1.00"))
    set_order(o.out_trade_no, status="paid", paid_at=datetime.now() - timedelta(minutes=paid_minutes_ago))
    return db.get_order(o.out_trade_no)


def new_user(tg=TG, embyid=None, us=0, lv="d"):
    add_user(tg=tg, embyid=embyid, lv=lv, ex=None, name=None)
    if us:
        with Session() as s:
            s.get(sql_emby.Emby, tg).us = us
            s.commit()


def paid_job(env, order, username="alice", password=SECRET, pwd2="1234", tg=TG):
    return env.queue_mod.RegisterJob(user_id=tg, username=username, pwd2=pwd2, stats=True, days=order.days,
                                     status_message=StatusMsg(), password=password, order_no=order.out_trade_no)


def fresh_queue(env):
    """每次 asyncio.run 都是新的事件循环，队列管理器里的 asyncio.Queue/Lock 绑定旧循环，需要换新的。"""
    env.queue_mod._register_queue_manager = None
    return env.queue()


async def enqueue_and_wait(env, *jobs):
    q = fresh_queue(env)
    results = [await q.enqueue(job) for job in jobs]
    await q._queue.join()
    return results


# ---------- emby_create 可选密码 ----------

def _load_emby_module(monkeypatch, generated="GEN12345"):
    monkeypatch.setattr(bot, "emby_url", "http://emby.local", raising=False)
    monkeypatch.setattr(bot, "emby_api", "k", raising=False)
    monkeypatch.setattr(bot, "emby_block", [], raising=False)
    monkeypatch.setattr(bot, "extra_emby_libs", [], raising=False)
    utils = types.ModuleType("bot.func_helper.utils")

    async def pwd_create(length=8, chars=None):
        return generated

    utils.pwd_create = pwd_create
    utils.convert_runtime = lambda *a, **k: None
    utils.cache = types.SimpleNamespace(memoize=lambda *a, **k: (lambda f: f))
    utils.Singleton = type
    monkeypatch.setitem(sys.modules, "bot.func_helper.utils", utils)
    spec = importlib.util.spec_from_file_location("emby_under_test", ROOT / "bot/func_helper/emby.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    svc = module.Embyservice("http://emby.local", "k")
    requests = []

    async def fake_request(method, endpoint, **kw):
        requests.append((method, endpoint, kw.get("json")))
        return module.EmbyApiResult(True, {"Id": "U1"})

    async def hide(*a, **k):
        return True

    svc._request = fake_request
    svc.hide_folders_by_names = hide
    return svc, requests


def test_emby_create_without_password_unchanged(monkeypatch, caplog):
    svc, requests = _load_emby_module(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        eid, pwd, ex = run(svc.emby_create(name="bob", days=30))
    assert eid == "U1" and pwd == "GEN12345" and near(ex, datetime.now() + timedelta(days=30))
    pw_req = [r for r in requests if r[1].endswith("/Password")][0]
    assert pw_req[2] == {"Id": "U1", "NewPw": "GEN12345"}


def test_emby_create_with_password_uses_it_and_not_logged(monkeypatch, caplog):
    svc, requests = _load_emby_module(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        eid, pwd, _ = run(svc.emby_create(name="bob", days=30, password=SECRET))
    assert pwd == SECRET
    assert [r for r in requests if r[1].endswith("/Password")][0][2]["NewPw"] == SECRET
    assert all(SECRET not in r.getMessage() for r in caplog.records)


# ---------- 纯逻辑 ----------

def test_register_button_visibility(pay):
    assert register_flow.pay_register_visible(pay, has_account=False)
    assert not register_flow.pay_register_visible(pay, has_account=True)
    assert not register_flow.pay_register_visible(make_pay(status=False), has_account=False)


def test_buy_block_reason(pay):
    user = types.SimpleNamespace(embyid=None)
    ok = types.SimpleNamespace(tem=3, all_user=10)
    full = types.SimpleNamespace(tem=10, all_user=10)
    assert register_flow.buy_block_reason(pay, user, ok) is None
    assert "名额已满" in register_flow.buy_block_reason(pay, user, full)
    assert "已经有账户" in register_flow.buy_block_reason(pay, types.SimpleNamespace(embyid="E"), ok)
    assert register_flow.buy_block_reason(make_pay(status=False), user, ok)
    assert register_flow.buy_block_reason(pay, None, ok)


def test_parse_register_input():
    got = register_flow.parse_register_input("  苏苏  pw1  1234 ")
    assert (got.username, got.password, got.pwd2) == ("苏苏", "pw1", "1234")
    assert SECRET not in repr(register_flow.parse_register_input(f"a {SECRET} 1"))
    for bad in ["", "a b", "a b c d", None]:
        assert register_flow.parse_register_input(bad) is None


def test_go_callback_roundtrip():
    assert register_flow.parse_go_callback(register_flow.go_callback(45, "wxpay")) == (45, "wxpay")
    assert register_flow.parse_go_callback(renew_flow.go_callback(45, "wxpay")) is None
    assert renew_flow.parse_go_callback(register_flow.go_callback(45, "wxpay")) is None
    # 新回调不能命中项目里不带锚点的 regex（create/reset/members 等）
    for cb in (register_flow.CB_START, register_flow.CB_INPUT, register_flow.go_callback(30, "alipay")):
        for word in ("create", "reset", "members", "exchange", "manage", "server", "gift", "sched", "store"):
            assert word not in cb


def test_pending_inputs_ttl_and_capacity():
    now = [0.0]
    p = register_flow.PendingInputs(ttl=10, max_size=2, clock=lambda: now[0])
    p.set(1, "A")
    p.set(2, "B")
    p.set(3, "C")
    assert p.get(1) is None and p.get(2) == "B"
    now[0] = 11
    assert p.get(3) is None
    p.set(4, "D")
    assert p.pop(4) == "D" and p.get(4) is None


def test_payment_message_register_text():
    started = service.StartedOrder(out_trade_no="NO1", amount=Decimal("60.00"),
                                   result=service.CreateResult(trade_no="T", kind="payurl", value="https://p"),
                                   days=60, pay_type="alipay")
    reg = renew_flow.payment_message(started, kind="register")
    assert "购买天数：60" in reg.text and "用户名 密码 安全码" in reg.text and reg.url == "https://p"
    renew = renew_flow.payment_message(started)
    assert "续期天数：60" in renew.text and "自动续期" in renew.text


def test_start_order_register_days_range(db, pay):
    with pytest.raises(ValueError):
        run(service.start_order(TG, "register", 29, "alipay", "127.0.0.1", gateway=CreateGateway()))
    started = run(service.start_order(TG, "register", 30, "alipay", "127.0.0.1", gateway=CreateGateway()))
    assert db.get_order(started.out_trade_no).kind == "register"


# ---------- 付费注册任务 ----------

def test_paid_register_success(env, db):
    new_user()
    order = paid_register_order(db, days=60)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    (ok, _, _), = run(enqueue_and_wait(env, paid_job(env, order)))
    assert ok
    got = db.get_order(order.out_trade_no)
    assert got.status == "fulfilled" and got.fulfilled_at is not None
    u = get_user(TG)
    assert u.embyid == "EID1" and u.name == "alice" and u.pwd is None and u.pwd2 == "1234" and u.lv == "b"
    assert near(u.ex, datetime.now() + timedelta(days=60)) and near(u.cr, datetime.now())
    assert u.us == 0  # 付费注册不动注册资格
    assert env.emby.created == [("alice", 60, SECRET)]
    assert env.open.tem == 1
    assert register_flow.pending_inputs.get(TG) is None
    final = env.edits[-1][1]
    # P7：开号成功消息把密码发给用户一次并提示自行保管（Bot 不保存）
    assert "创建用户成功" in final and SECRET in final and "自行妥善保管" in final and order.out_trade_no in final


def test_paid_register_uses_order_days_not_job_days(env, db):
    new_user()
    order = paid_register_order(db, days=90)
    job = paid_job(env, order)
    job.days = 1
    run(enqueue_and_wait(env, job))
    assert env.emby.created[0][1] == 90
    assert near(get_user(TG).ex, datetime.now() + timedelta(days=90))


def test_create_failure_keeps_paid_and_resubmit(env, db):
    new_user()
    env.emby.fail_times = 1
    order = paid_register_order(db)
    run(enqueue_and_wait(env, paid_job(env, order)))
    assert db.get_order(order.out_trade_no).status == "paid"
    assert get_user(TG).embyid is None and env.open.tem == 0
    assert register_flow.pending_inputs.get(TG) == order.out_trade_no  # 可直接重新提交
    assert "开通失败" in env.edits[-1][1] and "重新" in env.edits[-1][1]
    # 重新提交（经输入处理器）成功
    msg = InputMsg(f"alice2 {SECRET} 5678")
    run(_input_and_wait(env, msg))
    assert db.get_order(order.out_trade_no).status == "fulfilled"
    assert get_user(TG).name == "alice2"


class FakeCall:
    """确认/重新输入按钮的回调桩（P7）。"""

    def __init__(self, data, tg=TG, message=None):
        self.data = data
        self.from_user = types.SimpleNamespace(id=tg)
        self.message = message if message is not None else StatusMsg()
        self.answers = []

    async def answer(self, text, show_alert=False):
        self.answers.append((text, show_alert))


def confirm_call(tg=TG):
    item = register_flow.pending_confirms._data.get(tg)
    token = item.token if item is not None else "deadbeef"
    return FakeCall(register_flow.confirm_callback(token), tg=tg)


# 发送开通信息并（P7 起）点「✅ 确认开通」，等待注册队列处理完。confirm=False 时只发送、不确认。
async def _input_and_wait(env, msg, confirm=True):
    fresh_queue(env)
    await env.input_mod.handle_register_input(msg)
    if confirm and register_flow.pending_confirms.has(msg.from_user.id):
        await env.input_mod.handle_register_confirm(confirm_call(msg.from_user.id))
    await env.queue()._queue.join()


def test_duplicate_submit_same_order_creates_one_account(env, db):
    new_user()
    order = paid_register_order(db)
    results = run(enqueue_and_wait(env, paid_job(env, order), paid_job(env, order, username="other")))
    assert results[0][0] and results[1] == (False, "duplicate", None)
    assert len(env.emby.created) == 1
    # 第一单开通后再提交同一订单：预检发现已开通，不再建号
    run(enqueue_and_wait(env, paid_job(env, order, username="again")))
    assert len(env.emby.created) == 1
    assert "已开通过" in env.edits[-1][1]


def test_concurrent_jobs_race_rolls_back_second_account(env, db, monkeypatch):
    """模拟跨进程并发：两个任务都通过了预检并在 Emby 建了号，只有一个能落库，另一个的 Emby 账户被删除。"""
    new_user()
    order = paid_register_order(db)
    real_precheck = entitlements.paid_register_precheck
    snapshot = real_precheck(order.out_trade_no, TG)
    monkeypatch.setattr(entitlements, "paid_register_precheck", lambda no, tg: snapshot)

    async def both():
        # 依次执行：SQLite 测试库是单连接（StaticPool），真正的并发行锁在 MySQL 上验证（见 PR）
        q = fresh_queue(env)
        await q._process_paid_job(paid_job(env, order, username="u1"))
        await q._process_paid_job(paid_job(env, order, username="u2"))

    run(both())
    assert len(env.emby.created) == 2
    assert len(env.emby.deleted) == 1
    u = get_user(TG)
    assert u.embyid == "EID1" and u.name == "u1" and env.emby.deleted == ["EID2"]
    assert db.get_order(order.out_trade_no).status == "fulfilled"
    assert env.open.tem == 1


def test_existing_account_rejected(env, db, caplog):
    new_user(embyid="OLD", lv="b")
    order = paid_register_order(db)
    with caplog.at_level(logging.ERROR):
        run(enqueue_and_wait(env, paid_job(env, order)))
    assert env.emby.created == []
    assert db.get_order(order.out_trade_no).status == "paid"
    assert get_user(TG).embyid == "OLD"
    assert "人工" in env.edits[-1][1]
    assert any("需人工处理" in r.getMessage() for r in caplog.records)


def test_complete_paid_register_rejects_existing_account(db):
    new_user(embyid="OLD", lv="b")
    order = paid_register_order(db)
    r = entitlements.complete_paid_register(order.out_trade_no, TG, "NEW", "n", "1", datetime.now())
    assert r == entitlements.REG_HAS_ACCOUNT
    assert get_user(TG).embyid == "OLD" and db.get_order(order.out_trade_no).status == "paid"


def test_complete_paid_register_rejects_other_users_order(db):
    new_user()
    new_user(tg=TG + 1)
    order = paid_register_order(db, tg=TG + 1)
    r = entitlements.complete_paid_register(order.out_trade_no, TG, "NEW", "n", "1", datetime.now())
    assert r == entitlements.REG_ORDER_INVALID
    assert get_user(TG).embyid is None


def test_password_not_in_logs_or_order_table(env, db, caplog):
    new_user()
    order = paid_register_order(db)
    set_order(order.out_trade_no, notify_raw='{"out_trade_no": "x"}')
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    msg = InputMsg(f"alice {SECRET} 1234")
    with caplog.at_level(logging.DEBUG):
        run(_input_and_wait(env, msg))
    assert db.get_order(order.out_trade_no).status == "fulfilled"
    assert all(SECRET not in r.getMessage() for r in caplog.records)
    with Session() as s:
        row = s.get(PayOrder, order.out_trade_no)
        values = [str(getattr(row, c.name)) for c in PayOrder.__table__.columns]
    assert all(SECRET not in v for v in values)
    # P7：密码只在开号成功消息里发给用户一次，其他消息（确认、排队、处理中）都不含密码
    with_secret = [t for t in env.texts() if SECRET in t]
    assert len(with_secret) == 1 and "创建用户成功" in with_secret[0] and "自行妥善保管" in with_secret[0]
    assert get_user(TG).pwd is None  # P7：付费注册不保存密码


# ---------- 输入处理 ----------

def test_input_message_deleted_and_enqueued(env, db):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    msg = InputMsg(f"alice {SECRET} 1234")
    run(_input_and_wait(env, msg))
    assert msg.deleted
    assert env.emby.created == [("alice", order.days, SECRET)]


def test_input_delete_failure_logged_and_user_warned(env, db, caplog):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    msg = InputMsg(f"alice {SECRET} 1234", delete_exc=RuntimeError("no right"))
    with caplog.at_level(logging.WARNING):
        run(_input_and_wait(env, msg))
    assert any("删除开通信息消息失败" in r.getMessage() for r in caplog.records)
    assert (TG, register_flow.delete_failed_text()) in env.bot.sent
    assert db.get_order(order.out_trade_no).status == "fulfilled"


def test_input_format_error_not_echoed_and_state_kept(env, db):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    msg = InputMsg(f"alice {SECRET}")
    run(_input_and_wait(env, msg))
    assert msg.deleted and env.emby.created == []
    assert all(SECRET not in t for t in env.texts())
    assert register_flow.pending_inputs.get(TG) == order.out_trade_no


def test_input_cancel_keeps_order(env, db):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    run(_input_and_wait(env, InputMsg("/cancel")))
    assert register_flow.pending_inputs.get(TG) is None
    assert db.get_order(order.out_trade_no).status == "paid"


def test_input_filter(env):
    flt = env.input_mod.awaiting_register_input
    register_flow.pending_inputs.set(TG, "NO")
    assert run(flt(None, None, InputMsg("a b c")))
    assert run(flt(None, None, InputMsg("/cancel")))
    assert not run(flt(None, None, InputMsg("/start")))
    assert not run(flt(None, None, InputMsg("a b c", tg=TG + 1)))


def test_open_register_order_picks_earliest_paid(db):
    a = paid_register_order(db, paid_minutes_ago=10)
    paid_register_order(db, paid_minutes_ago=1)
    db.create_order(TG, "register", 30, Decimal("1.00"))  # pending，不算
    assert entitlements.get_open_register_order(TG).out_trade_no == a.out_trade_no
    assert entitlements.get_open_register_order(TG + 9) is None


# ---------- 名额 ----------

def test_slots_full_paid_order_still_created(env, db):
    new_user()
    env.open.tem = env.open.all_user = 5
    assert register_flow.slots_full(env.open)
    assert "名额已满" in register_flow.buy_block_reason(make_pay(), get_user(TG), env.open)
    order = paid_register_order(db)
    (ok, _, _), = run(enqueue_and_wait(env, paid_job(env, order)))
    assert ok and db.get_order(order.out_trade_no).status == "fulfilled"
    assert env.open.tem == 6


def test_slots_full_normal_register_still_refused(env, db):
    new_user()
    env.open.tem = env.open.all_user = 5
    job = env.queue_mod.RegisterJob(user_id=TG, username="x", pwd2="1", stats=True, days=30,
                                    status_message=StatusMsg())
    result, = run(enqueue_and_wait(env, job))
    assert result == (False, "slot_full", None) and env.emby.created == []


# ---------- 原有注册路径回归 ----------

def test_open_registration_unchanged(env, db):
    new_user()
    job = env.queue_mod.RegisterJob(user_id=TG, username="free", pwd2="1111", stats=True, days=30,
                                    status_message=StatusMsg())
    assert job.password is None and job.order_no is None and not job.paid
    run(enqueue_and_wait(env, job))
    assert env.emby.created == [("free", 30, None)]  # 不传密码：自动生成
    u = get_user(TG)
    assert u.embyid == "EID1" and u.pwd == "AUTOPWD1" and u.lv == "b" and u.us == 0
    assert env.open.tem == 1
    assert "AUTOPWD1" in env.edits[-1][1]  # 原有路径仍展示自动生成的密码


def test_register_code_path_unchanged(env, db):
    new_user(us=45)
    job = env.queue_mod.RegisterJob(user_id=TG, username="code", pwd2="2222", stats=False, days=45,
                                    status_message=StatusMsg())
    run(enqueue_and_wait(env, job))
    assert env.emby.created == [("code", 45, None)]
    u = get_user(TG)
    assert u.embyid == "EID1" and u.us == 0  # 注册码路径仍扣除资格


def test_register_code_path_without_quota_refused(env, db):
    new_user(us=0)
    job = env.queue_mod.RegisterJob(user_id=TG, username="code", pwd2="2222", stats=False, days=45,
                                    status_message=StatusMsg())
    run(enqueue_and_wait(env, job))
    assert env.emby.created == [] and "注册资格" in env.edits[-1][1]


# ---------- 开通钩子与补偿提醒 ----------

def test_register_hook_prompts_on_paid(db, pay, hooks, messages):
    new_user()
    o = db.create_order(TG, "register", 60, Decimal("1.00"))
    result = run(service.handle_paid(o.out_trade_no, "T1", "60.00", "alipay", {"x": 1}, service.SOURCE_NOTIFY))
    assert result == service.RESULT_PAID
    assert db.get_order(o.out_trade_no).status == "paid"
    assert register_flow.pending_inputs.get(TG) == o.out_trade_no
    (tg, text), = messages
    assert tg == TG and o.out_trade_no in text and "60 天" in text and "用户名 密码 安全码" in text
    register_flow.pending_inputs.clear()


def test_register_hook_existing_account_messages_once(db, pay, hooks, messages, caplog):
    new_user(embyid="OLD", lv="b")
    o = paid_register_order(db)
    with pytest.raises(entitlements.AccountExists):
        run(entitlements.fulfill_register(o))
    set_order(o.out_trade_no, fulfill_attempts=1)
    with pytest.raises(entitlements.AccountExists):
        run(entitlements.fulfill_register(o))
    assert len(messages) == 1 and "人工" in messages[0][1]


def test_register_compensation_reminds_with_backoff_never_creates(env, db, pay, hooks, messages, caplog):
    new_user()
    t0 = datetime.now()
    o = db.create_order(TG, "register", 60, Decimal("1.00"))
    set_order(o.out_trade_no, status="paid", paid_at=t0)
    gw = QueryGateway()

    def round_at(minutes):
        return run(reconcile.reconcile_once(gateway=gw, now=t0 + timedelta(minutes=minutes)))

    s = round_at(0.5)  # 未满 FULFILL_RETRY_AFTER_SECONDS
    assert s.fulfill_retried == 0 and messages == []
    s = round_at(1.5)
    assert s.fulfill_reminded == 1 and s.fulfill_ok == 0
    assert len(messages) == 1 and "提醒" in messages[-1][1]
    assert register_flow.pending_inputs.get(TG) == o.out_trade_no
    s = round_at(2.5)  # 退避 2 分钟未到
    assert s.fulfill_retried == 0 and len(messages) == 1
    s = round_at(3.6)
    assert s.fulfill_reminded == 1 and len(messages) == 2

    # 跑满上限：之后转人工、不再提醒
    minute = 3.6
    with caplog.at_level(logging.ERROR):
        for _ in range(40):
            minute += 61
            round_at(minute)
    got = db.get_order(o.out_trade_no)
    assert got.fulfill_attempts == reconcile.MAX_FULFILL_ATTEMPTS and got.status == "paid"
    reminders = [t for _, t in messages if t.startswith("⏰")]
    gave_up = [t for _, t in messages if "转人工" in t]
    assert len(reminders) == reconcile.MAX_FULFILL_ATTEMPTS - 1 and len(gave_up) == 1
    assert any("需人工处理" in r.getMessage() for r in caplog.records)
    assert env.emby.created == []  # 补偿从不自动建号


def test_register_reminders_stop_after_submit(env, db, pay, hooks, messages):
    new_user()
    t0 = datetime.now()
    o = db.create_order(TG, "register", 60, Decimal("1.00"))
    set_order(o.out_trade_no, status="paid", paid_at=t0)
    gw = QueryGateway()
    run(reconcile.reconcile_once(gateway=gw, now=t0 + timedelta(minutes=2)))
    assert len(messages) == 1
    run(_input_and_wait(env, InputMsg(f"alice {SECRET} 1234")))
    assert db.get_order(o.out_trade_no).status == "fulfilled"
    s = run(reconcile.reconcile_once(gateway=gw, now=t0 + timedelta(hours=2)))
    assert s.fulfill_retried == 0 and len(messages) == 1


# ---------- trade_no 比对 ----------

def test_trade_no_mismatch_warns_but_pays(db, pay, caplog):
    started = run(service.start_order(TG, "register", 30, "alipay", "127.0.0.1", gateway=CreateGateway()))
    assert db.get_order(started.out_trade_no).trade_no == "T1"  # 下单时已保存网关 trade_no
    with caplog.at_level(logging.WARNING):
        r = run(service.handle_paid(started.out_trade_no, "T2\nFAKE", "30.00", "alipay", {}, service.SOURCE_NOTIFY))
    assert r == service.RESULT_PAID
    warns = [r.getMessage() for r in caplog.records if "trade_no 与下单时" in r.getMessage()]
    assert len(warns) == 1 and "\n" not in warns[0]  # log_safe 转义
    assert db.get_order(started.out_trade_no).status == "paid"


def test_trade_no_match_or_missing_no_warning(db, pay, caplog):
    a = run(service.start_order(TG, "register", 30, "alipay", "127.0.0.1", gateway=CreateGateway()))
    b = db.create_order(TG + 1, "register", 30, Decimal("1.00"))  # 未保存 trade_no
    with caplog.at_level(logging.WARNING):
        run(service.handle_paid(a.out_trade_no, "T1", "30.00", "alipay", {}, service.SOURCE_NOTIFY))
        run(service.handle_paid(b.out_trade_no, "TX", "30.00", "alipay", {}, service.SOURCE_NOTIFY))
        run(service.handle_paid(a.out_trade_no, None, "30.00", "alipay", {}, service.SOURCE_NOTIFY))
    assert not any("trade_no 与下单时" in r.getMessage() for r in caplog.records)
