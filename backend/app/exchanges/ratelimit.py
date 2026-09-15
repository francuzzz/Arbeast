"""Предохранитель от бана за частоту запросов.

Биржа сначала отвечает `429` — это предупреждение, — а если продолжать
долбить, отвечает `418` и банит IP: от пары минут до нескольких суток. Раньше
адаптеры на `429` просто бросали ошибку, и следующий скан через две секунды
бил снова. Ничто не мешало пройти путь до бана до конца. Так и вышло, когда
вкладка сканера на боевой сети обходила все 400 пар: Aster ответил `429`, а
Binance дошёл до 2063 из 2400 единиц веса в минуту.

Поэтому у каждой биржи свой предохранитель. Он смотрит на ответы и, пока
действует пауза, отказывает в запросе ещё до того, как тот уйдёт в сеть.

* **Жёсткая пауза** — на `429` и `418`. Берётся `Retry-After`, если биржа его
  прислала, иначе пауза растёт с каждым повтором. Действует на все запросы,
  включая ордера: при превышении лимита биржа отклонит и их.
* **Мягкий тормоз** — когда биржа сообщает в заголовке, что израсходовано 85%
  веса за минуту (так делают и Binance, и Aster). Останавливаются только
  чтения до конца минуты; ордера проходят, чтобы тормоз не мешал закрыть
  позицию.

Повтором считается запрос, отправленный уже после паузы. Скан шлёт несколько
запросов разом, и на первый `429` приходят `429` и на остальные — они ушли в
сеть до паузы. Раньше каждый такой ответ считался повтором: шесть ответов за
секунду растили паузу 30 → 60 → … → 3600 с, и Aster на час выпадал из-за
одного превышения.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Mapping

from .base import RateLimited

WEIGHT_LIMIT_PER_MIN = 2400
SOFT_BRAKE_SHARE = 0.85
PAUSE_429_SEC = 30.0
PAUSE_418_SEC = 300.0
MAX_PAUSE_SEC = 3600.0
# Если за это время повторов не было, счётчик повторов обнуляется: пауза
# снова начнётся с малой, а не с той, до которой дорос прошлый инцидент.
STRIKES_FORGOTTEN_AFTER_SEC = 600.0
# Сколько после отказа ещё могут возвращаться ответы на запросы, ушедшие до
# него. Равно таймауту HTTP-клиента адаптеров: дольше запрос не живёт.
IN_FLIGHT_SEC = 15.0

# Методы, которые меняют состояние на бирже. Мягкий тормоз их не держит.
MUTATING = frozenset({"POST", "PUT", "DELETE"})


class RateLimitBreaker:
    def __init__(self, name: str, clock: Callable[[], float] = time.time) -> None:
        self.name = name
        self._clock = clock
        self.paused_until = 0.0
        self.hard = False
        self.reason: str | None = None
        self.strikes = 0
        self._last_strike_at = 0.0
        # Ответы за последнюю минуту (время, путь) — чтобы видеть свою частоту и
        # что именно её набирает до того, как это покажет биржа отказом.
        self._responses: deque[tuple[float, str]] = deque()
        self.last_used_weight: int | None = None

    @property
    def remaining_sec(self) -> float:
        return max(0.0, self.paused_until - self._clock())

    @property
    def requests_last_min(self) -> int:
        self._trim(self._clock())
        return len(self._responses)

    def requests_by_path(self) -> dict[str, int]:
        """Запросы за минуту по эндпоинтам, самые частые первыми."""
        self._trim(self._clock())
        counts: dict[str, int] = {}
        for _, path in self._responses:
            counts[path] = counts.get(path, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: item[1], reverse=True))

    def _trim(self, now: float) -> None:
        while self._responses and now - self._responses[0][0] > 60.0:
            self._responses.popleft()

    def check(self, method: str = "GET") -> None:
        """Отказывает в запросе, пока действует пауза."""
        remaining = self.remaining_sec
        if remaining <= 0:
            return
        if not self.hard and method.upper() in MUTATING:
            return
        raise RateLimited(
            self.name, f"запросы на паузе ещё {remaining:.0f} с — {self.reason}", remaining
        )

    def observe(self, status: int, headers: Mapping[str, str], path: str = "") -> None:
        """Разбирает ответ биржи и при необходимости ставит паузу."""
        now = self._clock()
        self._responses.append((now, path))
        self._trim(now)
        if status in (418, 429):
            retry_after = _retry_after(headers)
            if self.hard and self.remaining_sec > 0 and now - self._last_strike_at < IN_FLIGHT_SEC:
                # Ответ на запрос, ушедший до паузы: это тот же отказ, а не
                # новый повтор. Растить за него паузу нельзя.
                if retry_after and now + retry_after > self.paused_until:
                    self.paused_until = now + min(retry_after, MAX_PAUSE_SEC)
                if status == 418:
                    self.reason = "биржа заблокировала IP (418)"
                return
            if now - self._last_strike_at > STRIKES_FORGOTTEN_AFTER_SEC:
                self.strikes = 0
            self.strikes += 1
            self._last_strike_at = now
            if status == 418:
                pause = PAUSE_418_SEC * self.strikes
                reason = "биржа заблокировала IP (418)"
            else:
                pause = PAUSE_429_SEC * 2 ** (self.strikes - 1)
                reason = "превышен лимит частоты запросов (429)"
            # Retry-After — нижняя граница: раньше биржа всё равно не пустит
            pause = max(pause, retry_after or 0.0)
            self._pause(now, min(pause, MAX_PAUSE_SEC), reason, hard=True)
            return

        used = _used_weight(headers)
        if used is not None:
            self.last_used_weight = used
        if used is not None and used >= WEIGHT_LIMIT_PER_MIN * SOFT_BRAKE_SHARE:
            # Вес считается за календарную минуту — ждём её конца
            until_minute_end = 60.0 - (now % 60.0) + 1.0
            if not (self.hard and self.remaining_sec > until_minute_end):
                self._pause(
                    now,
                    until_minute_end,
                    f"израсходовано {used} из {WEIGHT_LIMIT_PER_MIN} веса за минуту",
                    hard=False,
                )

    def _pause(self, now: float, seconds: float, reason: str, hard: bool) -> None:
        self.paused_until = now + seconds
        self.hard = hard
        self.reason = reason


def _retry_after(headers: Mapping[str, str]) -> float | None:
    value = _header(headers, "retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _used_weight(headers: Mapping[str, str]) -> int | None:
    value = _header(headers, "x-mbx-used-weight-1m")
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _header(headers: Mapping[str, str], name: str) -> str | None:
    getter = getattr(headers, "get", None)
    if getter is None:
        return None
    # httpx.Headers нечувствителен к регистру, обычный dict — нет
    return getter(name) or getter(name.title()) or getter(name.upper())
