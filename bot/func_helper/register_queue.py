"""
注册队列：开放注册、注册码注册和（P6）付费注册共用。

付费注册任务（RegisterJob.order_no 非空）与原有任务的区别：
- 入队和处理都跳过注册名额检查（名额已在付款前检查过；钱付了必须能开号），也不检查/扣除注册资格 us；
- Emby 密码用用户自设的 job.password（不自动生成），密码不写日志；P7 起不写 emby.pwd（存 None），只在开号成功消息里
  发给用户一次；
- 建号成功后由 entitlements.complete_paid_register 在订单行锁内写 emby 表并把订单 paid -> fulfilled；
  落库被拒（订单已开通、该 tg 已有账户等）时删除刚建的 Emby 账户，保证一个订单最多一个账户；
- 落库抛异常时结果不明（P7）：数据库可能已提交、只是连接在返回前断开。先用新连接重新读订单和 emby 行
  （entitlements.verify_paid_register）：已落库（订单 fulfilled 且 embyid 是刚建的账户）按成功处理、不删除；
  确认未落库才删除；读也失败就不删除，记 error 转人工（宁可留一个待人工核对的账户，也不能删掉已开通用户的账户）；
- 建号失败时订单保持 paid，私聊失败原因，并重新设置待输入状态，用户可以直接重新提交。
"""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from bot import LOGGER, _open, emby_line, config, schedall
from bot.func_helper.concurrency import get_user_lock
from bot.func_helper.emby import emby
from bot.func_helper.fix_bottons import re_create_ikb
from bot.func_helper.msg_utils import editMessage, sendMessage
from pyromod.helpers import ikb
from bot.func_helper.utils import tem_adduser
from bot.sql_helper.sql_emby import sql_get_emby, sql_update_emby, Emby

@dataclass
class RegisterJob:
    user_id: int
    username: str
    pwd2: str
    stats: bool
    days: int
    status_message: object
    # P6 付费注册：用户自设的 Emby 密码（不进 repr，避免日志/异常里泄露）和订单号；原有注册路径不传
    password: Optional[str] = field(default=None, repr=False)
    order_no: Optional[str] = None

    @property
    def paid(self) -> bool:
        return bool(self.order_no)


