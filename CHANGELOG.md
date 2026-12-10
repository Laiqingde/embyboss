# CHANGELOG

本文件记录 Laiqingde/embyboss（Sakura_embyboss 的 fork）的变更与结论，最新条目在最上方。

## 2026-12-10（media206：Bot 升级到 7e252c4，payurl 也发二维码上线）

> 老板同意后执行。状态：**已上线**（21:28:36 切换）；本条目在分支 `docs/deploy-206-7e252c4`，待 PR 合并。

### 部署

- **涉及**：media206 的 `/home/embyboss/docker-compose.yml`（仅 `embybot` 的 `image` 一行）、容器 `embybot2`；`docs/deploy-206.md`。
- 为什么：上线 PR #13、#15（大力支付返回 payurl 时也发二维码，二维码只在 `BadRequest` 时换方式重发）。
- 范围核对：`git diff 926110f 7e252c4` 只涉及 `bot/modules/panel/member_panel.py`、`bot/payments/renew_flow.py` 两个业务文件及测试、脚本、文档；无 Alembic 迁移、无 `requirements.txt`/`Dockerfile` 变化、无新配置项。因此本次没有做数据库备份和迁移预演，也没有读取或修改 `config.json`。
- 镜像：测试服务器临时 builder 构建 `laiqingde/embyboss:7e252c4`，构建日志 `exporting config sha256:43fece85…`；tar.gz sha256 `dcab3c5e…30716` 在测试服务器和 media206 两端一致；`docker load` 后镜像 ID 等于构建摘要；容器内 `git rev-parse HEAD` 为 7e252c4。save 包存于 media206 `/home/embyboss-backup-20261210/embyboss-7e252c4.tar.gz`（600）。
- 时机：切换前查 `pay_order`，`pending` 为 0（最近一单 21:17 创建，已 `expired`）。
- 切换：`cp -a docker-compose.yml docker-compose.yml.bak-7e252c4-20261210-212809`（与原文件 `cmp` 一致）；`sed` 只改 `image: laiqingde/embyboss:926110f` → `7e252c4`，`diff` 只有这一行；`docker compose config -q` 通过；`docker compose up -d --no-deps embybot`。`ports` 仍为 `127.0.0.1:8838:8838`。未动 `mysql` 服务、宝塔 nginx。

### 验证

- 容器 `embybot2`：镜像 `laiqingde/embyboss:7e252c4`、`running`、`RestartCount=0`；`mysql57_sakura` 的 `StartedAt` 切换前后都是 `2026-12-10T12:48:07Z`，未重启。
- 启动日志：Alembic 正常（无新迁移）；`Added a job: pay_reconcile with interval trigger ... 'seconds': 120`；`Uvicorn running on http://0.0.0.0:8838`、`Application startup complete`；`————初始化 命令显示 done————`。无 ERROR、无堆栈。
- `curl -s http://127.0.0.1:8838/pay/notify` 返回 400（支付开关打开、验签失败），日志对应一条 `支付回调被拒：验签失败 out_trade_no=''`，即这次 curl 本身。宿主只在 `127.0.0.1:8838` 监听。
- 日志另有一条 `peer 预热失败 (gid=<配置里的 group>): Peer id invalid` 警告，与 `docs/known-issues.md` 已登记的「重建 Bot 容器后 session 丢失」一致，群里有第一条更新后恢复。
- 未在 Telegram 里实际下单验证二维码发送（需要真实用户下单）。

### 回滚

```bash
ssh media206
cd /home/embyboss
cp -a docker-compose.yml.bak-7e252c4-20261210-212809 docker-compose.yml   # image 回到 926110f
docker compose up -d --no-deps embybot
```

数据库与 `config.json` 不用动（本次无迁移、无配置变化）。`laiqingde/embyboss:926110f` 镜像仍在 media206 上。

### 踩坑

- 第一次远程执行切换脚本时，`docker exec -i mysql57_sakura ...` 读走了 `ssh media206 'bash -s' <<EOF` 剩余的 stdin，后续 `sed`、`up` 都没执行（此前另一次因引号转义报错在备份后停止）；两次都只生成/保留了备份文件，compose 未改动，核对后重跑。已写入 `docs/deploy-206.md`。

### 测试服务器（构建用，已清理）

- 只用 `/root/embyboss-build-7e252c4` 和临时 builder `embyboss-tmp-7e252c4`；结束后删除 builder、目录和 builder 拉取的 `moby/buildkit:buildx-stable-1`（构建前该镜像不存在），核对无残留。

## 2026-12-10（media206：MySQL 容器 mysql57_sakura 加固）

> 老板同意后执行。状态：**已在线上完成**（20:48 改密，20:50:40 mysql healthy，20:50:52 Bot 重建）；本条目经 PR #14（分支 `docs/mysql-harden-20261210`）提交，待合并。

### 排查结论（只读，改动前）

- Bot 用 `susu` 连 `mysql:3306`（compose 网络 `embyboss_default`），不经过宿主 13398。
- 13398 无人使用：`ss -tnp` 无连接；`performance_schema.accounts` 自 5 周前启动以来只有 `root@127.0.0.1`（331369 次，与容器内每 10 秒一次的健康检查数量吻合）、`susu@<Bot 容器地址>`（752 次）、`root@localhost`（22 次）和未认证连接 212 次（`Aborted_connects`=185，推断为公网扫描）；没有来自宿主网关或外部 IP 的成功登录。其他容器 inspect、宝塔 vhost/nginx 配置、`/home` 下 yml/json/env 均未引用（`/home/embyboss2` 是未运行的旧项目，用自己的 3318）。
- `root@'%'`、`root@localhost`、`susu` 三者密码相同，并与 `config.json` 的 `db_pwd`、compose 的 `MYSQL_PASSWORD`/`MYSQL_ROOT_PASSWORD`/健康检查明文相同，即 Bot 密码也已明文暴露。
- `skip_name_resolve=ON`：原健康检查 `-h 127.0.0.1` 走 TCP，实际匹配的是 `root@'%'`；删除 `root@'%'` 必须同时把健康检查改为 socket（`-h localhost`）。另：`mysqladmin ping` 认证失败也返回 0，所以 healthy 不能证明密码正确，本次另行用新密码登录验证。

### 变更

- **涉及**：media206 `/home/embyboss/docker-compose.yml`（只改 `mysql` 服务）、`/home/embyboss/config.json`（只改 `db_pwd`）、新建 `/home/embyboss/.env`（600）、`mysql57_sakura` 账号、容器 `mysql57_sakura` 和 `embybot2` 重建。
- 端口：`"13398:3306"` → `"127.0.0.1:13398:3306"`。为什么不删：保留本机/SSH 隧道管理入口（协调方 embyboss 在审阅排查结果后决定）。
- 账号：`ALTER USER root@localhost`、`ALTER USER susu@'%'` 换成两个不同的新密码（206 上 `openssl rand` 生成 32 位，直接写入 `.env`，未回显）；`DROP USER root@'%'`。`susu` 保留 `'%'`（协调方 embyboss 在审阅排查结果后决定，理由见 `docs/known-issues.md`）。
- compose：`MYSQL_ROOT_PASSWORD`、`MYSQL_PASSWORD` 改为 `${...}` 读 `.env`；删除 `MYSQL_ROOT_HOST: "%"`（已有数据目录时只在初始化生效，删除无副作用）；健康检查改为 `MYSQL_PWD="$$MYSQL_ROOT_PASSWORD" mysqladmin ping -h localhost -uroot --silent`，不再含明文。改前确认 compose 原本没有任何 `$` 引用、目录下无 `.env`，所以新 `.env` 不会改变其他取值。
- 重建：`docker compose up -d --no-deps mysql`，healthy 后 `docker compose up -d --no-deps --force-recreate embybot`（embybot 定义未变，需 force-recreate 才会用新配置重连）。其他 24 个容器未重启。

### 验证

- 两个容器 Up，`mysql57_sakura` healthy；健康检查日志 `mysqld is alive`。
- 新 root 密码经 socket 登录 `current_user()=root@localhost`；新 susu 密码登录并可查 `embyboss2.emby`。
- Bot 日志：`数据库迁移完成，当前已升级到最新版本`、API 服务启动、`初始化 命令显示 done`，无数据库错误；`peer 预热失败` 警告与之前两次重建时相同（已登记）。
- 行数与备份一致：Rcode 1956、emby 2912、emby2 44。`mysql.user` 只剩 `root@localhost`、`susu@%`、`mysql.session`、`mysql.sys`。
- 宿主只监听 `127.0.0.1:13398`；从两台外部服务器连 media206 的 13398 均 `Connection refused`，同时对照 SSH 端口能收到 SSH 握手。本机 Windows 测试无效：本机代理对任意端口都假握手（13397、45678 也显示 open），不作为证据。
- 事件：mysql 重建后第一次等待 90 秒未 healthy，脚本按设计停止（Bot 未重建）；查明是启动慢（entrypoint 启动 → 切换用户约 60 秒 → ready 约 90 秒），不是认证失败，继续等待后约 2.5 分钟 healthy。Bot 不可用时间约 20:48–20:51。

### 备份与回滚

- 备份：`/home/embyboss-backup-20261210/mysql-harden/`（700，文件 600）：`docker-compose.yml`、`config.json`（改前原件）、`mysql-user.sql`（`mysqldump mysql user`）、`embyboss2-full.sql`（`--databases embyboss2 --single-transaction --routines --triggers --events`）、`sha256.txt`、`rowcounts-before.txt`、`old-users.sql`（旧账号定义含旧 hash）、`rollback.sql`。
- 回滚：

```bash
ssh media206; cd /home/embyboss; B=/home/embyboss-backup-20261210/mysql-harden
docker exec -i mysql57_sakura sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot' < $B/rollback.sql   # 恢复 root@'%'、旧密码 hash
cp $B/docker-compose.yml docker-compose.yml; cp $B/config.json config.json; mv .env $B/env-after-harden
docker compose up -d --no-deps mysql            # 等 healthy（约 2.5 分钟）
docker compose up -d --no-deps --force-recreate embybot
```

- 注意：此后若用更早的 `config.json` 备份回滚 Bot，需先把 `db_pwd` 换成 `.env` 中 `MYSQL_PASSWORD`（已写入 `docs/deploy-206.md`）。

### 文档

- `docs/deploy-206.md`：布局表新增端口、账号、`.env` 说明；注意事项新增 `.env`、登录方式、mysql 启动耗时、旧 config 备份 `db_pwd` 失效。
- `docs/known-issues.md`：删除「compose 健康检查命令里有明文数据库 root 密码」（已修复）；新增「susu 的 host 仍为 '%'」；新增「部署目录的配置文件和备份曾经所有用户可读（已修复）」，处理过程见下。

### 追加：配置文件权限收紧为 600（同日，加固之后）

- **涉及**：media206 `/home/embyboss/config.json`、`config.json.bak-20261210`、`config.json.bak-codex-20260802-205930`、`config.json.bak-pay-20261210-200703`。
- 为什么：这些文件含 `bot_token`、数据库密码和支付 key 字段，原来是 755，宿主上所有用户都能读。
- 前提核对：`embybot2` 的 `Config.User` 为空，容器内 `id` 和 PID 1（`python3 main.py`）都是 uid 0；`docker info` 的安全选项里没有 userns；`config.json` 以可写 bind mount 挂到 `/app/config.json`。容器内 root 就是宿主 root，所以 600 不影响读写。
- 变更：以上文件 `chmod 600`。Bot 未重启。`docker exec embybot2` 用 Python 读取 `/app/config.json` 成功（55 个键），`os.access(W_OK)` 为 True。改前权限记录在 `/home/embyboss-backup-20261210/mysql-harden/perms-before-chmod.txt`，回滚为 `chmod 755 <文件>`。
- 重启后权限不会回退：`save_config()` 用 `open("config.json", "w")` 原地覆盖写（`bot/schemas/schemas.py:288`），不改变已有文件的权限和 inode（依据代码，未实测重启）。
- 随后（安全复核后补充）把 `docker-compose.yml`、`docker-compose.yml.bak.20260505_130810`、`docker-compose.yml.bak-20261210`、`docker-compose.yml.bak-pay-20261210-200703` 也从 755 改为 600。旧 `.bak` 文件里有加固前的明文密码，这些密码已经失效。compose 文件只由宿主 root 读取，改后 `docker compose config` 正常，两个容器仍在运行，未重启。至此部署目录下 8 个配置文件和备份连同 `.env` 全部是 600，改前权限追加到了同一个 `perms-before-chmod.txt`。
- 范围之外：宿主机上另有一个 mysqld 监听 3306，不属于本项目，本次没有动它。

## 2026-12-10（修复：大力支付返回 payurl 时也发二维码）

> 状态：主体改动经 PR #13 合并（合并的是 76e18db）；评审提出的「只在 BadRequest 时重发图」「重发说明里的链接加反引号」两处修复、补充测试和本条更正在分支 `fix/pay-payurl-qr-followup`，PR 待合并。均未部署。
>
> 更正：此前曾因「payurl 通道打开支付页面报验证失败」暂停本改动，推测与 `clientip=127.0.0.1` 有关、付款不成功。实际情况：2026-12-10 20:47 的那笔注册订单走的就是 payurl 支付页面，20:52 回调到账，已有真实付款成功记录；「验证失败」是付款后页面上的提示，不是付款失败。暂停取消。

### 修改

- **涉及**：`bot/payments/renew_flow.py`（`payment_message`）、`bot/modules/panel/member_panel.py`（`_send_payment`）
- 为什么：下单结果为 `kind=payurl`（支付页面链接，如 `https://y1yun.net/pay/submit/xxx/`）时原来只发「🔗 前往支付」链接按钮，电脑端用户无法用手机扫码。
- `payment_message`：payurl 时 `url` 与 `qr_content` 都填链接，文案改为「请用{支付方式}扫描二维码支付，或点击下方「🔗 前往支付」按钮打开支付页面（电脑上请用手机扫码）」。qrcode、urlscheme 行为不变。
- `_send_payment`（续期、注册共用）：有二维码内容就发二维码图片；payurl 时图片下带「🔗 前往支付」和「❌ 取消订单」两行按钮。只有 Telegram 明确拒绝（`BadRequest`，如链接按钮的 `BUTTON_URL_INVALID`）时才去掉链接按钮、把链接（用反引号包住，避免 Markdown 吃掉链接里的 `_`、`*`）写进说明文字再发一次图；超时、网络错误等其他异常不重发图（图片可能其实已送达，重发会让用户收到两张二维码），直接退回原来的文字链接消息；二维码生成失败同样退回文字消息（链接按钮，再不行给链接原文）。
- 限流复用旧订单时，`service._reuse_or_limit` 用 `pay_order` 里保存的 `pay_kind`/`pay_value` 重建结果，走同一个 `payment_message`/`_send_payment`，因此同样发二维码（`tests/test_pay_payurl_qr.py::test_reused_payurl_order_also_has_qr`）。

