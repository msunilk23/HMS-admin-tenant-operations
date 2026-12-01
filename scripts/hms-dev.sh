#!/usr/bin/env bash
# HMS development services manager (standalone server, no Docker).
#
# Checks PostgreSQL and Redis, and runs the HMS backend, worker and frontend dev servers
# inside a tmux session called "hms". Safe to run repeatedly: it only starts what
# is not already running. It never touches the insurance app (port 8000, nginx).
#
# Usage:
#   scripts/hms-dev.sh up        # start whatever is down (default)
#   scripts/hms-dev.sh status    # show what is running
#   scripts/hms-dev.sh down      # stop backend, worker and frontend (DB and Redis keep running)
#   scripts/hms-dev.sh restart   # down + up
#   scripts/hms-dev.sh logs [backend|worker|frontend]   # follow a log file
#   scripts/hms-dev.sh attach    # open the tmux session (Ctrl-b d to leave it running)
#   scripts/hms-dev.sh test [pytest args]        # run backend tests against hms_test
#
# After a reboot: add to crontab (crontab -e):
#   @reboot sleep 30 && /app/HMS/scripts/hms-dev.sh up >> /app/HMS/logs/reboot.log 2>&1

set -u

# ---- Settings (override with environment variables if needed) ----------------
HMS_ROOT="${HMS_ROOT:-/app/HMS}"
BACKEND_DIR="$HMS_ROOT/backend"
FRONTEND_DIR="$HMS_ROOT/frontend"
VENV="$BACKEND_DIR/.venv"
LOG_DIR="$HMS_ROOT/logs"
SESSION="${HMS_TMUX_SESSION:-hms}"

BACKEND_HOST="127.0.0.1"
BACKEND_PORT="${HMS_BACKEND_PORT:-8100}"
FRONTEND_PORT="${HMS_FRONTEND_PORT:-5183}"
PG_HOST="localhost"
PG_PORT="5432"
REDIS_PORT="6379"
PROTECTED_PORTS="80 8000"            # insurance app — never bind or kill these

# ---- Helpers -----------------------------------------------------------------
c_ok=$'\e[32m'; c_bad=$'\e[31m'; c_warn=$'\e[33m'; c_off=$'\e[0m'
[ -t 1 ] || { c_ok=""; c_bad=""; c_warn=""; c_off=""; }
ok()   { printf '%s[ OK ]%s %s\n'   "$c_ok"   "$c_off" "$*"; }
bad()  { printf '%s[FAIL]%s %s\n'   "$c_bad"  "$c_off" "$*"; }
warn() { printf '%s[WARN]%s %s\n'   "$c_warn" "$c_off" "$*"; }
info() { printf '       %s\n' "$*"; }

port_listening() { ss -ltn "( sport = :$1 )" 2>/dev/null | grep -q LISTEN; }

wait_for() {  # wait_for <seconds> <command...>
  local secs="$1"; shift
  for _ in $(seq 1 "$secs"); do "$@" >/dev/null 2>&1 && return 0; sleep 1; done
  return 1
}

can_sudo() { sudo -n true 2>/dev/null; }

check_guard_ports() {
  for p in $PROTECTED_PORTS; do
    if [ "$p" = "$BACKEND_PORT" ] || [ "$p" = "$FRONTEND_PORT" ]; then
      bad "HMS is configured to use port $p, which belongs to the insurance app. Aborting."
      exit 1
    fi
  done
}

check_files() {
  local missing=0
  [ -d "$BACKEND_DIR" ]            || { bad "Backend folder missing: $BACKEND_DIR"; missing=1; }
  [ -x "$VENV/bin/python" ]        || { bad "Python venv missing: $VENV (run: python3.12 -m venv .venv && pip install -r requirements.txt)"; missing=1; }
  [ -e "$BACKEND_DIR/.env" ]       || { bad "backend/.env missing (should link to ../.env)"; missing=1; }
  if [ ! -d "$FRONTEND_DIR" ]; then
    bad "Frontend folder missing: $FRONTEND_DIR"; missing=1
  elif [ ! -d "$FRONTEND_DIR/node_modules" ]; then
    warn "frontend/node_modules missing — running npm ci"; (cd "$FRONTEND_DIR" && npm ci) || missing=1
  fi
  command -v tmux >/dev/null       || { bad "tmux not installed (sudo apt install tmux)"; missing=1; }
  if [ -e "$BACKEND_DIR/.env" ]; then
    local keyfile
    keyfile="$(grep -E '^INTEGRATION_MASTER_KEY_FILE=' "$BACKEND_DIR/.env" | cut -d= -f2-)"
    if [ -n "$keyfile" ] && [ ! -r "$keyfile" ]; then
      bad "Integration master key file not readable: $keyfile"; missing=1
    fi
    if grep -qE '^([A-Z_]+)=\1=' "$BACKEND_DIR/.env"; then
      bad ".env has a doubled setting name (e.g. NAME=NAME=value):"
      grep -nE '^([A-Z_]+)=\1=' "$BACKEND_DIR/.env" | cut -d= -f1-2 | sed 's/^/       /'
      missing=1
    fi
  fi
  [ "$missing" -eq 0 ] || exit 1
}

