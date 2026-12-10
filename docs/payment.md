# 付费购买注册和续期

用户在 Bot 面板里按天付费购买 Emby 账户（注册）或延长到期时间（续期），对接易支付 V1 协议（`mapi.php` 下单、`api.php?act=order` 查单、异步回调）。功能默认关闭（`pay.status = false`），关闭时面板不显示购买按钮、对账任务每轮直接返回，原有开放注册、注册码、续期码不受影响。

本文以代码为准（`bot/payments/`、`bot/web/api/pay.py`、`bot/modules/panel/pay_admin_panel.py`）。已知限制见 [docs/known-issues.md](known-issues.md)。

## 1. 配置项（config.json 的 `pay` 段）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `status` | `false` | 付费总开关。可在 `/config` →「💳 支付设置」里切换，打开前会检查下面的接入配置是否齐全。 |
| `gateway_url` | 空 | 易支付站点根地址，如 `https://pay.example.com/`；下单拼 `mapi.php`，查单拼 `api.php`。**必须是 HTTPS**：查单时商户密钥放在 GET 参数里，非 HTTPS 会明文传输（面板拒绝在非 HTTPS 时打开开关）。 |
| `pid` | 空 | 商户 ID。 |
| `key` | 空 | 商户密钥。日志、面板、异常信息里都不会出现；写回 config.json 时保持明文（不会被写成 `**********`）。只能直接编辑 config.json 修改。 |
| `notify_domain` | 空 | 公网 HTTPS 回调域名，只填域名，如 `pay.example.com`（带 `https://` 也会被去掉）。回调地址固定为 `https://<notify_domain>/pay/notify`。 |
| `unit_price` | `"1.00"` | 单价（元/天），注册和续期共用。必须大于 0，**最多 2 位小数**；建议写成字符串，如 `"0.50"`。 |
| `min_days` | `30` | 单笔最少天数，必须 `>= 1`。 |
| `max_days` | `3650` | 单笔最多天数，必须 `>= min_days`。 |
| `order_expire_minutes` | `15` | 订单有效期（分钟）。超时未付的订单由对账任务查单确认未付后关闭。面板里可改为 1–1440。 |

以上任何一项不合法时，Bot 启动加载 config.json 就会报错退出。`status`、`unit_price`、`min_days`、`max_days`、`order_expire_minutes` 可以在面板里修改并立即生效（写回 config.json，不用重启）；`gateway_url`、`pid`、`key`、`notify_domain` 只能改 config.json 后重启。

金额 = 天数 × 单价，四舍五入保留 2 位小数。

## 2. 前置条件

### 2.1 打开内置 Web 服务

支付回调 `/pay/notify` 由 Bot 内置的 FastAPI 服务接收，必须打开：

```json
"api": {
  "status": true,
  "http_url": "127.0.0.1",
  "http_port": 8838
}
```

- 反向代理和 Bot 在同一台机器时，建议把 `http_url` 设为 `127.0.0.1`，8838 端口不对外监听；否则用防火墙只允许反向代理所在主机访问 8838。
- `api.status` 关闭时面板会拒绝打开付费开关。

### 2.2 公网 HTTPS 域名，只暴露 `/pay/notify`

网关回调需要一个公网可访问的 HTTPS 域名（即 `notify_domain`）。反向代理**只把 `/pay/notify` 转发给 Bot**，内置 API 的其他路径（`/emby/*`、`/user/*`、`/auth/*` 等）不要对公网开放。回调路由不校验 Bot token，安全依赖验签、pid、金额校验。

Caddy 示例（自动申请证书）：

```caddyfile
pay.example.com {
    handle /pay/notify {
        reverse_proxy 127.0.0.1:8838
    }
    handle {
        respond 404
    }
}
```

Nginx 示例：