### 测试

- 新增 `tests/test_pay_payurl_qr.py`：payurl 消息同时含链接和二维码（续期、注册两种文案）；复用订单同样有二维码；用 ast 取出真实 `_send_payment` 在桩环境执行，覆盖「发图 + 两行按钮」「按钮被拒后链接写进说明重发图」「两次被拒后退回链接消息」「超时等非 BadRequest 异常不重发图、直接退回链接消息」「注册流程（`kind=register`）走发送路径」「二维码生成失败且按钮被拒给链接原文」「qrcode 类型行为不变」。
- 更新 `tests/test_pay_order_limit.py::test_payment_message_kinds` 中 payurl 的断言。
- 全量 `pytest -q`：423 passed（借用 `../pay-owner-only/.venv` 的环境运行，本 worktree 没有 venv）。

## 2026-12-10（生产部署：media206 的 Bot 切换到本 fork master 926110f）

> 老板确认方案后执行。状态：**已上线**（2026-12-10 19:51 切换），等待老板在 Telegram 里 `/start` 冒烟；本条目和部署文档在分支 `docs/deploy-206-20261210`，待 PR 合并。

### 部署

- **涉及**：media206 的 `/home/embyboss/docker-compose.yml`、`/home/embyboss/config.json`、容器 `embybot2`、库 `embyboss2`
- 为什么：线上 Bot 仍是上游 f4c2165（2026-02）的镜像 `jingwei520/sakura_embyboss:latest`，本 fork 的付费功能（P1–P7）、PR #9 等都没有上线；`auto_update` 指向上游仓库，若打开会拉上游代码覆盖本 fork 的改动。
- 镜像：在测试服务器用仓库 `Dockerfile` 构建 `laiqingde/embyboss:926110f`（镜像 ID `sha256:36d36d8e9370…`），经本机中转传到 media206，加载后镜像 ID 与构建摘要一致，容器内 `git rev-parse HEAD` 为 926110f。为什么不在 media206 构建：它访问不了 GitHub、PyPI 官方源和 Docker Hub 官方源。
- `docker-compose.yml`：只把 `embybot` 的 `image` 改为 `laiqingde/embyboss:926110f`。
- `config.json`：新增 `pay` 段（`status=false`，`pid`、`key` 留空，其余为代码默认值）；`auto_update.git_repo` 改为 `Laiqingde/embyboss`，`auto_update.status` 保持 `false`。用新代码的 `Config.load_config()` 校验通过。启动时 `save_config()` 还会补齐上游新增的字段默认值（`client_filter_enabled=false`、`line_filter_*`、`partition_libs={}`、`schedall.partition_check=true`、`open.register_*` 等）。
- 切换：`docker compose up -d --no-deps embybot`，未动 `mysql` 服务；`mysql57_sakura` 的 `StartedAt` 切换前后都是 2026-11-01，未重启。

### 结论

- 预演（media206 上一次性 `mysql:5.7` 容器 + `--internal` 网络 + tmpfs，导入当天 dump，新镜像挂拷贝配置且 bot token 改为无效值，只执行 `import bot.sql_helper`）：迁移 `20260315_01 → 20260315_02 → 20261209_03 → 20261210_04` 全部成功；原 5 张表（Rcode、emby、emby2、emby_favorites、request_records）行数不变、`SHOW CREATE TABLE` 前后无差异、逐行导出的 md5 前后一致；新增 `alembic_version`、`partition_codes`、`partition_grants`、`pay_order` 四张表。
- 线上切换后日志：迁移同样升级到 `20261210_04`；调度器添加 `pay_reconcile`、`check_expired`、`partition_check`；API 服务在 8838 端口启动；`初始化 命令显示 done`（说明已登录 Telegram）；无异常堆栈，容器 `RestartCount=0`。线上库行数与备份时一致，`pay_order` 0 行。
- 日志有一条 `peer 预热失败 (gid=<配置里的 group>): Peer id invalid` 警告：新容器没有旧 session（session 文件不在挂载目录），新 session 里还没有该群的 access_hash；按 `warmup_peer_cache` 的设计，群里有第一条更新后自动写入并恢复。在恢复之前向该群发消息可能失败（推断，未验证）。
- 上游在 f4c2165 之后新增的 `line_report`、`client_filter` webhook 随 API 服务一起上线；它们只在网关 / nginx 主动回调时触发，`client_filter_enabled` 默认关闭，`partition_libs` 为空时分区检查直接返回。判断不会主动改变线上行为（推断，基于代码阅读）。
- 新代码启动会按配置模型回写 `config.json`；预演时用只读挂载会因此报 `Read-only file system`，部署时必须可写挂载（现有 compose 就是可写的）。

### 备份与回滚

- 备份目录 media206 `/home/embyboss-backup-20261210/`（700）：`docker commit` 镜像 `embybot2-backup:20261210`、旧镜像 tag `jingwei520/sakura_embyboss:backup-20261210`、`cp -a` 的部署目录副本、旧 session 文件、`embyboss2-20261210.sql.gz`（81532 字节，`gzip -t` 通过，附 sha256）、行数记录、新镜像 save 包。部署目录里另有 `docker-compose.yml.bak-20261210`、`config.json.bak-20261210`。
- 回滚：两个 `.bak-20261210` 复制回原名后 `docker compose up -d --no-deps embybot`；数据库不用动（旧代码不读新表）。完整命令见 `docs/deploy-206.md`。

### 测试服务器（构建用，已清理）

- 只用 `/root/embyboss-build-20261210` 目录和临时 builder `embyboss-tmp-20261210`（docker-container 驱动，产物直接输出 tar，不进本机镜像库）；结束后删除 builder（连同其中的基础镜像和构建缓存）、目录和 builder 拉取的 `moby/buildkit:buildx-stable-1`。与基线对比：卷相同、共享构建缓存仍为 98 条 / 4.08GB，本次新增的镜像、容器、网络、目录无残留。
- 基线对比还显示 `pay-e2e-*` 容器、`pay-e2e-net` 网络、`/root/pay-e2e*` 文件和 `mysql:5.7`、`emby/embyserver:latest`、`python:3.10-slim` 镜像在记录基线后消失，这是同时段付费联调任务按其流程自行清理的结果（见上一条 CHANGELOG），不是本次操作删除的。

### 文档

- 新增 `docs/deploy-206.md`：服务器目录布局、镜像名、构建方式、升级步骤、本次备份清单和回滚命令。
- `docs/known-issues.md` 登记两项：
  1. media206 的 compose 健康检查命令里有明文数据库 root 密码（本次未改，修改需重建 `mysql57_sakura`）。
  2. media206 重建 Bot 容器后 session 丢失（session 文件不在挂载目录），群 peer 要等群里第一条更新后才恢复。
- `docs/deploy-206.md` 的数据库整体恢复命令改为显式指定库名 `embyboss2`、密码用容器内 `MYSQL_PWD` 传递（不在命令行用 `-p`）。本次 dump 用 `--databases` 导出、自带 `USE`，原命令可用；改动是为了兼容不带 `USE` 的单库 dump，并避免密码进入进程列表。

## 2026-12-10（模拟环境联调工具修正：PR #10 评审问题）

> 修 PR #10（已合并）评审提出的 5 个问题。状态：已提交至分支 `fix/pay-e2e-tooling`，等待 PR 合并。只改测试工具和文档，不改业务代码；未在测试服务器上重跑（验证见下）。

### 修复

- **涉及文件**：`scripts/pay_e2e/run.sh`、`docs/payment.md`
- 基线与文档顺序矛盾：9.2 节要求先把源码上传到 `/root/pay-e2e/src` 再 `baseline`，而基线快照的 `/root` 列表没排除 `pay-e2e`，`down` 删掉目录后 `verify` 必报 FAIL。保留文档顺序（`run.sh` 本就要从 `$BASE/src` 复制出来），改为快照排除 `$BASE` 的目录名，`verify` 另行检查 `$BASE` 已不存在。为什么不改成先 baseline 再上传：`run.sh` 放在源码里，先上传才拿得到脚本。
- `test` 有场景失败也以 0 退出：`scripts/pay_e2e.py` 原来固定 `os._exit(0)`，`run.sh` 的管道末尾又是 `|| true`。现在驱动全部 PASS 退出 0、有 FAIL（含 KEY 检查）退出 1、自身异常退出 2；`run.sh test` 取管道第一段的退出码（`PIPESTATUS[0]`，因为 grep 无匹配也返回非 0），驱动非 0 或 `KEY_SCAN FAIL` 时以 1 退出，并补一行 `DRIVER FAIL`。`verify` 失败时也改为退出 1。
- 密钥出现在宿主机进程列表：`bot_env` 用 `docker exec -e E2E_DB_PWD=... -e E2E_PAY_KEY=...` 传值，MySQL 容器、模拟网关的 `docker run -e`、`mysqladmin -p<密码>`、`emby_init.py` 的密码参数、写回 API key 的 `sed -i`、`KEY_SCAN` 的 `grep -F <key>` 同样把密钥放进了命令行。全部改为：`docker run/exec --env-file` 读 `$BASE` 下按用途拆分的 env 文件（`umask 077` 写入），MySQL 客户端用容器内 `MYSQL_PWD`，`emby_init.py` 从环境变量 `EMBY_ADMIN_PASSWORD` 读密码，API key 用 shell 内建 `printf` 写回，`KEY_SCAN` 用 `grep -f` 从进程替换读模式。
- `PAY_E2E_BASE` 设错会让 `down` 误删：新增 `check_base`，`down` 前只接受 `/root/` 下一级、名字以 `pay-e2e` 开头的目录，否则报错退出，不删除任何东西。

### 修改

- **涉及文件**：`scripts/pay_e2e/run.sh`、`docs/payment.md`
- Emby 镜像从 `emby/embyserver:latest` 锁定为 `emby/embyserver:4.10.3.0`（PR #10 实测通过的版本），避免上游更新后联调结果不可复现。
- **涉及文件**：`scripts/pay_e2e/emby_init.py`：管理员密码改从环境变量 `EMBY_ADMIN_PASSWORD` 读取，不再接受第三个命令行参数。

### 验证（本机 Windows Git Bash，未上测试服务器）

- `bash -n scripts/pay_e2e/run.sh`、`python -m py_compile scripts/pay_e2e.py scripts/pay_e2e/emby_init.py` 通过。
- 用 docker 替身脚本（记录参数、按变量模拟驱动退出码和日志泄露）、把 `/root` 替换为临时目录跑 `run.sh`：驱动 0 / 无泄露 → 退出 0；驱动 1 → 退出 1 并输出 `DRIVER FAIL`；驱动 0 / 日志含 key → `KEY_SCAN FAIL` 退出 1；驱动 2 / 含 key → 退出 1。替身记录的全部 docker 参数中没有出现任何密钥。
- 先建 `$BASE/src` 再 `baseline` → 基线 `/root` 列表不含 `pay-e2e`；未 `down` 时 `verify` 报「残留目录」退出 1；`down` 后 `verify` 输出 `VERIFY PASS` 退出 0。
- `check_base`：`/root/pay-e2e`、`/root/pay-e2e-x` 允许；`/root`、`/tmp/pay-e2e`、`/root/pay-e2e/../etc`、`/root/other`、`/root/pay-e2e/sub` 拒绝。
- `exit_code()` 用 AST 单独取出验证：全 PASS → 0，含 FAIL / KEY FAIL / 空结果 → 1。
- 证据局限：Windows 文件系统不体现 `umask 077`，env 文件权限 600 是按 Linux 行为推断，需在测试服务器上首次运行时用 `ls -l /root/pay-e2e/*.env` 确认；`docker exec --env-file` 需 Docker 18.06 及以上（推断，测试服务器版本未核对）；替身测试不覆盖真实 docker、MySQL 和 Emby，下次在测试服务器联调时会实际走一遍。

## 2026-12-10（付费功能模拟环境端到端联调）

> 老板决定：没有真实商户和测试 Telegram Bot 之前，先在测试服务器上用模拟易支付网关 + 一次性 Emby 联调。状态：已提交至分支 `test/pay-mock-e2e`，等待 PR 合并；只加测试工具、脚本和文档，没有改业务代码，无迁移、无配置项变化。测试服务器上本次建的容器、网络、目录和新拉的镜像已全部删除，与基线对比无残留。

### 新增

- **涉及文件**：`scripts/mock_epay/app.py`、`scripts/mock_epay/requirements.txt`（新增）
- 模拟易支付 V1 网关（FastAPI）：`mapi.php` 下单（验签，返回 `payurl` / `qrcode` / `urlscheme` 可切换）、`api.php?act=order` 查单（可配置是否返回 `pid`、返回错误 `pid`）、测试接口 `/_mock/pay`（标记已付并按协议 GET + MD5 签名回调，可选回调丢失、重复、改金额重签、改金额不重签、错误签名、错误 pid、延迟）。为什么签名独立实现：import 被测代码的 `sign()` 会让两边同错时测试仍通过；独立实现才能交叉验证。
- **涉及文件**：`scripts/pay_e2e.py`、`scripts/pay_e2e/fake_telegram.py`、`scripts/pay_e2e/emby_init.py`、`scripts/pay_e2e/run.sh`（新增）
- 端到端驱动：按 `main.py` 的顺序导入真实 Bot 代码，内置 FastAPI 真实监听在专用 docker 网络内，回调走真实 `/pay/notify`，对账用真实 `reconcile_once` 和 APScheduler 里的 `pay_reconcile` 任务；只有 Telegram 换成替身客户端（替换 Pyrogram Client 实例上的发送/编辑/删除/应答/`ask`，处理器收到真实的 Pyrogram 对象）。为什么不用纯单测替身：要验证 Pyrogram `Message.delete()` / `edit()` / `chat.ask()` 到客户端方法这一段、真实 MySQL 行锁和真实 Emby 接口。预留 `E2E_TELEGRAM=real`（`run.sh realbot`）接真实测试 Bot，未实测。
- Emby 用官方镜像一次性容器，`emby_init.py` 调启动向导 API 建管理员和 API key，无需手工；所以没有改用 Emby API 模拟服务。
- `run.sh`：基线记录、起环境（MySQL 数据放 tmpfs、不映射端口、不 `docker build`、密钥随机生成在服务器目录里）、跑场景、启动导入检查、清理、与基线对比。
- **涉及文件**：`tests/test_mock_epay_sign.py`（新增）：模拟网关签名与 `epay_gateway.sign` / `verify` 交叉验证（3 组参数，含空值、`None`、中文和特殊字符）。