# ---- System services: PostgreSQL and Redis ------------------------------------
ensure_service() {  # ensure_service <label> <systemd unit> <check command...>
  local label="$1" unit="$2"; shift 2
  if "$@" >/dev/null 2>&1; then ok "$label is running"; return 0; fi
  warn "$label is not responding — trying to start $unit"
  if can_sudo; then
    sudo -n systemctl start "$unit"
  elif [ -t 0 ]; then
    sudo systemctl start "$unit"
  else
    bad "$label is down and sudo needs a password. Run: sudo systemctl start $unit"
    return 1
  fi
  if wait_for 20 "$@"; then ok "$label started"; else bad "$label did not start — check: sudo systemctl status $unit"; return 1; fi
}

pg_ready()    { pg_isready -h "$PG_HOST" -p "$PG_PORT" -q; }
redis_ready() { redis-cli -p "$REDIS_PORT" ping | grep -q PONG; }

# The PostgreSQL unit on Ubuntu is "postgresql" (it starts all clusters).
ensure_infra() {
  local rc=0
  ensure_service "PostgreSQL" "postgresql" pg_ready    || rc=1
  ensure_service "Redis"      "redis-server" redis_ready || rc=1
  return $rc
}

check_databases() {
  local url
  url="$(grep -E '^DATABASE_URL=' "$BACKEND_DIR/.env" | cut -d= -f2- | sed 's/+asyncpg//')"
  if [ -z "$url" ]; then bad "DATABASE_URL not set in .env"; return 1; fi
  if psql "$url" -qAtc "select 1" >/dev/null 2>&1; then
    ok "Database 'hms' reachable as configured in .env"
  else
    bad "Cannot connect with DATABASE_URL from .env (wrong password, or database missing)"; return 1
  fi
  if psql "${url%/hms}/hms_test" -qAtc "select 1" >/dev/null 2>&1; then
    ok "Test database 'hms_test' reachable"
  else
    warn "Test database 'hms_test' not reachable — tests will fail"
  fi
}

# ---- App processes in tmux ------------------------------------------------------
ensure_session() {
  tmux has-session -t "$SESSION" 2>/dev/null || tmux new-session -d -s "$SESSION" -n shell -c "$HMS_ROOT"
}

window_exists() { tmux list-windows -t "$SESSION" -F '#W' 2>/dev/null | grep -qx "$1"; }

backend_healthy()  { curl -fsS "http://$BACKEND_HOST:$BACKEND_PORT/health" >/dev/null; }
frontend_healthy() { curl -fsS -o /dev/null "http://127.0.0.1:$FRONTEND_PORT/"; }

start_backend() {
  if backend_healthy; then ok "Backend healthy on $BACKEND_HOST:$BACKEND_PORT"; return 0; fi
  if port_listening "$BACKEND_PORT"; then
    bad "Port $BACKEND_PORT is in use but /health does not answer. Check: ss -ltnp | grep :$BACKEND_PORT"; return 1
  fi
  mkdir -p "$LOG_DIR"
  ensure_session
  window_exists backend && tmux kill-window -t "$SESSION:backend"
  tmux new-window -d -t "$SESSION" -n backend -c "$BACKEND_DIR" \
    "source '$VENV/bin/activate' && uvicorn app.main:app --host $BACKEND_HOST --port $BACKEND_PORT --reload 2>&1 | tee -a '$LOG_DIR/backend.log'; echo; echo 'Backend stopped — press Enter to close'; read"
  if wait_for 40 backend_healthy; then
    ok "Backend started on $BACKEND_HOST:$BACKEND_PORT"
  else
    bad "Backend did not become healthy — see: $0 logs backend"; return 1
  fi
}

start_frontend() {
  if frontend_healthy; then ok "Frontend dev server on port $FRONTEND_PORT"; return 0; fi
  if port_listening "$FRONTEND_PORT"; then
    bad "Port $FRONTEND_PORT is in use by something else. Check: ss -ltnp | grep :$FRONTEND_PORT"; return 1
  fi
  mkdir -p "$LOG_DIR"
  ensure_session
  window_exists frontend && tmux kill-window -t "$SESSION:frontend"
  tmux new-window -d -t "$SESSION" -n frontend -c "$FRONTEND_DIR" \
    "VITE_BACKEND_TARGET=http://localhost:$BACKEND_PORT npm run dev -- --host 0.0.0.0 --port $FRONTEND_PORT --strictPort 2>&1 | tee -a '$LOG_DIR/frontend.log'; echo; echo 'Frontend stopped — press Enter to close'; read"
  if wait_for 60 frontend_healthy; then
    ok "Frontend started on port $FRONTEND_PORT (proxying API to $BACKEND_PORT)"
  else
    bad "Frontend did not start — see: $0 logs frontend"; return 1
  fi
}

