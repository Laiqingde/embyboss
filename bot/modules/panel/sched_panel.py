import asyncio
import os

import requests
from pyrogram import filters
from pyrogram.types import Message

from bot import bot, sakura_b, schedall, save_config, prefixes, _open, owner, LOGGER, auto_update, group
from bot.func_helper import bot_update
from bot.func_helper.filters import admins_on_filter, user_in_group_on_filter
from bot.func_helper.fix_bottons import sched_buttons, plays_list_button
from bot.func_helper.msg_utils import callAnswer, editMessage, deleteMessage, warmup_peer_cache
from bot.func_helper.scheduler import scheduler
from pyromod.helpers import ikb
from bot.scheduler import *


# 初始化命令 开机检查重启
loop = asyncio.get_event_loop()
loop.call_later(5, lambda: loop.create_task(BotCommands.set_commands(client=bot)))
loop.call_later(5, lambda: loop.create_task(check_restart()))
loop.call_later(8, lambda: loop.create_task(warmup_peer_cache()))

# 启动定时任务
auto_backup_db = DbBackupUtils.auto_backup_db
user_plays_rank = Uplaysinfo.user_plays_rank
check_low_activity = Uplaysinfo.check_low_activity

async def user_day_plays(): await user_plays_rank(1)


async def user_week_plays(): await user_plays_rank(7)


# 写优雅点
# 字典，method相应的操作函数
action_dict = {
    "dayrank": day_ranks,
    "weekrank": week_ranks,
    "dayplayrank": user_day_plays,
    "weekplayrank": user_week_plays,
    "check_ex": check_expired,
    "low_activity": check_low_activity,
    "backup_db": auto_backup_db,
    "partition_check": check_partition_access,
}

# 字典，对应的操作函数的参数和id
args_dict = {
    "dayrank": {'hour': 18, 'minute': 30, 'id': 'day_ranks'},
    "weekrank": {'day_of_week': "sun", 'hour': 23, 'minute': 59, 'id': 'week_ranks'},
    "dayplayrank": {'hour': 23, 'minute': 0, 'id': 'user_day_plays'},
    "weekplayrank": {'day_of_week': "sun", 'hour': 23, 'minute': 0, 'id': 'user_week_plays'},
    "check_ex": {'hour': 1, 'minute': 30, 'id': 'check_expired'},
    "low_activity": {'hour': 8, 'minute': 30, 'id': 'check_low_activity'},
    "backup_db": {'hour': 2, 'minute': 30, 'id': 'backup_db'},
    "partition_check": {'minute': '*/10', 'id': 'partition_check'},
}


def set_all_sche():
    for key, value in action_dict.items():
        if getattr(schedall, key):
            action = action_dict[key]
            args = args_dict[key]
            scheduler.add_job(action, 'cron', **args)


set_all_sche()


async def sched_panel(_, msg):
    # await deleteMessage(msg)
    await editMessage(msg,
                      text=f'🎮 **管理定时任务面板**\n\n',
                      buttons=sched_buttons())


@bot.on_callback_query(filters.regex('sched') & admins_on_filter)
async def sched_change_policy(_, call):
    try:
        method = call.data.split('-')[1]
        # 根据method的值来添加或移除相应的任务
        action = action_dict[method]
        args = args_dict[method]
        if getattr(schedall, method):
            scheduler.remove_job(job_id=args['id'], jobstore='default')
        else:
            scheduler.add_job(action, 'cron', **args)
        setattr(schedall, method, not getattr(schedall, method))
        save_config()
        await asyncio.gather(callAnswer(call, f'⭕️ {method} 更改成功'), sched_panel(_, call.message))
    except IndexError:
        await sched_panel(_, call.message)


@bot.on_message(filters.command('check_ex', prefixes) & admins_on_filter)
async def check_ex_admin(_, msg):
    await deleteMessage(msg)
    confirm = False
    try:
        confirm = msg.command[1]
    except:
        pass
    if confirm == 'true':
        send = await msg.reply("🍥 正在运行 【到期检测】。。。")
        await asyncio.gather(check_expired(), send.edit("✅ 【到期检测结束】"))
    else:
        await msg.reply("🔔 请输入 `/check_ex true` 确认运行")


