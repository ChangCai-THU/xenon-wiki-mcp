#!/bin/bash
# 每周全量刷新 XENON wiki 本地全文索引（由 crontab 调用）。
# 带 flock 防止与正在运行的实例重叠；日志按周滚动保留最近 4 份。
set -u

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCK="$DIR/.refresh.lock"
LOGDIR="$DIR/logs"
mkdir -p "$LOGDIR"
LOG="$LOGDIR/refresh_$(date +%Y%m%d).log"

exec 9>"$LOCK"
if ! flock -n 9; then
    echo "$(date '+%F %T') another refresh is running, skip" >> "$LOG"
    exit 0
fi

{
    echo "============================================================"
    echo "$(date '+%F %T') weekly wiki index refresh started (pid $$)"
    cd "$DIR"
    /usr/bin/python3 build_index.py
    rc=$?
    echo "$(date '+%F %T') refresh finished, exit code $rc"
} >> "$LOG" 2>&1

# 只保留最近 4 份日志
ls -1t "$LOGDIR"/refresh_*.log 2>/dev/null | tail -n +5 | xargs -r rm -f