# The worker has no port; find it by command line and working directory so other
# apps' processes on this server are never matched.
worker_running() {
  local pid
  for pid in $(pgrep -f -- "-m app.worker" 2>/dev/null); do
    [ "$(readlink "/proc/$pid/cwd" 2>/dev/null)" = "$BACKEND_DIR" ] && return 0
  done
  return 1
}

start_worker() {
  if worker_running; then ok "Worker running"; return 0; fi
  mkdir -p "$LOG_DIR"
  ensure_session
  window_exists worker && tmux kill-window -t "$SESSION:worker"
  tmux new-window -d -t "$SESSION" -n worker -c "$BACKEND_DIR" \
    "source '$VENV/bin/activate' && python -m app.worker 2>&1 | tee -a '$LOG_DIR/worker.log'; echo; echo 'Worker stopped — press Enter to close'; read"
  if wait_for 15 worker_running; then
    ok "Worker started (outbox consumer + periodic jobs)"
  else
    bad "Worker did not start — see: $0 logs worker"; return 1
  fi
}

stop_window() {
  if window_exists "$1"; then
    tmux send-keys -t "$SESSION:$1" C-c 2>/dev/null; sleep 2
    tmux kill-window -t "$SESSION:$1" 2>/dev/null
    ok "Stopped $1"
  else
    info "$1 not running in tmux session '$SESSION'"
  fi
}

# ---- Commands ------------------------------------------------------------------
cmd_status() {
  pg_ready    && ok "PostgreSQL running"           || bad "PostgreSQL down"
  redis_ready && ok "Redis running"                || bad "Redis down"
  backend_healthy  && ok "Backend healthy (:$BACKEND_PORT)"   || bad "Backend not answering on :$BACKEND_PORT"
  frontend_healthy && ok "Frontend up (:$FRONTEND_PORT)"      || bad "Frontend not answering on :$FRONTEND_PORT"
  worker_running   && ok "Worker running"                      || bad "Worker not running"
  if tmux has-session -t "$SESSION" 2>/dev/null; then
    info "tmux session '$SESSION' windows: $(tmux list-windows -t "$SESSION" -F '#W' | tr '\n' ' ')"
  fi
  for p in $PROTECTED_PORTS; do port_listening "$p" && info "Insurance app port $p: in use (not managed here)"; done
}

cmd_up() {
  check_guard_ports
  check_files
  local rc=0
  ensure_infra    || rc=1
  check_databases || rc=1
  if [ "$rc" -ne 0 ]; then bad "Fix the problems above, then run: $0 up"; exit 1; fi
  start_backend   || rc=1
  start_worker    || rc=1
  start_frontend  || rc=1
  echo
  if [ "$rc" -eq 0 ]; then
    ok "HMS dev environment is up."
    info "App:     http://$(hostname -I | awk '{print $1}'):$FRONTEND_PORT"
    info "API docs: http://127.0.0.1:$BACKEND_PORT/api/docs (on the server)"
    info "Session: $0 attach   (Ctrl-b d to detach)"
  else
    exit 1
  fi
}

cmd_down() { stop_window frontend; stop_window worker; stop_window backend; }

cmd_logs() {
  local which="${1:-backend}"
  local f="$LOG_DIR/$which.log"
  [ -f "$f" ] || { bad "No log yet: $f"; exit 1; }
  tail -n 100 -f "$f"
}

cmd_test() {
  check_files
  ensure_infra || exit 1
  local url test_url
  url="$(grep -E '^DATABASE_URL=' "$BACKEND_DIR/.env" | cut -d= -f2-)"
  test_url="${url%/hms}/hms_test"
  case "$test_url" in
    */hms_test) ;;
    *) bad "Could not derive hms_test URL from DATABASE_URL; refusing to run tests."; exit 1 ;;
  esac
  cd "$BACKEND_DIR" || exit 1
  # shellcheck disable=SC1091
  source "$VENV/bin/activate"
  DATABASE_URL="$test_url" alembic upgrade head || exit 1
  DATABASE_URL="$test_url" python -m pytest "${@:-tests/}" -q
}

case "${1:-up}" in
  up)       cmd_up ;;
  status)   cmd_status ;;
  down)     cmd_down ;;
  restart)  cmd_down; cmd_up ;;
  logs)     shift; cmd_logs "${1:-backend}" ;;
  attach)   tmux attach -t "$SESSION" ;;
  test)     shift; cmd_test "$@" ;;
  -h|--help|help) sed -n '2,20p' "$0" ;;
  *) echo "Unknown command: $1 (try: up, status, down, restart, logs, attach, test)"; exit 2 ;;
esac
