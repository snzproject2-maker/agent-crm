@echo off
rem Синхронизация мозга агента (Планировщик задач Windows, каждые 5 минут)
rem Гарантии: одна копия за раз (lock-файл), без потери локальных правок.
cd /d "%~dp0.."

if exist scripts\sync.lock (
  echo %date% %time% пропуск: синхронизация уже идёт >> scripts\sync.log
  exit /b 0
)
echo locked > scripts\sync.lock

echo %date% %time% sync start >> scripts\sync.log
git add -A >> scripts\sync.log 2>&1
git commit -q -m "agent memory: автосинхронизация %date% %time%" >> scripts\sync.log 2>&1
git pull --rebase --autostash >> scripts\sync.log 2>&1
if errorlevel 1 (
  echo %date% %time% конфликт/ошибка pull — продолжаю без push >> scripts\sync.log
  del scripts\sync.lock
  exit /b 0
)
git -c push.default=current push origin >> scripts\sync.log 2>&1
if errorlevel 1 echo %date% %time% push не удался — повторится в следующем цикле >> scripts\sync.log
echo %date% %time% sync done >> scripts\sync.log

del scripts\sync.lock
