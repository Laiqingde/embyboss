"""
启动导入检查（P7，手动运行，不属于 pytest）：用假配置按 main.py 的顺序导入全部模块，确认 Bot 能启动到注册完所有
handler 为止（不调用 bot.run()，不连 Telegram），数据库迁移升到最新，并打印 P7 新增的处理器是否已注册，
以及 PR #9「支付设置只限 owner」的过滤器挂载是否正确。

用法（在一次性容器里，源码目录为当前目录，MySQL 可连）：
    DB_HOST=mysql DB_USER=root DB_PWD=... DB_NAME=embyboss python scripts/startup_import_check.py
会在当前目录生成 config.json（假 bot token、假支付密钥），只应在源码的临时副本里运行。
"""
import asyncio
import importlib
import json
import os
import re
import sys

FAKE_KEY = "FAKE_PAY_KEY_FOR_IMPORT_CHECK"
P7_HANDLERS = {
    "pay_settings_panel", "pay_settings_toggle", "pay_settings_set", "pay_attention_panel", "pay_attention_cmd",
    "pay_find_order", "pay_order_cmd", "pay_gateway_query", "pay_retry_fulfill",
    "pay_cancel_order", "pay_register_confirm", "pay_register_redo",
    "get_update_bot", "confirm_update_bot", "cancel_update_bot",
    "pay_settings_owner_only",  # PR #9
}
# PR #9：这三个只允许 owner（过滤器里有 owner_on_filter）；pay_settings_owner_only 给非 owner 管理员提示（有 ~owner_on_filter）
OWNER_ONLY_HANDLERS = {"pay_settings_panel", "pay_settings_toggle", "pay_settings_set"}


# 遍历 Pyrogram 组合过滤器（AndFilter/OrFilter 的 base/other，InvertFilter 的 base），返回 (过滤器, 是否在取反之下)。
def walk_filters(f, inverted=False):
    yield f, inverted
    for attr in ("base", "other"):
        child = getattr(f, attr, None)
        if child is not None:
            yield from walk_filters(child, inverted ^ (type(f).__name__ == "InvertFilter" and attr == "base"))


def owner_filter_usage(handler, owner_filter):
    """返回 (是否直接使用 owner_on_filter, 是否使用 ~owner_on_filter)。"""
    found = list(walk_filters(handler.filters)) if handler.filters is not None else []
    return (any(f is owner_filter and not inv for f, inv in found),
            any(f is owner_filter and inv for f, inv in found))


def write_config():
    text = open("config_example.json", encoding="utf-8").read()
    text = text.replace("-100xxxxxx", "-1001234567890")
    text = re.sub(r":\s*xxxxxxx", ": 123456789", text)
    cfg = json.loads(text)
    cfg.update(bot_name="import_check_bot", bot_token="123456:FAKE", owner_api=12345, owner_hash="0" * 32,
               db_host=os.environ["DB_HOST"], db_user=os.environ["DB_USER"], db_pwd=os.environ["DB_PWD"],
               db_name=os.environ["DB_NAME"], db_port=int(os.environ.get("DB_PORT", "3306")))
    cfg["pay"].update(status=False, gateway_url="https://pay.example.com/", pid="1001", key=FAKE_KEY,
                      notify_domain="pay.example.com", unit_price="0.50")
    with open("config.json", "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def main():
    write_config()
    sys.path.insert(0, os.getcwd())
    # 与 main.py 相同的导入顺序（main.py 最后一行 bot.run() 不执行；main.py 用 import *，这里用 import_module 执行同样的模块）
    from bot import bot
    for name in ("bot.modules.panel", "bot.modules.commands", "bot.modules.extra", "bot.modules.callback", "bot.web"):
        importlib.import_module(name)

    # Pyrogram 的 add_handler 是往事件循环里投递任务，跑一下循环让它们执行完（sched_panel 的 5 秒延时任务不会触发）
    loop = asyncio.get_event_loop()
    loop.run_until_complete(asyncio.sleep(1))
    handlers = [h for group in bot.dispatcher.groups.values() for h in group]
    # pyromod 把处理函数包成 resolve_future_or_callback，原函数在 original_callback
    names = {getattr(h, "original_callback", h.callback).__name__ for h in handlers}
    missing = sorted(P7_HANDLERS - names)

    from bot.func_helper.filters import owner_on_filter
    by_name = {getattr(h, "original_callback", h.callback).__name__: h for h in handlers}
    owner_wiring = {}
    for name in sorted(OWNER_ONLY_HANDLERS | {"pay_settings_owner_only"}):
        h = by_name.get(name)
        owner_wiring[name] = owner_filter_usage(h, owner_on_filter) if h is not None else None
    owner_ok = (all(owner_wiring[n] == (True, False) for n in OWNER_ONLY_HANDLERS)
                and owner_wiring["pay_settings_owner_only"] == (False, True))

    from sqlalchemy import inspect, text
    from bot.sql_helper import engine
    with engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    cols = {c["name"] for c in inspect(engine).get_columns("pay_order")}

    from bot.payments import service
    hooks = sorted(k for k in ("renew", "register") if service.get_fulfiller(k))
    from bot.func_helper.scheduler import scheduler
    jobs = sorted(j.id for j in scheduler.SCHEDULER.get_jobs())

    report = {
        "handlers_total": len(handlers),
        "p7_handlers_missing": missing,
        "alembic_version": version,
        "pay_order_has_p5_columns": {"pay_kind", "pay_value", "last_query_at", "fulfill_attempts",
                                     "last_fulfill_at"} <= cols,
        "fulfill_hooks": hooks,
        "scheduler_has_pay_reconcile": "pay_reconcile" in jobs,
        "scheduler_has_update_bot": "update_bot" in jobs,
        # PR #9：[直接用 owner_on_filter, 用 ~owner_on_filter]
        "owner_only_filters": {k: list(v) if v else None for k, v in owner_wiring.items()},
        "owner_only_filters_ok": owner_ok,
    }
    print("IMPORT_CHECK " + json.dumps(report, ensure_ascii=False))
    ok = (not missing and version == "20261210_04" and report["pay_order_has_p5_columns"]
          and hooks == ["register", "renew"] and report["scheduler_has_pay_reconcile"] and owner_ok)
    print("IMPORT_CHECK_RESULT " + ("OK" if ok else "FAIL"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
