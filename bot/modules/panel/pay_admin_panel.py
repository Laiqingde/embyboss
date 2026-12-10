"""
付费功能管理（P7）：/config 面板里的「💳 支付设置」、管理员查单 /pay_order、需人工处理订单 /pay_orders。
权限划分：进入支付设置面板和修改配置（开关、单价、天数范围、订单有效期）只允许 owner（owner_on_filter），
非 owner 管理员点这些按钮只收到「仅 owner 可修改支付设置」提示；查单、需人工处理订单、向网关查单、重试开通
是运维操作，仍挂 admins_on_filter（owner、admins）。逻辑在 bot/payments/admin.py。
回调数据统一用 pyadm_ 前缀并以 ^ 锚定，避开项目里不带锚点的 filters.regex（如 'set_renew'、'create'）。
"""
import asyncio

from pyrogram import filters
from pyromod.helpers import ikb

from bot import bot, prefixes, save_config, api, LOGGER
from bot.func_helper.filters import admins_on_filter, owner_on_filter
from bot.func_helper.msg_utils import callAnswer, editMessage, callListen, sendMessage, deleteMessage
from bot.payments import admin as pay_admin
from bot.payments import service as pay_service
from bot.payments.base import log_safe
from bot.sql_helper import sql_order

CB_PANEL = "pyadm_panel"
CB_TOGGLE = "pyadm_toggle"
CB_SET_PREFIX = "pyadm_set-"
CB_ATTENTION = "pyadm_attn"
CB_FIND = "pyadm_find"
CB_QUERY_PREFIX = "pyadm_q-"
CB_RETRY_PREFIX = "pyadm_retry-"

_FIELD_RE = "|".join(pay_admin.SETTING_FIELDS)
# 只允许 owner 的回调：进入设置面板、开关、改单价/天数/有效期
OWNER_ONLY_RE = f'^({CB_PANEL}|{CB_TOGGLE}|{CB_SET_PREFIX}({_FIELD_RE}))$'
OWNER_ONLY_TIP = '⛔ 仅 owner 可修改支付设置'


def panel_ikb():
    pay = pay_service.pay_config()
    return ikb([
        [(f"{'✅' if pay.status else '❎'} 付费总开关", CB_TOGGLE)],
        [('💰 单价', f'{CB_SET_PREFIX}unit_price'), ('⏳ 订单有效分钟', f'{CB_SET_PREFIX}order_expire_minutes')],
        [('📉 最少天数', f'{CB_SET_PREFIX}min_days'), ('📈 最多天数', f'{CB_SET_PREFIX}max_days')],
        [('🧾 需人工处理订单', CB_ATTENTION), ('🔍 按订单号查询', CB_FIND)],
        [('🔙 返回', 'back_config')],
    ])


def back_panel_ikb():
    return ikb([[('🔙 返回支付设置', CB_PANEL)]])


def order_ikb(order):
    row = [('🔍 向网关查单', f'{CB_QUERY_PREFIX}{order.out_trade_no}')]
    if pay_admin.can_retry_fulfill(order):
        row.append(('🔁 重试开通', f'{CB_RETRY_PREFIX}{order.out_trade_no}'))
    return ikb([row, [('🔙 返回支付设置', CB_PANEL)]])


async def _show_panel(call, note: str = ""):
    text = pay_admin.settings_text(pay_service.pay_config(), api)
    if note:
        text = f"{note}\n\n{text}"
    await editMessage(call, text, buttons=panel_ikb())


@bot.on_callback_query(filters.regex(f'^{CB_PANEL}$') & owner_on_filter)
async def pay_settings_panel(_, call):
    await callAnswer(call, '💳 支付设置')
    await _show_panel(call)


@bot.on_callback_query(filters.regex(f'^{CB_TOGGLE}$') & owner_on_filter)
async def pay_settings_toggle(_, call):
    try:
        ok, message = pay_admin.toggle_status(pay_service.pay_config(), api, save_config)
    except Exception as e:  # noqa: BLE001  保存失败已回滚内存值
        LOGGER.error(f"【支付设置】保存开关失败: {type(e).__name__}")
        return await callAnswer(call, '❌ 保存配置失败，请查看日志', True)
    LOGGER.info(f"【支付设置】owner {call.from_user.id} 切换付费开关 ok={ok}")
    await callAnswer(call, message[:200], True)
    await _show_panel(call, "" if ok else message)


