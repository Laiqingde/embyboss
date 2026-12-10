"""
续期相关测试的公共桩：假 Emby 客户端、emby 表造数、按文件路径加载 exchange.py（不触发 bot.modules 包的整套导入）。
"""
import importlib.util
import sys
import types
from datetime import datetime

from conftest import ROOT


class FakeEmby:
    """记录 emby_change_policy 调用；fail=True 返回 False，exc 不为空时抛出。"""

    def __init__(self, fail=False, exc=None):
        self.fail = fail
        self.exc = exc
        self.calls = []

    async def emby_change_policy(self, emby_id, admin=False, disable=False):
        self.calls.append((emby_id, disable))
        if self.exc is not None:
            raise self.exc
        return not self.fail


def add_user(tg=10086, embyid="E1", lv="b", ex=None, name="u"):
    from bot.sql_helper import Session
    from bot.sql_helper.sql_emby import Emby
    with Session() as s:
        s.add(Emby(tg=tg, embyid=embyid, name=name, lv=lv, ex=ex, us=0, iv=0, cr=datetime.now()))
        s.commit()


def get_user(tg=10086):
    from bot.sql_helper import Session
    from bot.sql_helper.sql_emby import Emby
    with Session() as s:
        return s.get(Emby, tg)


def add_code(code, days, issuer=1, used=None):
    from bot.sql_helper import Session
    from bot.sql_helper.sql_code import Code
    with Session() as s:
        s.add(Code(code=code, tg=issuer, us=days, used=used))
        s.commit()


def get_code(code):
    from bot.sql_helper import Session
    from bot.sql_helper.sql_code import Code
    with Session() as s:
        return s.get(Code, code)


class FakeBot:
    async def get_chat(self, chat_id):
        return types.SimpleNamespace(first_name=f"issuer{chat_id}")


def load_exchange(monkeypatch, fake_emby, sent):
    """把 exchange.py 依赖的 Pyrogram/Emby/消息工具换成桩后按路径加载，返回模块。sent 收集 (text, send) 元组。"""
    import bot

    monkeypatch.setattr(bot, "bot", FakeBot(), raising=False)
    monkeypatch.setattr(bot, "_open", types.SimpleNamespace(stat=False, use_whitelist_code=True), raising=False)
    monkeypatch.setattr(bot, "bot_photo", "photo", raising=False)
    monkeypatch.setattr(bot, "ranks", types.SimpleNamespace(logo="SAKURA"), raising=False)

    emby_mod = types.ModuleType("bot.func_helper.emby")
    emby_mod.emby = fake_emby
    monkeypatch.setitem(sys.modules, "bot.func_helper.emby", emby_mod)

    buttons = types.ModuleType("bot.func_helper.fix_bottons")
    buttons.register_code_ikb = None
    monkeypatch.setitem(sys.modules, "bot.func_helper.fix_bottons", buttons)

    msg_utils = types.ModuleType("bot.func_helper.msg_utils")

    async def send_message(msg, text, buttons=None, timer=None, send=False, **kw):
        sent.append((text, send))
        return True

    async def send_photo(msg, photo=None, caption=None, buttons=None, timer=None, send=False, **kw):
        sent.append((caption, send))
        return True

    msg_utils.sendMessage = send_message
    msg_utils.sendPhoto = send_photo
    monkeypatch.setitem(sys.modules, "bot.func_helper.msg_utils", msg_utils)


    path = ROOT / "bot" / "modules" / "commands" / "exchange.py"
    spec = importlib.util.spec_from_file_location("exchange_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fake_msg(tg=10086):
    user = types.SimpleNamespace(id=tg, first_name="tester")
    return types.SimpleNamespace(from_user=user, chat=types.SimpleNamespace(id=tg))
