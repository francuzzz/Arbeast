import { memo, useEffect, useMemo, useState } from "react";
import {
  Area,
  CartesianGrid,
  ComposedChart,
  Line,
  ReferenceArea,
  ReferenceDot,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api, type HuntHistory, type SpreadHistoryPoint, type Hunter } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { exLabel, fmtTime, n, pct } from "../lib/format";

/** График расхождения и схождения спреда.
 *
 * Прошлый график рисовал валовый и нетто-спред двумя линиями, и по нему нельзя
 * было понять главного: широко ли разошлись цены **по меркам этой пары** и в
 * какую сторону идёт дело прямо сейчас.
 *
 * Здесь по вертикали отложено расхождение середин стаканов со знаком. Ноль —
 * цены сошлись, и это цель: заработок парной позиции равен пути от входа до
 * нуля. Модуль — насколько разъехались. Расхождение видно как уход ленты от
 * оси, схождение — как возврат к ней.
 *
 * Порог не надо помнить наизусть: серая полоса вокруг нуля показывает, при
 * каком расхождении круг ещё не окупается (два перехода через спред плюс
 * комиссии). Пока лента внутри полосы — входить не во что, сколько бы ни
 * показывал валовый спред. Вылезла наружу — появился запас, и он подсвечен.
 */
const EMPTY: SpreadHistoryPoint[] = [];