```nginx
server {
    listen 443 ssl http2;
    server_name pay.example.com;
    ssl_certificate     /etc/ssl/pay.example.com/fullchain.pem;
    ssl_certificate_key /etc/ssl/pay.example.com/privkey.pem;

    # 只转发支付回调；proxy_pass 不带 URI，原样保留查询串（回调参数在查询串里）
    location = /pay/notify {
        proxy_pass http://127.0.0.1:8838;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location / {
        return 404;
    }
}
```

验证：从公网执行 `curl -i https://pay.example.com/pay/notify`，付费开关关闭时应返回 `403` 和正文 `fail`，打开后返回 `400` 和 `fail`（没有签名的请求）；`curl -i https://pay.example.com/emby/` 之类的其他路径应返回 404。

### 2.3 统一进程时区

订单时间、到期时间、超时判断都用 Python 进程的本地时间（`datetime.now()`），不使用数据库 `NOW()`。

- Docker 部署：`Dockerfile` 已设 `TZ=Asia/Shanghai`，无需处理。
- 裸机 / systemd：在 service 文件的 `[Service]` 段加 `Environment=TZ=Asia/Shanghai`，或用 `timedatectl set-timezone Asia/Shanghai` 设置系统时区，然后重启 Bot。

### 2.4 关闭自动更新

上线付费功能的 fork 有本地改动，确认 `auto_update.status = false`（默认即关闭；`/config` 里「自动更新bot」显示 ❎）。

`/update_bot` 的行为（P7 起）：

- `auto_update.status` 关闭时，手动 `/update_bot` 也拒绝执行，提示先在 `/config` 打开「自动更新bot」；12:30 的定时更新同样不执行。
- 执行前要求管理员点按钮二次确认。`/update_bot` 为普通模式，`/update_bot force` 为强制模式，强制模式的确认文案会明确说明「将执行 `git reset --hard`，覆盖本地所有改动」。
- 拉取来源是配置里的 `auto_update.git_repo`（`https://github.com/<git_repo>.git` 的默认分支），不再依赖本地 `origin`；`git_repo` 必须形如 `owner/repo`。
- 普通模式只做快进合并（`git merge --ff-only FETCH_HEAD`），本地有分叉时失败、不覆盖；强制模式 `git reset --hard FETCH_HEAD`。任一 git 命令失败即停止，不安装依赖、不重启。

## 3. 数据库迁移

Bot 启动时自动执行 `alembic upgrade head`（`bot/sql_helper/__init__.py` 的 `run_migrations`），无需手动操作。与付费相关的两个版本：

| 版本 | 内容 |
| --- | --- |
| `20261209_03` | 新建 `pay_order` 表（订单号、tg、类型、天数、单价、金额、状态、trade_no、支付方式、各时间点、脱敏后的回调原文）及 `tg`、`status` 索引。 |
| `20261210_04` | `pay_order` 增加 `pay_kind`、`pay_value`（复用支付链接）、`last_query_at`（查单退避）、`fulfill_attempts`、`last_fulfill_at`（补偿重试）。 |

P7 没有新的迁移。

回滚（先备份数据库）：迁移文件在新代码里，所以**先用当前代码降级数据库，再部署旧代码**；反过来旧代码启动时会因为不认识数据库里的版本而迁移失败。在 Bot 目录（Docker 为容器内 `/app`）执行：

```bash
# 设置 SAKURA_RUNNING_MIGRATIONS=1，防止导入 bot.sql_helper 时自动升级回 head
SAKURA_RUNNING_MIGRATIONS=1 python3 -c "from alembic import command; from alembic.config import Config; \
from bot.sql_helper import DATABASE_URL; c = Config('alembic.ini'); \
c.set_main_option('sqlalchemy.url', DATABASE_URL); command.downgrade(c, '20261209_03')"
```

- 降到 `20261209_03`：删除 `20261210_04` 新增的 5 列，订单保留。
- 降到 `20260315_02`：**删除整张 `pay_order` 表和全部订单**，只在彻底撤掉付费功能且已导出订单时使用。

## 4. 上线顺序

