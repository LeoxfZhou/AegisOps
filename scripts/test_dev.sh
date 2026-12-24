#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
bash -n scripts/dev.sh
tmp=$(mktemp -d)
runner=
cleanup() {
  if [[ -n $runner ]]; then kill -TERM "$runner" 2>/dev/null || :; wait "$runner" || :; fi
  if [[ -f $tmp/.env ]]; then /bin/chmod 600 "$tmp/.env"; fi
  /bin/rm -rf "$tmp"
}
trap cleanup EXIT
mkdir -p "$tmp"/{scripts,bin,backend,frontend,sandbox-app}
cp scripts/dev.sh "$tmp/scripts/"
for launcher in Start-AegisOps.command Stop-AegisOps.command; do
  [[ -x $launcher ]] && bash -n "$launcher" || exit 1
  cp "$launcher" "$tmp/"
done
unset AEGISOPS_AUTO_START_DOCKER AEGISOPS_DOCKER_TIMEOUT_SECONDS
cp .env.example "$tmp/"
cd "$tmp"
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy NO_PROXY no_proxy
unset LLM_API_KEY LLM_BASE_URL FAST_MODEL STRONG_MODEL OLLAMA_BASE_URL SANDBOX_ADMIN_TOKEN POSTGRES_PASSWORD
export LOG="$tmp/calls"
OLDPATH=$PATH
export PATH="$tmp/bin"
for tool in bash dirname mkdir rmdir cat rm sleep grep node mkfifo chmod cp; do
  /bin/ln -s "$(PATH=$OLDPATH command -v "$tool")" "bin/$tool"
done
cat > bin/stub <<'STUB'
#!/usr/bin/env bash
set -eu
cmd=${0##*/}
echo "${PWD##*/} $cmd $*" >> "$LOG"
case "$cmd $*" in
  'scutil --proxy')
    echo called >> "$LOG.scutil"
    cat <<PROXY
<dictionary> {
  HTTPEnable : 1
  HTTPProxy : proxy.test
  HTTPPort : 8080
  HTTPSEnable : ${SECURE_ENABLED:-1}
  HTTPSProxy : secure.test
  HTTPSPort : 8888
}
PROXY
    exit 0 ;;
  'docker compose up '*|'uv run python '*|'uv run uvicorn '*)
    printf '%s\n' "${HTTP_PROXY-}|${HTTPS_PROXY-}|${http_proxy-}|${https_proxy-}|${ALL_PROXY-}|${all_proxy-}|${NO_PROXY-}|${no_proxy-}" >> "$LOG.proxy" ;;
