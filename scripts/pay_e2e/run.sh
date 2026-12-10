#!/usr/bin/env bash
# 付费功能模拟环境联调：在测试服务器上用一次性容器起 MySQL、Emby、模拟易支付网关和 Bot 进程容器，跑端到端驱动脚本。
#
# 约定（不要改）：所有东西都在 $BASE 目录、$NET 网络和 pay-e2e-* 容器里；不映射任何端口到宿主机；
# MySQL 数据放 tmpfs；不 docker build（避免留下构建缓存）；密钥在 $BASE/secrets.env 里随机生成，down 时随目录一起删除。
#
# 用法（在服务器上，源码已放到 $BASE/src）：
#   bash run.sh baseline      记录基线（镜像、容器、网络、卷、/root 目录）到 $BASE/../pay-e2e-baseline.txt
#   bash run.sh up            起全部容器并初始化 Emby
#   bash run.sh test [场景]   重建数据库后跑 scripts/pay_e2e.py（可用逗号分隔的场景编号过滤，如 S01,S04）；
#                             任一场景 FAIL 或 KEY_SCAN FAIL 时以非 0 退出
#   bash run.sh import-check  在 Bot 容器里用独立数据库跑 scripts/startup_import_check.py
#   bash run.sh realbot       （未实测）接真实测试 Bot：需先 export E2E_BOT_NAME E2E_BOT_TOKEN E2E_API_ID E2E_API_HASH
#                             E2E_OWNER E2E_GROUP，前台运行 main.py，人在 Telegram 上操作面板
#   bash run.sh pay 订单号 [notify]   让模拟网关把订单标记为已付并回调（notify 默认 normal，见 mock_epay/app.py）
#   bash run.sh down          删除本次建的容器、网络、目录和本次新拉的镜像
#   bash run.sh verify        与基线对比，确认无残留（$BASE 目录必须已不存在）
#
# 密钥不出现在任何进程的命令行参数里（宿主机 ps 可见）：容器用 --env-file 读 $BASE 下权限 600 的文件，
# MySQL 客户端用容器内的 MYSQL_PWD 环境变量，key 扫描用 grep -f 从管道读模式。
set -euo pipefail

BASE=${PAY_E2E_BASE:-/root/pay-e2e}
NET=pay-e2e-net
BASELINE=${PAY_E2E_BASELINE:-/root/pay-e2e-baseline.txt}
EMBY_IMAGE=emby/embyserver:4.10.3.0
IMAGES=(mysql:5.7 "$EMBY_IMAGE" python:3.10-slim)
PY=python:3.10-slim
SECRETS=$BASE/secrets.env

log() { echo "[$(date '+%F %T')] $*"; }