### 修改

- **涉及文件**：`scripts/startup_import_check.py`
- 加上 PR #9 的检查：`pay_settings_panel` / `pay_settings_toggle` / `pay_settings_set` 的过滤器树里直接含 `owner_on_filter`，`pay_settings_owner_only` 已注册且含 `~owner_on_filter`。为什么遍历过滤器树：只看处理器名字无法发现过滤器被改回 `admins_on_filter`。

### 联调结论（测试服务器，2026-12-10）

- 环境：`mysql:5.7`（tmpfs）、`emby/embyserver:latest`（实测 4.10.3.0）、`python:3.10-slim` 装 `requirements.txt` 跑 Bot 和模拟网关，专用网络 `pay-e2e-net`，无端口映射。
- `scripts/pay_e2e.py` 18 个场景 + 消息不含 key 检查共 19 项全部 PASS（完整运行两次都全部通过，第二次加入了 S06 的并发子场景）：S01–S03 三种支付返回的购买续期（过期账户解封、未过期顺延、通知各 1 次、管理员查单显示 pid 与配置一致）；S04 购买注册（名额满拒绝、输入消息被删除、确认只回显用户名、Emby 真实建号、自设密码登录 200、错误密码 401、`emby.pwd` 为空）；S05 回调丢失由调度器对账补单；S06 重复及并发回调只处理一次；S07 金额篡改（重签 → 金额不符 400，不重签 → 验签失败 400），之后对账按正确金额补单；S08 签名错误 400；S09 回调 pid 不符 400、查单 pid 不符对账不改订单；S10 查单不返回 pid；S11/S12 过期后才付款（对账 / 延迟回调）expired → paid；S13 取消订单及取消后仍付款；S14 Emby 不可用时订单保持 paid，恢复后补偿第 2 次成功；S15–S17 开放注册、注册码、续期码回归；S18 签名交叉验证。
- `KEY_SCAN`：Bot 文件日志和进程输出里都没有商户 key。
- 查单不返回 `pid` 的预演（S10）：已付但回调丢失的订单对账每轮记「查单返回 pid 与配置不符」并停在 pending，不会自动补单；此时用户点取消返回「无法确认支付状态」；回调本身不依赖查单的 pid，送达即到账。与 known-issues 的推断一致，真实网关仍需确认是否返回 `pid`。
- 启动导入检查（PR #9 合并后的 master）：`IMPORT_CHECK_RESULT OK`，194 个处理器，P7 处理器无缺失，`owner_only_filters_ok: true`；把 `pay_admin_panel.py` 换回 PR #9 之前的版本时输出 FAIL（反向验证新检查有效）。
- `pytest`（Bot 容器内 Linux，`requirements-dev.txt`）：414 个全部通过。
- 没有发现业务代码问题。观察到原项目代码在 Emby 没有媒体库时每次建号记两条 ERROR 日志（误报，已登记 known-issues）。
- 证据局限：Telegram 是替身，处理器函数被直接调用，没有经过 Pyrogram 过滤器路由和 Telegram 服务器；网关是 HTTP 的模拟实现，回调地址在网关侧改写（模拟反向代理 TLS 终止）；过期和补偿退避用 `reconcile_once(now=未来时间)` 模拟。

### 部署（测试服务器，已清理）

- 只用 `/root/pay-e2e` 目录、`pay-e2e-net` 网络和 `pay-e2e-*` 容器；开始前记录基线，结束后删除容器（含匿名卷）、网络、目录和本次新拉的 `mysql:5.7`、`emby/embyserver:latest`、`python:3.10-slim`（以及原型阶段临时拉的 `curlimages/curl:8.10.1`），`run.sh verify` 输出 `VERIFY PASS`，构建缓存数量与基线相同（未 `docker build`）。其他项目的容器未操作。

## 2026-12-10（支付设置只允许 owner 操作）

> 老板决定：改单价和开关付费只限 owner。状态：已提交至分支 `feat/pay-owner-only-settings`，等待 PR 合并，尚未部署。无数据库迁移、无配置项变化。

### 修改

- **涉及文件**：`bot/func_helper/filters.py`、`bot/modules/panel/pay_admin_panel.py`
- 新增 `owner_on_filter`（`from_user`/`sender_chat` 的 id 等于 `config.owner`；原文件里只有一段注释掉的 `owner_filter`，项目其他 owner 判断都是处理器内手写 `!= owner`，没有可复用的过滤器）。
- 「💳 支付设置」面板入口、付费总开关、单价 / 最少天数 / 最多天数 / 订单有效分钟这三个处理器从 `admins_on_filter` 改为 `owner_on_filter`。为什么：这些操作直接改收费，P7 里所有 admins 都能改，老板要求收紧到 owner。
- 新增 `pay_settings_owner_only`：同一组回调 + `admins_on_filter & ~owner_on_filter`，非 owner 管理员点击时弹出「⛔ 仅 owner 可修改支付设置」。为什么不直接让过滤器挡掉：挡掉后按钮没有任何回应（Telegram 客户端一直转圈），管理员不知道是权限问题。陌生人仍然不命中任何处理器。
- 查单（`/pay_order`、`/pay_orders`、面板「需人工处理订单」「按订单号查询」）、「向网关查单」「重试开通」保持 `admins_on_filter`：它们不改价格和开关，属于运维操作。「重试开通」是否也应限 owner 留给老板决定（见 PR 已知限制）。
- 限制（推断，未在真实 Telegram 上点过）：非 owner 管理员进不了支付设置面板，因此面板里的「需人工处理订单」「按订单号查询」按钮对他们不可达，改用 `/pay_orders`、`/pay_order 订单号`；查单结果上的「返回支付设置」对他们只弹提示。

### 修复

- **涉及文件**：`bot/modules/panel/pay_admin_panel.py`
- 「重试开通」的日志加上订单号（经 `log_safe` 转义），原来只记管理员 id，事后无法对应是哪一笔订单（评审小问题）。
- **涉及文件**：`bot/modules/panel/member_panel.py`
- 付费注册待输入处理器 `pay_register_input`：原来 `handle_register_input` 之后才 `msg.stop_propagation()`，处理中途抛异常时含密码的消息会继续传给后面 group 的处理器（评审追加）。改为 try/except/finally：无论是否出错都停止传播；出错只记异常类型名（异常信息可能带用户输入）。

### 验证

- **涉及文件**：`tests/test_pay_admin.py`、`tests/test_pay_p7_register.py`
- 用真实 `filters.py` 和真实 `pay_admin_panel.py` 注册出的过滤器树：6 种设置回调 owner 恰好命中设置处理器、普通 admin 只命中提示处理器、陌生人不命中；查单类 4 种回调和 `/pay_order`、`/pay_orders` 两个命令 owner 和 admin 都命中、陌生人不命中；`owner_on_filter` 不放行 admin、陌生人和以授权群身份发言；提示处理器只调用一次 `callAnswer(…, True)`；重试开通日志含订单号。
- `pay_register_input`：用 ast 取出 member_panel.py 里的真实函数体（整模块导入需要真实 Client 和数据库），处理出错时仍调用 `stop_propagation`，日志只有异常类型名、不含密码。
- 反向验证：把 `member_panel.py`、`pay_admin_panel.py` 换回 master 版本，上述新测试 10 个失败；恢复后 `pytest` 全部 411 个通过（Windows，uv .venv，Python 3.10，依赖去掉 uvloop）。`scripts/startup_import_check.py` 需要可连的 MySQL，本次未运行。

## 2026-12-10（P7：管理、收尾修复和上线文档）

> 「付费购买注册和续期」8 阶段计划的最后一阶段：`/config` 里的「💳 支付设置」、管理员查单与「需人工处理订单」「重试开通」；P6 评审遗留（`emby_create` 中途失败清理、付费注册开通信息确认、落库结果不明时不误删账户）；评审小问题（用户取消待支付订单、删除多余的 `asyncio` 依赖）；`/update_bot` 修复；付费注册不再保存 Emby 密码（老板决定）；上线文档 `docs/payment.md`。状态：已提交至分支 `feat/pay-p7-admin-docs`，等待 PR 合并，尚未部署；`pay.status` 默认关闭。无数据库迁移、无新增配置项。

### 新增

- **涉及文件**：`bot/payments/admin.py`（新增）、`bot/modules/panel/pay_admin_panel.py`（新增）、`bot/modules/panel/__init__.py`、`bot/func_helper/fix_bottons.py`、`bot/__init__.py`、`bot/sql_helper/sql_order.py`
- 支付设置面板（`/config` →「💳 支付设置」）：可改 `status`、`unit_price`、`min_days`、`max_days`、`order_expire_minutes`，写回走现有 `save_config()`（`Pay` 的序列化器保证 key 以明文写回）。为什么用「当前配置 + 新值重新构造 `Pay`」校验：与启动加载时的校验器完全一致，避免面板写出启动时会被拒绝的组合（如 `min_days > max_days`、单价 3 位小数）。单价额外要求输入本身最多 2 位小数且 > 0（`Decimal("1.234")` 不会被静默四舍五入）；订单有效分钟限 1–1440。保存失败时回滚内存值。key 不显示、不可改，只显示「已配置 / 未配置」。
- 打开付费开关前检查：`gateway_url`（且必须 `https://`）、`pid`、`key`、`notify_domain` 已配置、`api.status` 已开启，缺任何一项拒绝并列出缺什么；关闭不做检查。`gateway_url` 的 HTTPS 要求比任务描述多一项，理由是查单时 key 在 GET 参数里（与文档「gateway_url 必须 HTTPS」一致）。
- 管理员查单：`/pay_order 订单号` 或面板「🔍 按订单号查询」，显示状态、tg、类型、天数、金额、trade_no、创建/支付/开通/过期时间、补偿次数；「🔍 向网关查单」实时查询，显示支付状态、金额与订单是否一致、返回的 `pid` 是否与配置一致，**只读不改订单**（补单仍走回调/对账的金额、pid 校验，避免管理员误操作绕过）。回显只列固定字段，不输出网关原始响应；异常只显示类型名和经 `log_safe` 转义的信息（`PaymentError` 约定不含 key）。
- 需人工处理订单：`/pay_orders` 或面板「🧾 需人工处理订单」，两类各最多 30 笔：(1) 创建超过「有效期 + 10 分钟」仍是 pending；(2) paid 且 `fulfill_attempts >= 8`。第 (1) 类的判定是**推断**：对账会在查单确认未付后把超时 pending 置为 expired，所以停住的基本是金额/pid 不符（对账有意不处理）或查单一直失败；没有新增字段记录不符原因，以免为此加迁移。
- 重试开通：只对第 (2) 类订单显示。先用条件 UPDATE（仍是 paid 且次数 >= 8）把 `fulfill_attempts` 清零、`last_fulfill_at` 置空，再调用该类订单的开通钩子；钩子本身幂等（订单行锁 + 状态检查），与回调、对账并发也只开通一次。仍失败时订单保持 paid，因为次数已清零，补偿任务会按原退避重新自动重试 8 次。
- 权限：以上处理器全部挂现有的 `admins_on_filter`（owner、admins；原有行为里授权群以群身份发言也放行，已登记 known-issues），回调数据用 `pyadm_` 前缀并以 `^` 锚定。新增 BotCommand `pay_order`、`pay_orders`。
- **涉及文件**：`bot/payments/service.py`、`bot/payments/renew_flow.py`、`bot/modules/panel/member_panel.py`
- 用户取消待支付订单（评审小问题 a）：支付链接/二维码消息带「❌ 取消订单」（`paycancel-{订单号}`）。`service.cancel_order`：只能取消自己的订单；先查一次单（`confirm_by_query`）——已付款则走到账流程（复用 `handle_paid` 的幂等、通知和开通钩子）并拒绝取消；查单失败或金额/pid 不符时不取消（宁可等它按时过期，也不关掉可能已付款的订单）；确认未付才用已有的条件 UPDATE `mark_order_expired`（只改 pending）；UPDATE 没命中时以最新状态为准。取消后用户若仍付了款，回调或 24 小时窗口内的对账照常走 `expired → paid`。
- **涉及文件**：`scripts/startup_import_check.py`（新增）
- 启动导入检查脚本：用假配置按 `main.py` 顺序导入全部模块（不调用 `bot.run()`），检查 P7 处理器已注册、迁移版本、开通钩子和定时任务。

### 修复

- **涉及文件**：`bot/func_helper/emby.py`
- `emby_create` 第 1 步 `/Users/New` 成功、后续设置密码或策略失败（返回失败或抛异常）时，删除第 1 步已建的账户（`_cleanup_half_created` → `emby_del`），删除失败记 error「需人工删除」并带 Emby ID。为什么：原来直接返回 False，留下没有密码、策略不对的孤儿账户并占用用户名，用户用同一个名字重试会一直失败。开放注册、注册码、付费注册都调用 `emby_create`，因此都受益；其他行为不变（成功路径请求序列不变，`/Users/New` 失败时不发删除，隐藏媒体库失败仍只记日志不删号）。
- **涉及文件**：`bot/payments/register_flow.py`、`bot/func_helper/pay_register_input.py`、`bot/modules/panel/member_panel.py`
- 付费注册开通信息确认（P6 评审 b）：待输入状态（最长 24 小时）下用户随手发的三段文字原来会被直接当成「用户名 密码 安全码」建号。现在解析成功后只回显用户名（不回显密码和安全码），给「✅ 确认开通 / ✏️ 重新输入」，确认后才进注册队列；原消息仍然收到就删。解析结果（含密码）只放在内存 `pending_confirms`（`PendingConfirms`，5 分钟超时，每次读写先清理超时条目，另用 `loop.call_later` 在超时后主动清理），不写库不写日志；`PendingConfirm.parsed` 不进 repr。每份输入带随机 token，旧消息上的「确认」按钮不能确认之后重新发送的另一份输入；新输入、`/cancel`、「重新输入」都会作废待确认的输入。确认时复查订单（必须仍是同一笔已付款未开通订单）。处理中消息也不再显示安全码。
- **涉及文件**：`bot/func_helper/register_queue.py`、`bot/payments/entitlements.py`
- 付费注册落库结果不明时不误删 Emby 账户（P6 风险 3，协调方追加）：`complete_paid_register` 抛异常时，数据库可能已提交、只是连接在返回前断开，原来一律删除刚建的 Emby 账户，会出现「订单已开通但账户被删」。现在先用新连接重新读取（`verify_paid_register`）：订单 `fulfilled` 且 `emby.embyid` 等于刚建的账户 → 按成功处理、不删除；读到数据但不是这种情况 → 确认未落库，删除并保持 paid 让用户重提；读取也失败 → 不删除，记 error「落库结果无法确认……需人工核对」并提示用户已转人工（已登记 known-issues）。
- **涉及文件**：`bot/func_helper/bot_update.py`（新增）、`bot/modules/panel/sched_panel.py`
- `/update_bot`（老板已同意）：原实现手动命令不看 `auto_update.status`，且固定 `git fetch --all` + `git pull --all`（依赖本地 origin），force 时 `git reset --hard origin/master`；失败提示里写死上游仓库名 `berry8838/Sakura_embyboss`。现在：开关关闭时手动命令也拒绝（提示先在 `/config` 打开）；执行前发确认按钮（`updbot_ok-0/1`），`/update_bot force` 的确认文案明确说明会 `git reset --hard` 覆盖本地所有改动，确认时再查一次开关；拉取来源改为 `https://github.com/<git_repo>.git` 的默认分支（`git fetch <url> HEAD`），普通模式 `git merge --ff-only FETCH_HEAD`，force 为 `git reset --hard FETCH_HEAD`；任一 git 命令非 0 退出即停止，不装依赖、不重启（原来不看退出码）。`git_repo` 只允许 `owner/repo`（命令经 shell 执行，防注入）。查询 GitHub API 改为线程中执行并加 15 秒超时（原来在事件循环里同步阻塞）。

