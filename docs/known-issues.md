# 已知问题

## 付款成功后尚未开通（开通钩子未实现）

- 影响范围：付费注册/续期（P3 起）。
- 触发条件：`pay.status` 开启且用户完成支付。
- 现状：P3 的 `handle_paid` 把订单置为 `paid` 后只调用 `register_fulfiller` 注册的钩子；`register`/`renew` 的开通逻辑在 P5/P6 实现，在此之前订单停在 `paid`，只记一条 info 日志。钩子失败时订单同样停在 `paid`，目前没有自动补偿。
- 处理建议：P5/P6 合并前不要在生产开启 `pay.status`；P4/P5 增加对 `paid` 未 `fulfilled` 订单的补偿重试。

## 支付回调依赖 api.status 和反向代理

- 影响范围：`/pay/notify`（P3 起）。
- 触发条件：`api.status = false`（Web 服务整体不启动，回调 404/连接失败），或 `notify_domain` 的 HTTPS 反向代理没有把 `/pay/notify` 转发到 `api.http_port`。
- 现状：回调不挂 `verify_token`，靠验签、pid、金额校验保证安全；用户已付款但回调失败时，订单只能靠 P4 的对账（`confirm_by_query`）补救。
- 处理建议：开启付费前确认 `api.status = true`，并从公网用 `curl https://<notify_domain>/pay/notify` 确认能收到 `fail`（无签名请求的预期响应）。

## 进程时区与数据库时区不一致

- 影响范围：订单时间与 emby 到期时间（全项目）。
- 触发条件：Python 进程时区与预期不一致（Docker 部署已由 `Dockerfile` 设 `TZ=Asia/Shanghai`；裸机/systemd 部署取决于系统时区）。另外 MySQL `NOW()` 可能是 UTC（P3 在测试服务器上实测 MySQL 容器 UTC、Python Asia/Shanghai，相差 8 小时）。
- 现状：所有时间字段都由 Python 的 naive `datetime.now()` 写入，订单超时判断用同一时钟，不使用数据库 `NOW()`，因此只要进程时区固定就一致。
- 处理建议：部署时统一设置 `TZ=Asia/Shanghai`；新增 SQL 不要混用数据库 `NOW()`/`CURRENT_TIMESTAMP`。

## 初始迁移 20260315_01 只能在 MySQL 上执行

- 影响范围：测试与本地开发。
- 触发条件：在 SQLite 等非 MySQL 数据库上 `alembic upgrade head`，报 `sqlite3.OperationalError: near "=": syntax error`。
- 现状：迁移测试改为先 `stamp 20260315_02` 再测新迁移；新迁移只用通用类型，不受影响。
- 处理建议：若需要完整迁移链测试，在 CI 中起 MySQL 容器执行。

## config_example.json 不是合法 JSON

- 影响范围：直接复制示例文件或用程序解析示例文件。
- 触发条件：`owner`、`group` 等字段用 `xxxxxxx` 占位（master 上即如此）。
- 处理建议：使用前手动替换占位；测试只截取其中 `pay` 段校验。

## 易支付协议细节未对照官方文档和真实网关核验

- 影响范围：`bot/payments/epay_gateway.py`（P2 起）。
- 触发条件：大力支付文档页 `https://dalipay.gxftqd.com/doc/doc_old.html` 在 2026-12-09 访问时只返回 `Document file not found`，P2 的签名规则、字段名、`code`/`status`/`trade_status` 取值均按任务说明中的协议描述实现，签名测试样例为按规则手算（`md5sum` 独立计算），不是文档官方样例；本阶段也未连接真实网关。
- 处理建议：拿到商户 pid/key 后，用真实下单、查单、回调各跑一笔小额订单核对字段；若网关返回的 `code`、`status` 类型与实现不同，以真实响应为准修正。
- P3 补充：截至 P3 仍未连接真实网关，回调路由只用本地算出的签名做端到端测试。另外 P3 的 `confirm_by_query` 要求查单响应带 `pid` 字段（缺失视为不符、不改订单），若真实网关查单不返回 `pid`，对账会一直不生效，需要联调时确认。

## 查单接口的 key 走 GET 查询串

- 影响范围：查单 `api.php?act=order`。
- 触发条件：协议要求把商户 key 放在 GET 参数中；`gateway_url` 不是 HTTPS 时 key 明文传输，且网关或中间代理的访问日志可能记录完整 URL。
- 现状：本项目日志和异常中只记录路径 `/api.php?act=order`，不记录完整 URL；`gateway_url` 非 HTTPS 时构造网关会打 warning。查单响应本身无签名，可信度依赖 HTTPS。
- 处理建议：`gateway_url` 务必使用 HTTPS。

## Windows 上无法直接安装 requirements.txt

- 影响范围：Windows 本地开发/测试。
- 触发条件：`requirements.txt` 中的 `uvloop~=0.17.0` 不支持 Windows；`requirements-dev.txt` 现在 `-r requirements.txt`，在 Windows 上同样会失败。
- 处理建议：Windows 上先用去掉 `uvloop` 的副本安装运行时依赖，再装 `pytest`、`aioresponses`；或给 `uvloop` 加环境标记 `; sys_platform != "win32"`（需先确认 requirements.txt 的 UTF-16 编码改动不影响 Docker 构建）。
