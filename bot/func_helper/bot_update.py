"""
Bot 代码更新（/update_bot 与 12:30 的定时自动更新）的纯逻辑（P7），不依赖 Pyrogram，便于单测。处理器在 bot/modules/panel/sched_panel.py。

规则：
- auto_update.status 关闭时，手动 /update_bot 也拒绝执行，提示先在 /config 打开「自动更新bot」。
  为什么：fork 上有本地改动，开关关闭表示「不要拉上游代码」，原实现的手动命令绕过了开关。
- 拉取的远端一律用配置里的 git_repo（https://github.com/{git_repo}.git 的默认分支），不再依赖本地 origin 指向哪里；
  git_repo 只允许 owner/repo 形式（命令经 shell 执行，必须防注入）。
- 普通更新只做 fast-forward（git merge --ff-only），本地有分叉时失败、不覆盖；只有 force 才 git reset --hard，
  会丢弃本地所有改动，执行前的确认文案写明这一点。
- 任何 git 命令失败都停止，不安装依赖、不重启。
"""
import re
from typing import List, Optional

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

CB_CONFIRM_PREFIX = "updbot_ok-"   # updbot_ok-0（普通）/ updbot_ok-1（force）
CB_CANCEL = "updbot_no"


def valid_repo(git_repo: Optional[str]) -> bool:
    return bool(git_repo) and bool(REPO_RE.match(git_repo)) and ".." not in git_repo


def repo_url(git_repo: str) -> str:
    if not valid_repo(git_repo):
        raise ValueError(f"git_repo 格式不正确：{git_repo!r}")
    return f"https://github.com/{git_repo}.git"


# 手动更新是否可以执行：返回拒绝原因，None 表示可以。
def manual_block_reason(auto_update) -> Optional[str]:
    if not getattr(auto_update, "status", False):
        return ("❎ 自动更新已关闭，/update_bot 不会执行。\n"
                "如确需从上游更新，请先在 /config 打开「自动更新bot」，再执行 /update_bot。")
    if not valid_repo(getattr(auto_update, "git_repo", None)):
        return "⚠️ 配置中的 auto_update.git_repo 格式不正确，应形如 `owner/repo`，请先修改 config.json。"
    return None


def parse_force(args: List[str]) -> bool:
    return any(a.strip().lower() in ("force", "-f", "--force") for a in args)


def confirm_text(git_repo: str, force: bool) -> str:
    head = f"🔄 **确认更新 Bot 代码**\n\n来源：`{repo_url(git_repo)}`（默认分支）\n"
    if force:
        return (head + "模式：**强制（force）**\n\n"
                "⚠️ 将执行 `git reset --hard`，**覆盖本地所有改动**（包括未提交的修改和未推送的本地提交），"
                "然后安装依赖并重启 Bot。此操作不可撤销。\n\n确认要继续吗？")
    return (head + "模式：普通（只做快进合并，本地有分叉时会失败、不覆盖本地改动）\n\n"
            "更新成功后会安装依赖并重启 Bot。确认要继续吗？")


def confirm_callback(force: bool) -> str:
    return f"{CB_CONFIRM_PREFIX}{1 if force else 0}"


def parse_confirm_callback(data: str) -> Optional[bool]:
    if data == f"{CB_CONFIRM_PREFIX}1":
        return True
    if data == f"{CB_CONFIRM_PREFIX}0":
        return False
    return None


# 更新要执行的 git 命令（按顺序，任一失败即停止）。
def git_commands(git_repo: str, force: bool) -> List[str]:
    url = repo_url(git_repo)
    merge = "git reset --hard FETCH_HEAD" if force else "git merge --ff-only FETCH_HEAD"
    return [f"git fetch {url} HEAD", merge]


def failed_text(step: str, output: str) -> str:
    tail = (output or "").strip()[-500:]
    return f"【AutoUpdate_Bot】失败：`{step}` 执行出错，已停止（未安装依赖、未重启）。\n{tail}"
