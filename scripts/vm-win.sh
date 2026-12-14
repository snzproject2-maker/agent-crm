#!/usr/bin/env bash
# Управление Windows-ВМ на ноутбуке (для агента и владельца).
# Использование: ./vm-win.sh {start|start-gui|stop|save|status|ssh|snapshot|restore}
set -u
VM="windows-lira"
SSH_PORT=2222
WIN_USER="agent"
SSH_KEY="$HOME/.ssh/crm_laptop_key"

case "${1:-status}" in
  start)
    VBoxManage startvm "$VM" --type headless >/dev/null 2>&1
    echo "ВМ запущена (headless)";;
  start-gui)
    VBoxManage startvm "$VM" --type gui >/dev/null 2>&1
    echo "ВМ запущена (окно на экране)";;
  stop)
    VBoxManage controlvm "$VM" acpipowerbutton 2>/dev/null
    echo "Отправлено корректное выключение Windows";;
  save)
    VBoxManage controlvm "$VM" savestate
    echo "Состояние сохранено";;
  status)
    VBoxManage showvminfo "$VM" | grep -E "^State";;
  ssh)
    ssh -i "$SSH_KEY" -p $SSH_PORT "$WIN_USER"@127.0.0.1;;
  snapshot)
    VBoxManage snapshot "$VM" take "auto-$(date +%F-%H%M)" 2>/dev/null \
      && echo "Снимок создан" || echo "Снимок не создан (ВМ запущена? используйте после stop/save)";;
  restore)
    snap=$(VBoxManage snapshot "$VM" list 2>/dev/null | grep "Name:" | tail -1 | sed 's/.*Name: *//; s/ (.*//')
    [ -n "$snap" ] && VBoxManage snapshot "$VM" restore "$snap" && echo "Восстановлено: $snap";;
  *)
    echo "Использование: $0 {start|start-gui|stop|save|status|ssh|snapshot|restore}";;
esac
