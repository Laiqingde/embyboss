# CHANGELOG

本文件记录 Laiqingde/embyboss（Sakura_embyboss 的 fork）的变更与结论，最新条目在最上方。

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
