#!/usr/bin/env bash
# Выкладка прода: закоммиченный код → VPS, пересборка, проверка.
#
# Запуск из репозитория:
#   deploy/deploy.sh [host]        # по умолчанию vps-e7199df5.vps.ovh.ca
#
# Выкладывается HEAD, а не рабочая копия: на проде должно быть ровно то, что
# лежит в истории git. Перезапуск бэкенда останавливает охотников — они живут
# в памяти; сторожа восстанавливаются сами.
#
# На сервере:
#   /opt/arbeast/.env               секреты, общие для всех версий
#   /opt/arbeast/releases/<версия>  выложенный код, три последних
#   /opt/arbeast/current            ссылка на текущую версию
set -euo pipefail

HOST="${1:-${ARBEAST_HOST:-vps-e7199df5.vps.ovh.ca}}"
BASE="${APP_DIR:-/opt/arbeast}"
KEEP_RELEASES=3

cd "$(git rev-parse --show-toplevel)"
if [ -n "$(git status --porcelain)" ]; then
  echo "!! есть незакоммиченные изменения — они НЕ попадут на прод, выкладывается HEAD" >&2
fi
# Что на сервере сейчас живёт в памяти: перезапуск снимает охотников и задачи
# (сторожа поднимутся сами из файла). Лучше узнать об этом до выкладки.
ssh "$HOST" 'T=$(sudo grep ^WEB_TOKEN= '"$BASE"'/.env 2>/dev/null | cut -d= -f2-); [ -n "$T" ] || exit 0
  curl -s -m 5 -H "X-Arbeast-Token: $T" 127.0.0.1:4460/api/hunter/list | python3 -c "
import json,sys
try: rows=json.load(sys.stdin)
except Exception: raise SystemExit
for h in rows:
    if h[\"status\"] == \"HUNTING\":
        print(\"!! будет снят охотник\", h[\"id\"][:8], \"(вхолостую)\" if h[\"dryRun\"] else \"(боевой)\")
" 2>/dev/null
  curl -s -m 5 -H "X-Arbeast-Token: $T" 127.0.0.1:4460/api/executor/jobs | python3 -c "
import json,sys
try: rows=json.load(sys.stdin)
except Exception: raise SystemExit
for j in rows:
    if j[\"status\"] in (\"WAITING\", \"FILLING\"):
        print(\"!! будет снята задача\", j[\"id\"][:8], j[\"symbol\"], j[\"status\"])
" 2>/dev/null
  curl -s -m 5 -H "X-Arbeast-Token: $T" 127.0.0.1:4460/api/protection/guards | python3 -c "
import json,sys
try: rows=json.load(sys.stdin)
except Exception: raise SystemExit
live=[g for g in rows if g[\"status\"] in (\"WATCHING\", \"CLOSING\")]
if live:
    print(\"!! позиции под сторожами остаются без защиты на время перезапуска:\",
          \", \".join(g[\"symbol\"] for g in live))
" 2>/dev/null' || true

REV="$(git rev-parse --short HEAD)"
RELEASE="$BASE/releases/$REV-$(date -u +%Y%m%d%H%M%S)"
echo "== выкладываю $REV на $HOST:$RELEASE"

git archive --format=tar HEAD | ssh "$HOST" \
  "set -e; mkdir -p '$RELEASE'; tar -x -C '$RELEASE'; echo '$REV' > '$RELEASE/REVISION'"

ssh "$HOST" "BASE='$BASE' RELEASE='$RELEASE' KEEP='$KEEP_RELEASES' bash -s" <<'REMOTE'
set -euo pipefail

if [ ! -f "$BASE/.env" ]; then
  # Первая выкладка: .env собирается из примера со своим секретом. Ключи бирж
  # дописываются руками на сервере — через git они не ходят никогда.
  echo "== .env нет — создаю из .env.example"
  cp "$RELEASE/.env.example" "$BASE/.env"
  setvar() {
    if grep -q "^$1=" "$BASE/.env"; then sed -i "s|^$1=.*|$1=$2|" "$BASE/.env"; else echo "$1=$2" >> "$BASE/.env"; fi
  }
  setvar NETWORK mainnet
  setvar ALLOW_MAINNET false
  setvar ALLOW_NO_AUTH false
  setvar WEB_BIND 127.0.0.1
  setvar WEB_TOKEN "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  chmod 600 "$BASE/.env"
  echo "   WEB_TOKEN сгенерирован: grep WEB_TOKEN $BASE/.env"
fi
cp -p "$BASE/.env" "$RELEASE/.env"

ln -sfn "$RELEASE" "$BASE/current"
cd "$BASE/current"

echo "== сборка и запуск"
# Имя проекта задано явно: каталог релиза каждый раз новый, а контейнеры и
# том данных должны оставаться теми же
docker compose -p arbeast up -d --build 2>&1 | grep -E 'Built|Started|Healthy|Recreated|rror' || true

for _ in $(seq 1 60); do
  curl -fsS -m 3 http://127.0.0.1:4460/api/health >/dev/null 2>&1 && break
  sleep 2
done
echo "== health: $(curl -fsS -m 5 http://127.0.0.1:4460/api/health)"
echo "== ревизия: $(cat REVISION)"
docker compose -p arbeast ps --format '{{.Name}}\t{{.Status}}\t{{.Ports}}'

# Старые релизы: текущий и два предыдущих остаются для отката
ls -1dt "$BASE"/releases/*/ | tail -n +"$((KEEP + 1))" | xargs -r rm -rf
docker image prune -f >/dev/null
REMOTE
