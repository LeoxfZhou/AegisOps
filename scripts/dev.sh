#!/usr/bin/env bash
set -euo pipefail
auto_open=no
case "$*" in
  'up --auto-open'|'up --offline --auto-open') auto_open=yes ;;
esac
case "$*" in
  ''|help)
    echo '用法: aegisops up [--offline] [--auto-open] | down | reset [--yes] | test | eval | eval-live | help'
    exit 0 ;;
  'up --offline'|'up --offline --auto-open'|eval)
    offline=yes
    requested_mode=offline
    unset COMPOSE_ENV_FILES
    export COMPOSE_DISABLE_ENV_FILE=1 SANDBOX_ADMIN_TOKEN=''
    export POSTGRES_HOST=127.0.0.1 POSTGRES_DB=aegisops POSTGRES_USER=aegisops
    export POSTGRES_PASSWORD=local-demo-only POSTGRES_PORT=5432
    unset SANDBOX_ORDER_GATEWAY_URL SANDBOX_INVENTORY_SERVICE_URL SANDBOX_PAYMENT_WORKER_URL
    unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy ;;
  up|'up --auto-open'|eval-live) offline=no; requested_mode=online ;;
esac
script=$(node -e 'console.log(require("node:fs").realpathSync(process.argv[1]))' -- "$0")
cd "${script%/*}/.."
state=.aegisops
pidfile=$state/supervisor.pid
die() { echo "$*" >&2; exit 1; }

setup_proxy() {
  [[ $offline != yes ]] || return 0
  [[ -z ${HTTP_PROXY+x}${HTTPS_PROXY+x}${http_proxy+x}${https_proxy+x} ]] || return 0
  command -v scutil >/dev/null || return 0
  local config key sep value enabled= host= port= secure= shost= sport=
  config=$(scutil --proxy 2>/dev/null) || return 0
  while read -r key sep value; do
    [[ $sep == : ]] || continue
    case $key in
      HTTPEnable) enabled=$value ;;
      HTTPProxy) host=$value ;;
      HTTPPort) port=$value ;;
      HTTPSEnable) secure=$value ;;
      HTTPSProxy) shost=$value ;;
      HTTPSPort) sport=$value ;;
    esac
  done <<< "$config"
  if [[ $enabled == 1 && -n $host && $port =~ ^[0-9]{1,5}$ ]] && ((10#$port > 0 && 10#$port <= 65535)); then
    export HTTP_PROXY="http://$host:$port"
  fi
  if [[ $secure == 1 && -n $shost && $sport =~ ^[0-9]{1,5}$ ]] && ((10#$sport > 0 && 10#$sport <= 65535)); then
    export HTTPS_PROXY="http://$shost:$sport"
  fi
  if [[ -n ${HTTP_PROXY:-}${HTTPS_PROXY:-} ]]; then
    export NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1
  fi
}

check_config() {
  [[ -f .env ]] || return 1
  node <<'JS'
const {parseEnv} = require('node:util')
const cfg = parseEnv(require('node:fs').readFileSync('.env', 'utf8'))
const get = name => (cfg[name] ?? '').trim()
const url = get('LLM_BASE_URL')
const models = [get('FAST_MODEL'), get('STRONG_MODEL')]
const local = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\]):11434(\/v1)?\/?$/i
const explicit = models.some(m => /^(ollama[/:]|[\w.-]+:[\w.-]+$)/i.test(m))
if (!local.test(url) && (url || !explicit)) process.exit(get('LLM_API_KEY') ? 0 : 1)
const base = url || get('OLLAMA_BASE_URL') || 'http://127.0.0.1:11434'
if (!local.test(base)) process.exit(2)
async function check() {
  const res = await fetch(new URL('/api/tags', base), {signal: AbortSignal.timeout(4000), redirect:'error'})
  if (!res.ok) process.exit(2)
  const names = (await res.json()).models.map(m => m.name)
  for (const [i, model] of models.entries()) {
    const name = model || ['qwen2.5:3b','qwen2.5:7b'][i]
    if (!names.includes(name) && !names.includes(name + ':latest')) process.exit(3)
  }
}
check().catch(() => process.exit(2))
JS
}

open_browser() {
  open http://localhost:3000 || echo '请手动打开 http://localhost:3000' >&2
}

ensure_docker() {
  if [[ $auto_open != yes && ${AEGISOPS_AUTO_START_DOCKER:-0} != 1 ]] ||
     [[ $(uname -s) != Darwin ]] || ! command -v open >/dev/null; then
    docker info >/dev/null 2>&1 || die '无法连接 Docker daemon'
    return
  fi
  # Bound individual probes too, since docker info can hang during Desktop startup.
  node <<'JS'
const {spawnSync} = require('node:child_process')
const timeout = Number(process.env.AEGISOPS_DOCKER_TIMEOUT_SECONDS ?? 90)
if (!Number.isInteger(timeout) || timeout < 1 || timeout > 90) {
  console.error('AEGISOPS_DOCKER_TIMEOUT_SECONDS 必须为 1 到 90 的整数')
  process.exit(1)
}
const deadline = performance.now() + timeout * 1000
function run(cmd, args, limit) {
  const remaining = Math.ceil(deadline - performance.now())
  return remaining > 0 && spawnSync(cmd, args, {
    stdio: 'ignore', timeout: Math.min(limit, remaining), killSignal: 'SIGKILL'
  }).status === 0
}
const ready = () => run('docker', ['info'], 5000)
if (ready()) process.exit(0)
console.log('正在启动 Docker Desktop…')
if (!run('open', ['-a', 'Docker'], 10000)) {
  console.error(performance.now() >= deadline ? '等待 Docker Desktop 就绪超时' : '无法启动 Docker Desktop，请检查安装。')
  process.exit(1)
}
function poll() {
  if (ready()) return
  const remaining = deadline - performance.now()
  if (remaining <= 0) {
    console.error(`等待 Docker Desktop 就绪超时（${timeout} 秒）`)
    process.exit(1)
  }
  setTimeout(poll, Math.min(1000, remaining))
}
poll()
JS
}

preflight() {
  local tool port owner service target
  for tool in docker uv node npm curl lsof; do
    command -v "$tool" >/dev/null || die "缺少命令 $tool"
  done
  docker compose version >/dev/null 2>&1 || die '缺少 docker compose'
  ensure_docker
  if [[ $offline == yes ]]; then
    echo '离线模式，仅浏览 War Room 和体验靶机，外部模型调用已隔离。'
    export AEGISOPS_OFFLINE_MODE=1 NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8000
    export LLM_API_KEY='' LLM_BASE_URL=http://127.0.0.1:1/v1 OLLAMA_BASE_URL=http://127.0.0.1:1
    export NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1
  else
    check_config 2>/dev/null || {
      case $? in
        2) die '无法连接本机 Ollama，请检查服务和地址。' ;;
        3) die '本机 Ollama 缺少所需模型，请检查 FAST_MODEL 和 STRONG_MODEL。' ;;
      esac
      printf '%s\n' '1. 若缺少 .env，执行 cp .env.example .env' \
        '2. 在本机 .env 填写 LLM_BASE_URL / LLM_API_KEY / FAST_MODEL / STRONG_MODEL' \
        '3. 重跑 make up 或运行 make up-offline 离线体验' >&2
      exit 1
    }
  fi
  for port in 5432 6379 8001 8002 8003 8000 3000; do
    owner=$(lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null || :)
    [[ -n $owner ]] || continue
    case $port in
      5432) service=postgres ;;
      6379) service=redis ;;
      8001) service=order-gateway ;;
      8002) service=inventory-service ;;
      8003) service=payment-worker ;;
      *) service='' ;;
    esac
    if [[ -n $service ]]; then
      target=$(docker compose port "$service" "$port" 2>/dev/null || :)
      [[ $target != "127.0.0.1:$port" ]] || continue
    fi
    die "端口 $port 已占用，监听进程