1. 备份数据库和 config.json。
2. 部署代码并启动一次，确认日志出现「数据库迁移完成」，此时 `pay.status` 仍为 `false`。
3. 配置时区（2.3）、`api`（2.1）、反向代理（2.2），用 curl 验证回调地址。
4. 在 config.json 填 `gateway_url`、`pid`、`key`、`notify_domain`，重启 Bot。
5. `/config` →「💳 支付设置」：先把单价临时调到 `0.01`、最少天数调到 `1`，打开付费开关（缺项会被拒绝并列出缺什么）。
6. 按下面的清单做一笔小额联调；全部通过后把单价、天数改回正式值。

上线前可以先在模拟环境（第 9 节）里把同样的流程跑一遍；模拟环境不能代替这里的真实小额联调。

### 首笔小额联调检查清单

- [ ] **下单**：用户面板「💳 购买续期」输入 1 天，选支付宝/微信，收到「前往支付」按钮或二维码，订单号、金额正确；`/pay_order 订单号` 显示 `pending`、`trade_no` 已保存。
- [ ] **clientip 占位**：下单请求的 `clientip` 固定为 `127.0.0.1`（Telegram 拿不到用户 IP），确认网关没有因此拒单；若拒单，见 known-issues「下单 clientip 固定为 127.0.0.1」。
- [ ] **回调**：付款后几秒内收到「已收到付款」私聊；日志有「支付回调处理完成 … result=paid」；订单变为 `paid`。
- [ ] **查单**：`/pay_order 订单号` →「🔍 向网关查单」，显示「已支付」，并确认 **查单响应带 `pid`**（显示「与配置一致」）。若显示「未返回」，对账会一直不生效（见 known-issues「易支付协议细节未对照官方文档和真实网关核验」）。
- [ ] **对账补单**：临时停掉反向代理再付一笔，2–4 分钟内对账把它转为 `paid`（日志「对账发现回调未送达的到账」）。
- [ ] **续期**：收到「续期成功」私聊，到期时间正确顺延，订单变为 `fulfilled`；过期用户续期后 Emby 已解封。
- [ ] **取消订单**：再下一单不付款，点「❌ 取消订单」，提示已取消，订单变为 `expired`。
- [ ] **注册**：用没有账户的 Telegram 号在开始面板「💳 购买注册」付款，收到「请设置你的 Emby 账户」；发送「用户名 密码 安全码」后 **这条消息被 Bot 删除**（删除失败会收到提醒），Bot 回显用户名请求确认，密码和安全码不显示；点「✅ 确认开通」后进注册队列，收到「创建用户成功」，能用自设密码登录 Emby。
- [ ] **管理**：`/pay_orders` 能打开；日志、面板回显中搜索商户 key，确认没有出现。

## 5. 用户流程

**购买续期**（已有 Emby 账户）：用户面板「💳 购买续期」→ 发送天数（`min_days`–`max_days`）→ 确认金额并选支付宝/微信 → 收到支付链接按钮或二维码（附「❌ 取消订单」）→ 付款 → 私聊「已收到付款」→ 自动续期，私聊「续期成功 / 新的到期时间」。已过期的账户从付款时起算并在 Emby 侧解封；未到期的顺延。续期规则与续期码完全一致。

**购买注册**（还没有 Emby 账户）：开始面板「💳 购买注册」→ 检查注册名额（满了不能购买）→ 发送天数 → 选支付方式 → 付款 → 私聊提示发送「用户名 密码 安全码」→ 用户发送后 Bot 立即删除这条消息 → 回显用户名并给「✅ 确认开通 / ✏️ 重新输入」→ 确认后进入注册队列建号，成功后私聊账户信息。

