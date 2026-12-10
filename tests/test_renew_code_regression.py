"""
续期码（exchange.rgs_code）行为回归：P5 把「到期顺延 / 过期从现在起算 / lv c→b / Emby 解封」抽到
bot/payments/entitlements.py 之后，续期码的数据库结果、Emby 调用和提示文案都必须与抽取前一致。
这组用例先在抽取前的代码上跑通，再在抽取后的代码上跑通（见 CHANGELOG P5「验证」）。
"""
import asyncio
from datetime import datetime, timedelta

import pytest

from bot.sql_helper import sql_code, sql_emby  # noqa: F401  注册 emby / Rcode 表模型
from renew_helpers import FakeEmby, add_code, add_user, fake_msg, get_code, get_user, load_exchange

CODE = "SAKURA-30-Renew_abcdefg"
TOL = timedelta(seconds=30)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def env(db, monkeypatch):
    fake = FakeEmby()
    sent = []
    ex = load_exchange(monkeypatch, fake, sent)
    return ex, fake, sent


def redeem(ex, code=CODE, tg=10086):
    run(ex.rgs_code(None, fake_msg(tg), register_code=code))


def near(a, b):
    return abs(a - b) < TOL


def test_not_expired_extends_from_current_ex(env):
    ex, fake, sent = env
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    add_code(CODE, 30)
    redeem(ex)
    u = get_user()
    assert u.ex == old_ex + timedelta(days=30)
    assert u.lv == "b"
    assert fake.calls == []  # 未过期不动 Emby 策略
    c = get_code(CODE)
    assert c.used == 10086 and c.usedtime is not None
    user_msgs = [t for t, send in sent if not send]
    assert len(user_msgs) == 1 and "已收到" in user_msgs[0] and "30天" in user_msgs[0]
    assert "已解封" not in user_msgs[0]
    assert any(send and "续期码使用" in t for t, send in sent)


def test_expired_counts_from_now_and_restores_policy(env):
    ex, fake, sent = env
    add_user(lv="b", ex=datetime.now() - timedelta(days=3))
    add_code(CODE, 30)
    redeem(ex)
    u = get_user()
    assert near(u.ex, datetime.now() + timedelta(days=30))
    assert u.lv == "b"
    assert fake.calls == [("E1", False)]
    assert any("已解封账户" in t for t, send in sent if not send)


def test_banned_expired_user_unbanned(env):
    ex, fake, sent = env
    add_user(lv="c", ex=datetime.now() - timedelta(days=5))
    add_code(CODE, 30)
    redeem(ex)
    u = get_user()
    assert u.lv == "b"
    assert near(u.ex, datetime.now() + timedelta(days=30))
    assert fake.calls == [("E1", False)]


def test_banned_but_not_expired_stays_banned(env):
    """lv=c 但未到期（如管理员手动封禁）：只顺延，不改 lv、不解封。"""
    ex, fake, sent = env
    old_ex = datetime.now() + timedelta(days=5)
    add_user(lv="c", ex=old_ex)
    add_code(CODE, 30)
    redeem(ex)
    u = get_user()
    assert u.lv == "c" and u.ex == old_ex + timedelta(days=30)
    assert fake.calls == []


def test_whitelist_expired_keeps_lv_a(env):
    ex, fake, sent = env
    add_user(lv="a", ex=datetime.now() - timedelta(days=1))
    add_code(CODE, 30)
    redeem(ex)
    u = get_user()
    assert u.lv == "a" and near(u.ex, datetime.now() + timedelta(days=30))
    assert fake.calls == [("E1", False)]


def test_ex_none_counts_from_now_without_restore(env):
    """ex 为空时按「现在」计算且不视为已过期（原实现 current_ex = user.ex or now）。"""
    ex, fake, sent = env
    add_user(lv="b", ex=None)
    add_code(CODE, 30)
    redeem(ex)
    u = get_user()
    assert near(u.ex, datetime.now() + timedelta(days=30))
    assert fake.calls == []


def test_policy_restore_exception_is_swallowed(env, caplog):
    ex, fake, sent = env
    fake.exc = RuntimeError("emby down")
    add_user(lv="c", ex=datetime.now() - timedelta(days=1))
    add_code(CODE, 30)
    redeem(ex)
    u = get_user()
    assert u.lv == "b" and near(u.ex, datetime.now() + timedelta(days=30))  # 数据库照常续期
    assert any("已解封账户" in t for t, send in sent if not send)
    assert any("恢复账户策略失败" in r.getMessage() for r in caplog.records)


def test_used_code_rejected(env):
    ex, fake, sent = env
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    add_code(CODE, 30, used=42)
    redeem(ex)
    assert get_user().ex == old_ex
    assert any("已被使用" in t for t, _ in sent)


def test_invalid_code_rejected(env):
    ex, fake, sent = env
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    redeem(ex)
    assert get_user().ex == old_ex
    assert any("错误de续期码" in t for t, _ in sent)


def test_renew_code_without_account_rejected(env):
    ex, fake, sent = env
    add_user(embyid=None, lv="d", ex=None)
    add_code(CODE, 30)
    redeem(ex)
    assert get_code(CODE).used is None
    assert any("无法启用注册功能" in t for t, _ in sent)


def test_register_code_on_account_rejected(env):
    ex, fake, sent = env
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    add_code("SAKURA-30-Register_abcdefg", 30)
    redeem(ex, code="SAKURA-30-Register_abcdefg")
    assert get_user().ex == old_ex
    assert any("无法启用续期功能" in t for t, _ in sent)


def test_redeem_twice_only_once(env):
    ex, fake, sent = env
    old_ex = datetime.now() + timedelta(days=10)
    add_user(lv="b", ex=old_ex)
    add_code(CODE, 30)
    redeem(ex)
    redeem(ex)
    assert get_user().ex == old_ex + timedelta(days=30)
