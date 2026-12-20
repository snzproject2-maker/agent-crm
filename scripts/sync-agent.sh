#!/usr/bin/env bash
# Синхронизация мозга агента (запускать по cron каждые 5 минут).
# Гарантии: одна копия за раз (flock), таймауты, без потери локальных правок.
set -u
cd "$(dirname "$0")/.." || exit 1
LOCK="/tmp/agent-brain-sync.lock"
LOG="scripts/sync.log"

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "$(date '+%F %T') пропуск: синхронизация уже идёт" >> "$LOG"
  exit 0
fi

g() { timeout 60 git "$@"; }

echo "$(date '+%F %T') sync start" >> "$LOG"
g add -A >> "$LOG" 2>&1
if g commit -q -m "agent memory: автосинхронизация $(date '+%F %T')" >> "$LOG" 2>&1; then
  :
fi
if ! g pull --rebase --autostash >> "$LOG" 2>&1; then
  echo "$(date '+%F %T') конфликт/ошибка pull — продолжаю без push" >> "$LOG"
  exit 0
fi
if ! g -c push.default=current push origin >> "$LOG" 2>&1; then
  echo "$(date '+%F %T') push не удался (сеть?) — повторится в следующем цикле" >> "$LOG"
fi
echo "$(date '+%F %T') sync done" >> "$LOG"