### 修改

- **涉及文件**：`bot/payments/entitlements.py`、`bot/func_helper/register_queue.py`、`scripts/pay_mysql_register_check.py`
- 付费注册不再保存用户自设的 Emby 密码（老板 2026-12-10 决定）：`complete_paid_register` 去掉 `pwd` 参数，`emby.pwd` 写 None；`pwd2` 安全码照旧。开号成功消息把密码发给用户这一次，并提示「Bot 不保存付费注册的密码，请自行妥善保管」。影响：该用户「服务器」面板的密码显示为「空」（`server_panel.py` 原有逻辑），换绑 TG 时提示里显示 `None`、写库不报错（有单测）；忘记密码用重置密码功能。开放注册、注册码等其他方式和已有数据不变。
- **涉及文件**：`requirements.txt`
- 删除多余的 `asyncio~=3.4.3`：asyncio 是 Python 3 标准库；PyPI 上的 asyncio 3.4.3 是给 Python 3.3 用的回移包，Python 3.10 会优先导入标准库，安装它没有作用，只是多一个无用依赖。文件保持 UTF-16 LE 带 BOM、LF 换行，其余 25 行逐字不变（备份在 `tmp/requirements.txt.bak`，未入库）。
- **涉及文件**：`tests/test_pay_register.py`
- P6 用例适配：输入辅助函数 `_input_and_wait` 增加「点确认」一步；付费注册成功用例改为断言 `pwd is None`、成功消息含一次密码。

### 测试

- **涉及文件**：`tests/test_pay_admin.py`（新增 66 个）、`tests/test_pay_p7_register.py`（新增 20 个）
- 支付设置：单价合法/非法（0、负数、3 位小数、科学计数法、超上限等）、天数与有效分钟边界、key/status 不能经面板改、写回 JSON 中 key 为明文、保存失败回滚；开关检查逐项缺失（含 http 网关、空白 notify_domain、api 关闭）、缺项时不保存、关闭不检查。
- 权限：按路径加载真实 `filters.py`，owner/admin 放行、陌生人拒绝；加载真实 `pay_admin_panel.py`（记录型假 bot），断言每个处理器的过滤器树里都有 `admins_on_filter`，用真实 Pyrogram `CallbackQuery` 对象验证陌生人任何回调都不命中、管理员恰好命中一个处理器；面板开关被拒时回显不含 key。
- 查单：详情字段；向网关查单（已付/pid 不符/金额不符、只读不改）；真实 `EpayGateway` + `aioresponses` 模拟异常文本里带 key，回显和全部日志都不含 key。需人工处理列表两类订单的入选与排除。
- 重试开通：钩子看到的次数已清零、成功后再点被拒；非上限订单/pending/fulfilled/不存在不允许且不调用钩子；失败保持 paid、次数为 0、随后对账补偿成功；用真实续期钩子重试两次只加一次天数。
- 取消订单：未付 → expired；查单已付 → 不取消且走到账流程（通知一次）；库里已 paid 不查单直接拒绝；查单失败/金额不符不取消；他人订单、已过期订单；查单与 UPDATE 之间被回调改为 paid 时返回已付款；回调数据往返与 64 字节限制。
- `emby_create`：设密码/设策略失败（自动生成密码与自设密码两种路径）都删除 `U1` 且日志无密码；策略步骤抛异常也删除；删除失败记 error；`/Users/New` 失败不删除；成功路径只有三次 POST。
- 注册确认：回显用户名、不含密码和安全码、未确认不建号、确认后建号且内存清空；重新输入作废且旧按钮无效；新输入替换旧输入；5 分钟超时清除（假时钟）后确认无效、仍可重发；`/cancel` 清除；确认时订单状态变化。
- 落库结果不明：已提交 → 不删除、按成功处理；未提交 → 删除并可重提；复查也失败 → 不删除、记 error；`verify_paid_register` 三种结果。
- 不存密码：付费注册后 `pwd is None`、成功消息含一次密码、换绑写入 None 不报错。
- `/update_bot`：开关关闭拒绝、非法 `git_repo`（含 `;`、`&&`、`$(...)`、`..`）拒绝、命令使用配置仓库且不含 origin、force/普通命令与确认文案、`sched_panel.py` 不再含 `berry8838`/`origin/master`/`git pull`。
- 回调数据：扫描 `bot/` 下全部不带 `^` 的 `filters.regex`，断言 P7 新回调数据都不命中且不超过 64 字节。`requirements.txt`：UTF-16 BOM、无 asyncio、关键依赖仍在。

### 验证

- 本地（Windows，uv `.venv`，Python 3.10，跳过 uvloop）：`.venv/Scripts/python -m pytest -q` → 395 passed（原 309 + 新增 86）。首次在新建的 `.venv` 上跑时 `test_pay_renew.py::test_expired_unpaid_order_queries_per_day` 失败过一次，单独重跑和之后多次全量都通过（与本次改动无关，原因未查明，**推断**为首次运行较慢导致的时序问题）。
- `requirements.txt` 解析：pip 26.3.1 `parse_requirements` 解析出 25 条、无 asyncio；`uv pip compile --python-platform x86_64-manylinux_2_28 --python-version 3.10` 完整解析成功（56 个包、无 asyncio）；测试服务器上 `python:3.10-slim` 里 `pip install -r requirements.txt` 成功（Linux 上含 uvloop）。
- `/update_bot` 的 git 命令序列在本地临时仓库验证：上游有新提交时 `git fetch <repo> HEAD` + `merge --ff-only FETCH_HEAD` 快进成功；本地有分叉时 `merge --ff-only` 退出码 128 并停止；`reset --hard FETCH_HEAD` 回到上游。未对真实 GitHub 仓库执行。
- 启动导入检查（测试服务器，一次性 `mysql:5.7` 数据放 tmpfs + `--rm python:3.10-slim`，专用 `--internal` 网络、不映射端口）：`scripts/startup_import_check.py` 在空库上导入全部模块成功，193 个 handler，P7 新增的 15 个处理器全部注册，迁移从空库升到 `20261210_04`，`renew`/`register` 开通钩子和 `pay_reconcile`、`update_bot` 定时任务都在。容器网络是 `--internal`，说明导入期不需要外网。
- 迁移回滚：按 `docs/payment.md` 第 3 节的命令原样执行，`20261210_04 → 20261209_03`，`pay_order` 列从 19 变 14、预置订单保留；再次启动（导入检查）自动升回 `20261210_04`，列恢复 19、旧订单 `fulfill_attempts=0`。
- 服务器清理：测试前记录基线（镜像、容器、网络、卷、`/root` 目录、悬空镜像数）；测试后删除容器 `p7ic-mysql`、网络 `p7ic-net`、专用目录 `/root/p7ic`（含源码副本、依赖目录、临时数据库口令文件和日志）以及本次新拉的 `mysql:5.7`、`python:3.10-slim`，与基线逐项 `diff` 无差异；其他生产容器运行时长未变，未触碰。
- 未做：没有测试用 Telegram Bot、Emby 和真实易支付商户，面板按钮、确认按钮、取消订单、`/update_bot` 的真实交互和真实网关联调留到上线前按 `docs/payment.md` 的清单执行。
- 回滚方式：revert 本次提交；无数据库迁移、无配置项变更。若已有付费注册用户（`emby.pwd` 为空），回滚后其「服务器」面板仍显示「空」。

### 文档

- **涉及文件**：`docs/payment.md`（新增）、`README.md`、`docs/known-issues.md`
- `docs/payment.md`：`pay` 段每个字段、前置条件（`api.status`、公网 HTTPS、Caddy/Nginx 只暴露 `/pay/notify` 的示例、建议 `api.http_url=127.0.0.1`、时区）、关闭自动更新与 `/update_bot` 新行为、迁移 03/04 与回滚（先用新代码降级再部署旧代码，命令已实测）、上线顺序与首笔小额联调清单、用户流程、管理员操作、日志关键字。README 新增一节链接到该文档。
- `docs/known-issues.md`：删除「Emby 建号中途失败可能残留半成品账户」（已修复）。更新：密码明文一节（付费注册已不保存）、待输入状态一节（加确认步骤）、开关关闭后的入口、已有账户的注册订单、补偿上限（可「重试开通」）、回调依赖 api.status（面板已检查）、金额/pid 不符与过期 24 小时后付款（`/pay_orders` 可见，仍无手动关闭/补单按钮，给出 SQL 处理办法）、付费续期不解封（P7 未处理）、未联调（加 P7）。新增：落库结果不明且复查失败、删除半成品账户也失败、管理员命令在授权群里可见、`/update_bot` 普通模式遇分叉失败。

## 2026-12-10（P6：购买注册）

> 「付费购买注册和续期」8 阶段计划的第 6 阶段：没有 Emby 账户的用户可在面板「💳 购买注册」付款开号。付款成功后按提示发送「用户名 密码 安全码」，Bot 立即删除这条消息，进入现有注册队列建号。含评审追加的两项：到账时比对 `trade_no`、补偿重试对 register 订单生效（语义为「重新提醒」）。不含管理面板和上线文档（P7）。状态：已提交至分支 `feat/pay-p6-register`，等待 PR 合并，尚未部署；`pay.status` 默认关闭，关闭时不显示按钮、对账每轮直接返回，原有开放注册、注册码、续期码行为不变。无数据库迁移。

### 新增

- **涉及文件**：`bot/payments/register_flow.py`（新增）、`bot/modules/panel/member_panel.py`、`bot/func_helper/fix_bottons.py`、`bot/payments/renew_flow.py`
- 「💳 购买注册」按钮：只对还没有 Emby 账户的用户显示（开始面板 `judge_start_ikb`），`pay.status` 关闭时不显示。流程：检查注册名额（满了直接拒绝，不让付钱）→ 输入天数（显示单价和 `min_days`–`max_days`）→ 校验 → 展示金额 → 选支付宝/微信 → `start_order(kind='register')`（复用 P5 下单限流）→ 按 `payurl`/`qrcode`/`urlscheme` 发链接按钮或二维码（发送逻辑从续期抽成 `_send_payment`，续期行为不变；`payment_message` 加 `kind` 参数，默认仍是续期文案）。
- 名额只在付款前检查：进入购买和点支付方式时各查一次（`buy_block_reason`）。为什么：业务规则要求「钱付了必须能开号」，所以付款后的建号跳过名额检查，`tem` 可能超过 `all_user`（已登记 known-issues）。
- 「继续开通」：已付款未开通的用户再点「💳 购买注册」不会再下单，而是直接进入开通信息输入；建号失败消息里带「📝 继续开通」按钮（`payreg_input`）。都查询该 tg 名下最早付款的 `kind=register`、`status=paid` 订单（`entitlements.get_open_register_order` → `sql_order.get_paid_orders`）。
- 回调数据 `pay_register`、`payreg_go-{days}-{pay_type}`、`payreg_input` 都避开了项目里不带锚点的 `filters.regex`（`create`、`reset`、`members` 等），有单测检查。
- **涉及文件**：`bot/func_helper/pay_register_input.py`（新增）、`bot/payments/register_flow.py`
- 开通信息输入：待输入状态（`pending_inputs`，内存、24 小时有效）下用户私聊的非命令文本由 `group=-1` 的处理器接收，**先删除消息**再解析；删除失败记 warning 并私聊提醒用户自己删。按空白拆成恰好三段「用户名 密码 安全码」，规则沿用现有 `create_user`（它按空白拆两段，不额外校验字符）；格式错误时不回显原文（里面有密码），保持待输入状态可直接重发；`/cancel` 退出（订单保留）。为什么待输入状态放内存：真正的状态在订单表（`paid` 即待开通），重启丢失只需用户点按钮或等补偿提醒重新进入，不值得为它加表。
- **涉及文件**：`bot/func_helper/register_queue.py`
- `RegisterJob` 增加 `password`（`repr=False`）和 `order_no`，原有调用方不传。付费任务：入队只受队列长度上限约束、跳过名额检查；处理时不检查、不扣除注册资格 `us`。顺序：`paid_register_precheck`（订单属于该用户、`kind=register`、仍是 `paid`；用户存在且没有 Emby 账户）→ `emby_create(password=用户自设, days=订单天数)` → `complete_paid_register` 落库。建号失败：订单保持 `paid`，私聊失败原因，重新设置待输入状态，用户直接重发即可。落库被拒或异常：删除刚建的 Emby 账户。成功：`tem_adduser()`、清除待输入状态、私聊结果（不显示密码，只显示「你刚才设置的密码」）。
- **涉及文件**：`bot/payments/entitlements.py`
- `complete_paid_register`：一个事务里 `SELECT ... FOR UPDATE` 锁订单 → 仍是 `paid` → 锁 emby 行 → 仍没有 `embyid` → 写 emby 行（`embyid`/`name`/`pwd`/`pwd2`、`lv='b'`、`cr=现在`、`ex=建号时算出的现在 + 订单天数`，与现有注册一致；`us` 不动）→ 订单 `paid → fulfilled` → 提交。锁顺序与续期一致（先订单后用户）。为什么这样保证「一个订单一个账户」：同一进程内注册队列已按用户去重和加锁；跨进程时两边都可能先在 Emby 建号，但只有一个能通过行锁内的状态检查落库，另一个回滚并删除自己的 Emby 账户。该 tg 已有 Emby 账户时拒绝（`has_account`），记 error 并提示转人工。
- 开通钩子 `fulfill_register`（`install_fulfillers()` 同时注册 `renew` 和 `register`）：注册要用户输入，不能自动建号，所以钩子只私聊「付款成功，请发送 用户名 密码 安全码」（附订单号和天数）并设置待输入状态，返回 `service.FULFILL_AWAITING_INPUT`。用户已有 Emby 账户时抛 `AccountExists`（只在第一次私聊说明）。
- **涉及文件**：`bot/payments/reconcile.py`
- 补偿重试对 register 订单生效（评审要求 b）：钩子返回 `FULFILL_AWAITING_INPUT` 时计为一次「提醒」（`stats.fulfill_reminded`），沿用 P5 的退避（2、4、8……60 分钟）和 8 次上限；第 8 次不再发提醒，改为记 error 并私聊「已转人工」，订单保持 `paid`，用户仍可从面板继续开通。用户提交成功后订单 `fulfilled`，不再是补偿候选，提醒自然停止。为什么补偿是「提醒」而不是自动建号：建号需要用户自设的用户名和密码，系统不能代填。
- **涉及文件**：`bot/payments/service.py`
- 到账时比对 `trade_no`（评审要求 a）：P5 起下单时已经用 `set_order_payment` 保存网关返回的 `trade_no`，本次不需要改下单。`_mark_paid_tx` 里若回调/查单的 `trade_no` 与已存的不一致，记 warning（经 `log_safe` 转义），**不阻断到账**：金额、`pid`、签名都已校验，订单号也匹配，拒收只会让已付款的用户开不了号。任一方为空时不比对；到账时仍以回调的 `trade_no` 覆盖（P5 行为不变）。
- **涉及文件**：`bot/func_helper/emby.py`
- `emby_create(name, days, password=None)`：传入时用用户自设的密码，不传时仍自动生成 8 位随机密码（原有调用方不受影响，有回归测试）。密码不写日志。

