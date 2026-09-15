#!/usr/bin/env bash
# Быстрый туннель Cloudflare к интерфейсу прода.
#
# Запуск с машины разработчика:
#   ssh <host> 'sudo bash -s' < deploy/tunnel-vps.sh
#   ssh <host> arbeast-tunnel-url        # текущая ссылка
#
# Быстрый туннель не требует аккаунта, но его адрес случайный и меняется при
# каждом перезапуске службы. Постоянный адрес — только именованным туннелем на
# своём домене в Cloudflare.
#
# Интерфейс через туннель публичный: защищает его WEB_TOKEN, а торговлю на бою —
# ALLOW_MAINNET=false.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

if [ "$(id -u)" -ne 0 ]; then
  echo "запускать от root (sudo)" >&2
  exit 1
fi
if ! grep -qE '^WEB_TOKEN=.{16,}' /opt/arbeast/.env 2>/dev/null; then
  # Без токена интерфейс через туннель был бы открыт всем
  echo "в /opt/arbeast/.env нет WEB_TOKEN — туннель не поднимаю" >&2
  exit 1
fi

echo "== cloudflared"
if ! command -v cloudflared >/dev/null; then
  install -d -m 755 /usr/share/keyrings
  curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg
  echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' \
    > /etc/apt/sources.list.d/cloudflared.list
  apt-get update -q
  apt-get install -y -q cloudflared
fi
cloudflared --version

echo "== служба"
cat > /etc/systemd/system/arbeast-tunnel.service <<'UNIT'
[Unit]
Description=Arbeast: быстрый туннель Cloudflare к интерфейсу
After=network-online.target docker.service
Wants=network-online.target

[Service]
# Обновлять cloudflared должен apt, а не он сам себя
ExecStart=/usr/bin/cloudflared tunnel --no-autoupdate --protocol http2 --url http://127.0.0.1:4460
Restart=always
RestartSec=10
# Отдельный временный пользователь без прав: туннелю нужен только исходящий
# трафик и порт 4460 на localhost
DynamicUser=yes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes

[Install]
WantedBy=multi-user.target
UNIT

cat > /usr/local/bin/arbeast-tunnel-url <<'SCRIPT'
#!/bin/sh
# Текущая ссылка быстрого туннеля: она меняется при каждом перезапуске службы
journalctl -u arbeast-tunnel --no-pager -o cat 2>/dev/null \
  | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1
SCRIPT
chmod 755 /usr/local/bin/arbeast-tunnel-url
# Читать журнал службы без sudo
usermod -aG systemd-journal ubuntu

systemctl daemon-reload
systemctl enable arbeast-tunnel >/dev/null 2>&1
systemctl restart arbeast-tunnel

for _ in $(seq 1 30); do
  URL="$(/usr/local/bin/arbeast-tunnel-url)"
  if [ -n "$URL" ] && journalctl -u arbeast-tunnel --no-pager -o cat --since "-2min" | grep -q 'Registered tunnel connection'; then
    break
  fi
  sleep 2
done
echo "== ссылка: ${URL:-не получена}"
systemctl is-active arbeast-tunnel
