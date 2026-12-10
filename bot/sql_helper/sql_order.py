"""
付费注册/续期订单表 pay_order。

状态机：pending -> paid -> fulfilled，pending -> expired，expired -> paid（超时后才到账，钱已收到不能丢单，P3 起）；
其余迁移一律拒绝（返回 False，不改数据）。
迁移用带当前状态条件的 UPDATE（WHERE out_trade_no=? AND status=?）实现，并发下也只有一方能成功。

带 session 参数的函数：传入 session 时只在该事务里执行、不提交，由调用方（P3 回调处理）负责 commit/rollback；
不传时自行开启 Session 并提交，异常记日志后返回 None/False。
"""
import secrets
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional

from sqlalchemy import BigInteger, Column, DateTime, Integer, Numeric, String, Text, update
from sqlalchemy.exc import IntegrityError

from bot import LOGGER
from bot.payments.pricing import calc_amount
from bot.sql_helper import Base, Session

KIND_REGISTER = "register"
KIND_RENEW = "renew"
ORDER_KINDS = (KIND_REGISTER, KIND_RENEW)

STATUS_PENDING = "pending"
STATUS_PAID = "paid"
STATUS_FULFILLED = "fulfilled"
STATUS_EXPIRED = "expired"
UNFINISHED_STATUSES = (STATUS_PENDING, STATUS_PAID)

# Numeric(10, 2) 能存的上限
_MAX_AMOUNT = Decimal("99999999.99")