@bot.on_callback_query(filters.regex(f'^{CB_SET_PREFIX}({_FIELD_RE})$') & owner_on_filter)
async def pay_settings_set(_, call):
    field = call.data[len(CB_SET_PREFIX):]
    name = pay_admin.SETTING_FIELDS[field]
    pay = pay_service.pay_config()
    await callAnswer(call, f'设置{name}')
    hint = "最多 2 位小数且大于 0，例如 0.5" if field == "unit_price" else "正整数"
    send = await editMessage(call, f"💳 设置{name}\n\n当前值：{getattr(pay, field)}\n请在 120 秒内发送新值（{hint}）\n"
                                   f"取消请发送 /cancel", buttons=back_panel_ikb())
    if send is False:
        return
    txt = await callListen(call, 120, back_panel_ikb())
    if txt is False:
        return
    await deleteMessage(txt)
    if (txt.text or '').strip() == '/cancel':
        return await _show_panel(call)
    try:
        value = pay_admin.apply_setting(pay, field, txt.text, save_config)
    except ValueError as e:
        return await _show_panel(call, f"❌ {e}")
    except Exception as e:  # noqa: BLE001  保存失败已回滚内存值
        LOGGER.error(f"【支付设置】保存 {field} 失败: {type(e).__name__}")
        return await _show_panel(call, "❌ 保存配置失败，请查看日志")
    LOGGER.info(f"【支付设置】owner {call.from_user.id} 修改 {field}={value}")
    await _show_panel(call, f"✅ {name}已设置为 {value}")


# 必须注册在上面三个 owner 处理器之后；~owner_on_filter 保证与它们互斥
@bot.on_callback_query(filters.regex(OWNER_ONLY_RE) & admins_on_filter & ~owner_on_filter)
async def pay_settings_owner_only(_, call):
    await callAnswer(call, OWNER_ONLY_TIP, True)


async def _attention_text():
    stuck, gave_up = await asyncio.to_thread(pay_admin.attention_orders, pay_service.pay_config())
    return pay_admin.attention_text(stuck, gave_up)


@bot.on_callback_query(filters.regex(f'^{CB_ATTENTION}$') & admins_on_filter)
async def pay_attention_panel(_, call):
    await callAnswer(call, '🧾 需人工处理订单')
    await editMessage(call, await _attention_text(), buttons=back_panel_ikb())


@bot.on_message(filters.command('pay_orders', prefixes) & admins_on_filter)
async def pay_attention_cmd(_, msg):
    await deleteMessage(msg)
    await sendMessage(msg, await _attention_text())


async def _order_reply(no):
    order = await asyncio.to_thread(sql_order.get_order, no)
    if order is None:
        return f"⚠️ 没有找到订单 `{no}`", None
    return pay_admin.order_detail_text(order), order_ikb(order)


@bot.on_callback_query(filters.regex(f'^{CB_FIND}$') & admins_on_filter)
async def pay_find_order(_, call):
    await callAnswer(call, '🔍 按订单号查询')
    send = await editMessage(call, "🔍 请在 120 秒内发送订单号\n取消请发送 /cancel", buttons=back_panel_ikb())
    if send is False:
        return
    txt = await callListen(call, 120, back_panel_ikb())
    if txt is False:
        return
    await deleteMessage(txt)
    if (txt.text or '').strip() == '/cancel':
        return await _show_panel(call)
    no = pay_admin.normalize_order_no(txt.text)
    if no is None:
        return await editMessage(call, "⚠️ 订单号格式不对（只含字母和数字）", buttons=back_panel_ikb())
    text, buttons = await _order_reply(no)
    await editMessage(call, text, buttons=buttons or back_panel_ikb())


@bot.on_message(filters.command('pay_order', prefixes) & admins_on_filter)
async def pay_order_cmd(_, msg):
    await deleteMessage(msg)
    no = pay_admin.normalize_order_no(msg.command[1]) if len(msg.command) > 1 else None
    if no is None:
        return await sendMessage(msg, "🔔 用法：`/pay_order 订单号`；查看需人工处理的订单：/pay_orders")
    text, buttons = await _order_reply(no)
    await sendMessage(msg, text, buttons=buttons)


@bot.on_callback_query(filters.regex(f'^{CB_QUERY_PREFIX}[0-9A-Za-z]+$') & admins_on_filter)
async def pay_gateway_query(_, call):
    no = call.data[len(CB_QUERY_PREFIX):]
    await callAnswer(call, '⏳ 正在向网关查单…')
    text = await pay_admin.gateway_query_text(no)
    order = await asyncio.to_thread(sql_order.get_order, no)
    await editMessage(call, text, buttons=order_ikb(order) if order is not None else back_panel_ikb())


@bot.on_callback_query(filters.regex(f'^{CB_RETRY_PREFIX}[0-9A-Za-z]+$') & admins_on_filter)
async def pay_retry_fulfill(_, call):
    no = call.data[len(CB_RETRY_PREFIX):]
    await callAnswer(call, '⏳ 正在重试开通…')
    LOGGER.info(f"【支付管理】管理员 {call.from_user.id} 点击重试开通 订单 {log_safe(no)}")
    _, text = await pay_admin.retry_fulfill(no)
    detail, buttons = await _order_reply(no)
    await editMessage(call, f"{text}\n\n{detail}", buttons=buttons or back_panel_ikb())
