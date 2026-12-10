"""
P7 注册相关：emby_create 中途失败删除半成品账户、付费注册开通信息确认步骤（不回显密码、超时丢弃、重新输入、旧按钮无效）、
落库异常结果不明时先重新读取再决定是否删除 Emby 账户。复用 test_pay_register 的桩和 fixture。
"""
import importlib.util
import logging
import sys
import types
from datetime import datetime, timedelta

import pytest

import bot
from bot.payments import entitlements, register_flow
from conftest import ROOT
from renew_helpers import get_user
from test_pay_register import (SECRET, TG, FakeCall, InputMsg, _input_and_wait, confirm_call,  # noqa: F401
                               env, fresh_queue, new_user, paid_job, paid_register_order, pay, run)

PWD2 = "97531"


# ---------- emby_create 中途失败的清理 ----------

def _emby_service(monkeypatch, fail_on=None, raise_on=None, delete_ok=True):
    """按路径加载真实 emby.py；_request 换成桩：fail_on 端点返回失败，raise_on 端点抛异常，DELETE 按 delete_ok 返回。"""
    monkeypatch.setattr(bot, "emby_url", "http://emby.local", raising=False)
    monkeypatch.setattr(bot, "emby_api", "k", raising=False)
    monkeypatch.setattr(bot, "emby_block", [], raising=False)
    monkeypatch.setattr(bot, "extra_emby_libs", [], raising=False)
    utils = types.ModuleType("bot.func_helper.utils")

    async def pwd_create(length=8, chars=None):
        return "GEN12345"

    utils.pwd_create = pwd_create
    utils.convert_runtime = lambda *a, **k: None
    utils.cache = types.SimpleNamespace(memoize=lambda *a, **k: (lambda f: f))
    utils.Singleton = type
    monkeypatch.setitem(sys.modules, "bot.func_helper.utils", utils)
    spec = importlib.util.spec_from_file_location("emby_p7_test", ROOT / "bot/func_helper/emby.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    svc = module.Embyservice("http://emby.local", "k")
    requests = []

    async def fake_request(method, endpoint, **kw):
        requests.append((method, endpoint))
        if raise_on and endpoint.endswith(raise_on):
            raise RuntimeError("connection reset")
        if method == "DELETE":
            return module.EmbyApiResult(delete_ok, None, None if delete_ok else "500")
        if fail_on and endpoint.endswith(fail_on):
            return module.EmbyApiResult(False, None, "400 bad")
        return module.EmbyApiResult(True, {"Id": "U1"})

    async def hide(*a, **k):
        return True

    svc._request = fake_request
    svc.hide_folders_by_names = hide
    return svc, requests


@pytest.mark.parametrize("password", [None, SECRET])  # None = 开放注册/注册码路径（自动生成密码）
@pytest.mark.parametrize("fail_on", ["/Password", "/Policy"])
def test_emby_create_deletes_half_created_user(monkeypatch, fail_on, password, caplog):
    svc, requests = _emby_service(monkeypatch, fail_on=fail_on)
    with caplog.at_level(logging.DEBUG):
        assert run(svc.emby_create(name="bob", days=30, password=password)) is False
    assert ("DELETE", "/emby/Users/U1") in requests
    assert all(SECRET not in r.getMessage() for r in caplog.records)


def test_emby_create_deletes_on_exception_after_create(monkeypatch):
    svc, requests = _emby_service(monkeypatch, raise_on="/Policy")
    assert run(svc.emby_create(name="bob", days=30)) is False
    assert requests[-1] == ("DELETE", "/emby/Users/U1")


def test_emby_create_cleanup_failure_logged(monkeypatch, caplog):
    svc, requests = _emby_service(monkeypatch, fail_on="/Password", delete_ok=False)
    with caplog.at_level(logging.ERROR):
        assert run(svc.emby_create(name="bob", days=30)) is False
    assert ("DELETE", "/emby/Users/U1") in requests
    assert any("需人工删除" in r.getMessage() and "U1" in r.getMessage() for r in caplog.records)


def test_emby_create_new_user_failure_nothing_to_delete(monkeypatch):
    svc, requests = _emby_service(monkeypatch, fail_on="/Users/New")
    assert run(svc.emby_create(name="bob", days=30)) is False
    assert not any(m == "DELETE" for m, _ in requests)


def test_emby_create_success_unchanged(monkeypatch):
    svc, requests = _emby_service(monkeypatch)
    eid, pwd, _ = run(svc.emby_create(name="bob", days=30))
    assert (eid, pwd) == ("U1", "GEN12345")
    assert [m for m, _ in requests] == ["POST", "POST", "POST"]  # New、Password、Policy，没有 DELETE


# ---------- 开通信息确认 ----------

def _send(env, text):
    fresh_queue(env)
    msg = InputMsg(text)
    run(env.input_mod.handle_register_input(msg))
    return msg


def test_input_requires_confirmation_and_hides_secrets(env, db):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    msg = _send(env, f"alice {SECRET} {PWD2}")
    assert msg.deleted                                  # 原消息仍然收到就删
    assert env.emby.created == []                       # 未确认不建号
    prompt = env.bot.sent[-1][1]
    assert "alice" in prompt and SECRET not in prompt and PWD2 not in prompt
    assert register_flow.pending_inputs.get(TG) == order.out_trade_no
    assert SECRET not in repr(register_flow.pending_confirms._data)

    async def confirm():
        await env.input_mod.handle_register_confirm(confirm_call())
        await env.queue()._queue.join()

    run(confirm())
    assert env.emby.created == [("alice", order.days, SECRET)]
    assert db.get_order(order.out_trade_no).status == "fulfilled"
    assert len(register_flow.pending_confirms) == 0     # 确认后不再保留密码
    assert [t for t in env.texts() if SECRET in t] == [env.edits[-1][1]]  # 只有开号成功消息带密码


def test_redo_discards_input(env, db):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    _send(env, f"oops {SECRET} {PWD2}")
    stale = confirm_call()
    call = FakeCall(register_flow.CB_REDO)
    run(env.input_mod.handle_register_redo(call))
    assert len(register_flow.pending_confirms) == 0
    assert register_flow.pending_inputs.get(TG) == order.out_trade_no   # 可以直接重新发送
    assert "重新发送" in env.edits[-1][1]
    run(env.input_mod.handle_register_confirm(stale))                   # 旧按钮无效
    assert env.emby.created == [] and stale.answers and stale.answers[0][1] is True
    run(_input_and_wait(env, InputMsg(f"alice {SECRET} {PWD2}")))
    assert env.emby.created == [("alice", order.days, SECRET)]


def test_new_input_replaces_pending_and_old_button_invalid(env, db):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    _send(env, f"first {SECRET} {PWD2}")
    old = confirm_call()
    _send(env, f"second {SECRET} {PWD2}")
    run(env.input_mod.handle_register_confirm(old))
    assert env.emby.created == []

    async def confirm_new():
        fresh_queue(env)
        await env.input_mod.handle_register_confirm(confirm_call())
        await env.queue()._queue.join()

    run(confirm_new())
    assert [c[0] for c in env.emby.created] == ["second"]


def test_confirm_times_out_and_password_dropped(env, db, monkeypatch):
    new_user()
    order = paid_register_order(db)
    now = [1000.0]
    confirms = register_flow.PendingConfirms(ttl=300, clock=lambda: now[0])
    monkeypatch.setattr(register_flow, "pending_confirms", confirms)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    _send(env, f"alice {SECRET} {PWD2}")
    call = confirm_call()
    now[0] += 301
    confirms.purge()
    assert len(confirms) == 0                              # 超时后密码从内存中删除
    run(env.input_mod.handle_register_confirm(call))
    assert env.emby.created == []
    assert "超时" in env.edits[-1][1]
    assert register_flow.pending_inputs.get(TG) == order.out_trade_no   # 仍可重新发送
    assert db.get_order(order.out_trade_no).status == "paid"


def test_pending_confirms_unit():
    now = [0.0]
    p = register_flow.PendingConfirms(ttl=10, max_size=2, clock=lambda: now[0])
    parsed = register_flow.parse_register_input(f"u {SECRET} 1")
    t1 = p.put(1, "NO1", parsed)
    assert p.take(1, "wrong") is None and p.has(1)        # token 不符不删除
    assert p.take(1, t1).out_trade_no == "NO1" and not p.has(1)
    p.put(1, "A", parsed)
    p.put(2, "B", parsed)
    p.put(3, "C", parsed)
    assert len(p) == 2 and not p.has(1)                    # 容量上限淘汰最早的
    now[0] = 11
    assert not p.has(2) and len(p) == 0
    assert SECRET not in repr(register_flow.PendingConfirm("t", "n", parsed, 0.0))


def test_cancel_while_confirming_discards(env, db):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    _send(env, f"alice {SECRET} {PWD2}")
    run(env.input_mod.handle_register_input(InputMsg("/cancel")))
    assert len(register_flow.pending_confirms) == 0 and register_flow.pending_inputs.get(TG) is None
    assert db.get_order(order.out_trade_no).status == "paid"


def test_confirm_when_order_already_fulfilled(env, db, monkeypatch):
    new_user()
    order = paid_register_order(db)
    register_flow.pending_inputs.set(TG, order.out_trade_no)
    _send(env, f"alice {SECRET} {PWD2}")
    monkeypatch.setattr(entitlements, "get_open_register_order", lambda tg: None)
    run(env.input_mod.handle_register_confirm(confirm_call()))
    assert env.emby.created == [] and "状态已变化" in env.edits[-1][1]


# ---------- 落库异常、结果不明（P7 评审追加） ----------

def _raise_after(real, commit_first):
    def wrapper(*a, **k):
        if commit_first:
            real(*a, **k)          # 数据库已提交，但返回前连接断开
        raise ConnectionError("lost connection during commit")
    return wrapper


def test_commit_unknown_but_committed_keeps_account(env, db, monkeypatch, caplog):
    new_user()
    order = paid_register_order(db)
    monkeypatch.setattr(entitlements, "complete_paid_register",
                        _raise_after(entitlements.complete_paid_register, commit_first=True))
    with caplog.at_level(logging.WARNING):
        run(_enqueue(env, paid_job(env, order)))
    assert env.emby.deleted == []                       # 不能删：账户已经开通
    assert get_user(TG).embyid == "EID1"
    assert db.get_order(order.out_trade_no).status == "fulfilled"
    assert env.open.tem == 1 and "创建用户成功" in env.edits[-1][1]
    assert any("按成功处理" in r.getMessage() for r in caplog.records)


def test_commit_unknown_not_committed_deletes_account(env, db, monkeypatch):
    new_user()
    order = paid_register_order(db)
    monkeypatch.setattr(entitlements, "complete_paid_register",
                        _raise_after(entitlements.complete_paid_register, commit_first=False))
    run(_enqueue(env, paid_job(env, order)))
    assert env.emby.deleted == ["EID1"]
    assert get_user(TG).embyid is None and db.get_order(order.out_trade_no).status == "paid"
    assert register_flow.pending_inputs.get(TG) == order.out_trade_no


def test_commit_unknown_and_reread_fails_does_not_delete(env, db, monkeypatch, caplog):
    new_user()
    order = paid_register_order(db)
    monkeypatch.setattr(entitlements, "complete_paid_register",
                        _raise_after(entitlements.complete_paid_register, commit_first=False))
    monkeypatch.setattr(entitlements, "verify_paid_register", lambda *a: entitlements.VERIFY_UNKNOWN)
    with caplog.at_level(logging.ERROR):
        run(_enqueue(env, paid_job(env, order)))
    assert env.emby.deleted == []
    assert any("需人工核对" in r.getMessage() for r in caplog.records)
    assert "转人工" in env.edits[-1][1]


def test_verify_paid_register(db, monkeypatch):
    new_user()
    order = paid_register_order(db)
    assert entitlements.verify_paid_register(order.out_trade_no, TG, "E1") == entitlements.VERIFY_NOT_COMMITTED
    entitlements.complete_paid_register(order.out_trade_no, TG, "E1", "n", "1", datetime.now() + timedelta(days=1))
    assert entitlements.verify_paid_register(order.out_trade_no, TG, "E1") == entitlements.VERIFY_COMMITTED
    assert entitlements.verify_paid_register(order.out_trade_no, TG, "E2") == entitlements.VERIFY_NOT_COMMITTED

    class Broken:
        def __enter__(self):
            raise ConnectionError("db down")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(entitlements, "Session", lambda: Broken())
    assert entitlements.verify_paid_register(order.out_trade_no, TG, "E1") == entitlements.VERIFY_UNKNOWN


async def _enqueue(env, job):
    env.queue_mod._register_queue_manager = None
    q = env.queue()
    await q.enqueue(job)
    await q._queue.join()


# ---------- 付费注册不保存 Emby 密码（老板 2026-12-10 决定） ----------

def test_paid_register_stores_no_password_and_rebind_ok(env, db):
    from bot.sql_helper.sql_emby import Emby, sql_get_emby, sql_update_emby
    new_user()
    new_user(tg=TG + 1)
    order = paid_register_order(db)
    run(_enqueue(env, paid_job(env, order)))
    u = get_user(TG)
    assert u.embyid == "EID1" and u.pwd is None and u.pwd2 == "1234"
    final = env.edits[-1][1]
    assert SECRET in final and "自行妥善保管" in final      # 密码仍发给用户一次
    # 服务器面板的显示逻辑（server_panel.py: '空' if not data.pwd else data.pwd）不报错
    assert ('空' if not u.pwd else u.pwd) == '空'
    # 换绑 TG（member_panel.py）原样带上 pwd=None，写库不报错
    e = sql_get_emby(tg=TG)
    assert sql_update_emby(Emby.tg == TG + 1, embyid=e.embyid, name=e.name, pwd=e.pwd, pwd2=e.pwd2,
                           lv=e.lv, cr=e.cr, ex=e.ex, iv=e.iv)
    moved = get_user(TG + 1)
    assert moved.embyid == "EID1" and moved.pwd is None


# ---------- 待输入处理器出错时也停止传播 ----------

def _member_panel_input_handler(handle, logger):
    """member_panel.py 整体导入要真实 Pyrogram Client 和数据库；这里用 ast 只取出真实的 pay_register_input 函数体
    （去掉装饰器），在注入了桩 handle_register_input / LOGGER 的命名空间里编译执行。"""
    import ast
    tree = ast.parse((ROOT / "bot/modules/panel/member_panel.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "pay_register_input")
    fn.decorator_list = []
    ns = {"handle_register_input": handle, "LOGGER": logger}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "member_panel.py", "exec"), ns)
    return ns["pay_register_input"]


class _Stopped(Exception):
    pass


class _PropagationMsg:
    text = f"alice {SECRET} 1234"

    def __init__(self):
        self.stopped = False

    def stop_propagation(self):  # 真实实现抛 pyrogram.StopPropagation
        self.stopped = True
        raise _Stopped


@pytest.mark.parametrize("fail", [False, True])
def test_register_input_handler_always_stops_propagation(fail, caplog):
    async def handle(msg):
        if fail:
            raise RuntimeError(f"boom {msg.text}")

    handler = _member_panel_input_handler(handle, logging.getLogger("bot-test"))
    msg = _PropagationMsg()
    with caplog.at_level(logging.ERROR, logger="bot-test"), pytest.raises(_Stopped):
        run(handler(None, msg))
    assert msg.stopped  # 出错也不会把含密码的消息传给后面的处理器
    if fail:
        assert any("RuntimeError" in r.getMessage() for r in caplog.records)
    assert SECRET not in caplog.text  # 日志只有异常类型名
