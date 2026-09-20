"""Анализатор спредов: стоит ли входить в пару прямо сейчас.

По каждой паре на каждой паре бирж считается оценка от 0 до 100 — индикатор
«входить / можно / ждать / нет». Оценка складывается из признаков, каждый
из которых отвечает на свой вопрос:

* **всплеск** — насколько расхождение сейчас ушло от обычного для пары уровня,
  в сигмах разброса. Обычный уровень — медиана за 30 дней, а не ноль: у пары,
  где перекос держится неделями, вход «на схождение к нулю» не случится;
* **возвраты** — какая доля прошлых всплесков от 3σ в ту же сторону вернулась
  к обычному уровню за двое суток;
* **скорость** — медианное время возврата: чем дольше держать, тем больше
  риск и фандинг;
* **хвост** — насколько расхождение уходило дальше после входа, против
  нынешнего всплеска. LSKUSDT за месяц уходил на 12% после входа на 3σ.
  Уходило втрое дальше всплеска или больше чем на 5% — оценка не выше
  «ждать», как и у пары, возвращавшейся реже чем в половине случаев; вдвое
  дальше — не выше «можно»;
* **бэктест** — правило «вошли при всплеске от 3σ, но не меньше издержек
  плюс 0.1%, вышли при возврате или через двое суток» на истории пары, с
  комиссиями, двумя переходами через спред и фандингом за время удержания:
  доля сделок в плюс и средний итог. У пары с маленьким разбросом 3σ — это
  0.15%, меньше комиссий: такой порог входа давал бы бэктест в минусе у пары,
  которая на деле зарабатывает на крупных всплесках. Бэктест в минусе или
  меньше половины сделок в плюс — оценка не выше «ждать»;
* **фандинг** — сколько в сутки платят позиции в сторону сделки за 30 дней;
* **ликвидность** — объём на более тонкой бирже;
* **возвратность** — проверка Дики–Фуллера на ряде расхождения и период
  полураспада. Тест отвечает, тянет ли спред обратно к своему уровню или он
  свободно бродит; полураспад говорит, за сколько в среднем уходит половина
  отклонения. Это статистика, а не обещание: решают всё равно эпизоды —
  сколько всплесков реально вернулось и за какое время;
* **связь ног** — корреляция их движений и бета. У одного и того же актива на
  двух биржах корреляция близка к единице, а бета — к единице же: ноги ходят
  вместе и одинаково. Бета сильно мимо единицы означает разный размер
  контракта (PEPE против 1000PEPE), низкая корреляция — что пары сопоставлены
  неверно или рынок мёртвый. Такие пары в зелёные не попадают.

Меньше трёх всплесков в истории — не выше «можно»: не на чем судить.

Запас — всплеск минус комиссии и два перехода через спред. Если его нет,
оценка не поднимается выше «ждать»: заходить нечем, как бы хороша ни была
пара.

История — 15-минутные свечи за 30 дней (см. basis_history), сейчас — живые
лучшие цены (см. basis). Пока свечей по паре нет, уровень и разброс берутся из
своих корзин, а статистика возвратов пустая, и оценка осторожная.
"""

from __future__ import annotations

import asyncio
import math
import time
from array import array
from dataclasses import dataclass, field, replace
from statistics import median

from .basis import BucketRow, Key, Sample, collector, store_for
from .basis_history import STEP_SEC, Closes, aligned
from .basis_history import store_for as history_store_for
from .exchanges.base import DEFAULT_FEES
from .funding_farm import DAY_MS, Row, _daily, intervals
from .funding_farm import store_for as funding_store_for

