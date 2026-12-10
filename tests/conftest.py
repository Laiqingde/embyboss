"""
测试隔离：真实的 bot/__init__.py 会读 config.json 并创建 Pyrogram Client，bot/sql_helper/__init__.py 会连 MySQL 并跑迁移。
这里在任何 bot.* 导入之前，把 `bot` 和 `bot.sql_helper` 换成只带必要属性的桩模块（__path__ 仍指向真实目录），
这样 bot.schemas、bot.payments、bot.sql_helper.sql_order 等子模块加载的都是真实代码，但不触发上述副作用。
"""
import logging
import sys
import types
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]


def _install_stubs():
    bot = types.ModuleType("bot")
    bot.__path__ = [str(ROOT / "bot")]
    bot.LOGGER = logging.getLogger("bot-test")
    sys.modules["bot"] = bot

    sql_helper = types.ModuleType("bot.sql_helper")
    sql_helper.__path__ = [str(ROOT / "bot" / "sql_helper")]
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    sql_helper.engine = engine
    sql_helper.Base = declarative_base()
    sql_helper.Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    sys.modules["bot.sql_helper"] = sql_helper
    bot.sql_helper = sql_helper


_install_stubs()


@pytest.fixture
def db():
    """每个用例一张干净的 pay_order 表（SQLite 内存库）。"""
    from bot.sql_helper import Base, engine
    from bot.sql_helper import sql_order  # noqa: F401  注册模型

    Base.metadata.create_all(engine)
    yield sql_order
    Base.metadata.drop_all(engine)


@pytest.fixture(autouse=True)
def _enable_bot_logger():
    """alembic 的 env.py 调 logging.config.fileConfig（默认 disable_existing_loggers=True）会禁用 bot-test 日志器，
    之后的 caplog 断言就收不到记录；每个用例前重新启用。"""
    logger = logging.getLogger("bot-test")
    logger.disabled = False
    yield


@pytest.fixture(autouse=True)
def notices():
    """把到账私聊通知换成记录调用的假发送函数（真实实现要导入 Pyrogram Client），返回已通知的订单号列表。"""
    from bot.payments import service

    sent = []

    async def fake_notify(order):
        sent.append(order.out_trade_no)

    old = service.set_paid_notifier(fake_notify)
    yield sent
    service.set_paid_notifier(old)


@pytest.fixture(autouse=True)
def messages():
    """把通用私聊发送（P5 开通结果等）换成记录 (tg, text) 的假函数。"""
    from bot.payments import service

    sent = []

    async def fake_send(tg, text):
        sent.append((tg, text))

    old = service.set_user_messenger(fake_send)
    yield sent
    service.set_user_messenger(old)
