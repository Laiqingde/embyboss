# 生产部署记录：media206

本文记录 Bot 在生产服务器 `media206`（ssh 主机别名，root）上的部署方式、备份和回滚方法。服务器上的密码、bot token 等只在服务器的 `config.json`、`/home/embyboss/.env` 里，本文只写字段名。

## 服务器上的布局

| 项目 | 值 |
| --- | --- |
| 部署目录 | `/home/embyboss` |
| compose 文件 | `/home/embyboss/docker-compose.yml`（服务 `mysql` = 容器 `mysql57_sakura`；服务 `embybot` = 容器 `embybot2`） |
| Bot 配置 | `/home/embyboss/config.json`，挂载到容器 `/app/config.json` |
| Bot 日志 | `/home/embyboss/log`，挂载到容器 `/app/log` |
| 数据库 | `mysql:5.7`，库 `embyboss2`，数据目录 `/home/docker/bot/Sakura_embyboss/db` |
| 数据库端口（2026-12-10 加固后） | 宿主 `127.0.0.1:13398` → 容器 3306，只能本机或 SSH 隧道访问；Bot 走 compose 网络 `embyboss_default` 连 `mysql:3306`，不经过 13398 |
| 数据库账号（2026-12-10 加固后） | `root@localhost`（只能在容器内经 socket 登录）、`susu@'%'`（Bot 用，权限仅 `embyboss2.*`）；`root@'%'` 已删除。root 与 susu 密码不同 |
| 数据库密码 | `/home/embyboss/.env`（600）里的 `MYSQL_ROOT_PASSWORD`、`MYSQL_PASSWORD`，compose 用 `${...}` 引用；`config.json` 的 `db_pwd` 与 `MYSQL_PASSWORD` 相同 |
| Bot 镜像（2026-12-10 21:28 起） | `laiqingde/embyboss:7e252c4`（镜像 ID `sha256:43fece85dd2c22d7c343dc055a2e0892045ed3cbd996f0ec29d5676a1697aa4a`） |
| 上一版镜像 | `laiqingde/embyboss:926110f`（镜像 ID `sha256:36d36d8e9370…`，2026-12-10 19:51–21:28 在线，仍保留在 media206，用于回滚） |
| 最早的镜像 | `jingwei520/sakura_embyboss:latest`（上游 f4c2165，另打 tag `jingwei520/sakura_embyboss:backup-20261210`） |

注意事项：

- 同一台机器上还有很多别的容器（Emby 实例、网关、注册站、监控等），操作只针对 `embybot` 服务，不要 `docker compose down`，不要动 `mysql` 服务。
- 在部署目录执行 `docker compose` 会自动读取 `.env`；不要删除或移走它，否则 `mysql` 服务的密码变量为空（只影响重建后的健康检查和 env，不改已有账号密码）。
- 进 MySQL 用 `docker exec -i mysql57_sakura sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot'`（容器内 socket 登录 root@localhost）。由于 `skip_name_resolve=ON`，容器内 `-h 127.0.0.1` 不匹配 `root@localhost`，会被拒绝。
- `mysql57_sakura` 重建后约 2.5 分钟才 healthy（2026-12-10 实测：entrypoint 启动到切换用户约 60 秒，再到 `ready for connections` 约 90 秒），Bot 有 `depends_on: service_healthy`，期间不要误判为失败。
- 2026-12-10 MySQL 加固之后，早于加固的 `config.json` 备份（`config.json.bak-20261210`、`config.json.bak-pay-20261210-200703`、`/home/embyboss-backup-20261210/embyboss/config.json` 等）里的 `db_pwd` 已失效。用它们回滚 Bot 时，必须先把 `db_pwd` 改成 `.env` 里 `MYSQL_PASSWORD` 的值，否则 Bot 连不上库。
- 新代码启动时会执行 `bot/__init__.py` 的 `save_config()`，按配置模型回写 `config.json`（补齐新字段的默认值、统一为 4 空格缩进）。所以 `config.json` 被改写属于正常现象；手工改配置前先备份。
- Bot 启动时（导入 `bot.sql_helper`）自动执行 Alembic 迁移到最新版本。
- pyrogram 的 session 文件（`/app/<bot_name>.session*`）不在挂载目录里，重建容器后会丢失，Bot 用 bot token 自动重新登录并新建 session。新 session 里没有群的 access_hash，启动日志会出现一次 `peer 预热失败 (gid=...)` 警告，群里有第一条更新后自动恢复。