# down 会 rm -rf $BASE，PAY_E2E_BASE 设错会误删：只接受 /root/ 下一级、名字以 pay-e2e 开头的目录
check_base() {
  case "$BASE" in
    /root/pay-e2e*) ;;
    *) log "拒绝执行：PAY_E2E_BASE=$BASE 不在 /root/ 下或名字不以 pay-e2e 开头"; return 1 ;;
  esac
  local name=${BASE#/root/}
  case "$name" in
    */*|*..*|'') log "拒绝执行：PAY_E2E_BASE=$BASE 必须是 /root/ 下一级目录"; return 1 ;;
  esac
}

# 写一个只有本用户可读的 env 文件（供 docker --env-file），参数为 文件路径 KEY=VALUE...
write_env() {
  local f=$1; shift
  (umask 077; printf '%s\n' "$@" > "$f")
}

snapshot() {
  echo "---IMAGES"; docker images --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}' | sort
  echo "---CONTAINERS"; docker ps -a --format '{{.Names}} {{.Image}}' | sort
  echo "---NETWORKS"; docker network ls --format '{{.Name}}' | sort
  echo "---VOLUMES"; docker volume ls -q | sort
  # $BASE 本身不进快照：文档要求先上传源码到 $BASE/src 再 baseline，基线时它已存在；是否删干净由 verify 单独检查
  echo "---ROOT"; ls -1A /root | grep -v -x -e '.orca' -e '.orca-remote' -e "$(basename "$BASELINE")" -e pay-e2e-run.sh \
    -e "$(basename "$BASE")" | sort
}

cmd_baseline() {
  [ -e "$BASELINE" ] && { log "基线已存在：$BASELINE（不覆盖）"; return; }
  snapshot > "$BASELINE"
  # 记录哪些镜像是本来就有的，down 时只删本次新拉的
  for img in "${IMAGES[@]}"; do
    docker image inspect "$img" >/dev/null 2>&1 && echo "PRE_EXISTING $img" >> "$BASELINE" || true
  done
  log "基线已写入 $BASELINE"
}

gen_secrets() {
  [ -f "$SECRETS" ] && return
  umask 077
  {
    echo "MYSQL_ROOT_PASSWORD=$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)"
    echo "E2E_PAY_PID=$((RANDOM % 9000 + 1000))"
    echo "E2E_PAY_KEY=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)"
    echo "EMBY_ADMIN_PASSWORD=$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)"
  } > "$SECRETS"
}

wait_mysql() {
  for _ in $(seq 1 60); do
    docker exec pay-e2e-mysql sh -c 'MYSQL_PWD=$MYSQL_ROOT_PASSWORD exec mysqladmin -uroot ping' >/dev/null 2>&1 && return 0
    sleep 2
  done
  log "MySQL 未就绪"; return 1
}

cmd_up() {
  mkdir -p "$BASE/emby-config" "$BASE/out" "$BASE/pipcache"
  gen_secrets
  # shellcheck disable=SC1090
  source "$SECRETS"
  write_env "$BASE/mysql.env" "MYSQL_ROOT_PASSWORD=$MYSQL_ROOT_PASSWORD" MYSQL_DATABASE=embyboss TZ=UTC
  write_env "$BASE/mock.env" "MOCK_PID=$E2E_PAY_PID" "MOCK_KEY=$E2E_PAY_KEY"
  docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null
  log "启动 MySQL（tmpfs）"
  docker run -d --name pay-e2e-mysql --network "$NET" --tmpfs /var/lib/mysql:rw,size=512m \
    --env-file "$BASE/mysql.env" \
    mysql:5.7 --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci \
    --performance-schema=0 --innodb-buffer-pool-size=32M >/dev/null
  log "启动 Emby $EMBY_IMAGE（配置目录 $BASE/emby-config）"
  docker run -d --name pay-e2e-emby --network "$NET" --memory 800m -e UID=0 -e GID=0 \
    -v "$BASE/emby-config:/config" "$EMBY_IMAGE" >/dev/null
  log "启动模拟易支付网关"
  docker run -d --name pay-e2e-mock --network "$NET" -e TZ=Asia/Shanghai \
    --env-file "$BASE/mock.env" \
    -e MOCK_NOTIFY_REWRITE="https://pay-notify.e2e/=http://pay-e2e-bot:8838/" \
    -e MOCK_PUBLIC_BASE="https://mock-epay.e2e" \
    -v "$BASE/src/scripts/mock_epay:/mock:ro" -v "$BASE/pipcache:/root/.cache/pip" -w /mock "$PY" \
    sh -c 'pip install -q --root-user-action=ignore -r requirements.txt && exec uvicorn app:app --host 0.0.0.0 --port 8000 --no-access-log' >/dev/null
  log "启动 Bot 进程容器并安装依赖（requirements.txt）"
  docker run -d --name pay-e2e-bot --network "$NET" -e TZ=Asia/Shanghai -e PYTHONUNBUFFERED=1 \
    -v "$BASE/src:/app" -v "$BASE/out:/out" -v "$BASE/pipcache:/root/.cache/pip" -w /app "$PY" \
    sleep infinity >/dev/null
  docker exec pay-e2e-bot pip install -q --root-user-action=ignore -r requirements.txt
  log "初始化 Emby（启动向导 API）"
  local out key
  write_env "$BASE/emby.env" "EMBY_ADMIN_PASSWORD=$EMBY_ADMIN_PASSWORD"
  out=$(docker exec --env-file "$BASE/emby.env" pay-e2e-bot python scripts/pay_e2e/emby_init.py http://pay-e2e-emby:8096 e2eadmin)
  echo "$out" | grep -v '^EMBY_API_KEY='
  key=$(echo "$out" | sed -n 's/^EMBY_API_KEY=//p')
  [ -n "$key" ] || { log "没有拿到 Emby API key"; return 1; }
  # printf 是 shell 内建，key 不进任何子进程的命令行
  (umask 077; { grep -v '^E2E_EMBY_API_KEY=' "$SECRETS" || true; printf 'E2E_EMBY_API_KEY=%s\n' "$key"; } > "$SECRETS.tmp")
  mv -f "$SECRETS.tmp" "$SECRETS"
  wait_mysql
  for _ in $(seq 1 30); do
    docker exec pay-e2e-bot python -c "import urllib.request;urllib.request.urlopen('http://pay-e2e-mock:8000/healthz',timeout=3)" 2>/dev/null && break
    sleep 2
  done
  log "环境就绪"
  docker ps --filter name=pay-e2e- --format '{{.Names}} {{.Image}} {{.Status}} ports={{.Ports}}'
}

reset_db() {
  local db=$1
  docker exec pay-e2e-mysql sh -c 'MYSQL_PWD=$MYSQL_ROOT_PASSWORD exec mysql -uroot -e "$1"' sh \
    "DROP DATABASE IF EXISTS \`$db\`; CREATE DATABASE \`$db\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;" 2>/dev/null
}

# 写驱动用的 env 文件并输出其路径，参数为数据库名
bot_env() {
  local f=$BASE/bot-$1.env
  write_env "$f" E2E_DB_HOST=pay-e2e-mysql E2E_DB_USER=root "E2E_DB_PWD=$MYSQL_ROOT_PASSWORD" "E2E_DB_NAME=$1" \
    E2E_EMBY_URL=http://pay-e2e-emby:8096 "E2E_EMBY_API_KEY=$E2E_EMBY_API_KEY" \
    "E2E_PAY_PID=$E2E_PAY_PID" "E2E_PAY_KEY=$E2E_PAY_KEY" E2E_GATEWAY_URL=http://pay-e2e-mock:8000/ \
    E2E_MOCK_URL=http://pay-e2e-mock:8000 E2E_NOTIFY_DOMAIN=pay-notify.e2e
  echo "$f"
}

# 判断标准输入里是否含商户 key：模式经 grep -f 从进程替换读入，不出现在 grep 的命令行参数里
contains_key() { grep -qFf <(printf '%s\n' "$E2E_PAY_KEY"); }

cmd_test() {
  source "$SECRETS"
  reset_db embyboss
  # 每次从干净的源码副本运行：驱动会在工作目录写 config.json 和 log/
  docker exec pay-e2e-bot sh -c 'rm -rf /run-src && mkdir /run-src && cd /app && tar --exclude=./log --exclude=./config.json -cf - . | tar -xf - -C /run-src'
  local filter=${1:-} envf py_rc rc=0
  envf=$(bot_env embyboss)
  # 驱动有场景 FAIL 时以非 0 退出；grep 没有匹配行也返回非 0，所以取管道第一段的退出码
  set +e
  docker exec --env-file "$envf" -e E2E_SCENARIOS="$filter" -e E2E_OUT=/out -w /run-src pay-e2e-bot \
    python scripts/pay_e2e.py 2>&1 | tee "$BASE/out/run.log" | grep -E '^(RESULT|SUMMARY|\[e2e\])'
  py_rc=${PIPESTATUS[0]}
  set -e
  if [ "$py_rc" -ne 0 ]; then
    echo "DRIVER FAIL：scripts/pay_e2e.py 退出码 $py_rc（有场景未通过或驱动异常，完整输出见 $BASE/out/run.log）"
    rc=1
  fi
  docker exec pay-e2e-bot sh -c 'cat /run-src/log/*.txt' > "$BASE/out/bot-file.log" || true
  # Bot 侧日志里不能出现商户 key（loguru 文件日志 + 进程输出）
  if contains_key < "$BASE/out/bot-file.log" || contains_key < "$BASE/out/run.log"; then
    echo "KEY_SCAN FAIL：Bot 日志中出现了商户 key"
    rc=1
  else
    echo "KEY_SCAN PASS：Bot 文件日志和进程输出中都没有商户 key"
  fi
  return "$rc"
}

cmd_import_check() {
  source "$SECRETS"
  reset_db embyboss_ic
  docker exec pay-e2e-bot sh -c 'rm -rf /ic-src && mkdir /ic-src && cd /app && tar --exclude=./log --exclude=./config.json -cf - . | tar -xf - -C /ic-src'
  write_env "$BASE/ic.env" DB_HOST=pay-e2e-mysql DB_USER=root "DB_PWD=$MYSQL_ROOT_PASSWORD" DB_NAME=embyboss_ic
  docker exec --env-file "$BASE/ic.env" -w /ic-src pay-e2e-bot python scripts/startup_import_check.py 2>&1 | grep -E '^IMPORT_CHECK' || true
}

cmd_realbot() {
  source "$SECRETS"
  for v in E2E_BOT_NAME E2E_BOT_TOKEN E2E_API_ID E2E_API_HASH E2E_OWNER E2E_GROUP; do
    [ -n "${!v:-}" ] || { log "缺少环境变量 $v"; return 1; }
  done
  reset_db embyboss
  docker exec pay-e2e-bot sh -c 'rm -rf /run-src && mkdir /run-src && cd /app && tar --exclude=./log --exclude=./config.json -cf - . | tar -xf - -C /run-src'
  local envf; envf=$(bot_env embyboss)
  # E2E_BOT_TOKEN 等只写变量名，docker 从当前环境取值，不进命令行
  docker exec -it --env-file "$envf" -e E2E_TELEGRAM=real -e E2E_BOT_NAME -e E2E_BOT_TOKEN -e E2E_API_ID \
    -e E2E_API_HASH -e E2E_OWNER -e E2E_GROUP -w /run-src pay-e2e-bot python scripts/pay_e2e.py
}

cmd_pay() {
  local no=${1:?用法：run.sh pay 订单号 [notify]} notify=${2:-normal}
  docker exec pay-e2e-bot python -c "import json,sys,urllib.request as u;r=u.Request('http://pay-e2e-mock:8000/_mock/pay',json.dumps({'out_trade_no':sys.argv[1],'notify':sys.argv[2]}).encode(),{'Content-Type':'application/json'});print(u.urlopen(r).read().decode())" "$no" "$notify"
}

cmd_down() {
  check_base
  log "删除容器"
  docker rm -f -v pay-e2e-bot pay-e2e-mock pay-e2e-emby pay-e2e-mysql 2>/dev/null || true
  docker network rm "$NET" 2>/dev/null || true
  log "删除本次新拉的镜像"
  for img in "${IMAGES[@]}" ${EXTRA_IMAGES:-}; do
    if grep -qx "PRE_EXISTING $img" "$BASELINE" 2>/dev/null; then
      log "保留原有镜像 $img"
    else
      docker rmi "$img" >/dev/null 2>&1 && log "已删除 $img" || true
    fi
  done
  log "删除目录 $BASE"
  rm -rf "$BASE"
}

cmd_verify() {
  local now; now=$(mktemp)
  snapshot > "$now"
  local ok=1
  diff --strip-trailing-cr <(grep -v '^PRE_EXISTING' "$BASELINE") "$now" || ok=0
  if [ -e "$BASE" ]; then
    echo "残留目录：$BASE"
    ok=0
  fi
  rm -f "$now"
  if [ "$ok" = 1 ]; then
    echo "VERIFY PASS：与基线一致，无残留"
  else
    echo "VERIFY FAIL：与基线不一致（见上方 diff / 残留目录）"
    return 1
  fi
}

case "${1:-}" in
  baseline) cmd_baseline ;;
  up) cmd_up ;;
  test) shift; cmd_test "${1:-}" ;;
  import-check) cmd_import_check ;;
  realbot) cmd_realbot ;;
  pay) shift; cmd_pay "$@" ;;
  down) cmd_down ;;
  verify) cmd_verify ;;
  *) sed -n '2,22p' "$0"; exit 1 ;;
esac
