# Баг-карточка: sshd не запускается в свежей Windows 10 22H2 (VirtualBox)

Дата: 2026-12-14 · Машина: windows-lira (konstruktor) · Статус: решено (обходной путь)

## Симптом

- `Start-Service sshd` → «Не удается запустить службу» (Event 7000/7009,
  таймаут 30 с / код 1053);
- `sshd.exe -d` (встроенный 2019 года) → молчаливый мгновенный выход;
- после замены бинарников: авторизация проходит, но сессия рвётся
  (`CreateProcessAsUserW failed error:1314`, `fork of unprivileged child failed`);
- при запуске от SYSTEM: `sshd: no hostkeys available -- exiting`,
  «Permissions for ... are too open».

## Условия

- Windows 10 Pro 22H2 x64 (ru-RU), установка из ISO с autounattend;
- VirtualBox 7.1.18, гость без Guest Additions на момент установки OpenSSH;
- OpenSSH ставился командой `Add-WindowsCapability` уже после установки ОС.

## Root cause (цепочка)

1. **FirstLogonCommands не выполнились** (или выполнились частично):
   компонент OpenSSH не был установлен при первом входе → службы нет.
2. **Смешанные версии после Add-WindowsCapability:** `ssh.exe` = 9.5p1
   (LibreSSL), а `sshd.exe` остался встроенный от 15.10.2019 (974 848 байт)
   → старый sshd.exe падает молча, служба не стартует.
3. **Запуск от пользователя:** нужны привилегии SYSTEM
   (SeAssignPrimaryTokenPrivilege) → ошибка 1314 при создании сессии.
4. **Запуск от SYSTEM:** host-ключи созданы `ssh-keygen -A` от пользователя
   `agent` → владелец файлов «не тот» и лишний ACE пользователя →
   Win32-OpenSSH считает ключи «too open» и выходит.

## Исправление (рабочий порядок, ~5 минут)

```powershell
# 1. Скачать свежий Win32-OpenSSH (в обход кривого capability)
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Invoke-WebRequest -Uri "https://github.com/PowerShell/Win32-OpenSSH/releases/download/v9.5.0.0p1-Beta/OpenSSH-Win64.zip" -OutFile C:\openssh.zip
Expand-Archive -Force C:\openssh.zip C:\openssh

# 2. Ключи хоста: владелец SYSTEM, ACL только SYSTEM + Administrators
Get-ChildItem C:\ProgramData\ssh\ssh_host_*_key | ForEach-Object {
  icacls $_.FullName /setowner SYSTEM /inheritance:r /grant "SYSTEM:(F)" /grant "*S-1-5-32-544:(F)"
}

# 3. Автозапуск sshd от SYSTEM через Планировщик (служба sсhd глючит)
schtasks /Create /TN sshd /TR "C:\openssh\OpenSSH-Win64\sshd.exe" /SC ONSTART /RU SYSTEM /F
schtasks /Run /TN sshd
```

Проверка: `ssh agent@<host> -p 2222` (проброс VirtualBox: 2222→22).

## Что НЕ помогло (не тратить время)

- `sc.exe config sshd obj= LocalSystem` — не лечит таймаут;
- `ssh-keygen -A` без правки владельца/ACL — ключи остаются «too open»;
- запуск `sshd.exe -d` от пользователя — работает, но сессии падают (1314);
- замена exe в `C:\Windows\System32\OpenSSH` — «Отказано в доступе»
  (TrustedInstaller), битва не нужна: достаточно перенаправить
  `sc config sshd binPath=` или задачу на `C:\openssh\OpenSSH-Win64\sshd.exe`.

## Профилактика при следующей сборке ВМ

1. Ставить OpenSSH **не** через autounattend FirstLogonCommands,
   а первым делом после установки Windows выполнить «Исправление» выше.
2. Сразу после установки Guest Additions (буфер обмена) — весь блок
   вставляется копипастом.
3. Альтернативный канал управления, который работает всегда:
   RDP (3389) + VBoxManage (снимки/питание) — sshd не критичен.