# bot数据库手动备份
@bot.on_message(filters.command('backup_db', prefixes) & filters.user(owner))
async def manual_backup_db(_, msg):
    await asyncio.gather(deleteMessage(msg), auto_backup_db())


@bot.on_message(filters.command('days_ranks', prefixes) & admins_on_filter)
async def day_r_ranks(_, msg):
    await asyncio.gather(msg.delete(), day_ranks(pin_mode=False))


@bot.on_message(filters.command('week_ranks', prefixes) & admins_on_filter)
async def week_r_ranks(_, msg):
    await asyncio.gather(msg.delete(), week_ranks(pin_mode=False))


@bot.on_message(filters.command('low_activity', prefixes) & admins_on_filter)
async def run_low_ac(_, msg):
    await deleteMessage(msg)
    confirm = False
    try:
        confirm = msg.command[1]
    except:
        pass
    if confirm == 'true':
        send = await msg.reply("⭕ 不活跃检测运行ing···")
        await asyncio.gather(check_low_activity(), send.delete())
    else:
        await msg.reply("🔔 请输入 `/low_activity true` 确认运行")

@bot.on_message(filters.command('uranks', prefixes) & admins_on_filter)
async def shou_dong_uplayrank(_, msg):
    await deleteMessage(msg)
    try:
        days = int(msg.command[1])
        await user_plays_rank(days=days, uplays=False)
    except (IndexError, ValueError):
        await msg.reply(
            f"🔔 请输入 `/uranks 天数`，此运行手动不会影响{sakura_b}的结算（仅定时运行时结算），放心使用。\n"
            f"定时结算状态: {_open.uplays}")
@bot.on_message(filters.command('sync_favorites', prefixes) & admins_on_filter)
async def sync_favorites_admin(_, msg):
    await deleteMessage(msg)
    await msg.reply("⭕ 正在同步用户收藏记录...")
    await sync_favorites()
    await msg.reply("✅ 用户收藏记录同步完成")

@bot.on_message(filters.command('restart', prefixes) & admins_on_filter)
async def restart_bot(_, msg):
    await deleteMessage(msg)
    send = await msg.reply("Restarting，等待几秒钟。")
    schedall.restart_chat_id = send.chat.id
    schedall.restart_msg_id = send.id
    save_config()
    try:
        # some code here
        LOGGER.info("重启")
        os.execl('/bin/systemctl', 'systemctl', 'restart', 'embyboss')  # 用当前进程执行systemctl命令，重启embyboss服务
    except FileNotFoundError:
        exit(1)


@bot.on_callback_query(filters.regex('uranks') & user_in_group_on_filter)
async def page_uplayrank(_, call):
    j, days = map(int, call.data.split(":")[1].split('_'))
    await callAnswer(call, f'将为您翻到第 {j} 页')
    a, b, c = await Uplaysinfo.users_playback_list(days)
    if not a:
        return await callAnswer(call, f'🍥 获取过去{days}天UserPlays失败了嘤嘤嘤 ~ 手动重试', True)
    button = await plays_list_button(b, j, days)
    text = a[j - 1]
    await editMessage(call, text, buttons=button)


from asyncio import create_subprocess_shell

from asyncio.subprocess import PIPE


async def execute(command, pass_error=True):
    """执行"""
    executor = await create_subprocess_shell(
        command, stdout=PIPE, stderr=PIPE, stdin=PIPE
    )

    stdout, stderr = await executor.communicate()
    if pass_error:
        try:
            result = str(stdout.decode().strip()) + str(stderr.decode().strip())
        except UnicodeDecodeError:
            result = str(stdout.decode("gbk").strip()) + str(stderr.decode("gbk").strip())
    else:
        try:
            result = str(stdout.decode().strip())
        except UnicodeDecodeError:
            result = str(stdout.decode("gbk").strip())
    return result


from sys import executable, argv


async def execute_rc(command):
    """执行命令，返回 (退出码, 输出)。"""
    executor = await create_subprocess_shell(command, stdout=PIPE, stderr=PIPE, stdin=PIPE)
    stdout, stderr = await executor.communicate()
    out = b"\n".join(x for x in (stdout.strip(), stderr.strip()) if x)
    try:
        text = out.decode()
    except UnicodeDecodeError:
        text = out.decode("gbk", errors="replace")
    return executor.returncode, text


