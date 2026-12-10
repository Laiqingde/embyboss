# 已知问题

## 订单超时后才到账（expired → paid）尚未处理

- 影响范围：付费注册/续期（P1 起）。
- 触发条件：用户在订单置为 `expired` 之后才完成支付，网关回调到达。
- 现状：`bot/sql_helper/sql_order.py` 只允许 `pending → paid`，`mark_order_paid` 对 `expired` 订单返回 `False`，钱已收但不会开通。
- 处理建议：P3 回调处理时识别这种情况（查单确认已支付后允许 `expired → paid` 或通知管理员人工处理）。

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
- 处理建议：拿到商户 pid/key 后，在 P3/P4 联调时用真实下单、查单、回调各跑一笔小额订单核对字段；若网关返回的 `code`、`status` 类型与实现不同，以真实响应为准修正。

## 查单接口的 key 走 GET 查询串

- 影响范围：查单 `api.php?act=order`。
- 触发条件：协议要求把商户 key 放在 GET 参数中；`gateway_url` 不是 HTTPS 时 key 明文传输，且网关或中间代理的访问日志可能记录完整 URL。
- 现状：本项目日志和异常中只记录路径 `/api.php?act=order`，不记录完整 URL；`gateway_url` 非 HTTPS 时构造网关会打 warning。查单响应本身无签名，可信度依赖 HTTPS。
- 处理建议：`gateway_url` 务必使用 HTTPS。

## Windows 上无法直接安装 requirements.txt

- 影响范围：Windows 本地开发/测试。
- 触发条件：`requirements.txt` 中的 `uvloop~=0.17.0` 不支持 Windows；`requirements-dev.txt` 现在 `-r requirements.txt`，在 Windows 上同样会失败。
- 处理建议：Windows 上先用去掉 `uvloop` 的副本安装运行时依赖，再装 `pytest`、`aioresponses`；或给 `uvloop` 加环境标记 `; sys_platform != "win32"`（需先确认 requirements.txt 的 UTF-16 编码改动不影响 Docker 构建）。
