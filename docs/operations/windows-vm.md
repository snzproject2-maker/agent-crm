# Windows-ВМ на ноутбуке konstruktor (для ЛИРЫ)

## Параметры ВМ

| Параметр | Значение |
|---|---|
| Имя ВМ | `windows-lira` |
| ОС | Windows 10 Pro 22H2 x64 (ru-RU), установка автоматическая |
| RAM | 8 ГБ сейчас → **32 ГБ после привоза ОЗУ (64 ГБ)** |
| CPU | 6 vCPU |
| GPU | VBoxSVGA, 3D-ускорение, 256 МБ VRAM |
| Диск | 120 ГБ (NVMe) |
| Сеть | NAT; пробросы: **2222→22 SSH**, **3389→3389 RDP** |
| VRDE | порт 3390 (удалённый экран VirtualBox) |
| Учётка Windows | `agent` / `<WIN_PASSWORD>` (сменить после установки) |

Пароли и конкретные IP-адреса узлов хранятся только в приватных заметках
владельца и не коммитятся в репозиторий.

## Факт (2026-12-14)

Windows 10 Pro 22H2 установлена, **диск C: расширен до 400 ГБ**,
RDP включён и доступен (`<HOST_IP>:3389`, учётка `agent`).
sshd: служба падает по таймауту (Event 7000/7009) — полная баг-карточка
с готовым решением: **`docs/bugs/sshd-windows-vm.md`**.
Внимание: брандмауэр Windows временно выключался для диагностики —
**включить обратно** первой же командой.

## Чек-лист починки sshd (в админ-PowerShell внутри ВМ)

```powershell
Set-NetFirewallProfile -Profile Domain,Public,Private -Enabled True
Remove-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
ssh-keygen -A
Start-Service sshd
Set-Service sshd -StartupType Automatic
```

После Guest Additions можно вставлять эти строки через общий буфер обмена.

## Как агент управляет Windows

```text
Mint (агент)                     Windows-ВМ
├─ scripts/vm-win.sh start        └─ SSH: agent@127.0.0.1:2222 (OpenSSH Server)
├─ VBoxManage controlvm ...          ├─ команды, установка ПО, файлы (scp)
├─ VBoxManage snapshot/restore       └─ RDP: 3389 (экран, если нужно)
└─ журнал: действия → CRM
```

С Kali:
- SSH в Windows: `ssh -p 2222 agent@<HOST_IP>`
- Экран Windows: `xfreerdp /v:<HOST_IP>:3389 /u:agent` (после включения RDP)

## Порядок после установки Windows

1. Дождаться первого входа (автологин уже настроен).
2. Проверить SSH: с ноутбука `ssh -p 2222 agent@127.0.0.1` (пароль — из приватных заметок).
3. Поставить Guest Additions: в окне ВМ «Устройства → Подключить образ диска
   дополнений гостевой ОС», затем в Windows запустить установку с D:.
   (либо через SSH смонтировать ISO VBoxGuestAdditions и выполнить
   `VBoxWindowsAdditions.exe /S`).
4. Поднять RAM ВМ до 32 ГБ: `VBoxManage modifyvm windows-lira --memory 32768`
   (после привоза ОЗУ и выключения ВМ).
5. Установить демо LIRA-FEM 2025/2026 (включает учебный LIRA-CAD) —
   с сайта liraland.com или дистрибутива.
6. По желанию: AutoCAD 2024/2025/2026 (образы есть на флешке проекта).
7. Создать снимок «чистая система + ЛИРА»: `scripts/vm-win.sh snapshot`.

## Правила

- ЛИРА живёт только в ВМ; агент запускает её через SSH-команды.
- Модели (*.spf, *.lir) хранить в общей папке ВМ → Mint (Shared Folders),
  чтобы они попадали в резервные копии и были доступны агенту.
- Перед крупными изменениями — снимок ВМ.