ROUND_FEE_PCT = float(DEFAULT_FEES[1] * 4 * 100)
MAD_TO_SIGMA = 1.4826
MIN_SIGMA_PCT = 0.02
ENTRY_Z = 3.0
REVERT_Z = 0.5
MAX_HOLD_H = 48.0
NEAR_ZERO_PCT = 0.2
# Истории меньше этого — уровень и разброс по свечам ненадёжны
MIN_HISTORY_POINTS = 96 * 2
MIN_POSITIVE_SHARE = 0.6
# Меньше этого после издержек — не сделка, а лотерея на проскальзывании
MIN_EDGE_PCT = 0.1
# Всплесков меньше — «входить» не ставим: не на чем судить
MIN_EPISODES = 3
# После входа уходило дальше этого — не выше «ждать», каким бы ни был всплеск
MAX_ADVERSE_PCT = 5.0
# Ноги должны ходить вместе: это один и тот же актив на двух биржах
MIN_CORR = 0.8
# Критические значения теста Дики–Фуллера с константой (большая выборка):
# ниже −3.43 — уверенный возврат, ниже −2.86 — обычный порог, ниже −2.57 —
# слабое свидетельство. Выше — ряд ведёт себя как случайное блуждание.
ADF_STRONG, ADF_NORMAL, ADF_WEAK = -3.43, -2.86, -2.57
# Шаг ряда расхождения — 15-минутная свеча
STEP_HOURS = 0.25
# Бета дальше этого от единицы — почти наверняка разный размер контракта
BETA_TOLERANCE = 0.25
MAX_BETA_GAP = 0.5
CACHE_SEC = 60.0

# Вес признаков в оценке
WEIGHTS = {
    "spike": 0.20,
    "reverts": 0.20,
    "speed": 0.10,
    "tail": 0.15,
    "backtest": 0.15,
    "funding": 0.10,
    "liquidity": 0.10,
}
# Признак, по которому данных нет, — не нейтральный, а осторожный
UNKNOWN = 0.3


def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


@dataclass(frozen=True)
class Episode:
    sign: int                  # +1 — A дороже обычного, −1 — дешевле
    start_ts: int
    entry_dev: float           # отклонение от уровня на входе, по модулю
    peak_dev: float            # самое дальнее за эпизод, по модулю
    exit_dev: float            # на выходе, со знаком эпизода (меньше — лучше)
    hold_h: float
    reverted: bool             # вернулся к уровню, а не вышел по времени

    @property
    def adverse(self) -> float:
        return self.peak_dev - self.entry_dev

    @property
    def gross(self) -> float:
        """Сколько расхождения забрала сделка, до издержек."""
        return self.entry_dev - self.exit_dev


NAN = float("nan")
# Сколько порогов входа помним на пару. Порог зависит от живого спреда и
# меняется от замера к замеру, так что без предела словарь рос бы вечно.
MAX_EPISODE_THRESHOLDS = 8