### 修改

- **涉及文件**：`tests/test_pay_renew.py`
- `renew_hook` fixture 结束时同时注销 `register` 钩子。为什么：P6 起 `install_fulfillers()` 也注册 `register`，原 fixture 只注销 `renew`，会让后续「没有钩子的 kind 跳过补偿」用例失败。

### 密码处理结论

- 不写日志：`emby_create`、注册队列、输入处理器的日志只有 tg、订单号、用户名、embyid；`RegisterJob` 和 `RegisterInput` 的 `password` 字段 `repr=False`，打印对象也不会带出。有单测抓取全部日志级别断言不含密码。
- 不写订单表：密码只经过内存（`RegisterJob`）到 Emby 和 emby 表；`pay_order` 所有列（含 `notify_raw`，它只存网关参数）都不含密码，有单测逐列检查。
- 不回显：格式错误提示不带原文；成功消息不显示密码。
- emby 表 `pwd` 与现有注册一致（明文），原项目已知问题，本阶段不改（已登记 known-issues）。

### 验证

- 本地（Windows，uv `.venv`，Python 3.10，去掉 `uvloop` 的依赖副本）：`.venv/Scripts/python -m pytest -q` → 309 passed（原 274 + 新增 35，`tests/test_pay_register.py`）。覆盖：`emby_create` 不传密码行为不变 / 传密码时使用且不进日志；付费注册成功 → `fulfilled`、到期时间 = 现在 + 订单天数（且用订单天数而不是任务里的天数）；建号失败保持 `paid`、可直接重新提交并成功；同一订单重复提交/并发只建一个号（第二个落库被拒并删除 Emby 账户）；已有账号的 tg 被拒；密码不进日志、订单表、回显；输入消息被删除、删除失败记日志并提醒；格式错误不回显且保持待输入；`/cancel` 保留订单；名额满时下单被拒但已付订单放行建号；原开放注册（自动生成密码、`us` 不动）和注册码（扣除 `us`、无资格拒绝）路径不变；名额满时普通注册仍被拒；trade_no 不一致记 warning 且仍到账、一致或缺失不告警；register 到账提示、补偿按退避提醒（1.5 分钟提醒、2.5 分钟未到退避、3.6 分钟再提醒）、从不自动建号、上限后转人工、提交成功后不再提醒。
- MySQL 实测：测试服务器上一次性 `mysql:5.7`（5.7.44，`REPEATABLE-READ`，数据目录 tmpfs）+ `--rm python:3.10-slim`，专用 `--internal` 网络、不映射端口，运行 `scripts/pay_mysql_register_check.py` 3 次，全部通过（落库事务里人为持锁 0.3 秒）：
  - 同一订单 20 轮 × 4 线程用不同 embyid 同时落库：每轮恰好 1 个 `registered` + 3 个 `already`，emby 行是胜出者的 embyid，订单 `fulfilled`。
  - 同一 tg 两笔已付注册订单 20 轮并发落库：每轮 1 个 `registered` + 1 个 `has_account`，另一笔保持 `paid`。
  - 补偿提醒与用户提交 20 轮并发：订单 `fulfilled`，补偿不改 emby 行、不建号。
  - 清理：测试前记录基线（镜像、容器、网络、卷、`/root` 目录、磁盘占用）；测试后删除容器 `p6rg-mysql`、网络 `p6rg-net`、专用目录（含依赖安装目录）以及本次新拉的 `mysql:5.7`、`python:3.10-slim` 镜像，与基线逐项 `diff` 无差异，无悬空镜像；依赖安装用的是 `--rm` 容器（默认网络，仅用于 `pip install --target` 到专用目录）；未触碰机器上的其他容器。
- 未做：没有测试用 Telegram Bot、Emby 和真实易支付商户，面板交互、私聊中删除用户消息、真实 Emby 自设密码建号留到最终验收（见 known-issues 与 PR 手测步骤）。
- 回滚方式：revert 本次提交即可；无数据库迁移、无配置项变更。已产生的 `kind=register` 已付订单回滚后会回到 P5 的「没有钩子、只记日志」状态，需人工处理。

### 文档

- **涉及文件**：`docs/known-issues.md`
- 删除「购买注册付款后尚未开通」（P6 已实现）。新增：emby 表密码明文（付费注册沿用）、待输入状态只在内存且会拦截普通文本、关闭付费开关后已付未开通订单入口变少、已付款用户先通过其他途径有了账户、Emby 建号中途失败残留半成品账户、跨进程并发时 Emby 上可能短暂出现两个账户、注册人数可能超过总限制、开通信息只按空白拆分校验。更新：补偿重试上限一节加入 register 的「提醒」语义；端到端未联调一节加入 P6。

## 2026-12-10（P5：购买续期）

> 「付费购买注册和续期」8 阶段计划的第 5 阶段，第一个用户可用的付费功能：用户面板「💳 购买续期」、付款后自动续期、已付未开通的补偿重试、下单限流，以及评审追加的对账查单退避。不含购买注册（P6）、管理面板和上线文档（P7）。状态：已提交至分支 `feat/pay-p5-renew`，等待 PR 合并，尚未部署；`pay.status` 默认关闭，关闭时面板不显示按钮、对账每轮直接返回，运行时行为不变。新增迁移 `20261210_04`，合并后首次启动会自动执行。

### 新增

- **涉及文件**：`bot/payments/entitlements.py`（新增）、`bot/modules/commands/exchange.py`
- 公共续期函数 `renew(tg, days, *, session, now=None)`：在调用方事务中 `SELECT ... FOR UPDATE` 锁定 emby 行并续期（核心规则在 `apply_renew`），`enable_emby_account(embyid)` 负责 Emby 侧解封。规则从 `exchange._redeem_renew_code_atomic` 原样抽出：未过期顺延；已过期从现在起算、`lv` 为 `c` 时改回 `b`、需要解封；`ex` 为空按现在计算且不视为过期；`lv=c` 但未到期（如管理员手动封禁）只顺延不解封；白名单 `lv=a` 不变。为什么抽取：续期码和付费续期必须是同一套规则，分两份实现迟早不一致。续期码改为调用 `renew()` 和 `enable_emby_account()`，锁顺序（先用户后续期码）、返回字段、提示文案、「解封失败只记日志」都不变。
- 开通钩子 `fulfill_renew`（`kind=renew`，由 `bot/scheduler/pay_reconcile.py` 导入时 `install_fulfillers()` 注册；回调和对账在同一进程，注册一次两条路径都生效）。顺序与失败处理：
  1. 不加锁预读：订单已 `fulfilled` 直接返回 `already`；不是 `paid` 跳过；用户没有 Emby 账户抛错（订单保持 `paid`）。
  2. 用户已过期时先在 Emby 侧解封。为什么放在数据库事务之前：Emby 调用无法回滚，先做它、失败就什么都不写，订单保持 `paid` 等补偿重试；解封本身幂等，重复执行无副作用。反过来「先写库再解封」，解封失败时用户已续期却仍被封，而且无法通过重试修复。
  3. 一个事务内：锁订单 → 仍是 `paid` 才继续（否则说明别的执行者已完成，返回 `already`）→ 锁 emby 行 `renew()` → 订单条件 UPDATE `paid → fulfilled` → 提交。天数只在这一步加，受订单行锁和状态双重保护，回调、对账、补偿重试并发或重复执行都只加一次。
  4. 提交后：若预读时未过期、事务里发现刚好到期（第 2 步没解封），补做一次解封，失败只记日志（与续期码一致）；然后私聊用户「续期成功 / 续期天数 / 新的到期时间」（已过期的加一句「账户已恢复正常使用」）。只有真正把订单改为 `fulfilled` 的那次执行发通知。
- 到账通知与结果通知：P4 的「已收到付款……正在为你处理，结果会另行通知」保持不变，开通成功后再发一条续期结果；两条消息内容不重复。开通失败时用户只会收到第一条，补偿重试成功后才收到第二条。
- **涉及文件**：`bot/payments/reconcile.py`、`bot/sql_helper/sql_order.py`
- 已付未开通的补偿重试：每轮对账先处理 `status=paid`、`paid_at` 超过 60 秒（`FULFILL_RETRY_AFTER_SECONDS`，给回调里的首次开通留时间）仍未 `fulfilled` 的订单，按 `kind` 重新调用已注册的开通钩子。每次重试前用条件 UPDATE（仍是 `paid` 才命中）把 `fulfill_attempts + 1`、记 `last_fulfill_at`；间隔指数退避 2、4、8、16、32、60、60 分钟（上限 60 分钟，判断时留 30 秒调度容差），累计 `MAX_FULFILL_ATTEMPTS = 8` 次仍失败就不再自动重试，记 error「需人工处理」并私聊用户转人工。每轮最多 `MAX_FULFILL_PER_RUN = 20` 单，与查单共用 90 秒时长上限。没有注册钩子的 `kind`（P6 之前的 `register`）只记 info 跳过、不计次数。为什么记次数而不是无限重试：永久性失败（用户删了 Emby 账户）会每轮刷日志、占名额，必须有终点交给人工。
- 对账查单退避（评审追加，风险 2）：pending 订单仍每轮都查；expired 订单按过期时长退避——过期 1 小时内每 2 分钟、1–6 小时每 10 分钟、6–24 小时每 30 分钟（`EXPIRED_QUERY_BACKOFF`），依据订单新字段 `last_query_at`（查单前记录，查单失败也算一次）。过滤放在 SQL 里（`get_reconcile_candidates(now=, expired_backoff=)`），未到时间的订单不占每轮 50 单的名额。效果：一笔一直未付的过期订单 24 小时内查单从约 720 次降到 95 次（测试按 2 分钟一轮模拟实测），每次都带 key，降低被网关限流的风险。
- **涉及文件**：`bot/payments/service.py`
- 下单限流（评审要求）：
  - 每个用户同时最多 `MAX_PENDING_PER_USER = 1` 个未超时的 pending 订单。已有时直接返回该订单（`StartedOrder.reused=True`），复用下单时保存的支付链接/二维码（新字段 `pay_kind`/`pay_value`，下单成功后由 `set_order_payment` 写入，同时写入 `trade_no`、`pay_type`）；没保存到链接（例如另一笔正在下单）时提示「请先完成支付，或约 N 分钟后订单过期再试」。已超时但对账还没置为 expired 的 pending 不计入。
  - 频率：同一用户 60 秒内最多新建 1 单（`ORDER_MIN_INTERVAL_SECONDS`），每小时最多 5 单（`MAX_ORDERS_PER_HOUR`），超限抛 `OrderLimitError`（文案可直接给用户看）。
  - 选择数据库计数而不是内存计数：`pay_order` 按 `tg` 有索引，查询便宜；重启不清零，不需要清理过期计数的逻辑。同一用户连点按钮的并发由进程内按用户的 `asyncio.Lock` 串行化（有上限 1024 个，超出淘汰未持有的锁），否则两次检查会同时看到「没有 pending」。
  - 为什么要限流：防止用户反复下单把 pending 订单堆满对账每轮 50 单的名额，也减少对网关的请求。
  - 参数校验（开关、类型、支付方式、天数）仍在限流之前，错误提示优先。
- 通用私聊发送 `send_user_message(tg, text)`（15 秒超时，失败只记 warning）和 `set_user_messenger()`（测试注入），`get_fulfiller(kind)`，公开的 `pay_config()`。
- **涉及文件**：`bot/payments/renew_flow.py`（新增）、`bot/modules/panel/member_panel.py`、`bot/func_helper/fix_bottons.py`
- 用户面板「💳 购买续期」：只在已有 Emby 账户的用户面板（`members_ikb(account=True)`）且 `pay.status` 开启时显示（`pay_renew_visible`）。流程：点按钮 → 提示单价、最少/最多天数 → 用户发送天数（`ask_return`，与续期码输入一致，`/cancel` 退出）→ `validate_days` 校验 → 显示应付金额，选「支付宝 / 微信支付」（回调数据 `payrenew_go-{天数}-{方式}`）→ `start_order` → 按 `CreateResult.kind` 发送：`payurl` 发「前往支付」链接按钮（Telegram 拒绝该链接时改为正文给出链接），`qrcode` 用 `render_qrcode_png` 生成图片发送，`urlscheme` 发二维码并在说明里附上原文（Telegram 链接按钮只接受 http(s)/tg 链接）；附订单号、天数、金额和截止时间；复用已有订单时提示「你已有一笔待支付的订单」。点按钮和选择支付方式时都会重新检查开关和账户。纯逻辑（文案、回调解析、消息组织）放在 `renew_flow.py`，便于单测。
- clientip：Telegram 拿不到用户 IP，统一传占位 `127.0.0.1`（`PAY_CLIENT_IP`）；网关是否接受需联调确认（见 known-issues）。

