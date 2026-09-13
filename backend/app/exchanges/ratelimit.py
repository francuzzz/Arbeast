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
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

from .base import ExchangeError

WEIGHT_LIMIT_PER_MIN = 2400
SOFT_BRAKE_SHARE = 0.85
PAUSE_429_SEC = 30.0
PAUSE_418_SEC = 300.0
MAX_PAUSE_SEC = 3600.0
# Если за это время повторов не было, счётчик повторов обнуляется: пауза
# снова начнётся с малой, а не с той, до которой дорос прошлый инцидент.
STRIKES_FORGOTTEN_AFTER_SEC = 600.0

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

    @property
    def remaining_sec(self) -> float:
        return max(0.0, self.paused_until - self._clock())

    def check(self, method: str = "GET") -> None:
        """Отказывает в запросе, пока действует пауза."""
        remaining = self.remaining_sec
        if remaining <= 0:
            return
        if not self.hard and method.upper() in MUTATING:
            return
        raise ExchangeError(
            self.name, f"запросы на паузе ещё {remaining:.0f} с — {self.reason}"
        )

    def observe(self, status: int, headers: Mapping[str, str]) -> None:
        """Разбирает ответ биржи и при необходимости ставит паузу."""
        now = self._clock()
        if status in (418, 429):
            if now - self._last_strike_at > STRIKES_FORGOTTEN_AFTER_SEC:
                self.strikes = 0
            self.strikes += 1
            self._last_strike_at = now
            retry_after = _retry_after(headers)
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