$owner"
  done
}

# Parse data without sourcing shell code or passing credentials in argv.
prefix() {
  node -e '
    const fs = require("node:fs")
    const file = process.argv[2] !== "yes" && fs.existsSync(".env")
      ? require("node:util").parseEnv(fs.readFileSync(".env","utf8")) : {}
    const secrets = [file, process.env].flatMap(env =>
      ["LLM_API_KEY","SANDBOX_ADMIN_TOKEN","POSTGRES_PASSWORD"].map(k => env[k])).filter(Boolean)
    require("node:readline").createInterface({input: process.stdin}).on("line", line => {
      for (const secret of secrets) line = line.replaceAll(secret, "[hidden]")
      line = line.replace(/(\b(?:LLM_API_KEY|SANDBOX_ADMIN_TOKEN|POSTGRES_PASSWORD)\s*[:=]\s*|\bBearer\s+).*/gi, "$1[hidden]")
      console.log("[" + process.argv[1] + "] " + line)
    })
  ' "$1" "$offline"
}

clear_state() {
  rm -f "$state/backend" "$state/frontend" "$pidfile" "$state/stop" "$state/mode"
  rmdir "$state"
}

groups=''
cleanup() {
  local status=$? pid i
  trap - EXIT
  trap '' INT TERM
  for pid in $groups; do kill -TERM -- "-$pid" 2>/dev/null || :; done
  for ((i=0;i<50;i++)); do
    local alive=no
    for pid in $groups; do
      if kill -0 -- "-$pid" 2>/dev/null; then alive=yes; fi
    done
    [[ $alive == yes ]] || break
    sleep 0.1
  done
  for pid in $groups; do
    kill -KILL -- "-$pid" 2>/dev/null || :
    wait "$pid" 2>/dev/null || :
  done
  docker compose down >/dev/null 2>&1 || { echo "docker compose down 失败" >&2; status=1; }
  clear_state
  exit "$status"
}

