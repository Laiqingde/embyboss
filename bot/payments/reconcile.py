"""
定时对账与订单过期（P4）。调度注册在 bot/scheduler/pay_reconcile.py，这里只放可单测的逻辑。

为什么要对账：易支付的异步回调不保证送达（反向代理故障、服务重启、网关重推次数用尽），只靠回调会出现「用户付了钱、订单一直 pending」。
对账每轮对 pending 订单和过期不久的 expired 订单逐个查单，确认已付时走 service.confirm_by_query → handle_paid(source=reconcile)，
复用 P3 的行锁、幂等、到账通知和开通钩子，不另写状态变更。

过期：pending 超过 pay.order_expire_minutes 的订单，先查一次单确认未付才置为 expired；查单失败（网络、网关报错）本轮不过期，
避免把刚付的单过期。即使在「查单未付」和「置为 expired」之间用户恰好付款，回调或下一轮对账也会走 expired -> paid，不丢单。

过期窗口：expired 订单在过期后 EXPIRED_LOOKBACK_HOURS 小时内继续查单，用于捕获超时后才付款（扫码页未关闭）的情况。

查单退避（P5）：pending 订单每轮都查；expired 订单按过期时长退避（EXPIRED_QUERY_BACKOFF：过期 1 小时内每 2 分钟、
1–6 小时每 10 分钟、6–24 小时每 30 分钟），用订单上的 last_query_at 判断，在 SQL 里过滤，未到时间的订单不占每轮名额。
一笔一直未付的过期订单一天查单约 96 次（原来约 720 次），减少带 key 请求被网关限流的风险。

已付未开通的补偿重试（P5）：每轮先处理 status=paid、paid_at 超过 FULFILL_RETRY_AFTER_SECONDS 仍未 fulfilled 的订单，
按 kind 重新调用已注册的开通钩子（钩子本身幂等）。每次重试前 fulfill_attempts + 1 并记 last_fulfill_at；
重试间隔指数退避（2、4、8…分钟，上限 60 分钟），累计 MAX_FULFILL_ATTEMPTS 次仍失败就不再自动重试，
记 error 并私聊用户「需人工处理」。没有注册开通钩子的 kind 只记日志跳过、不计次数。

购买注册（P6）：register 订单要用户输入用户名/密码/安全码，不能自动建号。它的开通钩子只发提醒并返回
service.FULFILL_AWAITING_INPUT，这里把它计为一次「提醒」（stats.fulfill_reminded），同样占用重试次数、同样退避；
第 MAX_FULFILL_ATTEMPTS 次仍未开通就记 error、私聊用户「已转人工」（用户之后仍可从面板继续开通）。
用户提交成功后订单变为 fulfilled，不再是补偿候选，提醒自然停止。

单次运行有数量（MAX_ORDERS_PER_RUN、MAX_FULFILL_PER_RUN）和时长（MAX_RUN_SECONDS，补偿与查单共用）上限；
单个订单出错只记日志，继续下一个。同一进程内同一时刻只跑一个实例（模块级标志，加上调度器的 max_instances=1）。
"""
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from bot.sql_helper.sql_order import PayOrder

from bot import LOGGER
from bot.payments import service
from bot.payments.base import PaymentConfigError, PaymentGateway, log_safe
from bot.payments.epay_gateway import EpayGateway
from bot.sql_helper import sql_order
from bot.sql_helper.sql_order import STATUS_PENDING

RECONCILE_INTERVAL_SECONDS = 120
EXPIRED_LOOKBACK_HOURS = 24
MAX_ORDERS_PER_RUN = 50
# 小于调度间隔，保证一轮在下一轮触发前结束；单次查单另有网关超时（epay_gateway.DEFAULT_TIMEOUT）
MAX_RUN_SECONDS = 90
# 调度抖动容差：判断「距上次是否已满 N 分钟」时少算 30 秒，避免因触发时间的毫秒误差错过一整轮
SCHEDULE_GRACE_SECONDS = 30

# expired 订单的查单退避：(过期时长上限, 最小查单间隔)，按时长升序；最后一档的上限等于 EXPIRED_LOOKBACK_HOURS
EXPIRED_QUERY_BACKOFF = (
    (timedelta(hours=1), timedelta(minutes=2)),
    (timedelta(hours=6), timedelta(minutes=10)),
    (timedelta(hours=EXPIRED_LOOKBACK_HOURS), timedelta(minutes=30)),
)

