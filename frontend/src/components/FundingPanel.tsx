import { memo, useMemo, useState } from "react";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api, type FundingFarm, type FundingFarmRow, type FundingPairSeries } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { decimalInput, exLabel, fmtTime, signColor } from "../lib/format";
import { DEFAULT_MIN_VOLUME_K, volumeFloorUsd } from "../lib/universe";

/** Фандинг-фарм: пары, где разница ставок фандинга устойчиво в одну сторону.
 *
 * Здесь не ловят схождение цен, а держат парную позицию днями: лонг там, где
 * фандинг ниже, шорт там, где выше. Всё считается суммой за сутки — интервалы
 * выплат у одной пары на биржах бывают разными (8 часов и час).
 */

const WINDOWS = [7, 14, 30, 60, 90];
// Цвета приложения; пара up/down проверена валидатором на фоне панелей
const C = { up: "#26a69a", down: "#ef5350", grid: "#22262e", axis: "#5c6470", zero: "#8b93a1", line: "#f0b90b" };

const signed = (v: string | number | null | undefined, digits = 3) => {
  if (v === null || v === undefined) return "—";
  const x = typeof v === "number" ? v : parseFloat(v);
  if (!Number.isFinite(x)) return "—";
  return `${x > 0 ? "+" : ""}${x.toFixed(digits)}%`;
};
const dayLabel = (ms: number) =>
  new Date(ms).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", timeZone: "UTC" });
const usd = (v: string) => {
  const x = parseFloat(v);
  return x >= 1e6 ? `$${(x / 1e6).toFixed(1)}M` : `$${Math.round(x / 1e3)}k`;
};

interface Props {
  exchangeA: string;
  exchangeB: string;
  // Открыть пару в терминале вместе с направлением фарма
  onOpenFarm: (row: FundingFarmRow) => void;
}

