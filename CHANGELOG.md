# CHANGELOG

本文件记录 Laiqingde/embyboss（Sakura_embyboss 的 fork）的变更与结论，最新条目在最上方。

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