# 已付未开通的补偿重试
FULFILL_RETRY_AFTER_SECONDS = 60      # paid 超过这么久仍未 fulfilled 才补偿（给回调里的首次开通留时间）
MAX_FULFILL_ATTEMPTS = 8              # 补偿重试上限（不含 handle_paid 里的首次开通），约覆盖付款后 3 小时
FULFILL_BACKOFF_BASE_SECONDS = 120    # 第 n 次重试后至少等 base * 2^(n-1) 秒再试
FULFILL_BACKOFF_MAX_SECONDS = 3600
MAX_FULFILL_PER_RUN = 20

_running = False


@dataclass
class ReconcileStats:
    skipped: str = ""      # 非空表示本轮没有执行：disabled / running / config
    checked: int = 0
    paid: int = 0          # 本轮由对账迁移为 paid
    duplicate: int = 0     # 已是 paid/fulfilled（回调先到）
    expired: int = 0
    not_paid: int = 0
    mismatch: int = 0      # 金额或 pid 不符
    errors: int = 0        # 查单失败等
    truncated: bool = False  # 因时长上限提前结束
    fulfill_retried: int = 0  # 本轮补偿重试的订单数
    fulfill_ok: int = 0
    fulfill_failed: int = 0
    fulfill_gave_up: int = 0  # 本轮达到重试上限、转人工的订单数
    fulfill_reminded: int = 0  # 本轮提醒用户输入开通信息的订单数（P6 register）


# 跑一轮对账。gateway/now/clock 供测试注入；返回统计。不抛异常。
async def reconcile_once(gateway: Optional[PaymentGateway] = None, now: Optional[datetime] = None,
                         clock=time.monotonic) -> ReconcileStats:
    global _running
    stats = ReconcileStats()
    pay = service._pay_config()
    if not pay.status:
        stats.skipped = "disabled"
        return stats
    if _running:  # 单线程事件循环里检查并置位之间没有 await，不会竞争
        LOGGER.warning("上一轮支付对账尚未结束，跳过本轮")
        stats.skipped = "running"
        return stats
    _running = True
    try:
        try:
            gateway = gateway or EpayGateway.from_config(pay)
        except PaymentConfigError as e:
            LOGGER.warning(f"支付对账跳过：{log_safe(e, 200)}")
            stats.skipped = "config"
            return stats
        now = now or datetime.now()
        started = clock()
        await _retry_unfulfilled(now, clock, started, stats)
        await _run(gateway, pay, now, clock, started, stats)
    except Exception as e:  # noqa: BLE001  定时任务不能把异常抛给调度器
        LOGGER.error(f"支付对账异常中止: {type(e).__name__}: {log_safe(e, 200)}")
    finally:
        _running = False
    if stats.checked or stats.fulfill_retried:
        LOGGER.info(f"支付对账完成 {stats}")
    return stats


def _grace() -> timedelta:
    return timedelta(seconds=SCHEDULE_GRACE_SECONDS)


# 第 attempts 次补偿重试之后，至少要等多久才能再试。
def fulfill_backoff(attempts: int) -> timedelta:
    seconds = FULFILL_BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0))
    return timedelta(seconds=min(seconds, FULFILL_BACKOFF_MAX_SECONDS))


def _fulfill_due(order: PayOrder, now: datetime) -> bool:
    attempts = order.fulfill_attempts or 0
    if attempts == 0 or order.last_fulfill_at is None:
        return True
    return now - order.last_fulfill_at >= fulfill_backoff(attempts) - _grace()


def gave_up_text(order: PayOrder) -> str:
    return (f"⚠️ 你的订单已付款，但自动开通多次失败\n订单号：{order.out_trade_no}\n"
            f"已转人工处理，请联系管理员并提供订单号。")


def _awaiting_gave_up_text(order: PayOrder) -> str:
    from bot.payments import register_flow
    return register_flow.gave_up_text(order)