- 确认前，解析出的信息只在内存里保存 5 分钟，超时作废，需要重新发送；不写数据库、不写日志。
- **Bot 不保存付费注册的 Emby 密码**（`emby.pwd` 为空，2026-12-10 决定）：开号成功消息会把密码发给用户这一次，并提示自行保管。之后「服务器」面板的密码显示为「空」，换绑 TG 的提示里密码显示为 `None`，忘记密码请用面板的重置密码功能。安全码 `pwd2` 照常保存。开放注册、注册码等其他方式和已有数据不变。
- 已付款未开通时，再点「💳 购买注册」或失败消息里的「📝 继续开通」会直接进入输入，不会再下单；`/cancel` 退出输入，订单保留。
- 付款后的建号不再受注册名额限制（钱付了必须能开号）。

**下单限制**：每人同时最多 1 笔未超时的待支付订单（重复下单会返回原订单的支付链接）；同一用户 60 秒内最多新建 1 单，每小时最多 5 单。

**取消订单**：支付提示上的「❌ 取消订单」只能取消自己的待支付订单。取消前会查一次单：已付款则不取消、直接走到账流程；查单失败或金额不符时不取消（订单到期会自动关闭）。取消后如果用户仍在支付页付了款，回调或对账会照常到账开通。

## 6. 管理员操作

权限分两档（2026-12-10 起）：

| 操作 | 谁能用 | 过滤器 |
| --- | --- | --- |
| 进入「💳 支付设置」面板、付费总开关、单价、最少/最多天数、订单有效分钟 | 只有 owner（config.json 的 `owner`） | `owner_on_filter` |
| 查单（`/pay_order`、`/pay_orders`、面板查单）、向网关查单、重试开通 | owner 和 admins | `admins_on_filter` |

改价格和开关付费直接影响收费，只限 owner；查单和重试开通是不改价格的运维操作，所有管理员可用。非 owner 管理员在 `/config` 里点「💳 支付设置」（或旧消息上的开关、设置按钮）只会弹出「⛔ 仅 owner 可修改支付设置」提示，不报错、不改任何配置；他们用 `/pay_orders`、`/pay_order 订单号` 查单，查单结果上的「向网关查单」「重试开通」按钮照常可用（「返回支付设置」按钮对他们同样只弹提示）。

**支付设置**（仅 owner）：`/config` →「💳 支付设置」，显示开关、单价、天数范围、订单有效期，以及 `gateway_url`、`pid`、`key`、`notify_domain`、`api.status` 是否已配置（key 只显示「已配置 / 未配置」）。

- 「付费总开关」：打开前检查 `gateway_url`（必须 HTTPS）、`pid`、`key`、`notify_domain` 都已配置且 `api.status` 已开启，缺任何一项拒绝并列出缺什么。关闭不做检查。
- 「单价 / 最少天数 / 最多天数 / 订单有效分钟」：按提示发送新值，校验通过后写回 config.json；校验规则与启动时一致（单价最多 2 位小数且 > 0，最少天数 >= 1 且不大于最多天数）。

**查单**：`/pay_order 订单号`，或面板「🔍 按订单号查询」，显示状态、tg、类型、天数、金额、trade_no、创建/支付/开通/过期时间、补偿重试次数。

- 「🔍 向网关查单」：实时查询网关，显示支付状态、金额是否与订单一致、返回的 pid 是否与配置一致。只查询、不修改订单。
- 「🔁 重试开通」：只对「已付款、补偿重试已达上限（8 次）」的订单显示。把重试次数清零后立即再调用一次开通钩子（钩子幂等，与回调、对账并发也只开通一次）；仍失败时订单保持已付款，补偿任务会按原来的退避再自动重试。注册订单的「开通」是重新私聊提醒用户提交开通信息。

**需人工处理的订单**：`/pay_orders`，或面板「🧾 需人工处理订单」，列出两类（每类最多 30 笔）：

1. 创建超过「订单有效期 + 10 分钟」仍是待支付：通常是查单显示已付但金额或 pid 与订单/配置不符（对账有意不处理），或查单一直失败。用「向网关查单」看原因，到网关后台核对。
2. 已付款、补偿重试已达上限：例如 Emby 长时间不可用、用户删了账户、注册订单用户一直没提交开通信息、付了注册订单的用户已经通过其他途径有了账户。排除原因后点「重试开通」；无法开通的（如已有账户的注册订单）人工改为续期（`/renew`）或退款。