function SpreadChartInner({
  symbol,
  exchangeA,
  exchangeB,
}: {
  symbol: string;
  exchangeA: string;
  exchangeB: string;
}) {
  const [minutes, setMinutes] = useState(15);

  // История догружается, а не перекачивается целиком. Первый вариант забирал
  // всё окно каждые полторы секунды — двести килобайт на опрос, восемь
  // мегабайт в минуту, и вкладка падала с Out of Memory. Поэтому здесь не
  // usePolling: он заменяет данные целиком, а нам нужно их накапливать.
  // Ключ ряда хранится вместе с точками, а не сбрасывается отдельным вызовом:
  // при смене пары старые точки не должны мелькнуть под новым заголовком.
  const seriesKey = `${symbol}|${exchangeA}|${exchangeB}|${minutes}`;
  const [series, setSeries] = useState<{ key: string; points: SpreadHistoryPoint[] }>({
    key: "",
    points: [],
  });
  const [histError, setHistError] = useState<string | null>(null);
  // Пока ряд не совпал с ключом, отдаём одну и ту же пустышку: новый массив
  // на каждый рендер заставлял бы useMemo пересчитываться вхолостую.
  const raw = series.key === seriesKey ? series.points : EMPTY;

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let since = 0;
    let buffer: SpreadHistoryPoint[] = [];

    async function tick() {
      try {
        const data = await api.spreadHistory({
          symbol,
          a: exchangeA,
          b: exchangeB,
          minutes,
          sinceMs: since || undefined,
        });
        if (!cancelled) {
          if (data.points.length) {
            since = data.points[data.points.length - 1].t;
            buffer = buffer.concat(data.points);
          }
          // Окно скользит: без обрезки массив рос бы без конца, и мы бы просто
          // перенесли утечку с сети на клиент.
          const cutoff = Date.now() - minutes * 60_000;
          const from = buffer.findIndex((p) => p.t >= cutoff);
          if (from > 0) buffer = buffer.slice(from);
          setSeries({ key: seriesKey, points: buffer });
          setHistError(null);
        }
      } catch (e) {
        if (!cancelled) setHistError((e as Error).message);
      } finally {
        if (!cancelled) timer = setTimeout(tick, 2000);
      }
    }

    tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [symbol, exchangeA, exchangeB, minutes, seriesKey]);
  // Порог берём у работающего охотника, а не спрашиваем отдельно: на графике
  // должна стоять та черта, по которой на самом деле принимается решение.
  const hunters = usePolling<Hunter[]>(() => api.listHunters(), 5000, []);
  const journal = usePolling<HuntHistory>(() => api.hunterHistory(100), 10000, []);

  const edge = parseFloat(
    (hunters.data ?? []).find((s) => s.status === "HUNTING")?.minRoundPct ?? "0"
  );

  const rows = useMemo(() => {
    return raw.map((p) => {
      const div = parseFloat(p.divPct);
      const cost = parseFloat(p.costPct);
      const fee = parseFloat(p.feePct);
      // Круг выходит в ноль, когда расхождение перекрывает два перехода через
      // спред (вход и выход) и комиссии обеих ног.
      return {
        t: p.t,
        div,
        // Порог окупаемости этого тика: расхождение должно перекрыть два
        // перехода через спред (вход и выход) и комиссии обеих ног.
        be: 2 * cost + fee,
      };
    });
  }, [raw]);

  // Порог окупаемости берём медианой за окно, и дальше он один на всё: полоса,
  // подпись, подсветка, счёт эпизодов. По-тиковый порог скачет вместе с шириной
  // стакана (на BTC у Binance спред прыгает в разы), и первый вариант рисовал
  // полосу по медиане, а в шапке печатал значение последнего тика — числа
  // расходились вдвое. Одно число честнее двух несогласованных.
  const breakeven = useMemo(() => median(rows.map((r) => r.be)), [rows]);

  const points = useMemo(
    () => rows.map((r) => ({ ...r, hot: Math.abs(r.div) >= breakeven ? r.div : null })),
    [rows, breakeven]
  );

  const last = points[points.length - 1];
  const state = useMemo(() => describe(points, breakeven), [points, breakeven]);
  const episodes = useMemo(() => countEpisodes(points, breakeven), [points, breakeven]);

  // Шкала считается по самому расхождению, и только по нему. Первый вариант
  // включал в неё пороги — и когда пара далека от окупаемости (а это обычное
  // дело), они растягивали ось в пять раз, а расхождение превращалось в
  // ниточку у нуля. График про то, как ходят цены; если порог не влезает,
  // честнее показать его подписью у края.
  const span = useMemo(() => {
    const peak = points.reduce((m, r) => Math.max(m, Math.abs(r.div)), 0.01);
    return Math.min(Math.max(peak, breakeven), peak * 3) * 1.15;
  }, [points, breakeven]);

  const beFits = breakeven > 0 && breakeven <= span;

  const marks = useMemo(() => {
    if (!journal.data || points.length === 0) return [];
    const from = points[0].t;
    const to = points[points.length - 1].t;
    const at = (ms: number) =>
      points.reduce((best, r) => (Math.abs(r.t - ms) < Math.abs(best.t - ms) ? r : best), points[0]);

    const out: { t: number; y: number; kind: "in" | "out"; label: string }[] = [];
    for (const r of journal.data.rounds) {
      if (r.symbol !== symbol) continue;
      const entry = r.entryTs * 1000;
      if (entry >= from && entry <= to) {
        out.push({ t: entry, y: at(entry).div, kind: "in", label: "вход" });
      }
      const exit = r.exitTs === null ? null : r.exitTs * 1000;
      if (exit !== null && r.filled && exit >= from && exit <= to) {
        out.push({ t: exit, y: at(exit).div, kind: "out", label: r.exitReason ?? "выход" });
      }
    }
    return out;
  }, [journal.data, points, symbol]);

  return (
    <div className="rounded border border-bg-border bg-bg-panel h-full flex flex-col">
      <div className="px-3 py-2 border-b border-bg-border flex items-start gap-4 flex-wrap">
        <div>
          <div className="text-[11px] text-text-faint uppercase tracking-wide">расхождение</div>
          {last ? (
            <>
              <div className={`num text-lg leading-tight ${state.tone}`}>
                {pct(Math.abs(last.div), 3)}
              </div>
              <div className="text-[11px] text-text-faint">
                дороже на{" "}
                <span className="text-text-dim">
                  {exLabel(last.div >= 0 ? exchangeA : exchangeB)}
                </span>
              </div>
            </>
          ) : (
            <div className="num text-lg leading-tight text-text-faint">—</div>
          )}
        </div>

        <div className="text-xs leading-relaxed">
          <div className={state.tone}>{state.title}</div>
          <div className="text-text-faint">{state.detail}</div>
        </div>

        <div className="text-[11px] leading-relaxed text-text-faint">
          <div>
            круг окупается от{" "}
            <span className="num text-text-dim">{pct(breakeven, 3)}</span>
            {edge > 0 && (
              <>
                {" "}
                · порог охотника{" "}
                <span className="num text-up">{pct(breakeven + edge, 3)}</span>
              </>
            )}
          </div>
          <div>
            за окно{" "}
            {episodes.count === 0 ? (
              <span>расхождений выше окупаемости не было</span>
            ) : (
              <>
                <span className="num text-text-dim">{episodes.count}</span>{" "}
                {plural(episodes.count, "раз", "раза", "раз")} выходило в плюс,
                дольше всех <span className="num text-text-dim">{episodes.longestSec}с</span>,
                максимум <span className="num text-text-dim">{pct(episodes.peak, 3)}</span>
              </>
            )}
          </div>
        </div>

        <div className="ml-auto flex gap-1">
          {[5, 15, 60].map((m) => (
            <button
              key={m}
              onClick={() => setMinutes(m)}
              className={`text-[11px] px-2 py-0.5 rounded border ${
                minutes === m
                  ? "border-accent text-accent"
                  : "border-bg-border text-text-faint hover:text-text-dim"
              }`}
            >
              {m < 60 ? `${m}м` : "1ч"}
            </button>
          ))}
        </div>
      </div>

      <div className="flex-1 min-h-[160px]">
        {points.length < 2 ? (
          <div className="h-full flex items-center justify-center text-xs text-text-faint">
            {histError ?? "копим историю спреда…"}
          </div>
        ) : (
          <ResponsiveContainer width="100%" height="100%">
            <ComposedChart data={points} margin={{ top: 10, right: 14, bottom: 0, left: 0 }}>
              <defs>
                <linearGradient id="divUp" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="#f0b90b" stopOpacity={0.28} />
                  <stop offset="100%" stopColor="#f0b90b" stopOpacity={0.02} />
                </linearGradient>
              </defs>

              <CartesianGrid stroke="#22262e" strokeDasharray="3 3" vertical={false} />
              <XAxis
                dataKey="t"
                type="number"
                domain={["dataMin", "dataMax"]}
                tickFormatter={(t) => fmtTime(t as number).slice(0, 5)}
                stroke="#5c6470"
                fontSize={10}
                tickLine={false}
                axisLine={false}
                minTickGap={44}
              />
              <YAxis
                stroke="#5c6470"
                fontSize={10}
                tickLine={false}
                axisLine={false}
                width={52}
                domain={[-span, span]}
                ticks={[-span / 2, 0, span / 2]}
                tickFormatter={(v) => `${Number(v).toFixed(3)}%`}
              />

              {/* Полоса неокупаемости: пока расхождение внутри неё, круг в
                  минусе при любом размере позиции. */}
              {beFits && (
                <>
                  <ReferenceArea
                    y1={-breakeven}
                    y2={breakeven}
                    fill="#5c6470"
                    fillOpacity={0.14}
                    stroke="none"
                  />
                  {/* Границу видно, а не угадываешь по краю заливки */}
                  <ReferenceLine y={breakeven} stroke="#5c6470" strokeDasharray="4 4" />
                  <ReferenceLine y={-breakeven} stroke="#5c6470" strokeDasharray="4 4" />
                </>
              )}

              {!beFits && breakeven > 0 && (
                <ReferenceLine
                  y={span}
                  stroke="#5c6470"
                  strokeDasharray="2 4"
                  label={{
                    value: `окупаемость ${breakeven.toFixed(3)}% — выше графика`,
                    position: "insideTopLeft",
                    fill: "#5c6470",
                    fontSize: 10,
                  }}
                />
              )}

              <ReferenceLine y={0} stroke="#8b93a1" strokeWidth={1} />

              {/* baseValue={0} обязателен: без него заливка идёт до дна шкалы,
                  и «отклонение от нуля» превращается в сплошную массу. */}
              <Area
                type="monotone"
                dataKey="div"
                baseValue={0}
                stroke="#f0b90b"
                strokeWidth={1.5}
                fill="url(#divUp)"
                dot={false}
                isAnimationActive={false}
              />
              {/* Отрезки, где круг уже окупается. Разрывы намеренные: линия
                  обязана прерываться там, где расхождение ушло под порог. */}
              <Line
                type="monotone"
                dataKey="hot"
                stroke="#26a69a"
                strokeWidth={2.5}
                dot={false}
                connectNulls={false}
                isAnimationActive={false}
              />

              {marks.map((m) => (
                <ReferenceDot
                  key={`${m.kind}-${m.t}`}
                  x={m.t}
                  y={m.y}
                  r={3.5}
                  fill={m.kind === "in" ? "#26a69a" : "#ef5350"}
                  stroke="#0e1116"
                  strokeWidth={1}
                />
              ))}

              <Tooltip
                contentStyle={{
                  background: "#1a1d23",
                  border: "1px solid #22262e",
                  fontSize: 12,
                }}
                labelFormatter={(t) => fmtTime(t as number)}
                formatter={(v: unknown, key: unknown) => {
                  if (key === "hot") return [`${Number(v).toFixed(4)}%`, "круг окупается"];
                  return [`${Number(v).toFixed(4)}%`, "расхождение"];
                }}
              />
            </ComposedChart>
          </ResponsiveContainer>
        )}
      </div>

      <div className="px-3 py-1.5 border-t border-bg-border flex items-center gap-4 flex-wrap text-[10px] text-text-faint">
        <span className="flex items-center gap-1.5">
          <span className="h-2 w-3 rounded-sm bg-[#5c6470]/30" /> круг не окупается
        </span>
        <span className="flex items-center gap-1.5">
          <span className="h-0.5 w-3 rounded bg-[#26a69a]" /> есть запас
        </span>
        <span className="flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full bg-[#26a69a]" /> вход
          <span className="h-2 w-2 rounded-full bg-[#ef5350] ml-1.5" /> выход
        </span>
        <span className="ml-auto">
          по лучшим ценам стакана — на вашем объёме будет немного хуже
        </span>
      </div>
    </div>
  );
}