up() {
  local port i backend frontend deadline
  preflight
  mkdir -m 700 "$state" 2>/dev/null || die '已有启动记录，请先执行 make down。'
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  echo "$requested_mode" > "$state/mode"
  echo "$$" > "$pidfile"
  docker compose up --build -d 2>&1 | prefix compose
  for port in 8001 8002 8003; do
    for ((i=0;i<60;i++)); do
      [[ ! -f $state/stop ]] || exit 0
      if curl -fs --max-time 2 "http://127.0.0.1:$port/health" >/dev/null; then break; fi
      sleep 1
    done
    ((i < 60)) || die "靶机 $port 健康检查超时"
  done
  # Bash job control gives each launcher and its descendants a separate process group.
  mkfifo "$state/backend" "$state/frontend"
  set -m
  prefix backend < "$state/backend" &
  groups="$!"
  prefix frontend < "$state/frontend" &
  groups="$groups $!"
  (cd backend && exec uv run uvicorn aegisops.api:app --host 127.0.0.1 --port 8000) </dev/null > "$state/backend" 2>&1 &
  backend=$!
  groups="$groups $backend"
  (cd frontend && exec npm run dev) </dev/null > "$state/frontend" 2>&1 &
  frontend=$!
  groups="$groups $frontend"
  echo 'War Room http://localhost:3000  API http://127.0.0.1:8000/docs'
  deadline=$((SECONDS + 120))
  while :; do
    for i in $groups; do
      kill -0 "$i" 2>/dev/null || die '宿主机服务或日志进程意外退出，正在停止全栈。'
    done
    [[ ! -f $state/stop ]] || exit 0
    if [[ $auto_open == yes ]]; then
      if curl --noproxy '*' -fs --max-time 2 http://127.0.0.1:8000/health >/dev/null &&
         curl --noproxy '*' -fs --max-time 2 http://127.0.0.1:3000 >/dev/null; then
        open_browser
        auto_open=no
      elif ((SECONDS >= deadline)); then
        echo '等待前后端就绪超时，请检查日志并手动打开 http://localhost:3000' >&2
        auto_open=no
      fi
    fi
    sleep 0.3
  done
}

down() {
  local pid i
  if [[ -f $pidfile ]]; then
    read -r pid < "$pidfile" || die '启动记录不完整'
    [[ $pid =~ ^[1-9][0-9]*$ ]] || die '启动记录无效'
    # Never signal an arbitrary PID from disk. The owner stops its own groups.
    if kill -0 "$pid" 2>/dev/null; then
      : > "$state/stop"
      for ((i=0;i<300;i++)); do
        [[ -d $state ]] || break
        sleep 0.1
      done
      [[ ! -d $state ]] || die '等待停止超时，请检查启动终端。'
    else
      clear_state
    fi
  fi
  docker compose down "$@" >/dev/null 2>&1 || die "docker compose down 失败"
}

case "$*" in
  up|'up --auto-open'|'up --offline'|'up --offline --auto-open')
    if [[ $auto_open == yes && -f $pidfile ]] && read -r pid < "$pidfile" &&
       [[ $pid =~ ^[1-9][0-9]*$ ]] && kill -0 "$pid" 2>/dev/null; then
      current_mode=unknown
      if [[ -f $state/mode ]]; then
        read -r current_mode < "$state/mode" || current_mode=unknown
      fi
      case "$current_mode" in online|offline) ;; *) current_mode=unknown ;; esac
      [[ $current_mode == "$requested_mode" ]] ||
        die "当前运行模式为 ${current_mode}，请先执行 make down 再启动 ${requested_mode}。"
      echo '服务已在运行。'
      open_browser
      exit 0
    fi
    setup_proxy
    up ;;
  down) down ;;
  reset|'reset --yes')
    if [[ ${2:-} != --yes ]]; then
      printf '将删除 PostgreSQL 数据和复盘。输入 yes 确认清卷 > '
      read -r answer && [[ $answer == yes ]] || die '已取消清卷'
    fi
    down -v ;;
  test)
    (cd sandbox-app && uv run pytest -v)
    (cd backend && uv run pytest -v && uv run ruff check aegisops tests &&
      uv run pytest ../eval/test_eval.py -v && uv run ruff check ../eval)
    (cd frontend && npm run lint && npx tsc --noEmit && npm test && npm run build) ;;
  eval|eval-live)
    mode=offline
    if [[ $1 == eval-live ]]; then
      mode=live
      setup_proxy
    fi
    cd backend
    exec uv run python ../eval/run_eval.py --mode "$mode" --output-dir ../eval/reports ;;
  *) die '用法见 aegisops help 或 make help' ;;
esac
