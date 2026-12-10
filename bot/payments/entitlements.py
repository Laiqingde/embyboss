"""
权益变更（P5）：续期公共逻辑，以及付费续期订单（kind=renew）的开通钩子。

续期规则（从 exchange._redeem_renew_code_atomic 原样抽出，续期码与付费续期共用 renew()）：
- 以 ex 为基准；ex 为空时以「现在」为基准，且不视为已过期；
- 未过期（now <= ex）：ex 顺延 days 天，lv 不变，不动 Emby；
- 已过期（now > ex）：ex = now + days；lv 为 c（到期封禁）时改回 b；需要在 Emby 侧恢复策略（解封）；
- lv=c 但未过期（如管理员手动封禁）：只顺延，不解封。lv=a（白名单）保持不变。

付费续期开通（fulfill_renew）的顺序与失败处理：
1. 不加锁预读订单和用户：订单已 fulfilled 直接返回；不是 paid 则跳过；用户没有 Emby 账户则抛错（订单保持 paid）。
2. 若用户已过期，先在 Emby 侧解封（emby_change_policy(disable=False)）。Emby 调用无法放进数据库事务，所以放在前面：
   失败（返回 False 或抛异常）就直接抛错，数据库不做任何修改，订单保持 paid，由对账任务里的补偿重试再来。
   解封是幂等操作，重复执行无副作用。
3. 一个事务里：SELECT ... FOR UPDATE 锁订单 → 只有仍是 paid 才继续（已 fulfilled 说明别的执行者先完成了，直接返回）
   → 锁 emby 行并 renew() → 订单 paid -> fulfilled（条件 UPDATE）→ 提交。天数只在这一步加，且受订单行锁和状态
   保护，回调、对账、补偿重试并发或重复执行都只会加一次。
4. 提交之后：若第 3 步发现用户在预读之后才刚到期（第 2 步没解封），补做一次解封，失败只记日志（与续期码一致）；
   然后私聊用户新的到期时间（只有真正把订单改为 fulfilled 的那次执行才发）。

购买注册（P6，kind=register）：开通需要用户提供「用户名 密码 安全码」，不能自动建号，所以开通钩子 fulfill_register 只做
「提示/提醒用户输入」并设置待输入状态，返回 service.FULFILL_AWAITING_INPUT；对账的补偿重试沿用同样的退避和次数上限，
每次重试就是一次提醒，到上限后转人工。真正建号由注册队列（register_queue）在用户提交后完成：
1. paid_register_precheck：不加锁预检订单（属于该用户、kind=register、仍是 paid）和用户（存在、还没有 Emby 账户）。
2. Emby 建号（emby_create(password=用户自设)）。失败则订单保持 paid，用户可重新提交。
3. complete_paid_register 一个事务里：锁订单 → 仍是 paid → 锁 emby 行 → 仍没有 embyid → 写 emby 行 → 订单 paid -> fulfilled → 提交。
   锁顺序与续期一致（先订单后用户）。任何一步不满足就回滚，并由调用方删除第 2 步刚建的 Emby 账户，保证一个订单最多对应一个账户。
"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, Tuple

from bot import LOGGER
from bot.payments import service
from bot.payments.base import PaymentError, log_safe
from bot.sql_helper import Session
from bot.sql_helper import sql_order
from bot.sql_helper.sql_emby import Emby
from bot.sql_helper.sql_order import KIND_REGISTER, KIND_RENEW, STATUS_FULFILLED, STATUS_PAID, PayOrder

# fulfill_renew 的返回值
FULFILLED = "fulfilled"   # 本次完成续期并把订单改为 fulfilled
ALREADY = "already"       # 订单已是 fulfilled（别的执行者先完成）
SKIPPED = "skipped"       # 订单不存在或不是 paid，不处理


class FulfillError(PaymentError):
    """开通失败，订单保持 paid 等待补偿重试。"""


class NoEmbyAccount(FulfillError):
    pass


@dataclass(frozen=True)
class RenewOutcome:
    ex_old: Optional[datetime]
    ex_new: datetime
    expired: bool          # 续期前已过期：需要在 Emby 侧恢复策略
    lv_before: Optional[str]
    lv_after: Optional[str]
    embyid: Optional[str]


def _is_expired(ex: Optional[datetime], now: datetime) -> bool:
    return now > (ex or now)


# 在已锁定的 emby 行上续期（不提交）。规则见模块说明。
def apply_renew(user: Emby, days: int, now: Optional[datetime] = None) -> RenewOutcome:
    now = now or datetime.now()
    ex_old, lv_before = user.ex, user.lv
    current_ex = user.ex or now
    expired = now > current_ex
    if expired:
        ex_new = now + timedelta(days=days)
        if user.lv == 'c':
            user.lv = 'b'
    else:
        ex_new = current_ex + timedelta(days=days)
    user.ex = ex_new
    return RenewOutcome(ex_old=ex_old, ex_new=ex_new, expired=expired, lv_before=lv_before, lv_after=user.lv,
                        embyid=user.embyid)


# 续期公共入口：在调用方的事务 session 中以 SELECT ... FOR UPDATE 锁定用户行并续期 days 天，不提交。
# 用户不存在或没有 Emby 账户时抛 NoEmbyAccount。续期码和付费续期都调用它。
def renew(tg: int, days: int, *, session, now: Optional[datetime] = None) -> RenewOutcome:
    user = session.query(Emby).filter(Emby.tg == tg).with_for_update().first()
    if user is None or not user.embyid:
        raise NoEmbyAccount(f"用户 {tg} 没有 Emby 账户")
    return apply_renew(user, days, now)


# 在 Emby 侧恢复账户策略（解封）。返回 Emby 接口是否成功；网络等异常向上抛，由调用方决定如何处理。
async def enable_emby_account(embyid: str) -> bool:
    from bot.func_helper.emby import emby  # 延迟导入：Emby 客户端依赖完整配置，测试里替换为桩
    return bool(await emby.emby_change_policy(emby_id=embyid, disable=False))


def renew_done_text(order: PayOrder, outcome: RenewOutcome) -> str:
    text = (f"✅ 续期成功\n订单号：{order.out_trade_no}\n已为你的账户续期 {order.days} 天\n"
            f"新的到期时间：{outcome.ex_new.strftime('%Y-%m-%d %H:%M:%S')}")
    if outcome.expired:
        text += "\n账户已恢复正常使用。"
    return text


def _preview(out_trade_no: str) -> Tuple[Optional[PayOrder], Optional[Emby]]:
    with Session() as session:
        order = session.get(PayOrder, out_trade_no)
        user = session.get(Emby, order.tg) if order is not None else None
        return order, user


def _fulfill_tx(out_trade_no: str) -> Tuple[str, Optional[PayOrder], Optional[RenewOutcome]]:
    with Session() as session:
        try:
            order = sql_order.get_order_for_update(session, out_trade_no)
            if order is None:
                session.rollback()
                return SKIPPED, None, None
            if order.status == STATUS_FULFILLED:
                session.rollback()
                return ALREADY, None, None
            if order.status != STATUS_PAID:
                session.rollback()
                return SKIPPED, None, None
            outcome = renew(order.tg, order.days, session=session)
            if not sql_order.mark_order_fulfilled(out_trade_no, session=session):
                raise FulfillError("订单状态迁移 paid -> fulfilled 失败")
            session.commit()
            session.refresh(order)
            session.expunge(order)
            return FULFILLED, order, outcome
        except Exception:
            session.rollback()
            raise


# kind=renew 的开通钩子（由 install_fulfillers 注册到 service）。幂等；失败抛异常、订单保持 paid。顺序见模块说明。
async def fulfill_renew(order: PayOrder) -> str:
    no = order.out_trade_no
    current, user = await asyncio.to_thread(_preview, no)
    if current is None:
        LOGGER.warning(f"续期开通：订单不存在 out_trade_no={log_safe(no)}")
        return SKIPPED
    if current.status == STATUS_FULFILLED:
        return ALREADY
    if current.status != STATUS_PAID:
        LOGGER.warning(f"续期开通：订单状态为 {current.status}，跳过 out_trade_no={log_safe(no)}")
        return SKIPPED
    if user is None or not user.embyid:
        raise NoEmbyAccount(f"用户 {current.tg} 没有 Emby 账户，无法续期")

    enabled = False
    if _is_expired(user.ex, datetime.now()):
        if not await enable_emby_account(user.embyid):
            raise FulfillError("Emby 恢复账户策略失败")
        enabled = True

    result, done, outcome = await asyncio.to_thread(_fulfill_tx, no)
    if result != FULFILLED:
        return result

    if outcome.expired and not enabled:
        # 预读之后才刚到期：数据库已续期并改回 lv，补做解封；失败只记日志（与续期码一致）
        try:
            if not await enable_emby_account(outcome.embyid):
                LOGGER.error(f"【付费续期】恢复账户策略失败 tg={done.tg} out_trade_no={log_safe(no)}")
        except Exception as e:  # noqa: BLE001
            LOGGER.error(f"【付费续期】恢复账户策略失败 tg={done.tg} out_trade_no={log_safe(no)}: "
                         f"{type(e).__name__}: {log_safe(e, 200)}")

    LOGGER.info(f"【付费续期】tg={done.tg} out_trade_no={log_safe(no)} days={done.days} "
                f"ex: {outcome.ex_old} -> {outcome.ex_new} lv: {outcome.lv_before} -> {outcome.lv_after}")
    await service.send_user_message(done.tg, renew_done_text(done, outcome), what=f"续期结果 {log_safe(no)}")
    return FULFILLED


# ---------- 购买注册（P6） ----------

class AccountExists(FulfillError):
    """该 tg 已有 Emby 账户，注册订单无法开通，需人工处理（改续期或退款）。"""


# paid_register_precheck / complete_paid_register 的结果
REG_OK = "ok"                    # 预检通过
REG_DONE = "registered"          # 已写入 emby 表并把订单改为 fulfilled
REG_ALREADY = "already"          # 订单已 fulfilled
REG_ORDER_INVALID = "order_invalid"  # 订单不存在、不属于该用户、不是 register 或状态不是 paid/fulfilled
REG_NO_USER = "no_user"          # emby 表没有该 tg（未 /start）
REG_HAS_ACCOUNT = "has_account"  # 该 tg 已有 Emby 账户


# 该用户最早付款、尚未开通的注册订单（面板「继续开通」用）；没有返回 None。
def get_open_register_order(tg: int) -> Optional[PayOrder]:
    orders = sql_order.get_paid_orders(tg, KIND_REGISTER)
    return orders[0] if orders else None


def _check_register(order: Optional[PayOrder], tg: int, user: Optional[Emby]) -> str:
    if order is None or order.tg != tg or order.kind != KIND_REGISTER:
        return REG_ORDER_INVALID
    if order.status == STATUS_FULFILLED:
        return REG_ALREADY
    if order.status != STATUS_PAID:
        return REG_ORDER_INVALID
    if user is None:
        return REG_NO_USER
    if user.embyid:
        return REG_HAS_ACCOUNT
    return REG_OK


# 建号前的不加锁预检。返回 (结果, 订单快照)；结果为 REG_OK 才继续建号。
def paid_register_precheck(out_trade_no: str, tg: int) -> Tuple[str, Optional[PayOrder]]:
    order, user = _preview(out_trade_no)
    if order is not None and order.tg != tg:
        user = None
    return _check_register(order, tg, user), order


# Emby 建号成功后在一个事务里落库并把订单改为 fulfilled。返回 REG_DONE 或拒绝原因（已回滚，调用方需删除刚建的 Emby 账户）。
# 字段：embyid/name/pwd2、lv='b'、cr=现在、ex=建号时算出的到期时间（现在 + 订单天数）；us 不动（付费注册不消耗资格）。
# P7（老板 2026-12-10 决定）：付费注册不保存用户自设的 Emby 密码，emby.pwd 写 None（所以本函数不接收密码）；
# 密码只在开号成功消息里发给用户一次。其他注册方式和老数据不变。
def complete_paid_register(out_trade_no: str, tg: int, embyid: str, name: str, pwd2: str,
                           ex: datetime, now: Optional[datetime] = None) -> str:
    with Session() as session:
        try:
            order = sql_order.get_order_for_update(session, out_trade_no)
            user = None
            if order is not None and order.tg == tg:
                user = session.query(Emby).filter(Emby.tg == tg).with_for_update().first()
            result = _check_register(order, tg, user)
            if result != REG_OK:
                session.rollback()
                return result
            user.embyid = embyid
            user.name = name
            user.pwd = None
            user.pwd2 = pwd2
            user.lv = 'b'
            user.cr = now or datetime.now()
            user.ex = ex
            if not sql_order.mark_order_fulfilled(out_trade_no, session=session):
                raise FulfillError("订单状态迁移 paid -> fulfilled 失败")
            session.commit()
            return REG_DONE
        except Exception:
            session.rollback()
            raise


# verify_paid_register 的结果（P7）
VERIFY_COMMITTED = "committed"          # 订单已 fulfilled 且 emby 行的 embyid 就是刚建的账户：已落库
VERIFY_NOT_COMMITTED = "not_committed"  # 读到了数据，但不是上面的情况：没有落库（或被别的执行者抢先），可以删除刚建的账户
VERIFY_UNKNOWN = "unknown"              # 重新读取也失败：无法确认，不能删除


# complete_paid_register 抛异常时（例如提交后、返回前连接断开）用新连接重新读取，判断这次建的 Emby 账户是否已经落库。
def verify_paid_register(out_trade_no: str, tg: int, embyid: str) -> str:
    try:
        with Session() as session:
            order = session.get(PayOrder, out_trade_no)
            user = session.get(Emby, tg)
            if (order is not None and order.tg == tg and order.status == STATUS_FULFILLED
                    and user is not None and user.embyid == embyid):
                return VERIFY_COMMITTED
            return VERIFY_NOT_COMMITTED
    except Exception as e:  # noqa: BLE001
        LOGGER.error(f"【付费注册】重新读取落库结果失败 out_trade_no={log_safe(out_trade_no)} tg={tg}: {type(e).__name__}")
        return VERIFY_UNKNOWN


def _max_fulfill_attempts() -> int:
    from bot.payments.reconcile import MAX_FULFILL_ATTEMPTS  # 延迟导入，避免循环依赖
    return MAX_FULFILL_ATTEMPTS


# kind=register 的开通钩子：不能自动建号，只私聊提示用户输入开通信息并设置待输入状态，返回 FULFILL_AWAITING_INPUT。
# handle_paid 首次调用时发「付款成功，请设置账户」；补偿重试时发「提醒」；重试次数已到上限时不再提醒（对账会发转人工通知）。
# 订单已 fulfilled 返回 ALREADY；不是 paid 返回 SKIPPED；用户已有 Emby 账户抛 AccountExists（只在第一次私聊说明）。
async def fulfill_register(order: PayOrder) -> str:
    from bot.payments import register_flow
    no = order.out_trade_no
    current, user = await asyncio.to_thread(_preview, no)
    if current is None:
        LOGGER.warning(f"注册开通：订单不存在 out_trade_no={log_safe(no)}")
        return SKIPPED
    if current.status == STATUS_FULFILLED:
        return ALREADY
    if current.status != STATUS_PAID:
        LOGGER.warning(f"注册开通：订单状态为 {current.status}，跳过 out_trade_no={log_safe(no)}")
        return SKIPPED
    attempts = current.fulfill_attempts or 0
    if user is not None and user.embyid:
        if attempts == 0:
            await service.send_user_message(current.tg, register_flow.has_account_text(current),
                                            what=f"注册订单已有账户 {log_safe(no)}")
        raise AccountExists(f"用户 {current.tg} 已有 Emby 账户，注册订单需人工处理")
    register_flow.pending_inputs.set(current.tg, no)
    if attempts < _max_fulfill_attempts():
        await service.send_user_message(current.tg, register_flow.input_prompt_text(current, reminder=attempts > 0),
                                        what=f"注册开通提示 {log_safe(no)}")
    return service.FULFILL_AWAITING_INPUT


# 把本模块的开通钩子注册到订单服务。由 bot/scheduler/pay_reconcile.py 在启动时调用；重复调用无副作用。
def install_fulfillers() -> None:
    service.register_fulfiller(KIND_RENEW, fulfill_renew)
    service.register_fulfiller(KIND_REGISTER, fulfill_register)