面板暂不提供「手动关闭 / 手动补单」，这两类处理方式见 known-issues。

## 7. 日志关键字

| 日志 | 含义 |
| --- | --- |
| `支付回调被拒：验签失败` / `pid 不符` | 回调签名或商户号不对，检查 key / pid 配置，或有人伪造回调。 |
| `对账发现回调未送达的到账` | 回调没送达、由定时对账补上，检查反向代理。 |
| `查单金额与订单不符` / `查单返回 pid 与配置不符` | 订单停在待支付，进入「需人工处理」。 |
| `开通补偿重试已达上限` / `多次提醒仍未提交开通信息` | 进入「需人工处理」，可「重试开通」。 |
| `创建用户中途失败且删除半成品账户失败，需人工删除` | Emby 上残留了一个没设好密码的账户，按日志里的 ID 手动删除。 |
| `落库结果无法确认，未删除 Emby 账户，需人工核对` | 付费注册写库异常且重新读取也失败，核对该订单和 Emby 账户。 |

## 8. 已知限制

见 [docs/known-issues.md](known-issues.md)，与付费相关的主要有：尚未与真实网关、真实 Telegram 端到端联调（模拟环境已跑通，见第 9 节）、`clientip` 占位、查单是否返回 `pid`、待输入状态只在进程内存、金额/pid 不符和过期很久才付款的订单需人工处理、只支持单进程部署。

## 9. 模拟环境联调

没有真实商户、测试 Telegram Bot 时，用一套一次性的模拟环境把付费流程端到端跑一遍（2026-12-10 首次在测试服务器上跑通，结果见 CHANGELOG 和对应 PR）。它**不能代替**第 4 节的首笔真实小额联调：网关协议细节（字段、`clientip`、查单是否返回 `pid`）以真实网关为准。

### 9.1 组成

| 组件 | 实现 | 说明 |
| --- | --- | --- |
| 数据库 | `mysql:5.7` 容器，数据目录 tmpfs | 每次 `test` 前重建库，Bot 启动时自动迁移。 |
| Emby | `emby/embyserver:4.10.3.0` 一次性容器（锁定为 2026-12-10 实测通过的版本，升级前先在模拟环境重跑），不挂媒体库 | `scripts/pay_e2e/emby_init.py` 调 Emby 启动向导 API（`/Startup/Configuration`、`/Startup/User`、`/Startup/Complete`）建管理员，登录后 `POST /Auth/Keys` 建 API key，全程无交互。 |
| 易支付网关 | `scripts/mock_epay/app.py`（FastAPI） | 实现 `mapi.php` 下单（验签，返回 `payurl` / `qrcode` / `urlscheme`，可切换）、`api.php?act=order` 查单（可配置返回 / 不返回 / 返回错误的 `pid`），以及测试接口 `POST /_mock/pay`（标记已付并按协议回调，`notify` 可选 `normal`、`none` 回调丢失、`duplicate` 重复、`tamper_resign` 改金额并重签、`tamper_nosign` 改金额不重签、`badsign`、`wrong_pid`、`delay` 延迟）、`/_mock/renotify`、`/_mock/config`、`/_mock/orders/{订单号}`。签名独立实现，不 import 被测代码（`tests/test_mock_epay_sign.py` 和驱动的 S18 交叉验证）。 |
| Bot | `python:3.10-slim` 容器装 `requirements.txt` | 跑 `scripts/pay_e2e.py`：按 `main.py` 的顺序导入全部模块，内置 FastAPI 真实监听 `0.0.0.0:8838`（只在专用网络内可达），对账用真实的 `reconcile_once` 和 APScheduler 里的 `pay_reconcile` 任务。 |
| Telegram | 替身客户端 `scripts/pay_e2e/fake_telegram.py` | 替换 Pyrogram Client 实例上的发送/编辑/删除/应答/`ask` 方法并记录；面板处理器函数被直接调用，传入真实的 Pyrogram `CallbackQuery` / `Message` 对象。 |

