#!/usr/bin/env bash
# Выкладка прода: закоммиченный код → VPS, пересборка, проверка.
#
# Запуск из репозитория:
#   deploy/deploy.sh user@host     # или ARBEAST_HOST=user@host deploy/deploy.sh
#
# Выкладывается HEAD, а не рабочая копия: на проде должно быть ровно то, что
# лежит в истории git. Охоты, задачи и сторожа переживают выкладку: они лежат
# на диске и поднимаются на новом экземпляре.
#
# Работа передаётся второму бэкенду без простоя, но только если на машине
# хватает памяти на оба сразу. Не хватает — короткий перезапуск на месте.
# Поведение задаётся ARBEAST_HANDOVER=auto|on|off (по умолчанию auto).
#
# На сервере:
#   /opt/arbeast/.env               секреты, общие для всех версий
#   /opt/arbeast/releases/<версия>  выложенный код, три последних
#   /opt/arbeast/current            ссылка на текущую версию
set -euo pipefail

HOST="${1:-${ARBEAST_HOST:-}}"
if [ -z "$HOST" ]; then
  echo "укажите сервер: deploy/deploy.sh user@host или ARBEAST_HOST=user@host" >&2
  exit 2
fi
BASE="${APP_DIR:-/opt/arbeast}"
KEEP_RELEASES=3
# Соединение с сервером дважды (21.09.2026) замирало на середине: удалённая
# часть доходила до конца, а локальный ssh ждал вывода вечно. Keepalive
# обрывает мёртвое соединение за минуту — дальше смотреть состояние прода
# ssh-ом отдельно
SSH=(ssh -o ServerAliveInterval=15 -o ServerAliveCountMax=4)

cd "$(git rev-parse --show-toplevel)"
if [ -n "$(git status --porcelain)" ]; then
  echo "!! есть незакоммиченные изменения — они НЕ попадут на прод, выкладывается HEAD" >&2
fi
# Что на сервере сейчас живёт в памяти: перезапуск снимает охотников и задачи
# (сторожа поднимутся сами из файла). Лучше узнать об этом до выкладки.
"${SSH[@]}" "$HOST" 'T=$(sudo grep ^WEB_TOKEN= '"$BASE"'/.env 2>/dev/null | cut -d= -f2-); [ -n "$T" ] || exit 0
  curl -s -m 5 -H "X-Arbeast-Token: $T" 127.0.0.1:4460/api/hunter/list | python3 -c "