export function FundingPanel({ exchangeA, exchangeB, onOpenFarm }: Props) {
  const [windowDays, setWindowDays] = useState(30);
  const [minShare, setMinShare] = useState("80");
  const [minVolumeK, setMinVolumeK] = useState(DEFAULT_MIN_VOLUME_K);
  const [anomalies, setAnomalies] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);

  const farm = usePolling<FundingFarm>(
    () =>
      api.fundingFarm({
        a: exchangeA,
        b: exchangeB,
        window: windowDays,
        minSharePct: parseFloat(minShare) || 0,
        minVolumeUsd: volumeFloorUsd(minVolumeK),
        anomalies,
      }),
    60000,
    [exchangeA, exchangeB, windowDays, minShare, minVolumeK, anomalies]
  );
  const data = farm.data;
  const rows = data?.rows ?? [];
  const st = data?.status;
  const selectedRow = rows.find((r) => r.symbol === selected) ?? null;

  return (
    <div className="flex flex-col">
      <div className="flex items-center gap-3 px-3 py-2 border-b border-bg-border text-xs flex-wrap">
        <span className="flex items-center gap-1.5">
          <span className="text-[11px] text-text-faint uppercase">окно</span>
          {WINDOWS.map((w) => (
            <button
              key={w}
              onClick={() => setWindowDays(w)}
              className={`px-2 py-0.5 rounded border num ${
                windowDays === w ? "border-accent text-accent" : "border-bg-border text-text-dim hover:text-text"
              }`}
            >
              {w} дн
            </button>
          ))}
        </span>
        <span className="flex items-center gap-1.5" title="доля дней, когда разница ставок была в пользу позиции">
          <span className="text-text-faint">в нашу сторону от</span>
          <input
            value={minShare}
            onChange={(e) => setMinShare(decimalInput(e.target.value))}
            className="w-12 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
            inputMode="decimal"
          />
          <span className="text-text-faint">% дней</span>
        </span>
        <span className="flex items-center gap-1.5">
          <span className="text-text-faint">объём от $</span>
          <input
            value={minVolumeK}
            onChange={(e) => setMinVolumeK(decimalInput(e.target.value))}
            title="суточный объём на более тонкой бирже, тысяч долларов"
            className="w-14 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
            inputMode="decimal"
          />
          <span className="text-text-faint">тыс</span>
        </span>
        <label
          className="flex items-center gap-1 text-text-dim"
          title="больше 1% в сутки — обычно делистинг или ставка на границе, а не фарм"
        >
          <input type="checkbox" checked={anomalies} onChange={(e) => setAnomalies(e.target.checked)} />
          показывать аномалии
        </label>
        <span className="ml-auto text-[11px] text-text-faint">
          {st
            ? `история: ${st.pairsReady} из ${st.pairsTotal} пар · ${
                st.busy ? "догружаю…" : st.lastCycleAt ? `обновлено ${fmtTime(st.lastCycleAt * 1000)}` : "ещё не собиралась"
              } · нужно ≥ ${data?.minDays} дн общей истории · подходит ${data?.eligible} из ${data?.analyzed}`
            : farm.loading
              ? "загружаю…"
              : ""}
          {st?.lastError && <span className="text-down ml-1.5">· {st.lastError}</span>}
        </span>
      </div>

      {selected && (
        <FundingPairChart
          symbol={selected}
          exchangeA={exchangeA}
          exchangeB={exchangeB}
          days={windowDays}
          row={selectedRow}
          onClose={() => setSelected(null)}
          onOpenFarm={onOpenFarm}
        />
      )}

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead>
            <tr className="text-text-faint text-left border-b border-bg-border">
              <th className="font-normal px-3 py-1.5">Пара</th>
              <th className="font-normal py-1.5">Лонг → шорт</th>
              <th className="font-normal py-1.5 text-right" title="средняя разница ставок за сутки в пользу позиции">
                В сутки
              </th>
              <th className="font-normal py-1.5 text-right">Годовых</th>
              <th className="font-normal py-1.5 text-right" title="доля дней в пользу позиции">
                В нашу сторону
              </th>
              <th className="font-normal py-1.5 text-right" title="самая длинная серия дней подряд против позиции">
                Худшая серия
              </th>
              <th className="font-normal py-1.5 text-right" title="разброс суточной разницы">
                Разброс
              </th>
              <th className="font-normal py-1.5 text-right" title="по текущим ставкам, в сутки">
                Сейчас
              </th>
              <th
                className="font-normal py-1.5 text-right"
                title="спред входа сейчас по лучшим ценам: продаём по биду шорта, покупаем по аску лонга. Плюс — шорт дороже лонга, вход в плюсе; минус — вход стоит денег"
              >
                Спред входа
              </th>
              <th
                className="font-normal py-1.5 text-right"
                title="стоимость круга: комиссии, вход по текущему спреду и выход при сошедшихся ценах"
              >
                Круг стоит
              </th>
              <th
                className="font-normal py-1.5 text-right"
                title="через сколько дней фандинг покроет стоимость круга"
              >
                Окупится
              </th>
              <th className="font-normal py-1.5 text-right" title="интервал выплат на ноге лонга / шорта">
                Выплаты
              </th>
              <th className="font-normal py-1.5 text-right">Объём</th>
              <th className="font-normal py-1.5 text-right px-3">История</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <FarmRowView
                key={r.symbol}
                row={r}
                selected={r.symbol === selected}
                onSelect={(row) => {
                  // Клик — и график, и рынок в терминале: смотреть и торговать одну пару
                  setSelected(row.symbol);
                  onOpenFarm(row);
                }}
              />
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={14} className="px-3 py-6 text-center text-text-faint">
                  {farm.error
                    ? farm.error
                    : st && st.pairsReady === 0
                      ? "история фандинга ещё собирается — первый проход занимает минут пятнадцать"
                      : farm.loading
                        ? "считаю…"
                        : "под фильтры ничего не подходит"}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function FarmRowView({
  row: r,
  selected,
  onSelect,
}: {
  row: FundingFarmRow;
  selected: boolean;
  onSelect: (row: FundingFarmRow) => void;
}) {
  const mismatch = r.intervalLongH !== r.intervalShortH;
  return (
    <tr
      onClick={() => onSelect(r)}
      title="график и рынок в терминале с направлением фарма"
      className={`border-b border-bg-border/50 cursor-pointer hover:bg-bg-raised/50 ${selected ? "bg-bg-raised/70" : ""}`}
    >
      <td className="px-3 py-1.5 font-medium">
        {r.symbol}
        {r.anomaly && (
          <span className="text-down text-[10px] ml-1.5 font-normal" title="больше 1% в сутки">
            аномалия
          </span>
        )}
      </td>
      <td className="py-1.5 text-text-dim capitalize">
        {exLabel(r.longExchange)} → {exLabel(r.shortExchange)}
      </td>
      <td className={`py-1.5 text-right num font-medium ${signColor(r.avgDailyPct)}`}>{signed(r.avgDailyPct, 4)}</td>
      <td className={`py-1.5 text-right num ${signColor(r.aprPct)}`}>{signed(r.aprPct, 1)}</td>
      <td className="py-1.5 text-right num text-text-dim">{parseFloat(r.positiveSharePct).toFixed(0)}%</td>
      <td className="py-1.5 text-right num text-text-dim">{r.worstStreakDays} дн</td>
      <td className="py-1.5 text-right num text-text-faint">{parseFloat(r.stdevDailyPct).toFixed(4)}</td>
      <td className={`py-1.5 text-right num ${signColor(r.nowDailyPct ?? "0")}`}>{signed(r.nowDailyPct, 4)}</td>
      <td className={`py-1.5 text-right num ${signColor(r.entrySpreadPct ?? "0")}`}>
        {signed(r.entrySpreadPct, 3)}
      </td>
      <td className="py-1.5 text-right num text-text-dim">{signed(r.roundCostPct, 3).replace("+", "")}</td>
      <td className="py-1.5 text-right num text-text-dim">
        {r.breakevenDays === null ? "—" : parseFloat(r.breakevenDays) === 0 ? "сразу" : `${r.breakevenDays} дн`}
      </td>
      <td
        className={`py-1.5 text-right num ${mismatch ? "text-accent" : "text-text-faint"}`}
        title={mismatch ? "интервалы разные: между выплатами позиция получает фандинг только с одной стороны" : ""}
      >
        {r.intervalLongH}ч/{r.intervalShortH}ч
      </td>
      <td className="py-1.5 text-right num text-text-faint">{usd(r.volumeUsd)}</td>
      <td className="py-1.5 text-right num text-text-faint px-3">{r.days} дн</td>
    </tr>
  );
}

interface ChartPoint {
  day: number;
  gap: number;
  cum: number;
  long: number;
  short: number;
}

const tooltipStyle = {
  background: "#1a1d23",
  border: "1px solid #22262e",
  borderRadius: 4,
  fontSize: 11,
  color: "#e6e8eb",
};

const FundingPairChart = memo(function FundingPairChart({
  symbol,
  exchangeA,
  exchangeB,
  days,
  row,
  onClose,
  onOpenFarm,
}: {
  symbol: string;
  exchangeA: string;
  exchangeB: string;
  days: number;
  row: FundingFarmRow | null;
  onClose: () => void;
  onOpenFarm: (row: FundingFarmRow) => void;
}) {
  const [showTable, setShowTable] = useState(false);
  // История меняется раз в выплату — чаще раза в пять минут спрашивать незачем
  const series = usePolling<FundingPairSeries>(
    () => api.fundingPair({ symbol, a: exchangeA, b: exchangeB, days }),
    300000,
    [symbol, exchangeA, exchangeB, days]
  );
  const points = useMemo<ChartPoint[]>(
    () =>
      (series.data?.days ?? []).map((d) => ({
        day: d.day,
        gap: parseFloat(d.gapPct),
        cum: parseFloat(d.cumPct),
        long: parseFloat(d.longPct),
        short: parseFloat(d.shortPct),
      })),
    [series.data]
  );
  const longEx = series.data?.longExchange ?? row?.longExchange ?? exchangeA;
  const shortEx = series.data?.shortExchange ?? row?.shortExchange ?? exchangeB;
  const total = points.length ? points[points.length - 1].cum : null;

  const tooltip = (payload: readonly { payload?: ChartPoint }[] | undefined) => {
    const p = payload?.[0]?.payload;
    if (!p) return null;
    return (
      <div style={tooltipStyle} className="px-2 py-1.5 num">
        <div className="text-text-dim mb-0.5">{dayLabel(p.day)}</div>
        <div>разница: {signed(p.gap, 4)}</div>
        <div className="text-text-dim">
          {exLabel(shortEx)} (шорт) {signed(p.short, 4)} · {exLabel(longEx)} (лонг) {signed(p.long, 4)}
        </div>
        <div className="text-text-dim">накоплено: {signed(p.cum, 3)}</div>
      </div>
    );
  };

  return (
    <div className="border-b border-bg-border px-3 py-2 bg-bg-raised/20">
      <div className="flex items-center gap-3 text-xs flex-wrap mb-1">
        <span className="font-medium text-sm">{symbol}</span>
        <span className="text-text-dim capitalize">
          лонг {exLabel(longEx)} · шорт {exLabel(shortEx)}
        </span>
        {row && (
          <span className="text-text-faint num">
            в сутки <span className="text-text">{signed(row.avgDailyPct, 4)}</span> · годовых{" "}
            <span className="text-text">{signed(row.aprPct, 1)}</span> · в нашу сторону{" "}
            <span className="text-text">{parseFloat(row.positiveSharePct).toFixed(0)}%</span> дней · спред входа{" "}
            <span className={signColor(row.entrySpreadPct ?? "0")}>{signed(row.entrySpreadPct, 3)}</span> · круг
            стоит <span className="text-text">{signed(row.roundCostPct, 3).replace("+", "")}</span>
          </span>
        )}
        {total !== null && (
          <span className="text-text-faint num">
            за {points.length} дн <span className="text-text">{signed(total, 3)}</span>
          </span>
        )}
        <span className="ml-auto flex items-center gap-2">
          <button onClick={() => setShowTable((v) => !v)} className="text-text-dim hover:text-text">
            {showTable ? "график" : "по дням"}
          </button>
          {row && (
            <button
              onClick={() => {
                onOpenFarm(row);
                window.scrollTo({ top: 0, behavior: "smooth" });
              }}
              className="text-accent hover:text-text"
              title="пара, направление и триггер уже в форме входа"
            >
              торговать ↑
            </button>
          )}
          <button onClick={onClose} className="text-text-faint hover:text-text" aria-label="закрыть">
            ✕
          </button>
        </span>
      </div>

      {points.length === 0 ? (
        <div className="py-6 text-center text-xs text-text-faint">
          {series.loading ? "загружаю…" : "общей истории по паре пока нет"}
        </div>
      ) : showTable ? (
        <div className="max-h-56 overflow-y-auto">
          <table className="w-full text-xs num">
            <thead>
              <tr className="text-text-faint text-left border-b border-bg-border">
                <th className="font-normal py-1">Дата (UTC)</th>
                <th className="font-normal py-1 text-right capitalize">{exLabel(longEx)}, лонг</th>
                <th className="font-normal py-1 text-right capitalize">{exLabel(shortEx)}, шорт</th>
                <th className="font-normal py-1 text-right">Разница</th>
                <th className="font-normal py-1 text-right">Накоплено</th>
              </tr>
            </thead>
            <tbody>
              {[...points].reverse().map((p) => (
                <tr key={p.day} className="border-b border-bg-border/40">
                  <td className="py-0.5 text-text-dim">{dayLabel(p.day)}</td>
                  <td className="py-0.5 text-right text-text-dim">{signed(p.long, 4)}</td>
                  <td className="py-0.5 text-right text-text-dim">{signed(p.short, 4)}</td>
                  <td className={`py-0.5 text-right ${signColor(String(p.gap))}`}>{signed(p.gap, 4)}</td>
                  <td className="py-0.5 text-right">{signed(p.cum, 3)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
          <div>
            <div className="text-[11px] text-text-faint mb-1">
              Разница ставок за сутки, % — зелёный в пользу позиции, красный против
            </div>
            <div className="h-44">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={points} margin={{ top: 4, right: 8, bottom: 0, left: 0 }} barCategoryGap="20%">
                  <CartesianGrid stroke={C.grid} vertical={false} />
                  <XAxis
                    dataKey="day"
                    tickFormatter={dayLabel}
                    stroke={C.axis}
                    tick={{ fontSize: 10 }}
                    tickLine={false}
                    minTickGap={24}
                  />
                  <YAxis
                    stroke={C.axis}
                    tick={{ fontSize: 10 }}
                    tickLine={false}
                    axisLine={false}
                    width={48}
                    tickFormatter={(v: number) => v.toFixed(3)}
                  />
                  <ReferenceLine y={0} stroke={C.zero} />
                  <Tooltip
                    cursor={{ fill: "rgba(139,147,161,0.08)" }}
                    content={({ payload }) => tooltip(payload as readonly { payload?: ChartPoint }[])}
                  />
                  <Bar dataKey="gap" radius={2} isAnimationActive={false}>
                    {points.map((p) => (
                      <Cell key={p.day} fill={p.gap >= 0 ? C.up : C.down} />
                    ))}
                  </Bar>
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>
          <div>
            <div className="text-[11px] text-text-faint mb-1">
              Накопленный доход за окно, % от номинала ноги — без входа и выхода
            </div>
            <div className="h-44">
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={points} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
                  <defs>
                    <linearGradient id="fundingCum" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stopColor={C.line} stopOpacity={0.25} />
                      <stop offset="100%" stopColor={C.line} stopOpacity={0.02} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid stroke={C.grid} vertical={false} />
                  <XAxis
                    dataKey="day"
                    tickFormatter={dayLabel}
                    stroke={C.axis}
                    tick={{ fontSize: 10 }}
                    tickLine={false}
                    minTickGap={24}
                  />
                  <YAxis
                    stroke={C.axis}
                    tick={{ fontSize: 10 }}
                    tickLine={false}
                    axisLine={false}
                    width={48}
                    tickFormatter={(v: number) => v.toFixed(2)}
                  />
                  <ReferenceLine y={0} stroke={C.zero} />
                  {row && <ReferenceLine y={parseFloat(row.roundCostPct)} stroke={C.axis} />}
                  <Tooltip
                    cursor={{ stroke: C.axis, strokeWidth: 1 }}
                    content={({ payload }) => tooltip(payload as readonly { payload?: ChartPoint }[])}
                  />
                  <Area
                    type="monotone"
                    dataKey="cum"
                    stroke={C.line}
                    strokeWidth={2}
                    fill="url(#fundingCum)"
                    isAnimationActive={false}
                    dot={false}
                    activeDot={{ r: 4, stroke: "#131519", strokeWidth: 2 }}
                  />
                </AreaChart>
              </ResponsiveContainer>
            </div>
            {row && (
              <div className="text-[10px] text-text-faint mt-0.5">
                линия {signed(row.roundCostPct, 2)} — стоимость круга по текущему спреду: выше неё круг окупился
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
});