与生产的差别（都是有意的）：

- `gateway_url` 是 `http://pay-e2e-mock:8000/`。面板打开付费开关要求 HTTPS，所以驱动直接把 `pay.status = true` 写进 `config.json`；日志里会有「gateway_url 不是 HTTPS」的 warning。
- Bot 拼出的回调地址固定是 `https://<notify_domain>/pay/notify`，测试网络里没有 TLS 反向代理：模拟网关按 `MOCK_NOTIFY_REWRITE` 把 `https://pay-notify.e2e/` 改写为 `http://pay-e2e-bot:8838/`，相当于反向代理做 TLS 终止，请求仍打到真实的 `/pay/notify`。
- 过期、退避、补偿间隔通过给 `reconcile_once(now=...)` 传未来时间模拟，不真的等 15 分钟；「回调丢失」场景用调度器真实触发一次 `pay_reconcile` 任务。
- 「Emby 临时失败」在 Bot 进程内把 Emby 客户端地址指向同一主机的关闭端口（连接被拒），恢复时改回。
- 驱动直接调用面板处理器函数，不经过 Pyrogram 的过滤器（`user_in_group_on_filter` 等），也不经过 Telegram 服务器；按钮、链接按钮、二维码图片、删除用户消息在真实 Telegram 上的表现仍需真实 Bot 验证。

### 9.2 怎么起、怎么跑

在能 SSH 到测试服务器的机器上，把当前源码放到服务器的 `/root/pay-e2e/src`，然后在服务器上执行（`run.sh` 开头有全部子命令说明）：

```bash
# 本机：上传源码（不含 .git、log、config.json）
tar --exclude=./.git --exclude=./log --exclude=./config.json -cf - . | ssh root@<测试服务器> 'mkdir -p /root/pay-e2e/src && tar -xf - -C /root/pay-e2e/src'

# 服务器：先复制一份 run.sh 到目录外（down 会删除 /root/pay-e2e）
cp /root/pay-e2e/src/scripts/pay_e2e/run.sh /root/pay-e2e-run.sh
bash /root/pay-e2e-run.sh baseline       # 记录基线到 /root/pay-e2e-baseline.txt（已存在则不覆盖；/root/pay-e2e 本身不计入基线）
bash /root/pay-e2e-run.sh up             # 起 MySQL、Emby、模拟网关、Bot 容器，装依赖，初始化 Emby（首次拉镜像约 3 分钟）
bash /root/pay-e2e-run.sh test           # 跑全部场景；只跑部分：test S01,S04
bash /root/pay-e2e-run.sh import-check   # 顺带跑启动导入检查（独立数据库）
```

`test` 每个场景输出一行 `RESULT <编号> PASS|FAIL <名称> | <检查项>`，最后 `SUMMARY`，并扫描 Bot 的文件日志和进程输出里有没有商户 key（`KEY_SCAN`）。完整输出在 `/root/pay-e2e/out/run.log`，结果 JSON 在 `out/results.json`，Bot 文件日志在 `out/bot-file.log`。**退出码**：全部 PASS 且 `KEY_SCAN PASS` 时为 0；任一场景 FAIL、驱动异常（此时多输出一行 `DRIVER FAIL`）或 `KEY_SCAN FAIL` 时为 1，可直接用在 CI 或 `&&` 链里。`scripts/pay_e2e.py` 自身的退出码：全部 PASS 为 0，有 FAIL 为 1，驱动异常为 2。

