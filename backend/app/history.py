"""История спреда по паре — сырьё для графика расхождения и схождения.

Фронтенд копил точки у себя, поэтому график начинался с пустого места при
каждой перезагрузке страницы, а переключение пары стирало накопленное. Здесь
история живёт в процессе и набирается сама собой: и терминал, и сканер, и
охотник всё равно спрашивают спред по своим парам, а запись — побочный эффект
этих запросов. Отдельного опроса бирж ради графика не нужно.

**Величины берутся по лучшим ценам стакана, а не по VWAP на объёме.** График —
картина рынка, и она не должна прыгать оттого, что кто-то поменял размер
позиции: терминал спрашивает спред на одном объёме, сканер на другом, и обе
серии писались бы в один ряд. Решение о входе по-прежнему считается по VWAP на
нужном объёме — это другой вопрос и другие числа.

Что записывается:

* `div_pct` — расхождение середин стаканов, со знаком. Ноль означает, что цены
  сошлись; модуль — насколько разъехались. Именно эта величина и «расходится»
  или «сходится».
* `cost_pct` — половина суммы внутренних спредов обеих бирж, то есть цена
  одного перехода через спред. Круг требует двух: на входе и на выходе.
* `fee_pct` — тейкерские комиссии за круг.

Отсюда всё остальное выводится арифметикой, без хранения лишнего:
исполнимый спред входа = `|div| − cost`, итог круга = `|div| − 2·cost − fee`.
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover — только для подсказок типов
    from .spread import SpreadQuote

ZERO = Decimal(0)

# Сколько точек держим на пару. Терминал опрашивает пару раз в 600 мс, сканер —
# раз в 2 с, так что этого хватает на час активного наблюдения и на много
# больше для пар, за которыми только сканер и следит.
MAX_POINTS = 6000
# Сколько пар помним одновременно. Сканер обходит полтора десятка пар, но
# список общих инструментов длиннее, и без границы память росла бы молча.
MAX_PAIRS = 60
# Точки старше этого не отдаём и не храним: график про сейчас, а не про вчера.
MAX_AGE_SEC = 6 * 60 * 60


@dataclass(frozen=True)
class SpreadPoint:
    ts: float
    div_pct: Decimal
    cost_pct: Decimal
    fee_pct: Decimal

    @property
    def gross_pct(self) -> Decimal:
        """Исполнимый спред входа: расхождение минус один переход."""
        return abs(self.div_pct) - self.cost_pct

    @property
    def round_net_pct(self) -> Decimal:
        """Итог круга: переходов два, плюс комиссии."""
        return abs(self.div_pct) - self.cost_pct * 2 - self.fee_pct


Key = tuple[str, str, str]

_series: OrderedDict[Key, deque[SpreadPoint]] = OrderedDict()


def _key(symbol: str, exchange_a: str, exchange_b: str) -> Key:
    return (symbol.upper(), exchange_a, exchange_b)


def _mid(book) -> Decimal:
    bid, ask = book.best_bid, book.best_ask
    if not bid or not ask:
        return ZERO
    return (bid + ask) / 2


def _half_spread(book) -> Decimal:
    bid, ask = book.best_bid, book.best_ask
    if not bid or not ask:
        return ZERO
    return (ask - bid) / 2


def record(quote: SpreadQuote) -> None:
    """Кладёт точку по свежему снимку спреда.

    Тихо пропускает снимок с пустым стаканом: у графика дырка лучше, чем
    нарисованный ноль, которого на рынке не было.
    """
    mid_a, mid_b = _mid(quote.a.book), _mid(quote.b.book)
    if mid_a <= 0 or mid_b <= 0:
        return

    # Обе величины считаются от общей середины пары. Заявка меряется от цены
    # своей ноги, но у заявки есть направление, а у графика его нет: он обязан
    # выглядеть одинаково, куда бы ни разъехались цены. Отсюда расхождение с
    # расчётом заявки — в пределах ширины самого спреда, для картинки неважное.
    ref = (mid_a + mid_b) / 2
    # Знак: больше нуля — дороже на первой бирже. Направление входа отсюда
    # читается прямо: дорогую ногу шортим, дешёвую покупаем.
    div = (mid_a - mid_b) / ref * Decimal(100)
    # Один переход через спред стоит по половине спреда на каждой бирже.
    cost = (_half_spread(quote.a.book) + _half_spread(quote.b.book)) / ref * Decimal(100)
    fee = quote.sides[0].fee_pct if quote.sides else ZERO

    key = _key(quote.symbol, quote.a.exchange, quote.b.exchange)
    bucket = _series.get(key)
    if bucket is None:
        bucket = deque(maxlen=MAX_POINTS)
        _series[key] = bucket
        while len(_series) > MAX_PAIRS:
            _series.popitem(last=False)   # выбрасываем ту, к которой дольше всех не обращались
    _series.move_to_end(key)
    bucket.append(SpreadPoint(ts=time.time(), div_pct=div, cost_pct=cost, fee_pct=fee))


def series(
    symbol: str,
    exchange_a: str = "binance",
    exchange_b: str = "aster",
    minutes: float = 15.0,
    limit: int = 400,
    since_ms: int | None = None,
) -> list[SpreadPoint]:
    """Точки за последние `minutes`, старые первыми.

    `since_ms` отдаёт только то, чего у спрашивающего ещё нет. Без него график
    каждые полторы секунды забирал всё окно заново — двести килобайт на опрос,
    восемь мегабайт в минуту, и вкладка выедала память до отказа. Догрузка
    превращает это в несколько точек за раз.

    При длинном окне точек накапливается больше, чем нужно графику, поэтому
    ряд прореживается равномерно: терять хвост нельзя — именно там «сейчас».
    """
    key = _key(symbol, exchange_a, exchange_b)
    bucket = _series.get(key)
    if not bucket:
        return []
    _series.move_to_end(key)

    cutoff = time.time() - min(minutes * 60, MAX_AGE_SEC)
    points = [p for p in bucket if p.ts >= cutoff]
    if since_ms is not None:
        # Сравниваем в тех же единицах, в которых отдали: клиент присылает
        # обратно наше же целое число миллисекунд, дробная часть отброшена. По
        # дробной секунде пограничная точка проходила бы фильтр каждый раз и
        # дублировалась в графике.
        points = [p for p in points if int(p.ts * 1000) > since_ms]
    if len(points) <= limit:
        return points

    # Прореживание с конца: последняя точка обязана остаться на месте, иначе
    # «сейчас» на графике окажется не сейчас.
    step = len(points) / limit
    picked = [points[len(points) - 1 - int(i * step)] for i in range(limit)]
    return list(reversed(picked))


def reset() -> None:
    """Забыть всё. Нужно тестам, чтобы соседние не видели чужих точек."""
    _series.clear()