/** График живёт своими данными, а всё состояние опроса — в `App`.
 *
 * Без memo тик котировки раз в 600 мс перерисовывал и график: recharts заново
 * строил шкалы и пути, хотя данные графика меняются раз в две секунды. Пропсы
 * здесь три строки, так что сравнение дешёвое, а экономия — вся тяжёлая
 * перерисовка.
 */
export const SpreadChart = memo(SpreadChartInner);

type Point = { t: number; div: number; be: number };

/** Расходится или сходится — и насколько быстро.
 *
 * Наклон берём не по соседним точкам, а по последним нескольким секундам:
 * стакан дёргается, и по двум точкам «направление» менялось бы каждый тик.
 */
function describe(
  points: Point[],
  breakeven: number
): { title: string; detail: string; tone: string } {
  const last = points[points.length - 1];
  if (!last) return { title: "нет данных", detail: "", tone: "text-text-faint" };

  const since = last.t - 10_000;
  const past = points.find((r) => r.t >= since) ?? points[0];
  const dt = (last.t - past.t) / 1000;
  const change = Math.abs(last.div) - Math.abs(past.div);
  const perMin = dt > 1 ? (change / dt) * 60 : 0;

  const gap = Math.abs(last.div) - breakeven;
  const detail =
    gap >= 0
      ? `запас ${n(gap, 3)} п.п. сверх окупаемости`
      : `не хватает ${n(-gap, 3)} п.п. до окупаемости`;

  if (Math.abs(perMin) < 0.005) {
    return { title: "стоит на месте", detail, tone: "text-text-dim" };
  }
  if (perMin > 0) {
    return {
      title: `расходится, ${n(perMin, 2)} п.п./мин`,
      detail,
      tone: gap >= 0 ? "text-up" : "text-accent",
    };
  }
  return {
    title: `сходится, ${n(perMin, 2)} п.п./мин`,
    detail,
    tone: gap >= 0 ? "text-accent" : "text-text-dim",
  };
}

