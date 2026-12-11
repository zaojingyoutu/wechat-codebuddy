#!/bin/bash
# 看守 wechat-workbuddy-gateway 的 main.py：进程不在就拉起。
# 不停 codebuddy_worker.py（worker 由 main.py 管理，这里不检查、不停止）。
# 用法：crontab 每 5 分钟跑一次。路径自适应，不写死用户目录。

set -eu

# 项目目录 = 本脚本所在目录
WPI_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG_FILE="$WPI_DIR/monitor.log"
TIMESTAMP=$(date '+%Y-%m-%d %H:%M:%S')
WPI_PY="$(command -v python3 || echo /usr/bin/python3)"
WPI_MAIN="$WPI_DIR/main.py"
WPI_LOG="$WPI_DIR/gateway.log"
LOCK="/tmp/wechat-workbuddy-gateway.lock"
ENV_FILE="$WPI_DIR/state/.env"

exec 9>"$LOCK"
if ! flock -n 9; then
    echo "[$TIMESTAMP] lock busy, skip" >> "$LOG_FILE"
    exit 0
fi

if [ -f "$ENV_FILE" ]; then
    # shellcheck disable=SC1090
    set -a; . "$ENV_FILE"; set +a
fi

# 找 main.py 进程（精确匹配本项目目录 + main.py，避免误杀其它 python）
wpi_pids() {
    local pid cmd
    for pid in /proc/[0-9]*; do
        cmd=$(tr '\0' ' ' < "$pid/cmdline" 2>/dev/null || true)
        case "$cmd" in
            *wechat-workbuddy-gateway/main.py*) echo "${pid#/proc/}" ;;
        esac
    done
}

wpi=$(wpi_pids | tr '\n' ' ')
wpi=${wpi%% }
if [ -z "$wpi" ]; then
    echo "[$TIMESTAMP] gateway not running, starting" >> "$LOG_FILE"
    cd "$WPI_DIR" || exit 1
    if [ -z "${WPI_RESTART_REASON:-}" ]; then
        WPI_RESTART_REASON="看守脚本发现进程不在，已重新拉起"
    fi
    export WPI_RESTART_REASON
    nohup "$WPI_PY" -u "$WPI_MAIN" >> "$WPI_LOG" 2>&1 < /dev/null 9>&- &
    echo $! > "$WPI_DIR/gateway.pid"
    sleep 2
    wpi=$(wpi_pids | tr '\n' ' ')
    wpi=${wpi%% }
    if [ -n "$wpi" ]; then
        echo "[$TIMESTAMP] gateway started pid $wpi" >> "$LOG_FILE"
    else
        echo "[$TIMESTAMP] ERROR failed to start gateway (see gateway.log)" >> "$LOG_FILE"
    fi
else
    echo "[$TIMESTAMP] gateway running pid $wpi" >> "$LOG_FILE"
fi