async def _retry_unfulfilled(now: datetime, clock, started: float, stats: ReconcileStats) -> None:
    paid_before = now - timedelta(seconds=FULFILL_RETRY_AFTER_SECONDS)
    candidates = [o for o in sql_order.get_unfulfilled_paid_orders(paid_before, MAX_FULFILL_ATTEMPTS)
                  if _fulfill_due(o, now)]
    for order in candidates[:MAX_FULFILL_PER_RUN]:
        if clock() - started > MAX_RUN_SECONDS:
            stats.truncated = True
            LOGGER.warning(f"支付对账超过 {MAX_RUN_SECONDS} 秒，剩余补偿留到下一轮")
            return
        no = order.out_trade_no
        fn = service.get_fulfiller(order.kind)
        if fn is None:
            LOGGER.info(f"已付款订单的 {order.kind} 尚未注册开通钩子，跳过补偿 out_trade_no={log_safe(no)}")
            continue
        attempt = sql_order.record_fulfill_attempt(no, now)
        if attempt is None:  # 已不是 paid（刚被别的执行者开通）或记录失败，本轮不重试
            continue
        stats.fulfill_retried += 1
        try:
            result = await fn(order)
        except Exception as e:  # noqa: BLE001  单个订单失败不影响其他订单
            stats.fulfill_failed += 1
            detail = (f"out_trade_no={log_safe(no)} kind={order.kind} tg={order.tg} attempt={attempt}: "
                      f"{type(e).__name__}: {log_safe(e, 200)}")
            if attempt >= MAX_FULFILL_ATTEMPTS:
                stats.fulfill_gave_up += 1
                LOGGER.error(f"开通补偿重试已达上限 {MAX_FULFILL_ATTEMPTS} 次，需人工处理 {detail}")
                await service.send_user_message(order.tg, gave_up_text(order), what=f"开通失败 {log_safe(no)}")
            else:
                LOGGER.warning(f"开通补偿重试失败，订单保持 paid {detail}")
            continue
        if result == service.FULFILL_AWAITING_INPUT:
            stats.fulfill_reminded += 1
            if attempt >= MAX_FULFILL_ATTEMPTS:
                stats.fulfill_gave_up += 1
                LOGGER.error(f"已付款订单多次提醒仍未提交开通信息，已达上限 {MAX_FULFILL_ATTEMPTS} 次，需人工处理 "
                             f"out_trade_no={log_safe(no)} kind={order.kind} tg={order.tg}")
                await service.send_user_message(order.tg, _awaiting_gave_up_text(order),
                                                what=f"开通提醒转人工 {log_safe(no)}")
            else:
                LOGGER.info(f"已提醒用户提交开通信息 out_trade_no={log_safe(no)} kind={order.kind} attempt={attempt}")
            continue
        stats.fulfill_ok += 1
        LOGGER.info(f"开通补偿重试完成 out_trade_no={log_safe(no)} kind={order.kind} attempt={attempt}")


async def _run(gateway: PaymentGateway, pay, now: datetime, clock, started: float, stats: ReconcileStats) -> None:
    expire_before = now - timedelta(minutes=pay.order_expire_minutes)
    backoff = [(upper, interval - _grace()) for upper, interval in EXPIRED_QUERY_BACKOFF]
    orders = sql_order.get_reconcile_candidates(now - timedelta(hours=EXPIRED_LOOKBACK_HOURS),
                                                limit=MAX_ORDERS_PER_RUN, now=now, expired_backoff=backoff)
    for order in orders:
        if clock() - started > MAX_RUN_SECONDS:
            stats.truncated = True
            LOGGER.warning(f"支付对账超过 {MAX_RUN_SECONDS} 秒，剩余订单留到下一轮")
            break
        stats.checked += 1
        no = order.out_trade_no
        sql_order.touch_last_query(no, now)  # 查单前记录：查单失败也算一次，退避同样生效
        try:
            result = await service.confirm_by_query(no, gateway=gateway)
        except Exception as e:  # noqa: BLE001  单个订单失败不影响其他订单；查单失败本轮不过期
            stats.errors += 1
            # 过期窗口内的订单可能本就没在网关建单成功（下单失败置 expired），查单会一直报错，降为 info 避免刷屏
            log = LOGGER.warning if order.status == STATUS_PENDING else LOGGER.info
            log(f"对账查单失败 out_trade_no={log_safe(no)} status={order.status}: "
                f"{type(e).__name__}: {log_safe(e, 200)}")
            continue
        if result == service.RESULT_PAID:
            stats.paid += 1
            LOGGER.warning(f"对账发现回调未送达的到账，已转为 paid out_trade_no={log_safe(no)}")
        elif result == service.RESULT_DUPLICATE:
            stats.duplicate += 1
        elif result == service.RESULT_NOT_PAID:
            stats.not_paid += 1
            if order.status == STATUS_PENDING and order.created_at < expire_before:
                # 条件 UPDATE（只改 pending）：若此刻回调刚把它改成 paid，这里不会命中
                if sql_order.mark_order_expired(no):
                    stats.expired += 1
                    LOGGER.info(f"订单超时未支付，置为 expired out_trade_no={log_safe(no)}")
        elif result in (service.RESULT_AMOUNT_MISMATCH, service.RESULT_PID_MISMATCH):
            stats.mismatch += 1  # confirm_by_query 已记 warning；不改订单，也不过期，等人工核查
        else:
            stats.errors += 1
            LOGGER.warning(f"对账处理结果异常 out_trade_no={log_safe(no)} result={result}")
