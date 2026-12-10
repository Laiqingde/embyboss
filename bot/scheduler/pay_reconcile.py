"""
付费订单定时对账（P4）：每 RECONCILE_INTERVAL_SECONDS 秒跑一轮 bot.payments.reconcile.reconcile_once。

任务无条件注册，pay.status 关闭时每轮直接返回，这样运行中打开付费开关无需重启。
max_instances=1 + coalesce=True：上一轮没跑完时不会再起一个实例，积压的触发合并为一次。

P5/P6：同时在这里注册开通钩子（kind=renew 续期；kind=register 提示用户输入开通信息）。本模块在启动时由 sched_panel 经 bot.scheduler 导入，
回调 /pay/notify 与对账运行在同一进程，注册一次即对两条路径都生效。
"""
from bot.func_helper.scheduler import scheduler
from bot.payments.entitlements import install_fulfillers
from bot.payments.reconcile import RECONCILE_INTERVAL_SECONDS, reconcile_once

install_fulfillers()


async def pay_reconcile():
    await reconcile_once()


scheduler.add_job(pay_reconcile, 'interval', seconds=RECONCILE_INTERVAL_SECONDS, id='pay_reconcile',
                  max_instances=1, coalesce=True, replace_existing=True)
