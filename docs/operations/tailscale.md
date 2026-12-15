# Tailscale — VPN-сеть между тремя машинами

Дата настройки: 2026-12-15 · Аккаунт tailnet: `snzproject2@…` (единый для всех узлов)

## Зачем

LAN-адреса выдаются по DHCP и уже трижды менялись при смене сети (192.168.8.x,
10.118.123.x, снова 192.168.8.x). Из-за этого рвались `CRM_BASE_URL` рантайма,
SSH к ноутбуку и RDP/пробросы к ВМ. Tailscale даёт постоянные адреса
`100.x.y.z` в любой сети (дом, гости, хотспот) без проброса портов наружу.

## Узлы tailnet

| Узел | ОС | Tailscale IP | Установка / версия | Служба |
|---|---|---|---|---|
| `net` (Kali) | Linux | **100.105.72.95** | apt: `tailscale 1.94.1-kali` | `tailscaled` active + enabled |
| `konstruktor` (Mint, хост VirtualBox) | Linux | **100.81.65.42** | `curl -fsSL https://tailscale.com/install.sh \| sh` → `1.106.6` | `tailscaled` active + enabled |
| `lira-win` (Windows-ВМ windows-lira) | Windows 10 | **100.103.1.43** | `tailscale-setup-latest.exe` (официальный сайт) → `1.106.6` | служба `Tailscale`: Running |

`tailscale status` с Kali:
```
100.105.72.95  net          snzproject2@  linux    -
100.81.65.42   konstruktor  snzproject2@  linux    -
100.103.1.43   lira-win     snzproject2@  windows  -
```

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
   Chrome под тем же Google-аккаунтом.

## Проверки

- Все три узла видят друг друга в `tailscale status`.
- `ping 100.103.1.43` с Kali — 4 ms.
- **SSH к ВМ по tailnet:** `100.103.1.43:22` → баннер
  `SSH-2.0-OpenSSH_for_Windows_9.5` (работает без VBox-проброса портов).
- `tailscale ip -4` на каждом узле соответствует таблице выше.

## Что это меняет в эксплуатации

- Рантайм на ноутбуке: `CRM_BASE_URL` можно перевести с DHCP-адреса Kali
  (`http://192.168.8.88:8090`) на постоянный `http://100.105.72.95:8090`
  (в `~/.deepseek.env` на Mint). Пока НЕ переключено — ждёт подтверждения (этап 6).
- SSH к Mint: `ssh -i ~/.ssh/crm_laptop_key konstruktor@100.81.65.42` (вместо DHCP-IP).
- Доступ к ВМ: `ssh agent@100.103.1.43` (пароль agent) — всегда один и тот же адрес.
- Доступ к CRM Kali из любой сети: `http://100.105.72.95:8090`.

## Осталось (по плану настройки)

- **Этап 4:** systemd-автозапуск ВМ `windows-lira` на Mint
  (`/etc/systemd/system/vbox-windows-lira.service`, `enable --now`).
- **Этап 5:** проверка перезагрузкой Mint (ВМ должна подняться сама, tailscale
  подняться сам) — только после подтверждения владельца.
- **Этап 6:** перевести `CRM_BASE_URL` рантайма на Tailscale-IP (по согласованию).