密钥（MySQL root 密码、模拟商户 pid/key、Emby 管理员密码和 API key）在 `up` 时随机生成到 `/root/pay-e2e/secrets.env`（权限 600），不进仓库，`down` 时随目录删除。密钥不出现在任何进程的命令行参数里（宿主机 `ps` 能看到所有容器内外进程的参数）：`docker run` / `docker exec` 用 `--env-file` 读 `/root/pay-e2e/*.env`（按用途拆分，权限 600），MySQL 客户端用容器内的 `MYSQL_PWD` 环境变量，`emby_init.py` 从环境变量 `EMBY_ADMIN_PASSWORD` 读密码，`KEY_SCAN` 用 `grep -f` 从管道读模式。

`PAY_E2E_BASE` 可以覆盖工作目录，但因为 `down` 会递归删除它，只接受 `/root/` 下一级、名字以 `pay-e2e` 开头的目录（如 `/root/pay-e2e`、`/root/pay-e2e-2`），否则 `down` 报错退出、不删除任何东西。所有容器都在专用网络 `pay-e2e-net` 里，**不映射任何端口到宿主机**；不 `docker build`，不留构建缓存。

场景清单（编号与输出一致）：S01–S03 购买续期（payurl / qrcode / urlscheme 各一次，含过期账户解封、管理员 `/pay_order`、「向网关查单」、`/pay_orders`）；S04 购买注册（名额检查、输入消息删除、只回显用户名、确认、真实建号并用自设密码登录、`emby.pwd` 为空）；S05 回调丢失由调度器对账补单；S06 重复回调（含并发回调 + 对账）；S07 金额被篡改；S08 签名错误；S09 pid 不符（回调与查单）；S10 查单不返回 pid；S11 过期后才付款（对账补单）；S12 回调延迟到过期之后；S13 用户取消订单（取消后仍付款）；S14 Emby 临时失败后补偿重试；S15–S17 开放注册、注册码、续期码回归；S18 签名交叉验证。

### 9.3 接真实测试 Bot（预留，未实测）

拿到测试 Bot 后，`E2E_TELEGRAM=real` 让驱动不替换客户端、不跑场景，而是用真实凭据生成 `config.json` 后直接执行 `main.py`，网关、Emby、数据库仍用上面的模拟环境：

```bash
export E2E_BOT_NAME=... E2E_BOT_TOKEN=... E2E_API_ID=... E2E_API_HASH=... E2E_OWNER=<你的 tg id> E2E_GROUP=<测试群 id>
bash /root/pay-e2e-run.sh realbot              # 前台运行 Bot，Ctrl+C 结束
bash /root/pay-e2e-run.sh pay <订单号> [notify]  # 另开终端：让模拟网关把订单标记为已付并回调
```

然后在 Telegram 里按第 4 节的检查清单点一遍（支付链接按钮指向不存在的 `https://mock-epay.e2e/...`，不用打开，用 `pay` 子命令代替付款）。Bot 容器需要能访问 Telegram。`realbot` 和 `pay` 子命令本次没有实际运行过。

### 9.4 清理

```bash
bash /root/pay-e2e-run.sh down     # 删除 pay-e2e-* 容器（连同匿名卷）、pay-e2e-net 网络、/root/pay-e2e，以及基线里没有的 mysql:5.7、emby/embyserver:4.10.3.0、python:3.10-slim 镜像
bash /root/pay-e2e-run.sh verify   # 与基线对比镜像、容器、网络、卷、/root 目录，并确认 /root/pay-e2e 已不存在；输出 VERIFY PASS（退出码 0）/ FAIL（退出码 1）
rm -f /root/pay-e2e-run.sh /root/pay-e2e-baseline.txt
```

`verify` 不比较 `/root/.orca*`（其他会话的工作目录，会自己变化）和 `/root/pay-e2e-run.sh`、基线文件本身。`/root/pay-e2e` 也不进 `/root` 目录对比：按 9.2 的顺序先上传源码再 `baseline`，基线时它已存在，若参与对比则 `down` 之后必然报差异；改为由 `verify` 单独检查它已被删除。服务器上其他项目的容器、网络、卷不在本流程任何命令的操作范围内（所有命令只按 `pay-e2e-*` 名称和本次新拉的镜像操作）。