### 修改

- **涉及文件**：`bot/sql_helper/sql_order.py`
- `mark_order_paid` / `mark_expired_order_paid`：`trade_no`、`pay_type` 为 `None` 时不再覆盖。为什么：P5 起下单时就保存了这两个字段，查单结果可能缺字段，不能用空值抹掉。
- 新增 `get_active_pending_orders`、`get_order_stats_since`、`set_order_payment`、`touch_last_query`、`get_unfulfilled_paid_orders`、`record_fulfill_attempt`；`get_reconcile_candidates` 新增可选参数 `now`、`expired_backoff`（不传时行为与 P4 相同）。

### 数据库迁移

- **涉及文件**：`bot/sql_helper/alembic/versions/20261210_04_pay_order_fulfill_retry.py`
- `pay_order` 新增列：`pay_kind VARCHAR(16)`、`pay_value TEXT`、`last_query_at DATETIME`、`fulfill_attempts INT NOT NULL DEFAULT 0`、`last_fulfill_at DATETIME`，均可空或有默认值，已有订单不受影响。升级只补缺的列（兼容未装 alembic 时 `create_all` 已建过的情况）；降级用 `batch_alter_table` 删除这些列（SQLite 自动重建表，MySQL 为普通 `ALTER TABLE ... DROP COLUMN`），不删订单。
- 回滚方式：`alembic downgrade 20261209_03`，再 revert 本次提交。

### 测试

- **涉及文件**：`tests/test_renew_code_regression.py`（新增 12 个）、`tests/renew_helpers.py`、`tests/test_pay_renew.py`（新增 30 个）、`tests/test_pay_order_limit.py`（新增 13 个）、`tests/test_migration.py`（改 3 个、新增 2 个）、`tests/test_pay_reconcile.py`、`tests/conftest.py`
- 续期码回归：按文件路径加载真实的 `exchange.py`（Pyrogram、Emby、消息工具换成桩），走完整的 `rgs_code`，覆盖未过期顺延、已过期从现在起算并解封、`lv=c` 过期自动解封、`lv=c` 未到期不解封、白名单过期保持 `lv=a`、`ex` 为空、解封抛异常只记日志且照常续期、已用码/无效码/无账户/注册码用于续期被拒、同一码用两次只生效一次。**这组用例先单独提交（`test:` 提交），在抽取前的代码上 12 个全部通过；抽取后同一组用例不改一行再次全部通过。**
- 付费续期：`apply_renew` 规则；未过期顺延（不调 Emby）、已过期从现在起算并解封、被封用户解封、白名单保持；结果通知含新到期时间且只发一次、与到账通知不重复。
- 幂等：同一订单 `fulfill_renew` 两次只加一次天数；重复回调不重复开通；pending 订单跳过；预读后、加锁前被别的执行者完成时锁内复查返回 `already` 不加天数；预读时未过期、事务内刚到期时提交后补做解封。
- Emby 失败（返回 False、抛异常两种）：订单保持 `paid`、emby 表不变、无结果通知；付款不足 1 分钟不补偿；之后补偿重试成功变 `fulfilled`、`fulfill_attempts=1`、天数只加一次，再跑一轮不重复。无 Emby 账户保持 `paid`。
- 补偿重试：退避（第 1 次后 1 分钟不重试、2 分钟重试；第 2 次后 2 分钟不重试、4 分钟重试）、达到上限记 error 并私聊用户转人工、之后不再重试；退避序列 2/4/8/16/32/60/60/60 分钟；没有钩子的 `kind` 跳过且不计次数；每轮数量上限。
- 查单退避：8 组参数覆盖三个档位的「到时间查 / 没到时间不查」和窗口外不查；pending 每轮都查且查单失败也记录 `last_query_at`；24 小时模拟查单 95 次；未到时间的订单不占名额；退避档位内到账仍能转为 `paid`。
- 限流：已有 pending 时返回原订单和原支付链接、不调网关不建单；没保存支付链接时拒绝；已超时 pending 不计入；不同用户互不影响；并发双击只建 1 单；网关失败后 60 秒内拒绝、61 秒后放行；1 小时 5 单后拒绝、最早一单滑出窗口后放行；参数错误优先于限流。
- 面板纯逻辑：开关关闭/无账户时按钮不显示；提示文案含单价和天数范围；回调数据往返与非法输入；三种 `CreateResult.kind` 的消息组织；二维码可渲染。
- 迁移：SQLite 上 `20261209_03 → 20261210_04` 升级（已有订单保留、`fulfill_attempts` 为 0）、降级（列删除、订单保留）、再升级；MySQL 方言 offline SQL 检查 `ADD COLUMN`/`DROP COLUMN`。
- 变异验证：把 `apply_renew` 中 `lv` 从 `c` 改回 `b` 的一行去掉，续期码回归和付费续期共 7 个用例失败；去掉 `_fulfill_tx` 锁内的状态复查，`test_tx_rechecks_status_under_lock` 失败。恢复后全部通过。

### 验证

- 本地（Windows，uv `.venv`，Python 3.10，去掉 `uvloop` 的依赖副本）：`.venv/Scripts/python -m pytest -q` → 274 passed（原 217 + 新增 57）。
- MySQL 实测：在测试服务器上用一次性 `mysql:5.7`（5.7.44，数据目录 tmpfs）+ `--rm python:3.10-slim`，专用 `--internal` 网络、不映射端口，运行 `scripts/pay_mysql_renew_check.py` 3 次，全部通过：
  - 迁移：空库 `upgrade head` 到 `20261210_04`，`SHOW CREATE TABLE` 确认 5 个新列（`fulfill_attempts int(11) NOT NULL DEFAULT '0'`）；`downgrade 20261209_03` 后新列删除、已有订单保留；再次 `upgrade` 成功，旧订单 `fulfill_attempts=0`。
  - 开通并发：20 轮 × 4 个线程用 `threading.Barrier` 同时对同一 `paid` 订单 `fulfill_renew`，每轮恰好 1 个 `fulfilled` + 3 个 `already`，未过期用户 `ex` 精确等于原值 + 30 天，过期用户从现在起算且 `lv` 改回 `b`，结果通知 1 次。
  - 补偿与直接开通并发：20 轮，补偿任务 `reconcile_once` 与直接 `fulfill_renew` 同时处理同一订单，天数只加一次、通知 1 次。
  - Emby 失败：订单保持 `paid`、emby 行不变；Emby 恢复后补偿重试变为 `fulfilled`、`fulfill_attempts=1`、`lv` 改回 `b`。
  - 清理：测试前记录基线（镜像、容器、网络、卷、`/root` 目录、磁盘占用）；测试后删除容器 `p5rn-mysql`、网络 `p5rn-net`、专用目录和上传的压缩包，以及本次新拉的 `mysql:5.7`、`python:3.10-slim` 镜像；与基线逐项 `diff` 无差异，无悬空镜像；未触碰机器上的其他容器。
- 未做：没有测试用 Telegram Bot、Emby 和真实易支付商户，面板交互、真实网关和真实 Emby 解封留到最终验收联调（见 known-issues）。

### 文档

- **涉及文件**：`docs/known-issues.md`
- 移除「付款成功后尚未开通（开通钩子未实现）」：P5 已实现续期开通与补偿重试。新增：购买注册付款后尚未开通（P6）、补偿重试达到上限需人工处理、clientip 固定为 127.0.0.1、付费续期不解除未到期的封禁、网关下单失败后 60 秒内不能重下、查单退避推迟过期后付款的发现、未装 alembic 时不补列、尚未端到端联调；「对账单实例只在进程内生效」补充下单锁也是进程内的。

### 调查结论

- 续期码原实现中「是否解封」只看「是否已过期」，不看 `lv`：过期的 `lv=b`（到期检测还没跑到）和 `lv=a` 也会调用解封；未到期的 `lv=c` 不解封。付费续期沿用同一规则，没有另做判断。
- 续期码的 Emby 解封在数据库提交之后、失败只记日志；付费续期改为数据库事务之前、失败即中止。两者顺序不同：续期码保持原样（推断原设计意图：码在同一事务里已被消耗，Emby 失败时不应让用户白用一张码，所以先写库）；付费订单有补偿重试兜底，可以「Emby 成功才写库」，避免出现「已续期但仍被封」。

## 2026-12-10（P4：定时对账与订单过期）

> 「付费购买注册和续期」8 阶段计划的第 4 阶段：定时对账、订单过期、到账私聊通知，以及日志注入修复。不含注册/续期的开通动作和用户面板（P5/P6）、管理面板和文档（P7）。状态：已提交至分支 `feat/pay-p4-reconcile`，等待 PR 合并，尚未部署；`pay.status` 默认关闭，关闭时对账任务每轮直接返回，运行时行为不变。

### 新增

- **涉及文件**：`bot/payments/reconcile.py`、`bot/scheduler/pay_reconcile.py`、`bot/scheduler/__init__.py`、`bot/sql_helper/sql_order.py`
- 定时对账 `reconcile_once()`：每 120 秒（常量 `RECONCILE_INTERVAL_SECONDS`）跑一轮。为什么必须对账：易支付的异步回调不保证送达（反向代理故障、服务重启期间、网关重推次数用尽都会丢），只靠回调会出现「用户付了钱，订单一直 pending」。每轮取出全部 pending 订单和过期 24 小时内（`EXPIRED_LOOKBACK_HOURS`）的 expired 订单（`sql_order.get_reconcile_candidates`，pending 优先，合计不超过 `MAX_ORDERS_PER_RUN = 50`），逐个调用 P3 的 `confirm_by_query`；确认已付（`status == 1`、`pid`、金额都核对通过）时走 `handle_paid(source="reconcile")`，复用 P3 的 `SELECT ... FOR UPDATE`、幂等和开通钩子，没有另写一套状态变更。
- 订单过期：pending 订单超过 `pay.order_expire_minutes` 时，**先查一次单确认未付才**置为 expired（`mark_order_expired`，带 `status = pending` 条件的 UPDATE）。为什么先查单：避免把刚付款、回调还没到的订单过期；查单失败（网络、网关报错）时本轮不过期，下一轮再试。即使在「查单未付」与「置为 expired」之间回调恰好把订单改成 paid，条件 UPDATE 不会命中；若用户在过期之后才付款，回调或下一轮对账会走 `expired → paid`，不丢单。
- 过期窗口：expired 订单在过期后 24 小时内仍每轮查单，用于捕获「超时后才扫码付款」（支付页没关）的情况；超过窗口不再查，需要管理员人工处理（见 known-issues）。窗口内的查单失败只记 info：下单时网关失败而置为 expired 的订单在网关根本不存在，查单会一直报错，记 warning 会在 24 小时里刷 720 条。
- 健壮性：单轮总时长上限 `MAX_RUN_SECONDS = 90`（小于调度间隔，超出后剩余订单留到下一轮）；单个订单查单失败或抛出任何异常只记日志、继续下一个；整轮异常被捕获，不抛给调度器；`Pay` 配置不完整（缺 `gateway_url`/`pid`/`key`）时记 warning 后跳过本轮。金额或 `pid` 不符的订单不改状态、也不过期，留给人工核查。
- 单实例：调度注册用 `max_instances=1, coalesce=True, replace_existing=True`，另有模块级 `_running` 标志（单线程事件循环中检查与置位之间没有 await），上一轮没结束时新一轮直接跳过。任务无条件注册、每轮检查 `pay.status`，运行中打开付费开关不用重启。注册方式与 `sync_mp_download.py` 相同：模块导入时 `scheduler.add_job`，由 `bot/scheduler/__init__.py` 导入（`sched_panel` 启动时 `from bot.scheduler import *`）。
- 为什么逻辑放在 `bot/payments/reconcile.py`、`bot/scheduler/pay_reconcile.py` 只做注册：`bot/scheduler/__init__.py` 会导入整套依赖 Pyrogram 的任务，放在 `bot/payments` 下才能在 SQLite + 桩模块下单测。
- **涉及文件**：`bot/payments/service.py`
- 到账私聊通知：`handle_paid` 本次真正迁移为 paid 后（事务提交之后），先调用到账通知函数，再调用开通钩子。默认实现 `_default_paid_notifier` 用 bot 私聊用户「已收到付款 / 订单号 / 金额 / 正在为你处理，结果会另行通知」。文案只确认收款、不承诺已开通，因为开通在 P5/P6 实现且可能失败后补偿。通知有 15 秒超时（Pyrogram 遇 FloodWait 会就地等待，不能拖住开通钩子），失败只记 warning，不影响订单状态，开通钩子照常执行。回调和对账两条路径都经过 `handle_paid`，幂等命中（`duplicate`）不通知，所以同一订单只通知一次。`set_paid_notifier(fn)` 供测试注入假发送函数，传 `None` 关闭通知。
- **涉及文件**：`scripts/pay_mysql_reconcile_check.py`
- 手动 MySQL 验证脚本（不属于 pytest）：真实 MySQL 上对账与回调并发处理同一订单，校验每单只 paid 一次、通知与钩子各一次；以及「对账查单拿到未付旧状态、回调抢先付款」时订单不会被过期。

### 修复

- **涉及文件**：`bot/payments/base.py`（新增 `log_safe`）、`bot/web/api/pay.py`、`bot/payments/service.py`、`bot/payments/epay_gateway.py`
- 日志注入：`/pay/notify` 在验签之前就把请求里的 `out_trade_no` 原样写进日志，攻击者传入含 `\n` 的订单号即可伪造一行日志。新增 `log_safe(value, limit)`：截断后返回 `repr`，换行、回车等控制字符转义为 `\n`/`\r`/`\xNN`，中文原样保留。回调路由、`service.py`、`reconcile.py` 和 `epay_gateway.py` 中写进日志或异常文本的外部输入（订单号、`trade_no`、`trade_status`、网关 `code`/`msg`、异常文本）全部改用它。`epay_gateway` 抛出的 `PaymentGatewayError` 文本也已转义，因为对账会把它写进日志。

### 测试