/** Сколько раз за окно расхождение выходило за порог окупаемости.
 *
 * Это ответ на «часто ли вообще бывают спреды»: одно длинное окно полезнее
 * мгновенного значения, потому что показывает, стоит ли ждать этой пары.
 */
function countEpisodes(
  points: Point[],
  breakeven: number
): { count: number; longestSec: number; peak: number } {
  // Одиночный тик за порогом — не эпизод, а дрожание стакана: зайти за такое
  // время нельзя. Считаем только то, что продержалось хотя бы пару замеров.
  const MIN_POINTS = 2;

  let count = 0;
  let longest = 0;
  let peak = 0;
  let start: number | null = null;
  let held = 0;

  const close = (end: number) => {
    if (start !== null && held >= MIN_POINTS) {
      count += 1;
      longest = Math.max(longest, end - start);
    }
    start = null;
    held = 0;
  };

  for (const r of points) {
    if (Math.abs(r.div) >= breakeven) {
      if (start === null) start = r.t;
      held += 1;
      peak = Math.max(peak, Math.abs(r.div));
    } else {
      close(r.t);
    }
  }
  if (points.length) close(points[points.length - 1].t);

  return { count, longestSec: Math.round(longest / 1000), peak };
}

/** Русское склонение после числа: 1 раз, 2 раза, 5 раз. */
function plural(count: number, one: string, few: string, many: string): string {
  const mod100 = count % 100;
  if (mod100 >= 11 && mod100 <= 14) return many;
  const mod10 = count % 10;
  if (mod10 === 1) return one;
  if (mod10 >= 2 && mod10 <= 4) return few;
  return many;
}


function median(values: number[]): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.floor(sorted.length / 2)];
}
