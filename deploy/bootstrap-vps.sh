#!/usr/bin/env bash
# Подготовка чистого Ubuntu-сервера под Arbeast: безопасность и Docker.
#
# Запуск с машины разработчика:
#   ssh <host> 'sudo APP_USER=ubuntu bash -s' < deploy/bootstrap-vps.sh
#
# Скрипт идемпотентный: повторный запуск ничего не ломает. Что он делает и
# почему — в deploy/README.md.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

APP_USER="${APP_USER:-ubuntu}"
APP_DIR="${APP_DIR:-/opt/arbeast}"

if [ "$(id -u)" -ne 0 ]; then
  echo "запускать от root (sudo)" >&2
  exit 1
fi
if ! grep -qs . "/home/$APP_USER/.ssh/authorized_keys"; then
  # Без ключа у пользователя, которому разрешён вход, после усиления SSH
  # на сервер не попасть вообще
  echo "у $APP_USER нет authorized_keys — SSH не трогаю" >&2
  exit 1
fi

echo "== пакеты"
apt-get update -q
apt-get -y -q -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade
apt-get install -y -q ufw fail2ban docker.io docker-compose-v2 unattended-upgrades chrony curl ca-certificates

echo "== swap"
# Сборка фронтенда (vite) на 2–4 ГБ памяти без swap может упасть от нехватки памяти
if ! swapon --show | grep -q '/swapfile'; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
echo 'vm.swappiness=10' > /etc/sysctl.d/60-arbeast-swap.conf
sysctl -q -p /etc/sysctl.d/60-arbeast-swap.conf

echo "== ssh"
# Файл с номером 10 читается раньше 50-cloud-init.conf: в sshd побеждает первое
# значение, поэтому эти настройки не перебьёт облачная инициализация.
cat > /etc/ssh/sshd_config.d/10-arbeast-hardening.conf <<CONF
# Arbeast: вход только по ключу и только пользователем ${APP_USER}
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PubkeyAuthentication yes
AuthenticationMethods publickey
AllowUsers ${APP_USER}
MaxAuthTries 3
LoginGraceTime 30
X11Forwarding no
AllowAgentForwarding no
# Локальная переадресация нужна: интерфейс открывается через ssh -L
AllowTcpForwarding local
ClientAliveInterval 300
ClientAliveCountMax 2
CONF
sshd -t
# Перезапуск sshd не рвёт уже открытые сессии
systemctl reload ssh.service 2>/dev/null || systemctl restart ssh.service

echo "== файрвол"
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
# limit: больше 6 подключений за 30 с с одного адреса — отказ
ufw limit 22/tcp comment 'ssh' >/dev/null
ufw --force enable >/dev/null
ufw status verbose | head -12

echo "== fail2ban"
cat > /etc/fail2ban/jail.d/arbeast.local <<'CONF'
[DEFAULT]
bantime = 1h
findtime = 10m
maxretry = 5
backend = systemd

[sshd]
enabled = true
CONF
systemctl enable fail2ban >/dev/null 2>&1
systemctl restart fail2ban

echo "== автообновления"
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
CONF
# Автоматической перезагрузки нет намеренно: пока процесс лежит, сторожа позиций
# не работают. Нужна ли перезагрузка — видно по /var/run/reboot-required.

echo "== docker"
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<'CONF'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "3" },
  "live-restore": true
}
CONF
# live-restore: контейнеры продолжают работать, пока обновляется сам Docker
systemctl enable docker >/dev/null 2>&1
systemctl restart docker
usermod -aG docker "$APP_USER"

echo "== каталог приложения и бэкапы"
install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$APP_DIR"
install -d -m 700 /var/backups/arbeast
cat > /etc/cron.d/arbeast-backup <<'CONF'
# Бэкап тома данных Arbeast.
# Ежедневно — ваши данные (журналы, капитал, портфель, сторожа, коридоры), 30 дней.
# История спредов, цен и фандинга — рыночные данные на сотни мегабайт: только в
# еженедельной полной копии по воскресеньям, хранятся две последние. Полная
# копия каждый день съела 1.7 ГБ диска за две недели (04.10.2026).
SHELL=/bin/sh
30 3 * * * root docker run --rm -v arbeast-data:/data:ro -v /var/backups/arbeast:/backup busybox sh -c 'tar czf /backup/arbeast-data-$(date +\%F).tgz -C /data --exclude=./basis-* --exclude=./prices-* --exclude=./funding .' >/dev/null 2>&1 && find /var/backups/arbeast -name 'arbeast-data-*.tgz' -mtime +30 -delete
0 4 * * 0 root docker run --rm -v arbeast-data:/data:ro -v /var/backups/arbeast:/backup busybox sh -c 'tar czf /backup/arbeast-full-$(date +\%F).tgz -C /data .' >/dev/null 2>&1 && find /var/backups/arbeast -name 'arbeast-full-*.tgz' -mtime +13 -delete
CONF
chmod 644 /etc/cron.d/arbeast-backup

echo "== итог"
docker --version
docker compose version
swapon --show
systemctl is-active fail2ban docker ssh
[ -f /var/run/reboot-required ] && echo "нужна перезагрузка: $(cat /var/run/reboot-required.pkgs 2>/dev/null | tr '\n' ' ')" || echo "перезагрузка не нужна"
