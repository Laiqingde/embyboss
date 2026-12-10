"""
定时对账与订单过期（P4）。调度注册在 bot/scheduler/pay_reconcile.py，这里只放可单测的逻辑。

为什么要对账：易支付的异步回调不保证送达（反向代理故障、服务重启、网关重推次数用尽），只靠回调会出现「用户付了钱、订单一直 pending」。
对账每轮对 pending 订单和过期不久的 expired 订单逐个查单，确认已付时走 service.confirm_by_query → handle_paid(source=reconcile)，
复用 P3 的行锁、幂等、到账通知和开通钩子，不另写状态变更。

过期：pending 超过 pay.order_expire_minutes 的订单，先查一次单确认未付才置为 expired；查单失败（网络、网关报错）本轮不过期，
避免把刚付的单过期。即使在「查单未付」和「置为 expired」之间用户恰好付款，回调或下一轮对账也会走 expired -> paid，不丢单。

过期窗口：expired 订单在过期后 EXPIRED_LOOKBACK_HOURS 小时内继续查单，用于捕获超时后才付款（扫码页未关闭）的情况。

单次运行有数量（MAX_ORDERS_PER_RUN）和时长（MAX_RUN_SECONDS）上限；单个订单出错只记日志，继续下一个。
同一进程内同一时刻只跑一个实例（模块级标志，加上调度器的 max_instances=1）。
"""
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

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
        await _run(gateway, pay, now or datetime.now(), clock, stats)
    except Exception as e:  # noqa: BLE001  定时任务不能把异常抛给调度器
        LOGGER.error(f"支付对账异常中止: {type(e).__name__}: {log_safe(e, 200)}")
    finally:
        _running = False
    if stats.checked:
        LOGGER.info(f"支付对账完成 {stats}")
    return stats


async def _run(gateway: PaymentGateway, pay, now: datetime, clock, stats: ReconcileStats) -> None:
    started = clock()
    expire_before = now - timedelta(minutes=pay.order_expire_minutes)
    orders = sql_order.get_reconcile_candidates(now - timedelta(hours=EXPIRED_LOOKBACK_HOURS),
                                                limit=MAX_ORDERS_PER_RUN)
    for order in orders:
        if clock() - started > MAX_RUN_SECONDS:
            stats.truncated = True
            LOGGER.warning(f"支付对账超过 {MAX_RUN_SECONDS} 秒，剩余订单留到下一轮")
            break
        stats.checked += 1
        no = order.out_trade_no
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
