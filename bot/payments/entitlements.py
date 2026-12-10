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
from bot.sql_helper.sql_order import KIND_RENEW, STATUS_FULFILLED, STATUS_PAID, PayOrder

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


# 把本模块的开通钩子注册到订单服务。由 bot/scheduler/pay_reconcile.py 在启动时调用；重复调用无副作用。
def install_fulfillers() -> None:
    service.register_fulfiller(KIND_RENEW, fulfill_renew)
