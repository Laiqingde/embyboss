# CHANGELOG

本文件记录 Laiqingde/embyboss（Sakura_embyboss 的 fork）的变更与结论，最新条目在最上方。

## 2026-12-09

> 「付费购买注册和续期」功能 8 阶段计划的第 0 阶段（P0 准备阶段）。本阶段不涉及任何支付业务代码，只为后续阶段清理环境。状态：已提交至分支 `feat/pay-p0-prep`，等待 PR 合并，尚未部署。

### 配置

- **涉及文件**：`bot/schemas/schemas.py`（`class AutoUpdate`）、`config_example.json`（`auto_update` 段）
- `auto_update.status` 默认值由 `true` 改为 `false`，`auto_update.git_repo` 默认值由 `berry8838/Sakura_embyboss` 改为 `Laiqingde/embyboss`。
- 原因：本 fork 后续会持续加入付费功能代码。若自动更新开启，每天 12:30 的定时任务会对本地仓库执行 `git pull`（`force` 时为 `git reset --hard origin/master`）并重启 Bot，可能覆盖或打乱本 fork 的部署；同时上游仓库名作为默认值会让更新检测对比错误的仓库。
- 注意：只影响新部署或 `config.json` 中未写 `auto_update` 字段的实例；已有 `config.json` 中显式写了 `auto_update` 的实例需要手动修改或在面板中关闭。

### 新增

- **涉及文件**：`requirements.txt`
- 新增依赖 `qrcode~=7.4.2`，供后续阶段生成支付二维码（PNG 渲染依赖项目已有的 `Pillow~=10.3.0`）。`Dockerfile` 通过 `pip install -r requirements.txt` 安装依赖，无需另外修改。
- `requirements.txt` 原为 UTF-16 LE（带 BOM）编码，本次保持原编码追加，因此 `git diff` 会显示为二进制变更。

### 配置

- **涉及文件**：`.gitignore`
- 新增忽略 `.venv/` 和 `tmp/`（本地 uv 虚拟环境与临时文件目录），避免误提交。

### 调查结论

- **auto_update 代码路径**（`bot/modules/panel/sched_panel.py` 的 `update_bot`）：定时任务入口第一行为 `if not auto_update.status and not manual: return`，已从代码确认 `status=false` 时定时任务不会拉取代码。
- 但管理员命令 `/update_bot` 以 `manual=True` 调用，会**绕过** `status` 开关，照常执行 `git fetch/pull` 并重启。
- `git_repo` 只用于请求 GitHub API 获取最新 commit；实际拉取的是本地仓库的 `origin` 远程，且 `force` 分支硬编码了 `origin/master`。即 `git_repo` 与 `origin` 不一致时，检测与拉取的仓库会不同。
- 其他硬编码的上游仓库名（本阶段不修改）：`sched_panel.py` 中失败提示文案 `berry8838/Sakura_embyboss`、`README.md` 的徽章与文档链接、`docker-compose.yml` 的挂载路径 `/root/Sakura_embyboss/db`。
- 既有问题：`config_example.json` 中 `owner`、`group` 等使用 `xxxxxxx` 占位，本身不是合法 JSON（master 上即如此），不能直接 `json.load`。

### 验证

- 环境：`uv venv --python 3.10 .venv`（与 Dockerfile 的 Python 3.10 对齐）。Windows 上 `uvloop` 不支持构建（`RuntimeError: uvloop does not support Windows`），因此本地以去掉 `uvloop` 的副本安装，其余依赖全部安装成功（含 `qrcode==7.4.2`、`pillow==10.3.0`）。
- 直接 `import bot.schemas.schemas` 会先执行 `bot/__init__.py`（读取 `config.json`、创建 Pyrogram Client），无法在无配置环境下导入；改为按文件路径单独加载 schemas 模块，`AutoUpdate()` 输出 `status=False git_repo='Laiqingde/embyboss' commit_sha=None up_description=None`。
- `qrcode.make('weixin://x')` 生成 290×290 的 PIL 图片，保存为 PNG 后可被 Pillow 重新打开。
- 用 pip 自身的解析器读取 UTF-16 的 `requirements.txt`，共解析出 26 条依赖，最后一条为 `qrcode~=7.4.2`。
- 回滚方式：revert 本次提交即可，不涉及数据迁移。