- **涉及文件**：`tests/test_pay_reconcile.py`（新增 25 个）、`tests/test_pay_notify.py`（新增 2 个）、`tests/conftest.py`
- `conftest.py` 新增 autouse fixture `notices`：把到账通知换成记录订单号的假函数，避免测试导入 Pyrogram Client。
- 覆盖：回调丢失 → 对账后 paid、钩子和通知各一次，再跑一轮不重复；未付未超时保持 pending、超时先查单再 expired、超时阈值取 `order_expire_minutes`；查单报错（`PaymentGatewayError` 和任意异常）不过期且继续处理下一个；过期窗口内已付 → paid、窗口外不查、窗口内查单失败只记 info；金额/`pid` 不符不改订单（已超时也不过期）；开关关闭直接返回不查单；配置不完整跳过；回调在对账查单途中先到 / 对账先于回调 → 都只通知一次；超时订单在查单途中被回调付款不会被过期；通知失败订单仍 paid 且钩子照常调用；通知文案中性；默认通知函数私聊 `order.tg`；单实例（并发第二轮返回 `running`）；数量上限与 pending 优先；时长上限；对账日志中网关 msg 的换行被转义；调度注册参数（interval 120 秒、`max_instances=1`、`coalesce=True`）。
- 回调日志转义：含 `\n`/`\r\n` 的 `out_trade_no`（验签失败和验签通过两种路径）产生的日志记录都不含换行；回调重复到达只通知一次。
- 回归确认：把 `pay.py` 的 `log_safe` 临时换回原值、把 `reconcile.py` 的 `log_safe(e)` 换回 `{e}`，对应两个转义测试都失败，恢复后通过。

### 验证

- 本地（Windows，uv `.venv`，Python 3.10，去掉 `uvloop` 的依赖副本）：`.venv/Scripts/python -m pytest -q` → 217 passed（原 190 + 新增 27）。
- MySQL 实测：在测试服务器的一次性 `mysql:5.7`（5.7.44，数据目录用 tmpfs、不建卷）+ `--rm python:3.10-slim` 容器中运行 `scripts/pay_mysql_reconcile_check.py`，专用 `--internal` docker 网络、不映射端口，迁移从空库升到 `20261209_03`。共运行 6 次，每次全部通过：
  - race paid：对账与回调各一个线程、用 `threading.Barrier` 同时进入 `handle_paid`，每次 20 轮，每单只 paid 一次、通知 1 次、钩子 1 次；胜出方两边都出现过（例如某次为 `reconcile: 19, notify: 1`，未加 barrier 时为 `notify: 19, reconcile: 1`）。
  - race expire：已超时 pending 订单，查单返回未付（旧状态）且等回调先付款后才返回，每次 20 轮，最终都是 paid、`expired == 0`、通知 1 次。
  - expire window：超时未付 → expired；下一轮查单已付 → paid，通知 1 次。
  - 清理：测试前记录基线（镜像、容器、网络、卷、`/root` 目录、磁盘占用），测试后删除本次的容器、网络 `p4rc-net`、专用目录和本次新拉的 `mysql:5.7`、`python:3.10-slim` 镜像，与基线逐项对比无差异；未触碰机器上的其他容器。
- 回滚方式：revert 本次提交即可；无数据库迁移、无配置项变更。

### 调查结论

- 对账的 MySQL 并发正确性完全依赖 P3 的行锁和条件 UPDATE；P4 没有新增锁，实测（见上）确认对账 + 回调并发下不重复迁移、不重复通知。
- 单实例只在进程内生效：多个 bot 进程同时运行时会各自对账，重复查单但不会重复迁移或通知（推断：由行锁和幂等保证，已在双线程并发下实测，未测多进程）。

## 2026-12-10（P3：订单服务与支付回调）

> 「付费购买注册和续期」8 阶段计划的第 3 阶段：订单服务（下单、到账处理、查单确认）和易支付异步回调 `/pay/notify`。不含定时对账调度（P4）、注册/续期的开通动作和用户面板（P5/P6）、管理面板和文档（P7）。状态：已提交至分支 `feat/pay-p3-notify`，等待 PR 合并，尚未部署；`pay.status` 默认关闭，合并后在开启前运行时行为不变。

### 新增

- **涉及文件**：`bot/payments/service.py`
- `start_order(tg, kind, days, pay_type, clientip, gateway=None)`：依次校验 `pay.status`、订单类型、支付方式（`alipay`/`wxpay`）、天数（`validate_days`，`min_days`–`max_days`），拼 `notify_url = https://{notify_domain}/pay/notify`（`notify_domain` 带不带 `https://`、末尾 `/` 都可），先构造网关（配置不完整在建单前失败），再建 pending 订单（金额 `Decimal`）、调网关下单，返回 `StartedOrder(out_trade_no, amount, result: CreateResult)`。
- 网关下单失败时把订单置为 `expired` 后重新抛出原异常，不留 pending 垃圾单。为什么选 `expired` 而不是新增 `failed`：`expired` 本来就表示「未支付关闭」，新增状态要改迁移和状态机，收益不大；而且若网关其实已建单、用户照样付了款，回调仍能走 `expired → paid`，不会丢钱。
- `handle_paid(out_trade_no, trade_no, money, pay_type, notify_raw, source)`：回调（`source="notify"`）与对账（`source="reconcile"`，P4 复用）共用。在一个事务里 `get_order_for_update`（`SELECT ... FOR UPDATE`）锁单 → 金额 `Decimal` 比较（`"30"`、`"30.0"`、`"30.00"` 视为相等，非法金额视为不符）→ `pending → paid`；已是 `paid`/`fulfilled` 时返回 `duplicate`，不重复触发开通；`expired → paid` 也允许（见下）。数据库操作放在 `asyncio.to_thread` 中执行，等行锁时不阻塞事件循环。返回值为 `paid`/`duplicate`/`not_found`/`amount_mismatch`/`error`。
- `expired → paid` 的理由：订单超时只是本地判断，用户在超时后才完成支付时钱已经进了商户账户，拒绝会导致「收了钱不开通」。因此允许转为 `paid` 并打一条 warning 日志（`已过期订单收到到账确认`），便于管理员留意。`sql_order` 新增专用函数 `mark_expired_order_paid`，`mark_order_paid` 仍只接受 `pending`，状态机的其他迁移不变。
- 开通钩子：`register_fulfiller(kind, coro_fn)` / `unregister_fulfiller(kind)`，按 `register`/`renew` 注册。`handle_paid` 只在本次真正迁移为 `paid` 时调用一次，且在事务提交之后调用；钩子抛异常只记 error 日志，不回滚 `paid`（订单停在 `paid`，由后续补偿开通）。没有注册钩子时只记 info 日志。P5/P6 实现具体开通逻辑。
- `confirm_by_query(out_trade_no, gateway=None)`（P4 对账用）：查单后除 `QueryResult.paid`（即 `is_query_paid`，`status == 1`）外，还要求查单返回的 `pid` 等于配置 `pid`、`QueryResult.money` 等于订单 `amount`（`Decimal` 比较），任一不符返回 `pid_mismatch`/`amount_mismatch`、不改订单并记 warning；全部满足才调 `handle_paid(source="reconcile")`。为什么：查单响应没有签名，只靠 HTTPS，多核对两个字段防止配置错网关或网关数据错乱时误开通。返回中缺少 `pid` 也视为不符。
- notify_raw 脱敏：`sanitize_raw` 去掉 `sign`、`sign_type` 和任何名为 `key` 的字段（大小写不敏感）后再以 JSON 入库，`handle_paid` 收到 dict 时自动脱敏。为什么：签名本身虽不是密钥，但留在库里没有用处，且评审和安全检查要求库中不留签名与密钥相关字段；查单响应的原始数据也走同一函数。
- **涉及文件**：`bot/web/api/pay.py`、`bot/web/api/__init__.py`（`pay_api_route`，前缀 `/pay`）、`bot/web/__init__.py`（`include_router`）
- 新增 `/pay/notify`，同时支持 GET（易支付默认）和 POST 表单。**不挂 `verify_token`**：网关拿不到 bot token，挂上后回调全部 401。安全完全依赖以下校验，按顺序：`pay.status` 关闭 → 403 `fail`；验签（`epay_gateway.verify`，配置 key，未配置 key 也拒绝）失败 → 400 `fail`；`pid` 不等于配置 → 400 `fail`；`trade_status != TRADE_SUCCESS` → 200 `success` 但不改订单；缺 `out_trade_no`/`money` → 400 `fail`；之后由 `handle_paid` 核对订单存在和金额：成功或幂等命中 → 200 `success`，未知订单/金额不符 → 400 `fail`，数据库等内部错误 → 500 `fail`。
- 非成功 `trade_status` 选择返回 `success` 不改订单的理由：这类推送已通过验签，是网关的真实状态通知；返回 `fail` 只会让网关按重试策略反复推送同一非成功状态，没有任何收益。
- HTTP 状态码的选择：易支付只看正文是否为 `success`，状态码不影响网关行为；区分 4xx（请求本身不合法，重推也不会成功）与 500（内部错误，网关重推后可再处理）是为了在反向代理访问日志里便于排查。
- 日志只记订单号和处理结果，不打印完整查询串、签名或金额以外的参数。
- 暴露范围：Web 服务只在 `api.status = true` 时启动（`bot/web/__init__.py` 的 `Web.start` 在 `init_api` 之前就判断并返回），`api.status` 关闭时 `/pay/notify` 不会注册也不会监听端口。因此开启付费功能需要同时开启 `api.status`，并让 `notify_domain` 的 HTTPS 反向代理把 `/pay/notify` 转发到 `http_port`。

### 修改

- **涉及文件**：`bot/payments/epay_gateway.py`
- `_request_json` 发请求时加 `allow_redirects=False`，3xx 按「HTTP 非 200」抛 `PaymentGatewayError`。为什么：查单的 key 在 GET 查询串里，若网关域名返回重定向（被劫持或配置错误），aiohttp 默认跟随会把带 key 的请求发往其他主机。
- **涉及文件**：`bot/sql_helper/sql_order.py`
- 新增 `mark_expired_order_paid`（`expired → paid`），模块说明里的状态机同步更新。

### 配置

- **涉及文件**：`requirements-dev.txt`
- 新增 `httpx>=0.27,<1`：FastAPI/Starlette 的 `TestClient` 依赖 httpx，回调路由端到端测试需要；不进入运行时镜像。

### 文档

- **涉及文件**：`docs/known-issues.md`
- 移除「订单超时后才到账（expired → paid）尚未处理」：P3 已允许 `expired → paid`。新增「付款成功后尚未开通（开通钩子未实现）」「支付回调依赖 api.status 和反向代理」「进程时区与数据库时区不一致」三项，并在「易支付协议细节未核验」中补充 P3 仍未接真实网关、对账要求查单返回 `pid`。

### 调查结论

- 时区：现有代码（`sql_emby` 的 `cr`/`ex`、`bot/scheduler/check_ex.py`、`partition_access.py` 等）全部使用 naive 的 `datetime.now()`（进程本地时间），订单的 `created_at`/`paid_at`/`expired_at` 和超时判断 `get_timeout_pending_orders` 也用同一个 `datetime.now()`，P3 没有引入另一套时钟。`Dockerfile` 已设 `TZ=Asia/Shanghai`；裸机或 systemd 部署时须保证进程时区与之一致，否则订单时间与 emby 到期时间会错开。注意 MySQL 的 `NOW()` 与 Python 时钟可以不同（测试服务器上 MySQL 容器为 UTC、Python 进程为 Asia/Shanghai，相差 8 小时），代码里所有时间都由 Python 写入，不依赖数据库 `NOW()`，因此不受影响；今后新增 SQL 时也不要混用 `NOW()`。
- 测试的 `bot-test` 日志器会被 `test_migration` 中 alembic `env.py` 的 `logging.config.fileConfig`（默认 `disable_existing_loggers=True`）禁用，导致排在它之后的 `caplog` 断言收不到日志。`tests/conftest.py` 新增 autouse fixture 在每个用例前重新启用。

### 验证

- 本地：`uv venv --python 3.10 .venv`，安装去掉 `uvloop` 的 `requirements.txt` 副本 + `pytest`、`aioresponses`、`httpx`（FastAPI `TestClient` 依赖）；`.venv/Scripts/python -m pytest -q` → 190 passed（原 134 + 新增 56）。
  - `tests/test_pay_service.py`：重复到账只处理一次且钩子只调用一次、`fulfilled` 幂等、金额不符（含非法金额）拒绝、金额 `Decimal` 等值、未知订单、`expired → paid` 及 warning、无钩子只记日志、钩子失败保持 `paid`、钩子在提交后执行、notify_raw 不含 `sign`/`sign_type`/`key`；`start_order` 天数越界拒绝且不建单、开关关闭、支付方式非法、网关失败后订单为 `expired`；`confirm_by_query` 金额不符、`pid` 不符/缺失、未支付均不改订单。
  - `tests/test_pay_notify.py`（FastAPI `TestClient` 端到端，参数用 `sign` 现算）：成功与重复回调、POST 表单、签名错误、篡改金额、签名有效但金额不符、`pid` 不符、未知订单、缺订单号、非成功 `trade_status` 不改订单、开关关闭 403、`expired` 订单到账、内部错误 500、日志不含签名和查询串。
  - `tests/test_epay_gateway.py`：301/302/307 不跟随重定向、抛 `PaymentGatewayError`、请求带 `allow_redirects=False`。
- MySQL 行锁：用 `scripts/pay_mysql_lock_check.py` 在一次性 `mysql:5.7`（5.7.44，`REPEATABLE-READ`）+ `python:3.10-slim` 容器中执行，迁移从空库升到 `20261209_03` 成功。两个连接并发对同一订单调用 `handle_paid`，第一个拿锁的事务在提交前多持锁 2 秒：
  - pending、notify+notify：结果 `paid` + `duplicate`，钩子 1 次，第二个连接等锁 1.95 秒后看到 `paid`。
  - expired、notify+reconcile：结果 `paid` + `duplicate`，钩子 1 次，第二个连接等锁 2.01 秒。
  - 不加延迟、4 个连接并发 × 20 轮：每轮恰好 1 个 `paid`、1 次钩子。
  - 测试结束后已删除本次创建的容器、匿名卷、网络、目录和本次新拉的两个镜像，与测试前记录的基线（镜像、容器、网络、卷、`/root` 目录、磁盘占用）逐项对比无差异。
- 回滚方式：revert 本次提交；本阶段无数据库迁移和线上配置变更。

## 2026-12-09（P2：易支付网关客户端）

> 「付费购买注册和续期」8 阶段计划的第 2 阶段：只做支付网关客户端（签名/验签、下单、查单、二维码），不含回调路由、订单服务、对账调度、面板（P3–P7）。状态：已提交至分支 `feat/pay-p2-gateway`，等待 PR 合并，尚未部署；本阶段代码尚无调用方，合并后运行时行为不变。

### 新增