@dataclass(frozen=True)
class Series:
    """Ряд расхождения на сетке 15 минут: массив чисел вместо списка пар.

    Список из 2880 кортежей `(время, значение)` весит около 350 КБ: сами
    кортежи, объекты int и float внутри. По 1700 парам это 600 МБ — столько
    процесс и набирал за час, пока статистика пар копилась в кэше. Массив
    double на те же 2880 точек весит 23 КБ, время считается от начала ряда.
    Пропуски хранятся как NaN.
    """

    start: int
    values: array

    @classmethod
    def of(cls, points: list[tuple[int, float]]) -> "Series":
        start = points[0][0] // STEP_SEC * STEP_SEC
        size = (points[-1][0] // STEP_SEC * STEP_SEC - start) // STEP_SEC + 1
        values = array("d", [NAN]) * size
        for ts, value in points:
            values[(ts // STEP_SEC * STEP_SEC - start) // STEP_SEC] = value
        return cls(start, values)

    def points(self) -> list[tuple[int, float]]:
        return [
            (self.start + i * STEP_SEC, v)
            for i, v in enumerate(self.values)
            if not math.isnan(v)
        ]

    def numbers(self) -> list[float]:
        return [v for v in self.values if not math.isnan(v)]


@dataclass(frozen=True)
class PairStats:
    points: int
    baseline: float
    sigma: float
    near_zero_share: float
    minimum: float
    maximum: float
    # Как ноги ходят друг относительно друга: корреляция их движений и бета.
    # None — точек слишком мало
    corr: float | None = None
    beta: float | None = None
    # Возвратность ряда: t-статистика Дики–Фуллера и полураспад в часах
    adf_t: float | None = None
    half_life_h: float | None = None
    series: Series | None = field(repr=False, default=None)
    _episodes: dict = field(default_factory=dict, repr=False, compare=False)

    def episodes_at(self, entry_dev: float) -> tuple[Episode, ...]:
        """Эпизоды с входом от `entry_dev` % отклонения. Кэш по порогу с шагом 0.01%."""
        key = round(entry_dev, 2)
        if key not in self._episodes:
            points = self.series.points() if self.series is not None else []
            self._episodes[key] = tuple(episodes(points, self.baseline, self.sigma, entry_dev=key))
            # Словарь держим коротким: порог плывёт вместе со спредом, а
            # старые пороги больше никто не спросит
            while len(self._episodes) > MAX_EPISODE_THRESHOLDS:
                self._episodes.pop(next(iter(self._episodes)))
        return self._episodes[key]

    @property
    def episodes(self) -> tuple[Episode, ...]:
        return self.episodes_at(ENTRY_Z * self.sigma)


def episodes(series: list[tuple[int, float]], baseline: float, sigma: float, entry_dev: float | None = None,
             revert_z: float = REVERT_Z, max_hold_h: float = MAX_HOLD_H) -> list[Episode]:
    """Эпизоды «вошли при отклонении от entry_dev — вышли при возврате к уровню или по времени»."""
    threshold = ENTRY_Z * sigma if entry_dev is None else entry_dev
    out: list[Episode] = []
    i, n = 0, len(series)
    max_steps = int(max_hold_h * 3600 / 900)
    while i < n:
        ts, value = series[i]
        dev = value - baseline
        if abs(dev) < threshold:
            i += 1
            continue
        sign = 1 if dev > 0 else -1
        entry = abs(dev)
        peak = entry
        reverted = False
        j = i + max_steps
        for step in range(i + 1, min(n, i + max_steps + 1)):
            d = (series[step][1] - baseline) * sign
            peak = max(peak, d)
            if d <= revert_z * sigma:
                reverted, j = True, step
                break
        if j >= n:
            break   # эпизод не закончился к концу истории — итога у него нет
        exit_dev = (series[j][1] - baseline) * sign
        out.append(Episode(sign, ts, entry, peak, exit_dev, (series[j][0] - ts) / 3600, reverted))
        # Не входим снова в тот же уход: ждём, пока расхождение опустится ниже порога
        k = j
        while k < n and abs(series[k][1] - baseline) >= threshold:
            k += 1
        i = max(k, j + 1)
    return out


def pair_stats(series: list[tuple[int, float]]) -> PairStats | None:
    if not series:
        return None
    values = [v for _, v in series]
    baseline = median(values)
    sigma = max(median(abs(v - baseline) for v in values) * MAD_TO_SIGMA, MIN_SIGMA_PCT)
    return PairStats(
        points=len(values),
        baseline=baseline,
        sigma=sigma,
        near_zero_share=sum(1 for v in values if abs(v) < NEAR_ZERO_PCT) / len(values),
        minimum=min(values),
        maximum=max(values),
        series=Series.of(series),
    )


def _ols(x: list[float], y: list[float]) -> tuple[float, float] | None:
    """Наклон и его стандартная ошибка в регрессии y на x с константой."""
    n = len(x)
    if n < 30:
        return None
    mean_x, mean_y = sum(x) / n, sum(y) / n
    sxx = sum((v - mean_x) ** 2 for v in x)
    if sxx <= 0:
        return None
    sxy = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y))
    slope = sxy / sxx
    intercept = mean_y - slope * mean_x
    residual = sum((b - intercept - slope * a) ** 2 for a, b in zip(x, y))
    dof = n - 2
    if dof <= 0 or residual <= 0:
        return None
    se = math.sqrt(residual / dof / sxx)
    return slope, se


def mean_reversion(values: list[float]) -> tuple[float | None, float | None]:
    """Тест Дики–Фуллера и период полураспада по ряду расхождения.

    Оцениваем Δd = a + ρ·d(пред). Отрицательное ρ — ряд тянет обратно к
    своему уровню: t-статистика ρ и есть тест, а из самого ρ считается, за
    сколько часов уходит половина отклонения. Полная реализация теста с
    лагами здесь не нужна: ряд у нас и так остаток (расхождение), а не цена.

    Две оговорки, из-за которых тест не решает оценку. Расхождение двух почти
    одинаковых цен стационарно почти всегда — 19.09.2026 из 1759 пар тест
    признал возвратными 1752. А шум измерения (цена закрытия свечи против
    стакана) смещает ρ вниз, и полураспад выходит короче правды: значения
    меньше шага ряда в 15 минут читать как «меньше шага», а не как факт.
    """
    if len(values) < 50:
        return None, None
    prev = values[:-1]
    diff = [values[i] - values[i - 1] for i in range(1, len(values))]
    fit = _ols(prev, diff)
    if fit is None:
        return None, None
    rho, se = fit
    t_stat = rho / se if se > 0 else None
    half_life = None
    if -1 < rho < 0:
        half_life = -math.log(2) / math.log(1 + rho) * STEP_HOURS
    return t_stat, half_life


def link(rows: list[tuple[int, float, float]]) -> tuple[float | None, float | None]:
    """Корреляция движений ног и бета — насколько шаг одной отвечает шагу другой.

    Считается по изменениям цены, а не по самим ценам: две растущие монеты
    коррелируют «по уровню» всегда, а нас интересует, ходят ли они вместе.
    """
    ra: list[float] = []
    rb: list[float] = []
    for i in range(1, len(rows)):
        pa0, pb0 = rows[i - 1][1], rows[i - 1][2]
        if pa0 <= 0 or pb0 <= 0:
            continue
        ra.append(rows[i][1] / pa0 - 1)
        rb.append(rows[i][2] / pb0 - 1)
    n = len(ra)
    if n < MIN_HISTORY_POINTS:
        return None, None
    mean_a, mean_b = sum(ra) / n, sum(rb) / n
    cov = var_a = var_b = 0.0
    for x, y in zip(ra, rb):
        dx, dy = x - mean_a, y - mean_b
        cov += dx * dy
        var_a += dx * dx
        var_b += dy * dy
    if var_a <= 0 or var_b <= 0:
        return None, None
    corr = cov / math.sqrt(var_a * var_b)
    beta = cov / var_b          # на сколько ходит A на каждую единицу хода B
    return corr, beta


def divergence_series(a: Closes, b: Closes) -> list[tuple[int, float]]:
    return [(ts, (pa - pb) / ((pa + pb) / 2) * 100) for ts, pa, pb in aligned(a, b)]


def pair_stats_from(a: Closes, b: Closes) -> PairStats | None:
    """Статистика пары по свечам обеих ног: уровень, разброс, эпизоды и связь."""
    rows = aligned(a, b)
    if len(rows) < MIN_HISTORY_POINTS:
        return None
    series = [(ts, (pa - pb) / ((pa + pb) / 2) * 100) for ts, pa, pb in rows]
    stats = pair_stats(series)
    if stats is None:
        return None
    corr, beta = link(rows)
    adf_t, half_life = mean_reversion([v for _, v in series])
    return replace(stats, corr=corr, beta=beta, adf_t=adf_t, half_life_h=half_life)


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


@dataclass(frozen=True)
class BasisRow:
    symbol: str
    ex_a: str
    ex_b: str
    history_points: int
    history_source: str          # candles — свечи за 30 дней, buckets — свои корзины
    baseline_pct: float
    sigma_pct: float
    near_zero_share: float
    min_pct: float
    max_pct: float
    now_pct: float
    deviation_pct: float
    z: float
    # Короткое окно: среднее, разброс и отклонение за последние два часа
    short_mean_pct: float | None
    short_sigma_pct: float | None
    short_deviation_pct: float | None
    short_z: float | None
    short_points: int
    # Связь ног: корреляция движений и бета
    corr: float | None
    beta: float | None
    # Возвратность: тест Дики–Фуллера и полураспад отклонения в часах
    adf_t: float | None
    half_life_h: float | None
    mean_reverting: str          # уверенно / обычно / слабо / нет / неизвестно
    long_exchange: str
    short_exchange: str
    entry_pct: float
    exit_cost_pct: float
    edge_pct: float
    episodes: int                # всплесков от 3σ в эту сторону за историю
    reverted_share: float | None
    median_hold_h: float | None
    worst_hold_h: float | None
    worst_adverse_pct: float | None
    like_now: int                # всплесков, доходивших до нынешнего
    trades: int
    win_share: float | None
    avg_net_pct: float | None
    worst_net_pct: float | None
    carry_7d_pct: float | None
    carry_30d_pct: float | None
    positive_share_30d: float | None
    carry_now_pct: float | None
    volume_usd: float | None
    score: int
    verdict: str                 # go / maybe / wait / no
    parts: dict[str, float] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()

    @property
    def funding_ok(self) -> bool:
        return bool(
            self.carry_7d_pct and self.carry_30d_pct and self.carry_7d_pct > 0 and self.carry_30d_pct > 0
            and (self.positive_share_30d or 0) >= MIN_POSITIVE_SHARE
        )

    @property
    def spike_ok(self) -> bool:
        return abs(self.z) >= ENTRY_Z and self.edge_pct > 0

    @property
    def signal(self) -> bool:
        return self.verdict == "go"


def verdict_for(score: int) -> str:
    if score >= 70:
        return "go"
    if score >= 55:
        return "maybe"
    if score >= 40:
        return "wait"
    return "no"


def score_pair(
    key: Key,
    stats: PairStats,
    source: str,
    now: Sample,
    funding: dict[str, list[Row]],
    now_rates: dict[str, tuple[float, int] | None],
    volume_usd: float | None,
    now_ms: int,
    fee_pct: float = ROUND_FEE_PCT,
) -> BasisRow:
    symbol, ex_a, ex_b = key
    deviation = now.mid - stats.baseline
    z = deviation / stats.sigma
    # Короткое окно: то же отклонение, но от среднего за последние два часа
    short = collector.short_stats(key)
    short_mean = short_sigma = short_dev = short_z = None
    short_points = 0
    if short is not None:
        short_mean, raw_sigma, short_points = short
        short_sigma = max(raw_sigma, MIN_SIGMA_PCT)
        short_dev = now.mid - short_mean
        short_z = short_dev / short_sigma
    sign = 1 if deviation >= 0 else -1
    # A дороже обычного — шортим A, покупаем B
    long_ex, short_ex, entry = (ex_b, ex_a, now.long_b) if sign > 0 else (ex_a, ex_b, now.long_a)
    edge = abs(deviation) - fee_pct - 2 * now.exit

    carry_7 = carry(funding.get(long_ex, []), funding.get(short_ex, []), 7, now_ms)
    carry_30 = carry(funding.get(long_ex, []), funding.get(short_ex, []), 30, now_ms)
    daily_carry = carry_30[0] if carry_30 else (carry_7[0] if carry_7 else 0.0)
    rate_long, rate_short = now_rates.get(long_ex), now_rates.get(short_ex)
    carry_now = None
    if rate_long and rate_short:
        carry_now = (rate_short[0] * 24 / rate_short[1] - rate_long[0] * 24 / rate_long[1]) * 100

    # Порог входа — как входили бы на самом деле: всплеск от 3σ, и не меньше,
    # чем нужно, чтобы покрыть комиссии, два перехода через спред и запас
    cost = fee_pct + 2 * now.exit
    entry_threshold = max(ENTRY_Z * stats.sigma, cost + MIN_EDGE_PCT)
    same_side = [e for e in stats.episodes_at(entry_threshold) if e.sign == sign]
    reverted = [e for e in same_side if e.reverted]
    holds = [e.hold_h for e in reverted]
    like_now = sum(1 for e in same_side if e.peak_dev >= abs(deviation))
    nets = [e.gross - fee_pct - 2 * now.exit + daily_carry * e.hold_h / 24 for e in same_side]

    parts: dict[str, float] = {}
    reasons: list[str] = []
    # Всплеск берём по тому окну, где он заметнее, и только если оба окна
    # смотрят в одну сторону: месячное сглаживает движения, живущие минуты
    same_way = short_z is not None and (short_z >= 0) == (z >= 0)
    spike_z = max(abs(z), abs(short_z)) if same_way else abs(z)
    parts["spike"] = clamp((spike_z - 2) / 3)
    reverting = "неизвестно"
    if stats.adf_t is not None:
        t = stats.adf_t
        reverting = (
            "уверенно" if t <= ADF_STRONG
            else "обычно" if t <= ADF_NORMAL
            else "слабо" if t <= ADF_WEAK
            else "нет"
        )
        if reverting == "нет":
            reasons.append("статистика возврата не подтверждается — ряд бродит свободно")
    confidence = min(len(same_side) / 5, 1.0)
    if same_side:
        parts["reverts"] = UNKNOWN * (1 - confidence) + len(reverted) / len(same_side) * confidence
    else:
        parts["reverts"] = UNKNOWN
        reasons.append("всплесков в эту сторону в истории нет")
    if holds:
        h = median(holds)
        speed = clamp(1 - math.log2(max(h, 0.5) / 0.5) / math.log2(MAX_HOLD_H / 0.5))
        parts["speed"] = UNKNOWN * (1 - confidence) + speed * confidence
    else:
        parts["speed"] = UNKNOWN
    worst_adverse = max((e.adverse for e in same_side), default=None)
    if worst_adverse is not None and abs(deviation) > 0:
        ratio = worst_adverse / abs(deviation)
        parts["tail"] = UNKNOWN * (1 - confidence) + clamp(1 - (ratio - 0.5) / 2.5) * confidence
        if ratio > 2:
            reasons.append(f"после входа уходило ещё на {worst_adverse:.2f}%")
    else:
        parts["tail"] = UNKNOWN
    if len(nets) >= 3:
        win = sum(1 for x in nets if x > 0) / len(nets)
        avg = sum(nets) / len(nets)
        parts["backtest"] = 0.5 * win + 0.5 * clamp((avg + 0.5) / 1.0)
    else:
        parts["backtest"] = UNKNOWN
    if carry_30 is not None:
        parts["funding"] = clamp(0.5 + carry_30[0] / 0.1)
        if carry_30[0] < 0:
            reasons.append("фандинг против сделки")
    else:
        parts["funding"] = 0.5
    if volume_usd:
        parts["liquidity"] = clamp(math.log10(max(volume_usd, 1) / 50_000) / math.log10(40))
    else:
        parts["liquidity"] = UNKNOWN
    if now.exit > 0.3:
        parts["liquidity"] *= 0.5
        reasons.append("широкий стакан")

    score = round(100 * sum(WEIGHTS[k] * v for k, v in parts.items()))
    if edge <= 0:
        score = min(score, 39)
        reasons.insert(0, "всплеск не покрывает комиссии и спред")
    elif abs(z) < ENTRY_Z:
        score = min(score, 54)
        reasons.insert(0, f"всплеск меньше {ENTRY_Z:.0f}σ")
    # Уходило после входа втрое дальше нынешнего всплеска или возвращалось
    # реже чем в половине случаев — такой риск не перекрыть хорошими признаками
    if worst_adverse is not None and abs(deviation) > 0:
        if worst_adverse / abs(deviation) > 3 or worst_adverse >= MAX_ADVERSE_PCT:
            score = min(score, 54)
        elif worst_adverse / abs(deviation) > 2:
            score = min(score, 69)
    if len(same_side) < MIN_EPISODES:
        # Один-два случая — не статистика: пара может быть хорошей, но это не доказано
        score = min(score, 69)
        reasons.append(f"мало истории: всплесков в эту сторону {len(same_side)}")
    if same_side and len(reverted) / len(same_side) < 0.5:
        score = min(score, 54)
        reasons.append("возвращалось реже чем в половине случаев")
    if len(nets) >= 3:
        if sum(nets) / len(nets) <= 0:
            score = min(score, 54)
            reasons.append("бэктест в минусе")
        elif sum(1 for x in nets if x > 0) / len(nets) < 0.5:
            score = min(score, 54)
            reasons.append("в плюс меньше половины сделок бэктеста")
    if 0 < edge < MIN_EDGE_PCT:
        score = min(score, 54)
        reasons.append(f"запас меньше {MIN_EDGE_PCT}%")
    if stats.corr is not None and stats.corr < MIN_CORR:
        score = min(score, 39)
        reasons.append(f"ноги ходят вразнобой: связь {stats.corr:.2f}")
    if stats.beta is not None and abs(stats.beta - 1) > MAX_BETA_GAP:
        # Один и тот же актив ходит один к одному; сильное отличие — разный
        # размер контракта под тем же тикером
        score = min(score, 39)
        reasons.append(f"шаг ног не совпадает: бета {stats.beta:.2f}")
    elif stats.beta is not None and abs(stats.beta - 1) > BETA_TOLERANCE:
        score = min(score, 54)
        reasons.append(f"шаг ног расходится: бета {stats.beta:.2f}")
    if source != "candles":
        score = min(score, 54)
        reasons.append("истории свечей ещё нет — статистика по своим корзинам")

    return BasisRow(
        symbol=symbol, ex_a=ex_a, ex_b=ex_b,
        history_points=stats.points, history_source=source,
        baseline_pct=stats.baseline, sigma_pct=stats.sigma, near_zero_share=stats.near_zero_share,
        min_pct=stats.minimum, max_pct=stats.maximum,
        now_pct=now.mid, deviation_pct=deviation, z=z,
        short_mean_pct=short_mean, short_sigma_pct=short_sigma,
        short_deviation_pct=short_dev, short_z=short_z, short_points=short_points,
        corr=stats.corr, beta=stats.beta,
        adf_t=stats.adf_t, half_life_h=stats.half_life_h,
        mean_reverting=reverting,
        long_exchange=long_ex, short_exchange=short_ex, entry_pct=entry,
        exit_cost_pct=now.exit, edge_pct=edge,
        episodes=len(same_side),
        reverted_share=len(reverted) / len(same_side) if same_side else None,
        median_hold_h=median(holds) if holds else None,
        worst_hold_h=max((e.hold_h for e in same_side), default=None),
        worst_adverse_pct=worst_adverse,
        like_now=like_now,
        trades=len(nets),
        win_share=sum(1 for x in nets if x > 0) / len(nets) if nets else None,
        avg_net_pct=sum(nets) / len(nets) if nets else None,
        worst_net_pct=min(nets) if nets else None,
        carry_7d_pct=carry_7[0] if carry_7 else None,
        carry_30d_pct=carry_30[0] if carry_30 else None,
        positive_share_30d=carry_30[1] if carry_30 else None,
        carry_now_pct=carry_now,
        volume_usd=volume_usd,
        score=score, verdict=verdict_for(score),
        parts=parts, reasons=tuple(reasons),
    )


def bucket_series(rows: list[BucketRow]) -> list[tuple[int, float]]:
    return [(r.ts, r.mid_mean) for r in rows]


# Считанная статистика пары: по слоту на пару, а не по слоту на версию ряда.
# Версия меняется каждый раз, когда сборщик дописывает свечу, — раньше старые
# версии оставались в словаре навсегда, и процесс набирал сотни мегабайт в час,
# пока его не убивало ядро (19.09.2026 на прод-машине).
_stats_cache: dict[Key, tuple[tuple, PairStats | None]] = {}
_cache: dict[str, tuple[float, list[BasisRow]]] = {}


def candle_stats(key: Key, closes: dict[tuple[str, str], Closes]) -> PairStats | None:
    """Статистика пары по свечам. None — свечей нет или их слишком мало."""
    symbol, ex_a, ex_b = key
    a, b = closes.get((ex_a, symbol)), closes.get((ex_b, symbol))
    if a is None or b is None:
        return None
    version = (a.start, len(a.values), b.start, len(b.values), a.last_ts(), b.last_ts())
    hit = _stats_cache.get(key)
    if hit is None or hit[0] != version:
        hit = (version, pair_stats_from(a, b))
        _stats_cache[key] = hit
    return hit[1]


def forget_stats(keep: set[Key] | None = None) -> None:
    """Выбросить статистику пар, которых больше нет в замерах."""
    if keep is None:
        _stats_cache.clear()
        return
    for key in [k for k in _stats_cache if k not in keep]:
        del _stats_cache[key]


def stats_for(key: Key, closes: dict[tuple[str, str], Closes], buckets: list[BucketRow] | None) -> tuple[PairStats | None, str]:
    stats = candle_stats(key, closes)
    if stats is not None:
        return stats, "candles"
    if buckets:
        return pair_stats(bucket_series(buckets)), "buckets"
    return None, "none"


async def analyze() -> list[BasisRow]:
    """Все пары, по которым есть замер сейчас. Лучшие по оценке сверху."""
    from .network import current
    from .universe import market_data

    network = current()
    hit = _cache.get(network)
    if hit and time.time() - hit[0] < CACHE_SEC:
        return hit[1]

    now_ms = int(time.time() * 1000)
    since = int(time.time()) - 30 * 86400
    latest = dict(collector.latest)
    closes = await asyncio.to_thread(lambda: dict(history_store_for(network).all()))

    def by_candles() -> tuple[dict[Key, PairStats], set[Key]]:
        forget_stats(set(latest))
        ready: dict[Key, PairStats] = {}
        need: set[Key] = set()
        for key in latest:
            stats = candle_stats(key, closes)
            if stats is None:
                need.add(key)
            else:
                ready[key] = stats
        return ready, need

    # Корзины — запасной источник: читаем их только там, где свечей не хватило.
    # Месяц корзин по всем парам — сотни тысяч объектов на каждый разбор, и
    # именно они поднимали процесс на сотни мегабайт раз в минуту
    from_candles, without_candles = await asyncio.to_thread(by_candles)
    buckets = await asyncio.to_thread(store_for(network).series, since, without_candles)
    fstore = funding_store_for(network)

    exchanges = {ex for (_, a, b) in latest for ex in (a, b)}
    rates: dict[str, dict[str, tuple[float, int]]] = {}
    volumes: dict[str, dict[str, float]] = {}
    for ex in exchanges:
        try:
            bulk, iv = await asyncio.gather(market_data(ex), intervals(ex))
        except Exception:
            continue
        rates[ex], volumes[ex] = {}, {}
        for symbol, item in bulk.items():
            try:
                rates[ex][symbol] = (float(item["lastFundingRate"]), iv.get(symbol, 8))
            except (KeyError, TypeError, ValueError):
                pass
            try:
                volumes[ex][symbol] = float(item["quoteVolume"])
            except (KeyError, TypeError, ValueError):
                pass

    def compute() -> list[BasisRow]:
        out = []
        for key, now in latest.items():
            symbol, ex_a, ex_b = key
            stats = from_candles.get(key)
            source = "candles"
            if stats is None:
                rows = buckets.get(key)
                if not rows:
                    continue
                stats, source = pair_stats(bucket_series(rows)), "buckets"
                if stats is None:
                    continue
            funding = {ex: fstore.load(ex, symbol) for ex in (ex_a, ex_b)}
            now_rates = {ex: rates.get(ex, {}).get(symbol) for ex in (ex_a, ex_b)}
            vols = [volumes.get(ex, {}).get(symbol) for ex in (ex_a, ex_b)]
            volume = min(v for v in vols if v is not None) if all(v is not None for v in vols) else None
            out.append(score_pair(key, stats, source, now, funding, now_rates, volume, now_ms))
        out.sort(key=lambda r: r.score, reverse=True)
        return out

    result = await asyncio.to_thread(compute)
    _cache[network] = (time.time(), result)
    return result
