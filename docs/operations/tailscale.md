# Tailscale — VPN-сеть между тремя машинами

Дата настройки: 2026-12-15 · Аккаунт tailnet: единый для всех узлов

> Конкретные адреса узлов (`100.x.y.z`), логин аккаунта и пароли
> в публичную/приватную документацию не пишутся — смотрите приватные
> заметки владельца и `tailscale status` на узле.

## Зачем

LAN-адреса выдаются по DHCP и уже трижды менялись при смене сети
(разные подсети `192.168.x.x` и `10.x.x.x`). Из-за этого рвались
`CRM_BASE_URL` рантайма, SSH к ноутбуку и RDP/пробросы к ВМ.
Tailscale даёт постоянные адреса `100.x.y.z` в любой сети
(дом, гости, хотспот) без проброса портов наружу.

## Узлы tailnet

| Узел | ОС | Tailscale IP | Служба |
|---|---|---|---|
| `net` (Kali) | Linux | `<KALI_TS_IP>` | `tailscaled` active + enabled |
| `konstruktor` (Mint, хост VirtualBox) | Linux | `<MINT_TS_IP>` | `tailscaled` active + enabled |
| `lira-win` (Windows-ВМ windows-lira) | Windows 10 | `<WIN_TS_IP>` | служба `Tailscale`: Running |

`tailscale status` с Kali показывает все три узла в «зелёном» состоянии.

## Как ставили (кратко)

1. **Kali:** `sudo apt update && sudo apt install -y tailscale` →
   `sudo systemctl enable --now tailscaled` → `sudo tailscale up` → вход по
   ссылке `https://login.tailscale.com/a/...` в браузере.
   *Нюанс:* при установке через apt выскочил диалог needrestart
   («Демоны, которые необходимо перезапустить») — просто Enter, для Tailscale не нужен.
2. **Mint (по SSH с Kali):** `curl -fsSL https://tailscale.com/install.sh | sh` →
   `sudo systemctl enable --now tailscaled` → `sudo tailscale up` → вход по ссылке.
   На Mint `sudo` без пароля (konstruktor) и к моменту настройки был установлен
   Google Chrome (`.deb` из Google; Flatpak-вариант качал ~1.4 ГБ runtime и был отменён).
3. **Windows-ВМ:** установщик `tailscale-setup-latest.exe` скачан в
   `C:\Users\agent\Downloads\`; установка из интерактивной сессии (UAC; из
   неэлевейтед SSH-сессии `Start-Process -Verb RunAs` не показывает запрос).
   Авторизация: `"C:\Program Files\Tailscale\tailscale.exe" up` → URL открыт в
   Chrome под тем же аккаунтом.

## Проверки

- Все три узла видят друг друга в `tailscale status`.
- `ping <WIN_TS_IP>` с Kali — 4 ms.
- **SSH к ВМ по tailnet:** `<WIN_TS_IP>:22` → баннер
  `SSH-2.0-OpenSSH_for_Windows_9.5` (работает без VBox-проброса портов).
- `tailscale ip -4` на каждом узле соответствует таблице выше.

## Что это меняет в эксплуатации

- Рантайм на ноутбуке: `CRM_BASE_URL` можно перевести с DHCP-адреса Kali
  на постоянный `http://<KALI_TS_IP>:8090` (в `~/.deepseek.env` на Mint).
  Пока НЕ переключено — ждёт подтверждения (этап 6).
- SSH к Mint: `ssh -i ~/.ssh/crm_laptop_key konstruktor@<MINT_TS_IP>` (вместо DHCP-IP).
- Доступ к ВМ: `ssh agent@<WIN_TS_IP>` — всегда один и тот же адрес.
- Доступ к CRM Kali из любой сети: `http://<KALI_TS_IP>:8090`.

## Осталось (по плану настройки)

- **Этап 4:** systemd-автозапуск ВМ `windows-lira` на Mint
  (`/etc/systemd/system/vbox-windows-lira.service`, `enable --now`).
- **Этап 5:** проверка перезагрузкой Mint (ВМ должна подняться сама, tailscale
  подняться сам) — только после подтверждения владельца.
- **Этап 6:** перевести `CRM_BASE_URL` рантайма на Tailscale-IP (по согласованию).