async def _update_notify(msg, text):
    await bot.send_message(chat_id=group[0], text=text) if not msg else await msg.edit(text)
    LOGGER.info(text)


@scheduler.SCHEDULER.scheduled_job('cron', hour='12', minute='30', id='update_bot')
async def update_bot(force: bool = False, msg: Message = None, manual: bool = False):
    """
    从配置的 git_repo 更新代码（P7 起）：auto_update.status 关闭时定时任务和手动命令都不执行；
    普通模式只快进合并，force 才 reset --hard；git 失败则停止、不重启。规则见 bot/func_helper/bot_update.py。
    """
    if not auto_update.status:
        if manual:
            await _update_notify(msg, bot_update.manual_block_reason(auto_update))
        return
    if not bot_update.valid_repo(auto_update.git_repo):
        return await _update_notify(msg, bot_update.manual_block_reason(auto_update))
    commit_url = f"https://api.github.com/repos/{auto_update.git_repo}/commits?per_page=1"
    try:
        resp = await asyncio.to_thread(requests.get, commit_url, timeout=15)
    except Exception as e:
        return await _update_notify(msg, f'【AutoUpdate_Bot】失败，访问 GitHub API 出错：{type(e).__name__}')
    if resp.status_code != 200:
        return await _update_notify(
            msg, f'【AutoUpdate_Bot】失败，请检查 git_repo 是否正确（当前为 `{auto_update.git_repo}`，'
                 f'形如 `owner/repo`），HTTP {resp.status_code}')
    latest_commit = resp.json()[0]["sha"]
    if latest_commit == auto_update.commit_sha:
        return await _update_notify(msg, "【AutoUpdate_Bot】运行成功，未检测到更新，结束")
    up_description = resp.json()[0]["commit"]["message"]
    for command in bot_update.git_commands(auto_update.git_repo, force):
        code, output = await execute_rc(command)
        if code != 0:
            return await _update_notify(msg, bot_update.failed_text(command, output))
    await execute(f"{executable} -m pip install  -r requirements.txt")
    text = '【AutoUpdate_Bot】运行成功，已更新bot代码。重启bot中...'
    if not msg:
        reply = await bot.send_message(chat_id=group[0], text=text)
        schedall.restart_chat_id = group[0]
        schedall.restart_msg_id = reply.id
    else:
        await msg.edit(text)
    LOGGER.info(text)
    auto_update.commit_sha = latest_commit
    auto_update.up_description = up_description
    save_config()
    os.execl(executable, executable, *argv)


# /update_bot [force]：开关关闭时拒绝；否则先发确认按钮，管理员确认后才执行（P7）。
@bot.on_message(filters.command('update_bot', prefixes) & admins_on_filter)
async def get_update_bot(_, msg: Message):
    await deleteMessage(msg)
    reason = bot_update.manual_block_reason(auto_update)
    if reason:
        return await bot.send_message(chat_id=msg.chat.id, text=reason)
    force = bot_update.parse_force(msg.command[1:])
    await bot.send_message(chat_id=msg.chat.id, text=bot_update.confirm_text(auto_update.git_repo, force),
                           reply_markup=ikb([[('✅ 确认更新', bot_update.confirm_callback(force)),
                                              ('❌ 取消', bot_update.CB_CANCEL)]]))


@bot.on_callback_query(filters.regex(f'^{bot_update.CB_CANCEL}$') & admins_on_filter)
async def cancel_update_bot(_, call):
    await callAnswer(call, '已取消')
    await editMessage(call, '已取消更新。')


@bot.on_callback_query(filters.regex(f'^{bot_update.CB_CONFIRM_PREFIX}[01]$') & admins_on_filter)
async def confirm_update_bot(_, call):
    force = bot_update.parse_confirm_callback(call.data)
    reason = bot_update.manual_block_reason(auto_update)  # 确认期间开关可能被关闭
    if reason:
        await callAnswer(call, '自动更新已关闭', True)
        return await editMessage(call, reason)
    await callAnswer(call, '⏳ 开始更新')
    LOGGER.info(f"【admin】管理员 {call.from_user.id} 确认更新 bot force={force}")
    reply = call.message
    await reply.edit('正在更新bot代码，请稍等。。。')
    schedall.restart_chat_id = reply.chat.id
    schedall.restart_msg_id = reply.id
    save_config()
    await update_bot(force=force, msg=reply, manual=True)
