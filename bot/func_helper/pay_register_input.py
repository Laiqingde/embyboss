"""
付费注册（P6）：处理用户在待输入状态下发来的「用户名 密码 安全码」。处理器注册在 bot/modules/panel/member_panel.py。

顺序：/cancel 退出待输入（订单保留）→ 先删除这条消息（里面有密码；删除失败记日志并提醒用户自己删）→ 解析三段 →
查该用户最早的已付款未开通注册订单 → 提交注册队列（付费任务，跳过名额检查）。
密码只放进 RegisterJob.password（不进 repr），不写日志、不回显、不写订单表。
"""
import asyncio

from bot import LOGGER, bot
from bot.func_helper.msg_utils import editMessage
from bot.func_helper.register_queue import RegisterJob, get_register_queue_manager
from bot.payments import entitlements, register_flow
from bot.payments.base import log_safe


# 消息过滤器：该用户处于待输入状态，且消息不是命令（/cancel 除外，其他命令照常交给原有处理器）。
async def awaiting_register_input(_, __, m) -> bool:
    if not getattr(m, "from_user", None) or not register_flow.pending_inputs.get(m.from_user.id):
        return False
    text = (m.text or '').strip()
    return not text.startswith('/') or text == '/cancel'


# 删除含密码的输入消息；失败记日志并提醒用户自己删除。返回是否删除成功。
async def delete_secret_message(msg) -> bool:
    try:
        await msg.delete()
        return True
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"【付费注册】删除开通信息消息失败 tg={msg.from_user.id}: {type(e).__name__}")
        try:
            await bot.send_message(msg.from_user.id, register_flow.delete_failed_text())
        except Exception as e2:  # noqa: BLE001
            LOGGER.warning(f"【付费注册】提醒用户删除消息失败 tg={msg.from_user.id}: {type(e2).__name__}")
        return False


def _received_text(order, parsed, tail: str) -> str:
    return (f'🆗 收到设置\n\n订单号：`{order.out_trade_no}`\n用户名：**{parsed.username}**  安全码：**{parsed.pwd2}**'
            f'\n\n{tail}')


async def handle_register_input(msg):
    tg = msg.from_user.id
    text = (msg.text or '').strip()
    if text == '/cancel':
        register_flow.pending_inputs.pop(tg)
        return await bot.send_message(tg, '已退出开通。订单保留，之后可在面板点「💳 购买注册」继续开通。')
    await delete_secret_message(msg)
    parsed = register_flow.parse_register_input(text)
    if parsed is None:  # 保持待输入状态，用户可直接重发
        return await bot.send_message(tg, register_flow.format_error_text())
    queue = get_register_queue_manager()
    if await queue.is_user_busy(tg):
        return await bot.send_message(tg, '⚠️ 你已有注册任务正在排队或处理中，请等待结果。')
    order = await asyncio.to_thread(entitlements.get_open_register_order, tg)
    register_flow.pending_inputs.pop(tg)
    if order is None:
        return await bot.send_message(tg, '没有待开通的已付款注册订单。')
    send = await bot.send_message(tg, _received_text(order, parsed, '__正在加入注册队列__......'))
    ok, reason, position = await queue.enqueue(RegisterJob(
        user_id=tg, username=parsed.username, pwd2=parsed.pwd2, stats=True, days=order.days,
        status_message=send, password=parsed.password, order_no=order.out_trade_no))
    if ok:
        LOGGER.info(f"【付费注册】已提交注册队列 tg={tg} out_trade_no={log_safe(order.out_trade_no)}")
        return await editMessage(send, _received_text(
            order, parsed, f'__已进入注册队列，当前排队序号：{position}__\n请耐心等待，创建完成后我会在这里直接通知你。'))
    register_flow.pending_inputs.set(tg, order.out_trade_no)
    failure_text = {
        "duplicate": "⚠️ 你已经有一个注册任务正在排队或处理中，请勿重复提交。",
        "queue_full": "⚠️ 当前注册排队人数过多，请稍后直接重新发送「用户名 密码 安全码」。",
    }.get(reason, "❌ 注册任务提交失败，请稍后直接重新发送「用户名 密码 安全码」。")
    return await editMessage(send, failure_text)
