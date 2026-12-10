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