## 构建方式

media206 访问不了 GitHub、PyPI 官方源和 Docker Hub 官方源，镜像在能上外网的测试服务器上构建，再传到 media206：

```bash
# 测试服务器：专用目录 + 临时 docker-container builder，产物直接输出成 tar，不进本机镜像库和共享构建缓存
D=/root/embyboss-build-<日期>
mkdir $D && cd $D && git clone https://github.com/Laiqingde/embyboss.git src && cd src && git checkout <commit>
docker buildx create --name embyboss-tmp-<日期> --driver docker-container
docker buildx build --builder embyboss-tmp-<日期> \
  --output type=docker,name=laiqingde/embyboss:<commit>,dest=$D/embyboss-<commit>.tar .
gzip -c $D/embyboss-<commit>.tar > $D/embyboss-<commit>.tar.gz

# 经本机中转到 media206 并加载（两端核对 sha256；加载后核对镜像 ID 等于构建日志里的 exporting config 摘要）
ssh <测试服务器> "cat $D/embyboss-<commit>.tar.gz" | ssh media206 "cat > /home/embyboss-backup-<日期>/embyboss-<commit>.tar.gz"
ssh media206 "gunzip -c /home/embyboss-backup-<日期>/embyboss-<commit>.tar.gz | docker load"

# 测试服务器清理：builder（连同其中的基础镜像和构建缓存）、专用目录、builder 拉的 moby/buildkit 镜像
docker buildx rm embyboss-tmp-<日期>; rm -rf $D; docker rmi moby/buildkit:buildx-stable-1
```

为什么用临时 builder：测试服务器上有别的生产项目和它们的构建缓存，`docker builder prune` 无法只删本次新增的缓存；临时 builder 的缓存和基础镜像都在它自己的卷里，`docker buildx rm` 一并删除。

## 升级步骤（2026-12-10 首次切换实际执行的流程）

1. 备份（不停机）：`docker commit` 运行中的容器、给旧镜像打 backup tag、`docker cp` 出 session 文件、`cp -a` 部署目录、`mysqldump --single-transaction --routines --triggers` 并 `gzip -t` 校验、记录各表行数。
2. 在测试服务器构建镜像并传到 media206（见上）。
3. 预演迁移：一次性 `mysql:5.7` 容器（tmpfs、`--internal` 网络、不映射端口）导入 dump；新镜像挂**拷贝的** `config.json`（`bot_token` 改为无效值、`db_*` 指向预演库），只执行 `python3 -c "import bot.sql_helper"`（触发迁移，不执行 `bot.run()`）。核对 `alembic_version`、原表行数、`SHOW CREATE TABLE` 和逐行导出的 md5。预演完删除容器、网络和拷贝的配置。
4. 切换：`docker-compose.yml`、`config.json` 各复制一份 `.bak-<日期>`；改 `embybot` 的 `image`；用 Python 改 `config.json`；用新代码的 `Config.load_config()` 校验；`docker compose up -d --no-deps embybot`；观察日志，确认 `mysql57_sakura` 的 `StartedAt` 没变。

## 后续小版本升级（无迁移时）

以 2026-12-10 升级到 7e252c4 为例：确认 `git diff <旧> <新>` 无迁移、无依赖、无配置项变化后，省略数据库备份和预演；按上文构建并传镜像；查 `pay_order` 确认没有 `pending` 订单；`cp -a docker-compose.yml docker-compose.yml.bak-<commit>-<时间>`，只改 `embybot` 的 `image` 一行；`docker compose up -d --no-deps embybot`；检查日志（迁移、`pay_reconcile` 注册、Uvicorn 8838、`初始化 命令显示 done`）和 `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8838/pay/notify`（支付开关打开时返回 400）。

