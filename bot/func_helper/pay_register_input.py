"""
付费注册（P6）：处理用户在待输入状态下发来的「用户名 密码 安全码」。处理器注册在 bot/modules/panel/member_panel.py。

顺序：/cancel 退出待输入（订单保留）→ 先删除这条消息（里面有密码；删除失败记日志并提醒用户自己删）→ 解析三段 →
查该用户最早的已付款未开通注册订单 → （P7）回显用户名并等待用户点「✅ 确认开通」/「✏️ 重新输入」→ 确认后提交注册队列
（付费任务，跳过名额检查）。
密码在确认前只放在 register_flow.pending_confirms（内存，CONFIRM_TTL_SECONDS 后丢弃），确认后放进 RegisterJob.password
（不进 repr）；不写日志、不回显、不写订单表。
"""
import asyncio

from pyromod.helpers import ikb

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
    # 不回显密码和安全码（P7）
    return f'🆗 收到设置\n\n订单号：`{order.out_trade_no}`\n用户名：**{parsed.username}**\n\n{tail}'


def confirm_ikb(token: str):
    return ikb([[('✅ 确认开通', register_flow.confirm_callback(token)), ('✏️ 重新输入', register_flow.CB_REDO)]])


async def _answer(call, text: str, alert: bool = False) -> None:
    try:
        await call.answer(text, show_alert=alert)
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"【付费注册】回调应答失败 tg={call.from_user.id}: {type(e).__name__}")


def _schedule_purge() -> None:
    # 确认超时后即使用户不再有任何操作，也把内存里的密码清掉（purge 只删超时条目）
    try:
        asyncio.get_running_loop().call_later(register_flow.pending_confirms.ttl + 1,
                                              register_flow.pending_confirms.purge)
    except RuntimeError:
        pass


async def handle_register_input(msg):
    tg = msg.from_user.id
    text = (msg.text or '').strip()
    if text == '/cancel':
        register_flow.pending_inputs.pop(tg)
        register_flow.pending_confirms.discard(tg)
        return await bot.send_message(tg, '已退出开通。订单保留，之后可在面板点「💳 购买注册」继续开通。')
    await delete_secret_message(msg)
    register_flow.pending_confirms.discard(tg)  # 新的输入使旧的待确认输入作废
    parsed = register_flow.parse_register_input(text)
    if parsed is None:  # 保持待输入状态，用户可直接重发
        return await bot.send_message(tg, register_flow.format_error_text())
    if await get_register_queue_manager().is_user_busy(tg):
        return await bot.send_message(tg, '⚠️ 你已有注册任务正在排队或处理中，请等待结果。')
    order = await asyncio.to_thread(entitlements.get_open_register_order, tg)
    if order is None:
        register_flow.pending_inputs.pop(tg)
        return await bot.send_message(tg, '没有待开通的已付款注册订单。')
    # 待输入状态保留：确认前用户可以直接重新发送，新的输入会替换这一份
    token = register_flow.pending_confirms.put(tg, order.out_trade_no, parsed)
    _schedule_purge()
    return await bot.send_message(tg, register_flow.confirm_input_text(order, parsed), reply_markup=confirm_ikb(token))


# 「✏️ 重新输入」：作废待确认的输入，保持待输入状态。
async def handle_register_redo(call):
    tg = call.from_user.id
    register_flow.pending_confirms.discard(tg)
    if register_flow.pending_inputs.get(tg) is None:
        order = await asyncio.to_thread(entitlements.get_open_register_order, tg)
        if order is None:
            await _answer(call, '没有待开通的已付款注册订单', True)
            return await editMessage(call.message, '没有待开通的已付款注册订单。')
        register_flow.pending_inputs.set(tg, order.out_trade_no)
    await _answer(call, '✏️ 请重新发送')
    return await editMessage(call.message, register_flow.redo_text())


# 「✅ 确认开通」：取出待确认的输入（token 必须匹配、未超时），复查订单后提交注册队列。
async def handle_register_confirm(call):
    tg = call.from_user.id
    token = register_flow.parse_confirm_callback(call.data)
    item = register_flow.pending_confirms.take(tg, token) if token else None
    if item is None:
        await _answer(call, '⌛ 输入已超时或已失效，请重新发送', True)
        return await editMessage(call.message, register_flow.confirm_expired_text())
    parsed = item.parsed
    queue = get_register_queue_manager()
    if await queue.is_user_busy(tg):
        await _answer(call, '⚠️ 已有注册任务在处理中', True)
        return await editMessage(call.message, '⚠️ 你已有注册任务正在排队或处理中，请等待结果。')
    order = await asyncio.to_thread(entitlements.get_open_register_order, tg)
    if order is None or order.out_trade_no != item.out_trade_no:
        register_flow.pending_inputs.pop(tg)
        await _answer(call, '订单状态已变化', True)
        return await editMessage(call.message, '⚠️ 订单状态已变化（可能已开通），没有可开通的已付款注册订单。')
    await _answer(call, '✅ 已确认')
    register_flow.pending_inputs.pop(tg)
    send = call.message
    await editMessage(send, _received_text(order, parsed, '__正在加入注册队列__......'))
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