class RegisterQueueManager:
    def __init__(self):
        self._queue: asyncio.Queue[RegisterJob] = asyncio.Queue()
        self._workers: list[asyncio.Task] = []
        self._busy_users: set[int] = set()
        self._reserved_slots = 0
        self._lock = asyncio.Lock()
        self._active_jobs = 0

    def _configured_worker_count(self) -> int:
        return max(1, int(getattr(_open, "register_worker_count", 5) or 5))

    def _configured_queue_limit(self) -> int:
        return max(1, int(getattr(_open, "register_queue_limit", 100) or 100))

    def _remaining_slot_count_locked(self) -> int:
        return max(0, int(_open.all_user) - int(_open.tem or 0))

    def _max_waiting_queue_size_locked(self) -> int:
        remaining_after_active = self._remaining_slot_count_locked() - self._active_jobs
        return max(0, min(self._configured_queue_limit(), remaining_after_active))

    async def ensure_started(self):
        async with self._lock:
            self._workers = [task for task in self._workers if not task.done()]
            missing = self._configured_worker_count() - len(self._workers)
            for index in range(missing):
                task = asyncio.create_task(self._worker_loop(index), name=f"register-worker-{index}")
                self._workers.append(task)

    async def is_user_busy(self, user_id: int) -> bool:
        async with self._lock:
            return user_id in self._busy_users

    async def enqueue(self, job: RegisterJob) -> tuple[bool, str, Optional[int]]:
        await self.ensure_started()
        async with self._lock:
            if job.user_id in self._busy_users:
                return False, "duplicate", None
            if job.paid:
                # 付费订单不受名额限制（付款前已检查），只受队列长度上限约束
                if self._queue.qsize() >= self._configured_queue_limit():
                    return False, "queue_full", None
            else:
                current_tem = int(_open.tem or 0)
                if current_tem + self._reserved_slots >= _open.all_user:
                    return False, "slot_full", None
                if self._queue.qsize() >= self._max_waiting_queue_size_locked():
                    return False, "queue_full", None

            ahead = self._active_jobs + self._queue.qsize()
            self._busy_users.add(job.user_id)
            self._reserved_slots += 1
            await self._queue.put(job)
            return True, "queued", ahead + 1

    async def _worker_loop(self, worker_index: int):
        while True:
            job = await self._queue.get()
            async with self._lock:
                self._active_jobs += 1

            try:
                await self._process_job(job)
            except Exception as e:
                LOGGER.exception(f"注册队列worker异常[{worker_index}]: {e}")
                await self._safe_edit(job.status_message, "❌ 注册任务执行异常，请稍后重试。", re_create_ikb)
            finally:
                async with self._lock:
                    self._active_jobs = max(0, self._active_jobs - 1)
                    self._busy_users.discard(job.user_id)
                    self._reserved_slots = max(0, self._reserved_slots - 1)
                self._queue.task_done()

    async def _process_job(self, job: RegisterJob):
        async with get_user_lock(job.user_id):
            if job.paid:
                return await self._process_paid_job(job)
            current = sql_get_emby(tg=job.user_id)
            if not current:
                return await self._safe_edit(job.status_message, "⚠️ 数据库没有你，请重新 /start录入")
            if current.embyid:
                return await self._safe_edit(job.status_message, "💦 你已经有账户啦！请勿重复注册。")
            if not job.stats and int(current.us or 0) <= 0:
                return await self._safe_edit(job.status_message, "🤖 当前没有可用注册资格，请重新领取注册码后再试。")
            if _open.tem >= _open.all_user:
                return await self._safe_edit(
                    job.status_message,
                    f'**🚫 很抱歉，剩余可注册总数({_open.tem})，已达总注册限制({_open.all_user})。**',
                )

            await self._safe_edit(
                job.status_message,
                f'🆗 已进入处理\n\n用户名：**{job.username}**  安全码：**{job.pwd2}** \n\n__正在为您初始化账户，更新用户策略__......',
            )

            data = await emby.emby_create(name=job.username, days=job.days)
            if not data:
                return await self._safe_edit(
                    job.status_message,
                    '**- ❎ 已有此账户名，请重新输入注册\n- ❎ 或检查有无特殊字符\n- ❎ 或emby服务器连接不通，会话已结束！**',
                    re_create_ikb,
                )

            pwd = data[1]
            eid = data[0]
            ex = data[2]

            refreshed = sql_get_emby(tg=job.user_id)
            if not refreshed or refreshed.embyid:
                await self._rollback_created_account(job.user_id, eid, "创建后检测到账户状态已变化")
                return await self._safe_edit(job.status_message, '⚠️ 账户状态已变化，请重新打开面板确认。')

            if job.stats:
                updated = sql_update_emby(
                    Emby.tg == job.user_id,
                    embyid=eid,
                    name=job.username,
                    pwd=pwd,
                    pwd2=job.pwd2,
                    lv='b',
                    cr=datetime.now(),
                    ex=ex,
                )
            else:
                updated = sql_update_emby(
                    Emby.tg == job.user_id,
                    embyid=eid,
                    name=job.username,
                    pwd=pwd,
                    pwd2=job.pwd2,
                    lv='b',
                    cr=datetime.now(),
                    ex=ex,
                    us=0,
                )

            if not updated:
                await self._rollback_created_account(job.user_id, eid, "创建后写入数据库失败")
                return await self._safe_edit(job.status_message, "❌ 账户初始化失败，请稍后重试。")

            tem_adduser()

            if schedall.check_ex:
                ex_text = ex.strftime("%Y-%m-%d %H:%M:%S")
            elif schedall.low_activity:
                ex_text = f'__若{config.activity_check_days}天无观看将封禁__'
            else:
                ex_text = '__无需保号，放心食用__'

            await self._safe_edit(
                job.status_message,
                f'**▎创建用户成功🎉**\n\n'
                f'· 用户名称 | `{job.username}`\n'
                f'· 用户密码 | `{pwd}`\n'
                f'· 安全密码 | `{job.pwd2}`（仅发送一次）\n'
                f'· 到期时间 | `{ex_text}`\n'
                f'· 当前线路：\n'
                f'{emby_line}\n\n'
                f'**·【服务器】 - 查看线路和密码**',
            )

    async def _process_paid_job(self, job: RegisterJob):
        # 延迟导入：payments 模块依赖较少，但保持本模块导入期不变
        from bot.payments import entitlements as ent
        from bot.payments import register_flow
        from bot.payments.base import log_safe

        no = job.order_no
        retry_ikb = ikb([[('📝 继续开通', register_flow.CB_INPUT), ('💫 用户主页', 'members')]])
        result, order = await asyncio.to_thread(ent.paid_register_precheck, no, job.user_id)
        if result != ent.REG_OK:
            return await self._paid_rejected(job, result, order)

        await self._safe_edit(
            job.status_message,
            f'🆗 已进入处理\n\n订单号：`{no}`\n用户名：**{job.username}**\n\n'
            f'__正在为您初始化账户，更新用户策略__......',
        )
        data = await emby.emby_create(name=job.username, days=order.days, password=job.password)
        if not data:
            LOGGER.warning(f"【付费注册】建号失败，订单保持 paid tg={job.user_id} out_trade_no={log_safe(no)}")
            register_flow.pending_inputs.set(job.user_id, no)
            return await self._safe_edit(
                job.status_message,
                f'**❎ 开通失败，订单仍然有效（已付款，尚未开通）**\n\n'
                f'- 可能已有此账户名，或含有特殊字符\n- 或 Emby 服务器连接不通\n\n'
                f'请直接重新发送 `用户名 密码 安全码` 重新提交，或稍后点「📝 继续开通」。\n订单号：`{no}`',
                retry_ikb,
            )
        eid, pwd, ex = data[0], data[1], data[2]
        try:
            done = await asyncio.to_thread(ent.complete_paid_register, no, job.user_id, eid, job.username,
                                           job.pwd2, ex)
        except Exception as e:
            LOGGER.error(f"【付费注册】落库异常，结果不明，重新读取确认 tg={job.user_id} out_trade_no={log_safe(no)}: "
                         f"{type(e).__name__}")
            done = None
        if done is None:
            state = await asyncio.to_thread(ent.verify_paid_register, no, job.user_id, eid)
            if state == ent.VERIFY_COMMITTED:
                LOGGER.warning(f"【付费注册】落库异常但数据已提交，按成功处理 tg={job.user_id} out_trade_no={log_safe(no)}")
                done = ent.REG_DONE
            elif state == ent.VERIFY_UNKNOWN:
                LOGGER.error(f"【付费注册】落库结果无法确认，未删除 Emby 账户，需人工核对 tg={job.user_id} "
                             f"out_trade_no={log_safe(no)} embyid={eid}")
                return await self._safe_edit(
                    job.status_message,
                    f"⚠️ 账户开通结果暂时无法确认，已转人工核对，请勿重复提交。\n"
                    f"请稍后在用户面板查看，或联系管理员并提供订单号：`{no}`")
            else:
                await self._rollback_created_account(job.user_id, eid, "付费注册落库异常且确认未落库")
                register_flow.pending_inputs.set(job.user_id, no)
                return await self._safe_edit(job.status_message,
                                             f"❌ 账户初始化失败，订单仍有效，请稍后重新提交。\n订单号：`{no}`", retry_ikb)
        if done != ent.REG_DONE:
            await self._rollback_created_account(job.user_id, eid, f"付费注册落库未完成 result={done}")
            return await self._paid_rejected(job, done, order)

        tem_adduser()
        register_flow.pending_inputs.pop(job.user_id)
        LOGGER.info(f"【付费注册】tg={job.user_id} out_trade_no={log_safe(no)} name={log_safe(job.username)} "
                    f"embyid={eid} days={order.days} ex={ex}")
        await self._safe_edit(
            job.status_message,
            f'**▎创建用户成功🎉**\n\n'
            f'· 订单号码 | `{no}`\n'
            f'· 用户名称 | `{job.username}`\n'
            f'· 用户密码 | `{pwd}`（仅发送这一次：Bot 不保存付费注册的密码，请自行妥善保管）\n'
            f'· 安全密码 | `{job.pwd2}`（仅发送一次）\n'
            f'· 到期时间 | `{ex.strftime("%Y-%m-%d %H:%M:%S")}`\n'
            f'· 当前线路：\n'
            f'{emby_line}\n\n'
            f'**·【服务器】 - 查看线路和密码**',
        )

    async def _paid_rejected(self, job: RegisterJob, result: str, order):
        from bot.payments import entitlements as ent
        from bot.payments.base import log_safe

        no = job.order_no
        if result == ent.REG_ALREADY:
            text = f"✅ 该订单已开通过账户，无需重复提交。\n订单号：`{no}`"
        elif result == ent.REG_HAS_ACCOUNT:
            LOGGER.error(f"【付费注册】该 tg 已有 Emby 账户，注册订单需人工处理 tg={job.user_id} out_trade_no={log_safe(no)}")
            text = (f"⚠️ 你已经有 Emby 账户，这笔注册订单无法再开通新账户。\n订单号：`{no}`\n"
                    f"已转人工处理，请联系管理员并提供订单号（可改为续期或退款）。")
        elif result == ent.REG_NO_USER:
            text = "⚠️ 数据库没有你，请重新 /start录入后再点「📝 继续开通」。"
        else:
            LOGGER.warning(f"【付费注册】订单不可开通 result={result} tg={job.user_id} out_trade_no={log_safe(no)}")
            text = f"⚠️ 没有找到可开通的已付款注册订单。\n订单号：`{no}`"
        return await self._safe_edit(job.status_message, text)

    async def _safe_edit(self, message, text: str, buttons=None):
        result = await editMessage(message, text, buttons)
        if result is True:
            return True
        return await sendMessage(message, text, buttons=buttons)

    async def _rollback_created_account(self, user_id: int, emby_id: str, reason: str):
        LOGGER.warning(f"注册队列回滚远端账户: tg={user_id}, emby_id={emby_id}, reason={reason}")
        try:
            deleted = await emby.emby_del(emby_id=emby_id)
            if not deleted:
                LOGGER.error(f"注册队列回滚失败: tg={user_id}, emby_id={emby_id}")
        except Exception as e:
            LOGGER.exception(f"注册队列回滚异常: tg={user_id}, emby_id={emby_id}, error={e}")


_register_queue_manager: Optional[RegisterQueueManager] = None


def get_register_queue_manager() -> RegisterQueueManager:
    global _register_queue_manager
    if _register_queue_manager is None:
        _register_queue_manager = RegisterQueueManager()
    return _register_queue_manager