注意：远程执行脚本时，`docker exec -i` 会读走 `ssh host 'bash -s' <<EOF` 剩余的 stdin，导致后面的命令静默不执行；脚本里的 `docker exec` 不要带 `-i`，或加 `</dev/null`。

## 2026-12-10 的备份（media206：`/home/embyboss-backup-20261210/`，权限 700）

| 文件 | 说明 |
| --- | --- |
| 镜像 `embybot2-backup:20261210`（ID `e8dc94344696`） | `docker commit embybot2`，含容器内旧 session 文件 |
| 镜像 `jingwei520/sakura_embyboss:backup-20261210`（ID `400f8ea5bf48`） | 旧镜像的备份 tag |
| `embyboss/` | `cp -a /home/embyboss` 的完整副本（约 11M，与原目录 `diff -r` 一致） |
| `sessions/` | 旧容器 `/app` 下的 `*.session*` 文件 |
| `embyboss2-20261210.sql.gz` | 库 `embyboss2` 的 dump，81532 字节，`gzip -t` 通过，sha256 见同名 `.sha256` |
| `rowcounts.txt` | 备份时行数：Rcode 1956、emby 2912、emby2 44、emby_favorites 0、request_records 0 |
| `embyboss-926110f.tar.gz` | 926110f 镜像的 docker save 包（sha256 `dc631a6f…cfbd9`） |
| `embyboss-7e252c4.tar.gz`（600） | 7e252c4 镜像的 docker save 包（sha256 `dcab3c5e…30716`），2026-12-10 21:28 升级时加入 |

另外部署目录里有 `docker-compose.yml.bak-20261210`、`config.json.bak-20261210`（切换前的原文件）。

## 回滚

### 从 7e252c4 回到 926110f（2026-12-10 21:28 升级）

926110f → 7e252c4 只改了支付消息的发送方式（payurl 也发二维码），没有迁移、没有新配置项、没有依赖变化，数据库和 `config.json` 都不用动：

```bash
ssh media206
cd /home/embyboss
cp -a docker-compose.yml.bak-7e252c4-20261210-212809 docker-compose.yml   # image 回到 laiqingde/embyboss:926110f
docker compose up -d --no-deps embybot
docker logs -f embybot2
```

### 回到上游旧镜像（2026-12-10 19:51 的切换）


数据库不用动：迁移只新增了 `alembic_version`、`partition_codes`、`partition_grants`、`pay_order` 四张表，原 5 张表结构和数据未变，旧代码不读新表。

```bash
ssh media206
cd /home/embyboss
cp -a docker-compose.yml.bak-20261210 docker-compose.yml
cp -a config.json.bak-20261210 config.json
docker compose up -d --no-deps embybot     # 用 jingwei520/sakura_embyboss:latest 重建 embybot2
docker logs -f embybot2
```

如需连同旧 session 一起恢复，可把 compose 里 `embybot` 的 `image` 临时改成 `embybot2-backup:20261210` 再执行 `docker compose up -d --no-deps embybot`。

数据库需要整体恢复时（一般不需要；会覆盖切换后产生的数据，必须先确认）：

```bash
gunzip -c /home/embyboss-backup-20261210/embyboss2-20261210.sql.gz | \
  docker exec -i mysql57_sakura sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot embyboss2'
```

- 密码用容器内环境变量 `MYSQL_PWD` 传给客户端，不出现在 `-p` 命令行参数里（不进进程列表）。
- 显式指定库名 `embyboss2`：本次 dump 用 `mysqldump --databases embyboss2` 导出，文件开头自带 `CREATE DATABASE IF NOT EXISTS` 和 ``USE `embyboss2` ``（已核对），不指定库名也能导入；但单库方式（`mysqldump embyboss2`）导出的文件没有 `USE`，不指定库名会报 `No database selected`。写上库名后两种 dump 都适用。
- 这份 dump 只包含旧的 5 张表（每张表先 `DROP TABLE IF EXISTS` 再重建），不会删除迁移新增的 4 张表。
