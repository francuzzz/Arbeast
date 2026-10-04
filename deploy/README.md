# Прод на VPS

Тестовая сеть и разработка — локально (Docker на машине разработчика). Прод —
на VPS в Сингапуре: `vps-e7199df5.vps.ovh.ca`, Ubuntu 26.04, IPv4
`51.79.240.228`. Биржи из Сингапура отвечают по IPv4 без ограничений региона;
у Binance и Aster нет IPv6, поэтому IPv4 на сервере обязателен.

## Подготовка сервера

```bash
ssh vps-e7199df5.vps.ovh.ca 'sudo APP_USER=ubuntu bash -s' < deploy/bootstrap-vps.sh
```

Скрипт идемпотентный. Что он настраивает:

| что | зачем |
|---|---|
| обновления пакетов, автообновления безопасности | закрытые уязвимости без ручной работы; **автоперезагрузки нет** — пока процесс лежит, сторожа позиций не работают |
| SSH: только ключ, только `ubuntu`, без root, без X11 и проброса агента, `MaxAuthTries 3` | вход на сервер — это доступ к ключам бирж |
| ufw: входящие закрыты, кроме `22/tcp` с ограничением частоты | приложение наружу не смотрит вообще |
| fail2ban на sshd | перебор ключей банится на час |
| Docker с ротацией логов и `live-restore` | логи не забьют диск; контейнеры не падают при обновлении Docker |
| swap 2 ГБ | сборка фронтенда не падает от нехватки памяти |
| бэкап тома `arbeast-data` в `/var/backups/arbeast`: ежедневно ваши данные (30 дней), по воскресеньям полная копия с историей спредов и цен (две последние) | журналы, капитал, портфель и сторожа переживут ошибку, а история рынка не съедает диск |

Порт приложения публикуется только на `127.0.0.1` (`WEB_BIND`). Docker обходит
ufw для опубликованных портов, поэтому привязка к localhost здесь — основная
защита, а не файрвол.

## Выкладка

```bash
deploy/deploy.sh
```

Выкладывается **HEAD** (`git archive`), не рабочая копия: незакоммиченное на прод
не попадает. Каждая выкладка — в `/opt/arbeast/releases/<версия>`, текущая —
ссылка `/opt/arbeast/current`, хранятся три последних. Имя проекта compose
задано явно (`-p arbeast`), поэтому контейнеры и том данных одни для всех
версий. Откат — переставить ссылку на прошлый релиз и `docker compose -p arbeast up -d --build`.

Первая выкладка создаёт `/opt/arbeast/.env` из `.env.example`: боевая сеть,
`ALLOW_MAINNET=false`, порт на localhost и новый `WEB_TOKEN`. Ключи бирж
дописываются в этот файл руками на сервере — через git они не ходят.

```bash
ssh vps-e7199df5.vps.ovh.ca 'grep WEB_TOKEN /opt/arbeast/.env'   # токен интерфейса
ssh vps-e7199df5.vps.ovh.ca 'nano /opt/arbeast/.env'             # ключи; затем:
ssh vps-e7199df5.vps.ovh.ca 'cp /opt/arbeast/.env /opt/arbeast/current/.env && cd /opt/arbeast/current && docker compose -p arbeast up -d'
```

Перезапуск бэкенда останавливает охотников и следопытов: они живут в памяти.
Сторожа восстанавливаются сами.

## Интерфейс

Наружу приложение не открыто. Интерфейс — через SSH-туннель:

```bash
ssh -N -L 14460:127.0.0.1:4460 vps-e7199df5.vps.ovh.ca
```

и `http://localhost:14460/?token=<WEB_TOKEN>`. Порт 14460, а не 4460: на 4460
локально работает тестовый стенд.

### Публичная ссылка

```bash
ssh vps-e7199df5.vps.ovh.ca 'sudo bash -s' < deploy/tunnel-vps.sh   # один раз
ssh vps-e7199df5.vps.ovh.ca arbeast-tunnel-url                      # текущая ссылка
```

Быстрый туннель Cloudflare работает службой `arbeast-tunnel`: переживает
перезагрузку и сам перезапускается. Аккаунт Cloudflare не нужен, но адрес
`*.trycloudflare.com` случайный и **меняется при каждом перезапуске службы или
сервера** — актуальный показывает `arbeast-tunnel-url`. Постоянный адрес — только
именованным туннелем на своём домене.

Через туннель интерфейс публичный: его защищает `WEB_TOKEN` (скрипт не поднимет
туннель без него), а торговлю на бою — `ALLOW_MAINNET=false`. cloudflared
работает под временным пользователем без прав, обновляется через apt.
Остановить: `ssh vps-e7199df5.vps.ovh.ca 'sudo systemctl disable --now arbeast-tunnel'`.

## Бэкап и восстановление

```bash
ssh vps-e7199df5.vps.ovh.ca 'ls -lh /var/backups/arbeast'
# восстановить: остановить бэкенд, распаковать в том сначала полную копию
# (история рынка), поверх — свежую ежедневную (ваши данные), запустить
ssh vps-e7199df5.vps.ovh.ca 'cd /opt/arbeast/current && docker compose -p arbeast stop backend &&
  docker run --rm -v arbeast-data:/data -v /var/backups/arbeast:/backup busybox \
    sh -c "tar xzf /backup/arbeast-full-YYYY-MM-DD.tgz -C /data && tar xzf /backup/arbeast-data-YYYY-MM-DD.tgz -C /data" &&
  docker compose -p arbeast up -d'
```