- **涉及文件**：`bot/payments/base.py`
- 支付层最小抽象：`PaymentGateway`（`Protocol`，方法 `create_order`、`query_order`）、结构化结果 `CreateResult`（`trade_no`、`kind ∈ {payurl, qrcode, urlscheme}`、`value`）和 `QueryResult`（`paid`、`status`、`money` 等），异常 `PaymentError` / `PaymentConfigError` / `PaymentGatewayError`。为什么：后续订单服务和面板只依赖这个接口，换支付平台时只需新增一个实现。
- **涉及文件**：`bot/payments/epay_gateway.py`
- `sign(params, key)` / `verify(params, key)`：去掉 `sign`、`sign_type` 和空值（`None`、`""`；`"0"` 不算空），按参数名 ASCII 升序拼 `a=b&c=d`（不做 URL 编码），末尾拼 key 做 MD5 小写。`verify` 用 `hmac.compare_digest` 比较，避免计时侧信道；`sign` 缺失或非 ASCII 时返回 `False` 而不是抛异常。
- `EpayGateway`（`from_config(pay)` 从 `Pay` 配置构造，`gateway_url`/`pid`/`key` 任一缺失抛 `PaymentConfigError`）：`create_order` POST `mapi.php`，`code != 1`、HTTP 非 200、非 JSON、缺 `trade_no` 或三种支付链接都缺失时抛 `PaymentGatewayError`；`query_order` GET `api.php?act=order`，校验返回的 `out_trade_no` 与请求一致。HTTP 用 aiohttp，默认总超时 10 秒。部分易支付站点用 `text/html` 头返回 JSON，所以按文本 `json.loads` 解析而不是 `resp.json()`。
- 「已支付」判定拆成两个函数：`is_query_paid`（查单 `status == 1`，兼容整数和字符串 `"1"`）和 `is_notify_success`（回调 `trade_status == "TRADE_SUCCESS"`）。为什么分开：两个接口的成功字段不同，查单没有 `trade_status`、回调没有 `status`，混用会把「字段不存在」静默判成未付或已付；测试 `test_notify_and_query_checks_not_interchangeable` 锁定这一点。
- 金额统一由 `format_money` 处理：`Decimal` quantize 到 2 位（`ROUND_HALF_UP`）转字符串（如 `"30.00"`），拒绝 `float`/`bool`/非正数，与 P1 的 `calc_amount` 一致。
- 密钥防泄露：查单的 key 按协议放在 GET 参数里，而 aiohttp 的异常文本会带完整 URL。因此网络异常只记录异常类型名，抛出的 `PaymentGatewayError` 用 `from None` 切断异常链；日志里的 URL 只写路径（`/mapi.php`、`/api.php?act=order`）；网关返回的 `msg` 和非 JSON 正文片段写日志前把 key 替换成 `***`；`EpayGateway.__repr__` 不含 key；`gateway_url` 非 HTTPS 时打 warning。
- **涉及文件**：`bot/payments/qr.py`
- `render_qrcode_png(text) -> bytes`：用 P0 加入的 `qrcode` 库把网关返回的 `qrcode` 文本（如 `weixin://...`）或 `payurl` 渲染为 PNG，供 P4 面板发图。
- **涉及文件**：`tests/test_epay_gateway.py`
- 新增 61 个用例：手算签名样例（见下）、空值与 `sign`/`sign_type` 排除、参数顺序无关、篡改金额/错 key/缺签名验签失败；下单三种返回、`code != 1`、超时、非 JSON、HTTP 500、参数校验；查单 `status=1/"1"` 已付、`0`/`"0"`/缺失未付、订单号不一致；两套判定互不通用；`caplog` 断言所有日志、异常文本和 `repr` 中都不出现 key（包括模拟 aiohttp 把带 key 的 URL 写进异常文本）；二维码 PNG 魔数。

### 配置

- **涉及文件**：`.gitignore`
- 新增忽略根目录 `/config.json`。P1 起支付 key 会明文写进 `config.json`，避免误提交。已确认 `git ls-files config.json` 为空（此前未被跟踪）；`config_example.json` 不受影响（`git check-ignore` 验证）。
- **涉及文件**：`requirements-dev.txt`
- 改为先 `-r requirements.txt` 再加 `pytest~=8.3`、`aioresponses~=0.7.9`（新增，用于 mock aiohttp）。为什么：P1 评审指出只装开发依赖会缺运行时依赖。`requirements.txt` 是 UTF-16 LE 带 BOM，已验证 pip（`parse_requirements`）和 `uv pip install --dry-run -r` 都能通过 `-r` 正确解析出全部 26 个依赖。

### 调查结论

- 大力支付文档页 `https://dalipay.gxftqd.com/doc/doc_old.html` 在 2026-12-09 访问只返回 `Document file not found`，无法摘取官方签名样例；签名测试样例为按规则手算，期望值用 `printf '%s' '<拼接串>' '<key>' | md5sum` 独立计算：
  - 下单样例拼接串 `clientip=1.2.3.4&money=30.00&name=Emby VIP&notify_url=https://pay.example.com/notify&out_trade_no=20261209120000ab12cd34ef56ab78cd&pid=1001&type=alipay`，key `TESTKEY0123456789`（测试用假值）→ `0ae3f3a233d6fa5b918bc3e9fbc5673c`。
  - 简单样例 `a=1&b=2&c=3` + `abc` → `781dc5c978527c835e66899e8002341e`。
  - 协议字段与取值按任务说明实现，未与真实网关核对，已登记到 `docs/known-issues.md`。
- 在 Windows 上 `-r requirements.txt` 会因 `uvloop` 安装失败（与编码无关，已登记 known-issues）。

### 验证

- 环境：`uv venv --python 3.10 .venv`，安装去掉 `uvloop` 的 `requirements.txt` 副本 + `pytest`、`aioresponses`；aiohttp 3.11.11、aioresponses 0.7.9、qrcode 7.4.2、pytest 8.4.2。
- `.venv/Scripts/python -m pytest -q`：134 passed（P1 的 73 个 + P2 的 61 个）。
- 回滚方式：revert 本次提交；本阶段无数据库或线上配置变更。

## 2026-12-09（P1：付费配置与订单数据层）

> 「付费购买注册和续期」8 阶段计划的第 1 阶段：只做配置和数据层，不含支付网关、回调、面板（P2–P7）。状态：已提交至分支 `feat/pay-p1-data`，等待 PR 合并，尚未部署。合并后首次启动会自动执行迁移 `20261209_03` 建表。

### 新增

- **涉及文件**：`bot/schemas/schemas.py`（`class Pay`、`Config.pay`）、`bot/schemas/__init__.py`、`bot/__init__.py`（导出 `pay`）、`config_example.json`（`pay` 段）
- 新增 `pay` 配置段：`status`（默认 `false`）、`gateway_url`、`pid`、`key`、`notify_domain`、`unit_price`（元/天，默认 `1.00`）、`min_days`（30）、`max_days`（3650）、`order_expire_minutes`（15）。
- 校验：`min_days >= 1`、`max_days >= min_days`、`order_expire_minutes >= 1`、`0 < unit_price < 100000000` 且最多 2 位小数（超过 2 位直接拒绝而不是静默四舍五入，避免管理员看到的单价和实收不一致）。
- `key` 用 pydantic `SecretStr`，`repr`/`str`/日志中显示为 `**********`；`key` 填空字符串视为未配置。
- 旧 `config.json` 没有 `pay` 段时使用默认值，正常启动（`Config.pay` 用 `default_factory`）。
- **涉及文件**：`bot/payments/__init__.py`、`bot/payments/pricing.py`
- `calc_amount(days, unit_price)`：应付金额 = 天数 × 单价，全程 `Decimal`，`ROUND_HALF_UP` 保留 2 位；拒绝 `float` 单价，避免二进制浮点误差进入金额。
- `validate_days(days, min_days, max_days)`：只接受整数或纯 ASCII 数字字符串（Telegram 输入是字符串），拒绝小数、布尔、全角数字。放在 `bot/payments/` 是因为它是纯函数，后续支付层直接复用，且不依赖数据库。
- **涉及文件**：`bot/sql_helper/sql_order.py`、`bot/sql_helper/__init__.py`（兜底建表导入列表）、`bot/sql_helper/alembic/env.py`（导入列表）
- 新建订单表模型 `PayOrder`（表 `pay_order`），状态机 `pending → paid → fulfilled`、`pending → expired`。
- 为什么单独建订单表、不复用 `emby.us` 积分字段：`us` 同时承担签到积分和注册天数资格，混用后无法区分「买来的天数」和「签到积分」，退款/对账/幂等也无从做起；订单表还要保存网关订单号、金额快照（单价随时可能被管理员修改）和原始回调，供后续对账。
- 订单号 `gen_out_trade_no()`：14 位时间戳 + 16 位随机十六进制（`secrets`），不含 tg id 明文；创建时撞主键会重试 3 次。
- 状态迁移用带当前状态条件的 `UPDATE ... WHERE out_trade_no=? AND status=?`，以影响行数判断成功与否：非法迁移返回 `False` 且不改数据，并发下同一迁移只有一方成功。
- 提供接受 `session` 的版本（`create_order_in_session`、`get_order_for_update`、各 `mark_order_*` 的 `session=` 参数），只在调用方事务内执行、不提交，供 P3 回调做 `SELECT ... FOR UPDATE` 幂等处理时复用。
- **涉及文件**：`bot/sql_helper/alembic/versions/20261209_03_add_pay_order.py`
- 迁移 `20261209_03`（down_revision `20260315_02`）：建表 `pay_order`（InnoDB / utf8mb4_unicode_ci）和索引 `ix_pay_order_tg`、`ix_pay_order_status`；downgrade 删表。表已存在（未装 alembic 时 `create_all` 兜底建过）时跳过；offline 模式下不探测表。
- **涉及文件**：`tests/`、`pytest.ini`、`requirements-dev.txt`
- 新增 pytest 测试（73 个用例）和开发依赖清单 `requirements-dev.txt`（`pytest~=8.3`），不进运行时 `requirements.txt`（其 UTF-16 LE 编码未改动）。

### 修改

- **涉及文件**：`bot/schemas/schemas.py`（`Config.save_config`）
- `save_config` 改为 `json.dump(self.model_dump(mode="json"))`。原来的 `model_dump()` 遇到 `Decimal`、`SecretStr` 会让 `json.dump` 抛 `TypeError`；而 `mode="json"` 默认会把 `SecretStr` 写成 `**********`，导致密钥被覆盖丢失，所以 `Pay` 上用 `field_serializer(when_used="json")` 让 `key` 写回明文、`unit_price` 写成字符串（如 `"0.33"`），重新加载不丢精度。读取时 `unit_price` 写成数字也兼容（`float` 先转 `str` 再转 `Decimal`）。其余字段均为 JSON 原生类型，`mode="json"` 输出与原来一致（测试 `test_save_and_reload_roundtrip`、`test_save_old_config_adds_default_pay` 覆盖）。

### 调查结论

- `bot/__init__.py` 导入即读取 `config.json`、创建 Pyrogram Client；`bot/sql_helper/__init__.py` 导入即连接 MySQL 并执行迁移。测试在 `tests/conftest.py` 里用桩模块替换 `bot`、`bot.sql_helper`（`__path__` 指向真实目录，`Session` 绑定 SQLite 内存库），子模块加载的仍是真实代码。
- 现有迁移 `20260315_01` 是手写 MySQL 专用 SQL，在 SQLite 上 `alembic upgrade head` 失败：`sqlite3.OperationalError: near "=": syntax error`（`ENGINE=InnoDB` 处）。因此迁移测试改为 SQLite 上 `stamp 20260315_02` 后对本次迁移做 upgrade → downgrade -1 → upgrade，另加 MySQL 方言 offline SQL 生成检查。未在真实 MySQL 上执行过本次迁移。
- `PayOrder` 只用了通用类型（`String`、`BigInteger`、`Numeric`、`DateTime`、`Text`），可直接在 SQLite 上测试 CRUD；SQLite 没有原生 Decimal，SQLAlchemy 会给出警告（已在 `pytest.ini` 过滤），生产 MySQL 的 `DECIMAL(10,2)` 不受影响。SQLite 不支持 `FOR UPDATE`，行锁行为需在 P3 用 MySQL 验证。

### 验证

- 环境：`uv venv --python 3.10 .venv`，安装去掉 `uvloop` 的 `requirements.txt` 副本（Windows 不支持 uvloop）+ `requirements-dev.txt`；Python 3.10.22、pydantic 2.1.1、SQLAlchemy 2.0.59、alembic 1.18.5、pytest 8.4.2。
- `.venv/Scripts/python -m pytest -v`：73 passed。覆盖金额计算（30×1.00=30.00、31×0.33=10.23、0.125→0.13 等 HALF_UP 边界）、天数校验（29 拒绝、30 接受、3651 拒绝、小数/全角/布尔拒绝）、Pay 配置默认值/repr 隐藏 key/JSON 读写精度、订单 CRUD 与全部非法迁移、迁移 upgrade/downgrade 与 offline SQL。
- 回滚方式：revert 本次提交；若已部署并建表，先 `alembic -c alembic.ini downgrade 20260315_02` 删除 `pay_order` 表（表内订单数据会丢失，必要时先备份）。

## 2026-12-09

> 「付费购买注册和续期」功能 8 阶段计划的第 0 阶段（P0 准备阶段）。本阶段不涉及任何支付业务代码，只为后续阶段清理环境。状态：已提交至分支 `feat/pay-p0-prep`，等待 PR 合并，尚未部署。

### 配置

- **涉及文件**：`bot/schemas/schemas.py`（`class AutoUpdate`）、`config_example.json`（`auto_update` 段）
- `auto_update.status` 默认值由 `true` 改为 `false`，`auto_update.git_repo` 默认值由 `berry8838/Sakura_embyboss` 改为 `Laiqingde/embyboss`。
- 原因：本 fork 后续会持续加入付费功能代码。若自动更新开启，每天 12:30 的定时任务会对本地仓库执行 `git pull`（`force` 时为 `git reset --hard origin/master`）并重启 Bot，可能覆盖或打乱本 fork 的部署；同时上游仓库名作为默认值会让更新检测对比错误的仓库。
- 注意：只影响新部署或 `config.json` 中未写 `auto_update` 字段的实例；已有 `config.json` 中显式写了 `auto_update` 的实例需要手动修改或在面板中关闭。
- **涉及文件**：`.gitignore`
- 新增忽略 `.venv/` 和 `tmp/`（本地 uv 虚拟环境与临时文件目录），避免误提交。

### 新增

- **涉及文件**：`requirements.txt`
- 新增依赖 `qrcode~=7.4.2`，供后续阶段生成支付二维码（PNG 渲染依赖项目已有的 `Pillow~=10.3.0`）。`Dockerfile` 通过 `pip install -r requirements.txt` 安装依赖，无需另外修改。
- `requirements.txt` 原为 UTF-16 LE（带 BOM）编码，本次保持原编码追加，因此 `git diff` 会显示为二进制变更。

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