esac
log_fixture() {
  if [[ ${CHECK_OFFLINE:-} == yes ]]; then
    echo 'LLM_API_KEY=SECRET_TEST_MARKER'
  else
    echo SECRET_TEST_MARKER
  fi
}
case "$cmd $*" in
  'uname -s') echo Darwin ;;
  'open -a Docker') : > "$LOG.desktop" ;;
  'docker info')
    if [[ ${COLD:-} == yes ]]; then
      [[ -f $LOG.desktop ]] || exit 1
      if [[ ! -f $LOG.retry ]]; then : > "$LOG.retry"; exit 1; fi
    fi
    exit "${DAEMON_STATUS:-0}" ;;
  'curl '*8000/health|'curl '*3000)
    port=${!#}
    port=${port##*:}
    port=${port%/health}
    if [[ ! -f $LOG.$port ]]; then : > "$LOG.$port"; exit 1; fi
    : > "$LOG.ready.$port" ;;
  'open http://localhost:3000')
    [[ -f $LOG.ready.8000 && -f $LOG.ready.3000 ]] || : > "$LOG.early"
    : > "$LOG.browser" ;;
  'docker compose version') exit "${COMPOSE_STATUS:-0}" ;;
  'docker compose up '*)
    if [[ ${CHECK_OFFLINE:-} == yes ]]; then
      [[ $COMPOSE_DISABLE_ENV_FILE == 1 && ${COMPOSE_ENV_FILES+x} != x && $SANDBOX_ADMIN_TOKEN == '' ]] || exit 11
      [[ $POSTGRES_HOST == 127.0.0.1 && $POSTGRES_DB == aegisops && $POSTGRES_USER == aegisops &&
         $POSTGRES_PASSWORD == local-demo-only && $POSTGRES_PORT == 5432 ]] || exit 12
      : > "$LOG.isolated"
    fi
    log_fixture; exit "${BUILD_STATUS:-0}" ;;
  'docker compose port '*) exit 1 ;;
  'uv run uvicorn '*|'npm run dev')
    if [[ ${CHECK_OFFLINE:-} == yes ]]; then
      [[ $LLM_API_KEY == '' && $LLM_BASE_URL == http://127.0.0.1:1/v1 ]] || exit 9
      [[ ${AEGISOPS_OFFLINE_MODE:-} == 1 && ${NEXT_PUBLIC_API_BASE_URL:-} == http://127.0.0.1:8000 ]] || exit 10
    fi
    echo "$$" > "$LOG.$cmd"
    echo running
    log_fixture
    sleep 60 &
    child=$!
    echo "$child" > "$LOG.$cmd.child"
    if [[ $cmd == npm && ${CRASH:-} == yes ]]; then sleep 0.4; exit 7; fi
    wait "$child" ;;
  'uv run python '*live*) exit 8 ;;
  'uv run ruff '* ) exit "${RUFF_STATUS:-0}" ;;
esac
STUB
chmod +x bin/stub
for tool in uv npm npx curl lsof uname open; do /bin/ln -s stub "bin/$tool"; done
dev() { bash scripts/dev.sh "$@"; }
fail() { echo "FAIL $*" >&2; exit 1; }
reject() { if dev "$@" >out 2>&1; then fail "$* succeeded"; fi; }
contains() { grep -Fq -- "$1" "${2:-out}" || fail "missing $1"; }
# Keep grep independent of command output containing sensitive values.
safe() { if grep -q SECRET_TEST_MARKER out; then fail "secret leaked"; fi; }
guide() {
  contains 'cp .env.example .env'
  grep 'LLM_BASE_URL.*LLM_API_KEY.*FAST_MODEL.*STRONG_MODEL' out >/dev/null || fail models
  grep 'make up.*make up-offline' out >/dev/null || fail offline
  safe
}
/bin/ln -s stub bin/scutil
/bin/ln -s ../scripts/dev.sh bin/aegisops
dev help >out
contains 'up [--offline]'
dev >out
contains 'eval-live'
(cd frontend && aegisops eval)
contains 'backend uv run python ../eval/run_eval.py --mode offline' "$LOG"
[[ ! -e $LOG.scutil ]] || fail 'offline proxy lookup'
echo 'PASS help, no arguments and symlink from another directory'
local_hosts=127.0.0.1,localhost,::1
auto_proxy="http://proxy.test:8080|http://secure.test:8888|||||$local_hosts|$local_hosts"
reject eval-live
contains "$auto_proxy" "$LOG.proxy"
SECURE_ENABLED=0 reject eval-live
contains "http://proxy.test:8080||||||$local_hosts|$local_hosts" "$LOG.proxy"
rm "$LOG.scutil"
https_proxy=http://manual.test:1234 reject eval-live
contains '|||http://manual.test:1234||||' "$LOG.proxy"
[[ ! -e $LOG.scutil ]] || fail 'manual proxy lookup'
echo 'PASS eval-live automatic, disabled and manual proxy'
reject up
contains docker
/bin/ln -s stub bin/docker
COMPOSE_STATUS=1 reject up
contains 'docker compose'
DAEMON_STATUS=1 reject up
contains daemon
reject up
guide
cp .env.example .env
echo 'SANDBOX_ADMIN_TOKEN=SECRET_TEST_MARKER' >> .env
echo 'LLM_API_KEY="  " # blank' >> .env
reject up
guide
cat > mock-fetch.cjs <<'JS'
global.fetch = async url => {
  if (url.href !== 'http://127.0.0.1:11434/api/tags' || !process.env.MODELS) throw Error()
  return {ok:true, json:async () => ({models:process.env.MODELS.split(',').map(name => ({name}))})}
}
JS
export NODE_OPTIONS="--require=$tmp/mock-fetch.cjs"
echo 'LLM_BASE_URL=http://127.0.0.1:11434/v1' >> .env
reject up
contains '无法连接本机 Ollama'
MODELS=qwen2.5:3b reject up
contains '缺少所需模型'
MODELS=qwen2.5:3b,qwen2.5:7b BUILD_STATUS=4 reject up
contains 'compose up --build -d' "$LOG"
: > "$LOG"
unset NODE_OPTIONS
echo 'PASS Compose, daemon and Ollama preflight'
echo 'LLM_API_KEY=SECRET_TEST_MARKER' >> .env
echo 'LLM_BASE_URL=https://example.invalid/v1' >> .env
rm bin/lsof
cat > bin/lsof <<'PORT'
#!/usr/bin/env bash
[[ $* == *:8002* ]] || exit 1
echo "other 123"
PORT
chmod +x bin/lsof
reject up
contains 8002
safe
if grep -q 'compose up' "$LOG"; then fail preflight; fi
rm bin/lsof
/bin/ln -s stub bin/lsof
echo 'PASS dependencies, configuration, secrecy, port conflict'
: > "$LOG.proxy"
BUILD_STATUS=3 reject up
contains "$auto_proxy" "$LOG.proxy"
echo 'PASS automatic proxy for up'
safe
contains 'docker compose down' "$LOG"
echo 'PASS partial Compose failure'
start() {
  rm -f "$LOG".{uv,npm}{,.child}
  : > "$LOG"
  SANDBOX_ADMIN_TOKEN=SECRET_TEST_MARKER POSTGRES_PASSWORD=SECRET_TEST_MARKER POSTGRES_DB=wrong \
  POSTGRES_USER=wrong POSTGRES_PORT=6543 POSTGRES_HOST=wrong COMPOSE_ENV_FILES=.env \
  NEXT_PUBLIC_API_BASE_URL=https://example.invalid CHECK_OFFLINE=yes bash scripts/dev.sh up --offline >out 2>&1 &
  runner=$!
  for ((i=0;i<120;i++)); do
    if [[ -s $LOG.uv.child && -s $LOG.npm.child ]]; then return; fi
    sleep 0.1
  done
  safe
  fail startup
}
stopped() {
  runner=
  for pidfile in "$LOG".{uv,npm}{,.child}; do
    if kill -0 "$(cat "$pidfile")" 2>/dev/null; then fail "orphan $pidfile"; fi
  done
  contains 'docker compose down' "$LOG"
  if grep -q 'down -v' "$LOG"; then fail volume; fi
  safe
}
cat > guard.cjs <<'JS'
const fs = require('node:fs')
const path = require('node:path')
for (const key of ['existsSync', 'readFileSync', 'openSync', 'statSync']) {
  const original = fs[key]
  fs[key] = function (file, ...args) {
    if (typeof file === 'string' && path.resolve(file) === path.resolve('.env')) {
      fs.appendFileSync(process.env.LOG + '.access', key + '\n')
      throw Error('offline dotenv access')
    }
    return original.call(this, file, ...args)
  }
}
JS
chmod 000 .env
rm -f "$LOG.scutil"
: > "$LOG.proxy"
HTTP_PROXY=http://manual.test:1234 NODE_OPTIONS="--require=$tmp/guard.cjs" start
sleep 0.5
[[ -f $LOG.isolated && $(cat .aegisops/mode) == offline ]] || fail 'offline Compose defaults'
if dev up --auto-open >mismatch 2>&1; then fail 'reopened offline as online'; fi
contains '当前运行模式为 offline' mismatch
[[ ! -e $LOG.browser ]] || fail 'opened wrong mode'
echo 'PASS offline Compose defaults and offline mode guard'
kill -TERM "$runner"
wait "$runner" || :
chmod 600 .env
[[ ! -e $LOG.access ]] || fail 'offline dotenv access'
[[ ! -e $LOG.scutil ]] || fail 'offline startup proxy lookup'
if grep -qvFx "||||||$local_hosts|$local_hosts" "$LOG.proxy"; then fail 'offline startup proxy'; fi
echo 'PASS offline startup proxy isolation'
stopped
for source in compose backend frontend; do contains "[$source] LLM_API_KEY=[hidden]"; done
echo 'PASS offline logs without touching mode-000 .env'
contains '离线'
contains '[backend] running'
contains '[frontend] running'
contains http://localhost:3000
contains http://127.0.0.1:8000/docs
for port in 8001 8002 8003; do contains "127.0.0.1:$port/health" "$LOG"; done
echo 'PASS offline stack, health, logs, signal and process trees'
CRASH=yes start
if wait "$runner"; then fail crash; fi
[[ ! -e $LOG.scutil ]] || fail 'offline proxy lookup without manual proxy'
stopped
echo 'PASS child failure cleanup'
rm -f "$LOG".{uv,npm}{,.child}
: > "$LOG"
node <<'JS' >out 2>&1
const fs = require('node:fs')
const proc = require('node:child_process').spawn('bash', ['scripts/dev.sh', 'up'], {stdio:'inherit'})
const timeout = setTimeout(() => proc.kill('SIGTERM'), 10000)
const poll = setInterval(() => {
  if (['uv','npm'].every(k => fs.existsSync(process.env.LOG + '.' + k + '.child'))) {
    clearInterval(poll)
    proc.kill('SIGINT')
  }
}, 100)
proc.on('exit', code => {
  clearTimeout(timeout)
  clearInterval(poll)
  process.exitCode = code === 130 ? 0 : 1
})
JS
stopped
if grep -q ' open ' "$LOG"; then fail 'unexpected open'; fi
echo 'PASS regular startup and SIGINT'
rm -f "$LOG.scutil"
HTTP_PROXY=http://manual.test:1234 NODE_OPTIONS="--require=$tmp/guard.cjs" \
  AEGISOPS_DOCKER_TIMEOUT_SECONDS=1 DAEMON_STATUS=1 reject up --offline --auto-open
[[ ! -e $LOG.scutil && ! -e $LOG.access ]] || fail 'offline auto-open isolation'
contains 'Docker Desktop 就绪超时'
rm -f "$LOG.desktop" "$LOG".{uv,npm}{,.child}
: > "$LOG"
(cd backend && COLD=yes AEGISOPS_DOCKER_TIMEOUT_SECONDS=5 exec ../Start-AegisOps.command) >out 2>&1 &
runner=$!
for ((i=0;i<100;i++)); do
  [[ ! -f $LOG.browser ]] || break
  sleep 0.1
done
contains 'open -a Docker' "$LOG"
contains 'open http://localhost:3000' "$LOG"
[[ -e $LOG.retry && -e $LOG.browser && ! -e $LOG.early ]] || fail readiness
echo 'PASS Docker Desktop timeout, retry and browser after both health checks'
rm "$LOG.browser"
[[ $(cat .aegisops/mode) == online ]] || fail 'online mode'
reject up --offline --auto-open
contains '当前运行模式为 online'
[[ ! -e $LOG.browser ]] || fail 'reopened online as offline'
echo 'PASS online mode guard'
DAEMON_STATUS=1 dev up --auto-open >again
contains '已在运行' again
[[ -f $LOG.browser ]] || fail 'reopen'
(cd frontend && ../Stop-AegisOps.command) >stopout
contains '已停止' stopout
wait "$runner"
stopped
echo 'PASS active instance, executable Start and Stop launchers'

rm .env
start
echo 'PASS offline startup without .env'
dev down
wait "$runner" || :
stopped
dev down
dev down
reject reset </dev/null
reject reset <<< no
if grep -q 'down -v' "$LOG"; then fail confirmation; fi
dev reset --yes
contains 'docker compose down -v' "$LOG"
echo 'PASS active and repeated down, reset confirmation'
: > "$LOG"
RUFF_STATUS=2 reject test
if grep -q npm "$LOG"; then fail fail-fast; fi
dev test
contains 'sandbox-app uv run pytest -v' "$LOG"
contains 'backend uv run ruff check ../eval' "$LOG"
contains 'frontend npm run build' "$LOG"
rm -f "$LOG.scutil"
: > "$LOG.proxy"
HTTPS_PROXY=http://manual.test:1234 dev eval
[[ ! -e $LOG.scutil && $(cat "$LOG.proxy") == '|||||||' ]] || fail 'offline eval proxy'
echo 'PASS offline eval proxy isolation'
contains '--mode offline' "$LOG"
reject eval-live
contains '--mode live' "$LOG"
echo 'PASS test and eval dispatch, failure propagation'
echo '0 failed'
