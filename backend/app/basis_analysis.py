"""Анализатор спредов: всплеск сверх обычного уровня и фандинг в сторону сделки.

Для каждой пары на каждой паре бирж по истории корзин (см. basis):

* **обычный уровень** — медиана среднего расхождения за окно. У пары, где
  перекос висит неделями, это не ноль: LSKUSDT держался на Bybit на 3.5% выше;
* **разброс** — медианное отклонение от уровня, пересчитанное в сигму
  (×1.4826). Медиана, а не среднее: сами всплески не должны раздувать норму,
  иначе они перестают быть всплесками;
* **всплеск** — насколько текущее расхождение ушло от уровня, в процентах и в
  сигмах. Сделка — на возврат к уровню: дорогую сейчас биржу шортим, дешёвую
  покупаем;
* **запас** — всплеск минус комиссии круга и два перехода через спред (вход и
  выход). Это то, что остаётся, если расхождение вернётся к обычному уровню;
* **фандинг в сторону сделки** — сколько в сутки получает такая позиция: шорт
  получает ставку своей биржи, лонг платит ставку своей. За 7 и 30 дней и доля
  дней в плюс. Позиция может ждать возврата долго, и держать её стоит, только
  если всё это время за неё платят.

Сигнал — когда сходится всё: всплеск не меньше `MIN_Z` сигм, запас
положительный, фандинг в сторону сделки положительный за оба окна и в плюс
большую часть дней.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from statistics import median

from .basis import BUCKET_SEC, BucketRow, Key, Sample, collector, store_for
from .exchanges.base import DEFAULT_FEES
from .funding_farm import DAY_MS, Row, _daily, intervals
from .funding_farm import store_for as funding_store_for

# Комиссии круга по типовой ставке тейкера: четыре сделки
ROUND_FEE_PCT = float(DEFAULT_FEES[1] * 4 * 100)
MAD_TO_SIGMA = 1.4826
# Разброс не ниже этого: у пары, где расхождение стоит как вкопанное, сигма
# почти ноль, и любое движение на тик выглядело бы всплеском в десятки сигм
MIN_SIGMA_PCT = 0.02
MIN_Z = 3.0
MIN_POSITIVE_SHARE = 0.6
# Корзин должно быть хотя бы столько от окна, иначе уровень ненадёжен
MIN_COVERAGE = 0.5
CACHE_SEC = 60.0


@dataclass(frozen=True)
class BasisRow:
    symbol: str
    ex_a: str
    ex_b: str
    buckets: int
    coverage: float
    baseline_pct: float          # обычное расхождение A − B
    sigma_pct: float
    p10_pct: float
    p90_pct: float
    now_pct: float               # расхождение сейчас
    deviation_pct: float         # сейчас минус обычное
    z: float
    long_exchange: str           # сделка на возврат к обычному уровню
    short_exchange: str
    entry_pct: float             # спред входа в эту сторону сейчас, по лучшим ценам
    exit_cost_pct: float
    edge_pct: float              # |всплеск| − комиссии − два перехода
    spikes_like_now: int         # корзин за окно с всплеском не меньше нынешнего
    max_deviation_pct: float     # самый большой всплеск в эту сторону за окно
    carry_7d_pct: float | None   # фандинг в сторону сделки, в сутки
    carry_30d_pct: float | None
    positive_share_30d: float | None
    carry_now_pct: float | None  # по текущим ставкам, в сутки
    funding_ok: bool
    spike_ok: bool

    @property
    def signal(self) -> bool:
        return self.funding_ok and self.spike_ok


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int(q * (len(ordered) - 1))))]


def carry(long_rows: list[Row], short_rows: list[Row], days: int, now_ms: int) -> tuple[float, float] | None:
    """Средний фандинг позиции в сутки за полные дни окна и доля дней в плюс."""
    end = now_ms // DAY_MS * DAY_MS
    start = end - days * DAY_MS
    long_daily, short_daily = _daily(long_rows, start, end), _daily(short_rows, start, end)
    common = sorted(set(long_daily) & set(short_daily))
    if not common:
        return None
    gaps = [short_daily[d] - long_daily[d] for d in common]
    return sum(gaps) / len(gaps), sum(1 for g in gaps if g > 0) / len(gaps)


def analyze_pair(
    key: Key,
    rows: list[BucketRow],
    now: Sample,
    window_days: int,
    funding: dict[str, list[Row]],
    now_rates: dict[str, tuple[float, int] | None],
    now_ms: int,
    fee_pct: float = ROUND_FEE_PCT,
) -> BasisRow | None:
    symbol, ex_a, ex_b = key
    if not rows:
        return None
    expected = window_days * 86400 / BUCKET_SEC
    coverage = len(rows) / expected
    means = [r.mid_mean for r in rows]
    baseline = median(means)
    sigma = max(median(abs(m - baseline) for m in means) * MAD_TO_SIGMA, MIN_SIGMA_PCT)
    deviation = now.mid - baseline
    z = deviation / sigma

    # A сейчас дороже обычного — шортим A, покупаем B
    if deviation >= 0:
        long_ex, short_ex, entry = ex_b, ex_a, now.long_b
        spikes = sum(1 for r in rows if r.mid_max - baseline >= deviation)
        max_dev = max(r.mid_max - baseline for r in rows)
    else:
        long_ex, short_ex, entry = ex_a, ex_b, now.long_a
        spikes = sum(1 for r in rows if r.mid_min - baseline <= deviation)
        max_dev = min(r.mid_min - baseline for r in rows)
    edge = abs(deviation) - fee_pct - 2 * now.exit

    carry_7 = carry(funding.get(long_ex, []), funding.get(short_ex, []), 7, now_ms)
    carry_30 = carry(funding.get(long_ex, []), funding.get(short_ex, []), 30, now_ms)
    rate_long, rate_short = now_rates.get(long_ex), now_rates.get(short_ex)
    carry_now = None
    if rate_long and rate_short:
        carry_now = (rate_short[0] * 24 / rate_short[1] - rate_long[0] * 24 / rate_long[1]) * 100

    funding_ok = bool(
        carry_7 and carry_30 and carry_7[0] > 0 and carry_30[0] > 0 and carry_30[1] >= MIN_POSITIVE_SHARE
    )
    spike_ok = abs(z) >= MIN_Z and edge > 0 and coverage >= MIN_COVERAGE

    return BasisRow(
        symbol=symbol,
        ex_a=ex_a,
        ex_b=ex_b,
        buckets=len(rows),
        coverage=min(coverage, 1.0),
        baseline_pct=baseline,
        sigma_pct=sigma,
        p10_pct=_quantile(means, 0.1),
        p90_pct=_quantile(means, 0.9),
        now_pct=now.mid,
        deviation_pct=deviation,
        z=z,
        long_exchange=long_ex,
        short_exchange=short_ex,
        entry_pct=entry,
        exit_cost_pct=now.exit,
        edge_pct=edge,
        spikes_like_now=spikes,
        max_deviation_pct=max_dev,
        carry_7d_pct=carry_7[0] if carry_7 else None,
        carry_30d_pct=carry_30[0] if carry_30 else None,
        positive_share_30d=carry_30[1] if carry_30 else None,
        carry_now_pct=carry_now,
        funding_ok=funding_ok,
        spike_ok=spike_ok,
    )


_cache: dict[tuple[str, int], tuple[float, list[BasisRow]]] = {}


async def analyze(window_days: int = 7) -> list[BasisRow]:
    """Все пары, по которым есть история и замер сейчас. Сигналы сверху, дальше по запасу."""
    from .network import current
    from .universe import market_data

    network = current()
    key = (network, window_days)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SEC:
        return hit[1]

    now_ms = int(time.time() * 1000)
    since = int(time.time()) - window_days * 86400
    series = await asyncio.to_thread(store_for(network).series, since)
    latest = dict(collector.latest)
    fstore = funding_store_for(network)

    exchanges = {ex for (_, a, b) in series for ex in (a, b)}
    rates: dict[str, dict[str, tuple[float, int]]] = {}
    for ex in exchanges:
        try:
            bulk, iv = await asyncio.gather(market_data(ex), intervals(ex))
        except Exception:
            continue
        rates[ex] = {}
        for symbol, item in bulk.items():
            try:
                rates[ex][symbol] = (float(item["lastFundingRate"]), iv.get(symbol, 8))
            except (KeyError, TypeError, ValueError):
                continue

    def compute() -> list[BasisRow]:
        out = []
        for pair_key, rows in series.items():
            now = latest.get(pair_key)
            if now is None:
                continue
            symbol, ex_a, ex_b = pair_key
            funding = {ex: fstore.load(ex, symbol) for ex in (ex_a, ex_b)}
            now_rates = {ex: rates.get(ex, {}).get(symbol) for ex in (ex_a, ex_b)}
            row = analyze_pair(pair_key, rows, now, window_days, funding, now_rates, now_ms)
            if row is not None:
                out.append(row)
        out.sort(key=lambda r: (r.signal, r.spike_ok, r.edge_pct), reverse=True)
        return out

    result = await asyncio.to_thread(compute)
    _cache[key] = (time.time(), result)
    return result