class PayOrder(Base):
    __tablename__ = "pay_order"
    out_trade_no = Column(String(64), primary_key=True, autoincrement=False)
    tg = Column(BigInteger, nullable=False, index=True)
    kind = Column(String(16), nullable=False)
    days = Column(Integer, nullable=False)
    unit_price = Column(Numeric(10, 2), nullable=False)
    amount = Column(Numeric(10, 2), nullable=False)
    status = Column(String(16), nullable=False, default=STATUS_PENDING, index=True)
    trade_no = Column(String(64), nullable=True)
    pay_type = Column(String(16), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    paid_at = Column(DateTime, nullable=True)
    fulfilled_at = Column(DateTime, nullable=True)
    expired_at = Column(DateTime, nullable=True)
    notify_raw = Column(Text, nullable=True)

    def __repr__(self):
        return (f"<PayOrder {self.out_trade_no} tg={self.tg} kind={self.kind} days={self.days} "
                f"amount={self.amount} status={self.status}>")


# 生成商户订单号：14 位本地时间戳 + 16 位随机十六进制，共 30 位；不含 tg id，外部无法据此猜出用户。
def gen_out_trade_no() -> str:
    return datetime.now().strftime("%Y%m%d%H%M%S") + secrets.token_hex(8)


# 在给定 session 中新建 pending 订单（不提交）；金额 = days × unit_price（Decimal，ROUND_HALF_UP 保留 2 位）。
def create_order_in_session(session, tg: int, kind: str, days: int, unit_price: Decimal,
                            out_trade_no: Optional[str] = None) -> PayOrder:
    if kind not in ORDER_KINDS:
        raise ValueError(f"未知订单类型: {kind!r}")
    amount = calc_amount(days, unit_price)
    if amount > _MAX_AMOUNT:
        raise ValueError(f"订单金额超出上限: {amount}")
    order = PayOrder(
        out_trade_no=out_trade_no or gen_out_trade_no(),
        tg=tg,
        kind=kind,
        days=days,
        unit_price=Decimal(unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        amount=amount,
        status=STATUS_PENDING,
        created_at=datetime.now(),
    )
    session.add(order)
    session.flush()
    return order


# 新建订单并提交；订单号极小概率撞主键时重试，数据库失败返回 None。参数非法（天数、类型、金额）抛 ValueError/TypeError。
def create_order(tg: int, kind: str, days: int, unit_price: Decimal) -> Optional[PayOrder]:
    for _ in range(3):
        with Session() as session:
            try:
                order = create_order_in_session(session, tg, kind, days, unit_price)
                session.commit()
                return order
            except IntegrityError as e:
                session.rollback()
                LOGGER.warning(f"创建订单主键冲突，重试: {e}")
            except (ValueError, TypeError):
                session.rollback()
                raise
            except Exception as e:
                session.rollback()
                LOGGER.error(f"创建订单失败 tg={tg} kind={kind} days={days}: {e}")
                return None
    return None


def get_order(out_trade_no: str) -> Optional[PayOrder]:
    with Session() as session:
        return session.get(PayOrder, out_trade_no)


# 在调用方事务中以 SELECT ... FOR UPDATE 锁定订单行，供 P3 回调幂等处理使用。
def get_order_for_update(session, out_trade_no: str) -> Optional[PayOrder]:
    return (session.query(PayOrder)
            .filter(PayOrder.out_trade_no == out_trade_no)
            .with_for_update()
            .one_or_none())


# 某用户未完成（pending / paid）的订单，最新在前。
def get_unfinished_orders(tg: int) -> List[PayOrder]:
    with Session() as session:
        return (session.query(PayOrder)
                .filter(PayOrder.tg == tg, PayOrder.status.in_(UNFINISHED_STATUSES))
                .order_by(PayOrder.created_at.desc())
                .all())


# 创建时间早于 now - expire_minutes 仍为 pending 的订单（供定时任务置为 expired）。
def get_timeout_pending_orders(expire_minutes: int, now: Optional[datetime] = None,
                               limit: int = 500) -> List[PayOrder]:
    deadline = (now or datetime.now()) - timedelta(minutes=expire_minutes)
    with Session() as session:
        return (session.query(PayOrder)
                .filter(PayOrder.status == STATUS_PENDING, PayOrder.created_at < deadline)
                .order_by(PayOrder.created_at)
                .limit(limit)
                .all())


# 对账候选（P4）：全部 pending（最早创建的在前），再补 expired_at >= expired_since 的 expired（最近过期的在前），
# 合计不超过 limit。pending 优先：它们既可能丢了回调，也要靠对账判断是否过期。
def get_reconcile_candidates(expired_since: datetime, limit: int = 50) -> List[PayOrder]:
    with Session() as session:
        pending = (session.query(PayOrder)
                   .filter(PayOrder.status == STATUS_PENDING)
                   .order_by(PayOrder.created_at)
                   .limit(limit)
                   .all())
        rest = limit - len(pending)
        expired = []
        if rest > 0:
            expired = (session.query(PayOrder)
                       .filter(PayOrder.status == STATUS_EXPIRED, PayOrder.expired_at >= expired_since)
                       .order_by(PayOrder.expired_at.desc())
                       .limit(rest)
                       .all())
        return pending + expired


# 条件 UPDATE：仅当当前状态为 from_status 时改为 to_status，返回是否命中 1 行。
def _transition(session, out_trade_no: str, from_status: str, to_status: str, **values) -> bool:
    result = session.execute(
        update(PayOrder)
        .where(PayOrder.out_trade_no == out_trade_no, PayOrder.status == from_status)
        .values(status=to_status, **values)
    )
    return result.rowcount == 1


def _run_transition(session, out_trade_no: str, from_status: str, to_status: str, **values) -> bool:
    if session is not None:
        return _transition(session, out_trade_no, from_status, to_status, **values)
    with Session() as own:
        try:
            ok = _transition(own, out_trade_no, from_status, to_status, **values)
            if ok:
                own.commit()
            else:
                own.rollback()
            return ok
        except Exception as e:
            own.rollback()
            LOGGER.error(f"订单 {out_trade_no} 状态 {from_status}->{to_status} 失败: {e}")
            return False


# pending -> paid，记录网关订单号、支付方式和（已脱敏的）原始回调参数。
def mark_order_paid(out_trade_no: str, trade_no: Optional[str] = None, pay_type: Optional[str] = None,
                    notify_raw: Optional[str] = None, paid_at: Optional[datetime] = None, session=None) -> bool:
    return _run_transition(session, out_trade_no, STATUS_PENDING, STATUS_PAID,
                           trade_no=trade_no, pay_type=pay_type, notify_raw=notify_raw,
                           paid_at=paid_at or datetime.now())


# expired -> paid：订单超时置为 expired 后网关才确认到账。钱已收到，必须转为 paid 以便开通，由调用方记 warning。
def mark_expired_order_paid(out_trade_no: str, trade_no: Optional[str] = None, pay_type: Optional[str] = None,
                            notify_raw: Optional[str] = None, paid_at: Optional[datetime] = None,
                            session=None) -> bool:
    return _run_transition(session, out_trade_no, STATUS_EXPIRED, STATUS_PAID,
                           trade_no=trade_no, pay_type=pay_type, notify_raw=notify_raw,
                           paid_at=paid_at or datetime.now())


# paid -> fulfilled（已给用户开通/续期）。
def mark_order_fulfilled(out_trade_no: str, fulfilled_at: Optional[datetime] = None, session=None) -> bool:
    return _run_transition(session, out_trade_no, STATUS_PAID, STATUS_FULFILLED,
                           fulfilled_at=fulfilled_at or datetime.now())


# pending -> expired（超时未支付）。
def mark_order_expired(out_trade_no: str, expired_at: Optional[datetime] = None, session=None) -> bool:
    return _run_transition(session, out_trade_no, STATUS_PENDING, STATUS_EXPIRED,
                           expired_at=expired_at or datetime.now())