import json,sys
try: rows=json.load(sys.stdin)
except Exception: raise SystemExit
for h in rows:
    if h[\"status\"] == \"HUNTING\":
        print(\"   охота\", h[\"id\"][:8], \"(вхолостую)\" if h[\"dryRun\"] else \"(боевой)\", \"— продолжится на новом экземпляре\")
" 2>/dev/null
  curl -s -m 5 -H "X-Arbeast-Token: $T" 127.0.0.1:4460/api/executor/jobs | python3 -c "
import json,sys
try: rows=json.load(sys.stdin)
except Exception: raise SystemExit
for j in rows:
    if j[\"status\"] in (\"WAITING\", \"FILLING\"):
        print(\"   задача\", j[\"id\"][:8], j[\"symbol\"], j[\"status\"],
              \"— продолжится\" if j[\"status\"] == \"WAITING\" else \"— посреди залива, её разберёт сверка\")
" 2>/dev/null
  curl -s -m 5 -H "X-Arbeast-Token: $T" 127.0.0.1:4460/api/protection/guards | python3 -c "
import json,sys
try: rows=json.load(sys.stdin)
except Exception: raise SystemExit
live=[g for g in rows if g[\"status\"] in (\"WATCHING\", \"CLOSING\")]
if live:
    print(\"   под сторожами:\", \", \".join(g[\"symbol\"] for g in live),
          \"— передача работы занимает секунду-другую\")
" 2>/dev/null' || true

REV="$(git rev-parse --short HEAD)"
RELEASE="$BASE/releases/$REV-$(date -u +%Y%m%d%H%M%S)"
echo "== выкладываю $REV на $HOST:$RELEASE"

# Где собирать образы. По умолчанию — здесь, а на сервер уезжают готовые:
# 28.09.2026 сборка на сервере (pip install и npm ci с нуля рядом с работающим
# бэкендом, 908 МБ памяти) за 20 минут не дошла и до середины и загнала
# машину в своп. ARBEAST_BUILD=server — прежняя сборка на сервере.
BUILD_MODE="${ARBEAST_BUILD:-local}"
if [ "$BUILD_MODE" = local ]; then
  echo "== сборка здесь"
  SRC="$(mktemp -d)"
  trap 'rm -rf "$SRC"' EXIT
  git archive --format=tar HEAD | tar -x -C "$SRC"
  docker build -q -t "arbeast-backend:$REV" --build-arg REVISION="$REV" "$SRC/backend" >/dev/null
  docker build -q -t arbeast-web:latest --build-arg REVISION="$REV" "$SRC/frontend" >/dev/null
  echo "== передаю образы на сервер"
  docker save "arbeast-backend:$REV" arbeast-web:latest | gzip -1 | "${SSH[@]}" "$HOST" 'gunzip | docker load' \
    | sed 's/^/   /'
fi

git archive --format=tar HEAD | "${SSH[@]}" "$HOST" \
  "set -e; mkdir -p '$RELEASE'; tar -x -C '$RELEASE'; echo '$REV' > '$RELEASE/REVISION'"

"${SSH[@]}" "$HOST" "BASE='$BASE' RELEASE='$RELEASE' KEEP='$KEEP_RELEASES' BUILD_MODE='$BUILD_MODE' bash -s" <<'REMOTE'
set -euo pipefail
# Этот скрипт приходит в bash через stdin. Любая команда, читающая stdin, —
# а docker compose exec читает его всегда, даже с -T, — проглатывает остаток
# скрипта, и тот молча не выполняется. Так до 21.09.2026 ни разу не доходило
# до отчёта и чистки: релизов накопилось восемь, диск забился до 96%.
# Поэтому у каждого exec ниже stdin закрыт: </dev/null.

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

# Адрес активного бэкенда для nginx живёт вне релиза: его переписывает
# переключение, и он должен пережить выкладку
UPSTREAM="$BASE/upstream.conf"
if [ ! -f "$UPSTREAM" ]; then
  echo 'set $upstream http://backend-a:8000;' > "$UPSTREAM"
fi
export ARBEAST_UPSTREAM_CONF="$UPSTREAM"
COMPOSE="docker compose -p arbeast"
TOKEN="$(grep ^WEB_TOKEN= "$BASE/.env" | cut -d= -f2-)"
api() {  # api <служба> <метод> <путь> — запрос к бэкенду изнутри его контейнера
  $COMPOSE exec -T -e TOK="$TOKEN" -e M="$2" -e P="$3" "$1" python -c '
import os, urllib.request
req = urllib.request.Request("http://localhost:8000" + os.environ["P"], method=os.environ["M"],
                             headers={"X-Arbeast-Token": os.environ["TOK"]})
print(urllib.request.urlopen(req, timeout=60).read().decode())
' 2>/dev/null </dev/null
}

# Контейнер прежней однобэкендовой раскладки: он не входит в новый compose и
# остался бы работать вторым торгующим процессом
docker rm -f arbeast-backend-1 >/dev/null 2>&1 || true

# Кто сейчас работает: по файлу для nginx. Новый поднимаем вторым.
if grep -q backend-b "$UPSTREAM"; then OLD=backend-b; NEW=backend-a; else OLD=backend-a; NEW=backend-b; fi
RUNNING="$($COMPOSE ps --status running --format '{{.Service}}' | tr '\n' ' ')"

# Ревизия уходит в метку образа: по ней после перезапуска видно, что работает
# именно выложенный код
export ARBEAST_REVISION="$(cat REVISION)"

# Сборке нужно место под новые слои. Диск на машине 6.7 ГБ, и 23.09.2026
# сборка упала на «no space left on device» — перед ней освобождаем кэш, если
# места мало. Работающие образы это не трогает
FREE_DISK_MB="$(df -Pm / | awk 'NR==2 {print $4}')"
if [ "$FREE_DISK_MB" -lt 800 ]; then
  echo "== на диске свободно ${FREE_DISK_MB} МБ — чищу кэш сборки перед сборкой"
  docker builder prune -af >/dev/null 2>&1 || true
  docker image prune -f >/dev/null 2>&1 || true
fi

if [ "$BUILD_MODE" = local ]; then
  # Образы собраны на стороне выкладки и уже загружены — проверяем, что они здесь
  if ! docker image inspect "arbeast-backend:$ARBEAST_REVISION" arbeast-web:latest >/dev/null 2>&1; then
    echo "!! готовых образов $ARBEAST_REVISION на сервере нет — выкладка остановлена" >&2
    exit 1
  fi
  NO_BUILD="--no-build"
else
NO_BUILD=""
echo "== сборка на сервере"
# Вывод сборки — целиком в файл. Раньше он фильтровался до «Built|rror», а
# сборка с ошибкой (ERROR заглавными) проходила молча: 22.09.2026 прод
# перезапустился из вчерашнего образа при отчёте об успехе. Ошибка сборки
# останавливает выкладку до перезапуска — прод остаётся на прежней версии.
BUILD_LOG="$RELEASE/build.log"
# Бэкенды делят один образ — собираем его один раз, через backend-a. Сборка
# обоих сразу гонялась за одно имя образа («already exists»), а до общего
# образа занимала диск дважды
if ! $COMPOSE build backend-a web </dev/null >"$BUILD_LOG" 2>&1; then
  echo "!! сборка не прошла — выкладка остановлена, работает прежняя версия" >&2
  tail -25 "$BUILD_LOG" >&2
  exit 1
fi
grep -E ' Built$' "$BUILD_LOG" || true
fi

# Передача работы держит два бэкенда одновременно. Если памяти на второй нет,
# машина уходит в своп, и «выкладка без простоя» оборачивается получасовой
# комой: так было 19.09.2026 в Токио. Тогда честнее короткий перезапуск на
# месте — сторожа, охоты и задачи поднимаются с диска за несколько секунд.
# Потолок памяти берём у работающего контейнера. Пустой ответ здесь не повод
# останавливать выкладку — потолка может не быть вовсе, тогда считаем по
# умолчанию (set -e обрывал выкладку прямо на этой строке 20.09.2026)
LIMIT_MB="$({ docker inspect arbeast-backend-b-1 arbeast-backend-a-1 \
  --format '{{.HostConfig.Memory}}' 2>/dev/null || true; } \
  | awk '$1 > 0 {print int($1/1048576); exit}')"
LIMIT_MB="${LIMIT_MB:-640}"
FREE_MB="$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)"
NEED_MB="$((LIMIT_MB + 200))"   # запас на сборку и на nginx
HANDOVER="${ARBEAST_HANDOVER:-auto}"
if [ "$HANDOVER" = auto ]; then
  if [ "$FREE_MB" -ge "$NEED_MB" ]; then HANDOVER=on; else HANDOVER=off; fi
fi

if ! echo "$RUNNING" | grep -q backend; then
  # Первый запуск: некому передавать работу
  echo "== первый запуск: поднимаю $OLD"
  $COMPOSE up -d $NO_BUILD "$OLD" web 2>&1 | grep -E 'Started|Healthy|rror' || true
elif [ "$HANDOVER" != on ]; then
  echo "== перезапуск на месте: свободно ${FREE_MB} МБ, второму экземпляру нужно ${NEED_MB} МБ"
  echo "   простой на несколько секунд; сторожа и охоты поднимутся с диска"
  CURRENT="$OLD"
  echo "set \$upstream http://$CURRENT:8000;" > "$UPSTREAM"
  # --force-recreate: выкладка — это всегда новый код. 21.09.2026 compose
  # собрал свежий образ, но контейнер оставил прежним, и прод продолжал
  # работать на старой версии при отчёте об успешной выкладке
  $COMPOSE up -d --no-deps $NO_BUILD --force-recreate "$CURRENT" </dev/null 2>&1 | grep -E 'Started|Recreated|rror' || true
  $COMPOSE up -d --no-deps $NO_BUILD web </dev/null 2>&1 | grep -E 'Started|Recreated|rror' || true
  $COMPOSE exec -T web nginx -s reload 2>/dev/null </dev/null || true
else
  echo "== поднимаю запасной $NEW и прогреваю его"
  $COMPOSE --profile standby up -d --no-deps $NO_BUILD "$NEW" 2>&1 | grep -E 'Started|Recreated|rror' || true
  for _ in $(seq 1 60); do
    api "$NEW" GET /api/health >/dev/null 2>&1 && break
    sleep 1
  done
  if ! api "$NEW" GET /api/health >/dev/null 2>&1; then
    echo "!! запасной $NEW не поднялся — выкладка отменена, работает прежний $OLD" >&2
    $COMPOSE stop "$NEW" >/dev/null 2>&1 || true
    exit 1
  fi

  # Сеть у обоих должна совпадать: иначе новый экземпляр искал бы сторожей и
  # задачи другой сети и молча оставил позиции без защиты
  NET_OLD="$(api "$OLD" GET /api/network | python3 -c 'import json,sys; print(json.load(sys.stdin)["network"])' 2>/dev/null || echo '?')"
  NET_NEW="$(api "$NEW" GET /api/network | python3 -c 'import json,sys; print(json.load(sys.stdin)["network"])' 2>/dev/null || echo '?')"
  if [ "$NET_OLD" != "$NET_NEW" ]; then
    echo "!! сети не совпадают: работает $NET_OLD, запасной $NET_NEW — выкладка отменена" >&2
    echo "   поправьте NETWORK в $BASE/.env и повторите" >&2
    $COMPOSE stop "$NEW" >/dev/null 2>&1 || true
    exit 1
  fi

  echo "== передаю работу: $OLD → $NEW (сеть $NET_OLD)"
  api "$OLD" POST /api/admin/drain >/dev/null || true     # сторожа и охота остановлены, состояние на диске
  if ! api "$NEW" POST /api/admin/activate >/dev/null; then
    # Работу не принял никто — возвращаем её прежнему, иначе позиции останутся
    # без сторожей (так и случилось 19.09.2026)
    echo "!! $NEW не принял работу — возвращаю её $OLD" >&2
    api "$OLD" POST /api/admin/activate >/dev/null || true
    $COMPOSE stop "$NEW" >/dev/null 2>&1 || true
    curl -fsS -m 5 -H "X-Arbeast-Token: $TOKEN" http://127.0.0.1:4460/api/admin/state || true
    exit 1
  fi

  echo "set \$upstream http://$NEW:8000;" > "$UPSTREAM"
  $COMPOSE up -d --no-deps $NO_BUILD web 2>&1 | grep -E 'Started|Recreated|rror' || true
  $COMPOSE exec -T web nginx -s reload 2>/dev/null </dev/null || true

  echo "== останавливаю прежний $OLD"
  $COMPOSE stop "$OLD" >/dev/null 2>&1 || true
  $COMPOSE rm -f "$OLD" >/dev/null 2>&1 || true
fi

for _ in $(seq 1 60); do
  curl -fsS -m 3 http://127.0.0.1:4460/api/health >/dev/null 2>&1 && break
  sleep 2
done
# Итог печатаем как есть: неответивший запрос — повод показать это глазами,
# а не оборвать выкладку молча на последнем шаге (set -e делал именно так)
echo "== health: $(curl -fsS -m 5 http://127.0.0.1:4460/api/health || echo 'не ответил')"
echo "== работает: $(curl -fsS -m 5 -H "X-Arbeast-Token: $TOKEN" http://127.0.0.1:4460/api/admin/state || echo 'не ответил')"
echo "== ревизия: $(cat REVISION)"
# Работает ли выложенный код: ревизия в метке образа каждого контейнера.
# Сравнивать образ контейнера с тегом нельзя — если сборка не прошла, тег
# тоже старый, и проверка проходит
ACTIVE="$(grep -o 'backend-[ab]' "$UPSTREAM" | head -1)"
for SVC in "$ACTIVE" web; do
  RUNNING_REV="$(docker inspect "arbeast-$SVC-1" --format '{{index .Config.Labels "org.arbeast.revision"}}' 2>/dev/null || true)"
  if [ "$RUNNING_REV" = "$ARBEAST_REVISION" ]; then
    echo "== $SVC работает на $RUNNING_REV"
  else
    echo "!! $SVC работает на «${RUNNING_REV:-неизвестно}», а выложена $ARBEAST_REVISION — новая версия НЕ запущена" >&2
  fi
done
$COMPOSE ps --format '{{.Name}}\t{{.Status}}\t{{.Ports}}'

# Старые релизы: текущий и два предыдущих остаются для отката
ls -1dt "$BASE"/releases/*/ | tail -n +"$((KEEP + 1))" | xargs -r rm -rf
# Диск на машине 6.7 ГБ, и каждая сборка оставляет сотни мегабайт: старые
# образы без контейнеров и кэш сборки. Образы, которым больше часа и которые
# не заняты контейнером, удаляем; кэша оставляем 300 МБ — слой зависимостей
# бэкенда в него помещается
docker image prune -af --filter until=1h >/dev/null 2>&1 || true
docker builder prune -f --keep-storage 300MB >/dev/null 2>&1 || true
echo "== диск: $(df -h / | awk 'NR==2 {print $4 " свободно из " $2}')"
REMOTE
