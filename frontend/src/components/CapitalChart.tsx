import { useState } from "react";
import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api, type CapitalHistory, type CapitalPoint } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { exLabel, n } from "../lib/format";

// Цвета — категориальная палитра для тёмной темы, проверена валидатором против
// фона панели #131519 (контраст, различимость при дальтонизме). Цвет закреплён
// за сущностью, а не за местом в списке: Binance всегда синий, как бы ни
// менялся набор бирж.
const SERIES = { equity: "#3987e5", result: "#d95926" };
const VENUE_COLOR: Record<string, string> = {
  binance: "#3987e5",
  aster: "#d95926",
  bybit: "#199e70",
  gate: "#c98500",
  hyperliquid: "#d55181",
};
const C = { grid: "#22262e", axis: "#5c6470", surface: "#131519" };

const PERIODS: { hours: number; label: string }[] = [
  { hours: 24, label: "сутки" },
  { hours: 24 * 7, label: "неделя" },
  { hours: 24 * 30, label: "месяц" },
  { hours: 0, label: "всё" },
];

type Mode = "total" | "venues";

const timeLabel = (ts: number, spanSec: number) => {
  const d = new Date(ts * 1000);
  return spanSec <= 36 * 3600
    ? d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
};

const usdt = (v: number) => `${n(String(v), 2)} USDT`;
const signedUsdt = (v: number) => `${v >= 0 ? "+" : ""}${n(String(v), 2)} USDT`;

export function CapitalChart() {
  const [hours, setHours] = useState(24 * 7);
  const [mode, setMode] = useState<Mode>("total");
  // Снимок раз в 15 минут — чаще спрашивать незачем
  const hist = usePolling<CapitalHistory>(() => api.capitalHistory(hours), 60000, [hours]);
  const points = hist.data?.points ?? [];

  const venues = Array.from(new Set(points.flatMap((p) => Object.keys(p.venues)))).sort(
    (a, b) => Object.keys(VENUE_COLOR).indexOf(a) - Object.keys(VENUE_COLOR).indexOf(b)
  );
  const data = points.map((p) => ({ ...p, ...Object.fromEntries(venues.map((v) => [`v_${v}`, p.venues[v]])) }));
  const span = points.length > 1 ? points[points.length - 1].ts - points[0].ts : 0;
  // Знаков на оси — по размаху значений: на узком диапазоне целые давали
  // одинаковые подписи «386, 386, 386»
  const values = data.flatMap((p) =>
    mode === "total" ? [p.equity, p.result] : venues.map((v) => p.venues[v]).filter((x) => x !== undefined)
  );
  const range = values.length ? Math.max(...values) - Math.min(...values) : 0;
  const axisDigits = range < 5 ? 2 : range < 50 ? 1 : 0;

  const first = points[0];
  const last = points[points.length - 1];
  const change = first && last ? last.result - first.result : null;
  const moved = first && last ? last.equity - first.equity - (last.result - first.result) : 0;

  return (
    <div className="px-3 py-3 border-b border-bg-border">
      <div className="flex items-center gap-3 flex-wrap text-xs mb-2">
        <span className="text-[11px] text-text-faint uppercase tracking-wide">история капитала</span>
        {PERIODS.map((p) => (
          <Toggle key={p.label} on={hours === p.hours} onClick={() => setHours(p.hours)}>
            {p.label}
          </Toggle>
        ))}
        <span className="w-px h-4 bg-bg-border" />
        <Toggle on={mode === "total"} onClick={() => setMode("total")}>
          всего
        </Toggle>
        <Toggle on={mode === "venues"} onClick={() => setMode("venues")}>
          по биржам
        </Toggle>
        {change !== null && (
          <span className="ml-auto text-text-dim">
            за период результат{" "}
            <span className={change >= 0 ? "text-up" : "text-down"}>{signedUsdt(change)}</span>
            {Math.abs(moved) >= 0.01 && <span className="text-text-faint"> · переводы {signedUsdt(moved)}</span>}
          </span>
        )}
      </div>

      {points.length < 2 ? (
        <div className="h-56 flex items-center justify-center text-xs text-text-faint text-center px-6">
          {hist.error ??
            (!hist.data
              ? "загрузка истории…"
              : points.length === 1
              ? "Первый снимок есть — следующие будут каждые 15 минут, график появится со второго"
              : "Снимков пока нет — первый снимается при запуске, дальше каждые 15 минут")}
        </div>
      ) : (
        <>
          <Legend
            items={
              mode === "total"
                ? [
                    { color: SERIES.equity, label: "капитал" },
                    { color: SERIES.result, label: "без переводов — только торговля", dashed: true },
                  ]
                : venues.map((v) => ({ color: VENUE_COLOR[v] ?? C.axis, label: exLabel(v) }))
            }
          />
          <div className="h-56">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={data} margin={{ top: 6, right: 12, bottom: 0, left: 0 }}>
                {/* Прямые между снимками: сглаживание дорисовывало изгибы, которых
                    не было, а на узкой шкале они выглядели как колебания */}
                <CartesianGrid stroke={C.grid} vertical={false} />
                <XAxis
                  dataKey="ts"
                  type="number"
                  domain={["dataMin", "dataMax"]}
                  tickFormatter={(t: number) => timeLabel(t, span)}
                  stroke={C.axis}
                  tick={{ fontSize: 10 }}
                  tickLine={false}
                  minTickGap={32}
                />
                <YAxis
                  stroke={C.axis}
                  tick={{ fontSize: 10 }}
                  tickLine={false}
                  axisLine={false}
                  width={52}
                  domain={["auto", "auto"]}
                  tickFormatter={(v: number) => v.toFixed(axisDigits)}
                />
                <Tooltip
                  cursor={{ stroke: C.axis, strokeWidth: 1 }}
                  content={({ payload }) => (
                    <Tip point={(payload?.[0]?.payload as CapitalPoint | undefined) ?? null} mode={mode} venues={venues} />
                  )}
                />
                {mode === "total" ? (
                  <>
                    <Line
                      type="linear"
                      dataKey="equity"
                      stroke={SERIES.equity}
                      strokeWidth={2}
                      dot={false}
                      isAnimationActive={false}
                      activeDot={{ r: 4, stroke: C.surface, strokeWidth: 2 }}
                    />
                    {/* Пунктир: без переводов линии совпадают, и сплошная закрыла
                        бы капитал целиком. Пунктир — ещё и второй признак, кроме цвета */}
                    <Line
                      type="linear"
                      dataKey="result"
                      stroke={SERIES.result}
                      strokeDasharray="6 4"
                      strokeWidth={2}
                      dot={false}
                      isAnimationActive={false}
                      activeDot={{ r: 4, stroke: C.surface, strokeWidth: 2 }}
                    />
                  </>
                ) : (
                  venues.map((v) => (
                    <Line
                      key={v}
                      type="linear"
                      dataKey={`v_${v}`}
                      name={exLabel(v)}
                      stroke={VENUE_COLOR[v] ?? C.axis}
                      strokeWidth={2}
                      dot={false}
                      connectNulls
                      isAnimationActive={false}
                      activeDot={{ r: 4, stroke: C.surface, strokeWidth: 2 }}
                    />
                  ))
                )}
              </LineChart>
            </ResponsiveContainer>
          </div>
          <div className="text-[10px] text-text-faint mt-1">
            {mode === "total"
              ? "Капитал — кошельки плюс нереализованный PnL. Вторая линия вычитает депозиты и прибавляет выводы: она двигается только от торговли, фандинга и комиссий"
              : "Капитал каждой биржи: видно, как прибыль и убыток ног связок расходятся по биржам"}
          </div>
        </>
      )}
    </div>
  );
}

function Toggle({ on, onClick, children }: { on: boolean; onClick: () => void; children: React.ReactNode }) {
  return (
    <button
      onClick={onClick}
      className={`px-2 py-0.5 rounded border ${
        on ? "border-accent text-accent" : "border-bg-border text-text-dim hover:text-text"
      }`}
    >
      {children}
    </button>
  );
}

function Legend({ items }: { items: { color: string; label: string; dashed?: boolean }[] }) {
  return (
    <div className="flex gap-4 flex-wrap text-[11px] text-text-dim mb-1">
      {items.map((i) => (
        <span key={i.label} className="flex items-center gap-1.5">
          <svg width="16" height="4" aria-hidden>
            <line x1="0" y1="2" x2="16" y2="2" stroke={i.color} strokeWidth="2" strokeDasharray={i.dashed ? "4 3" : undefined} />
          </svg>
          {i.label}
        </span>
      ))}
    </div>
  );
}

function Tip({ point, mode, venues }: { point: CapitalPoint | null; mode: Mode; venues: string[] }) {
  if (!point) return null;
  const d = new Date(point.ts * 1000);
  return (
    <div className="rounded border border-bg-border bg-bg-panel px-2.5 py-1.5 text-[11px] shadow-lg">
      <div className="text-text-faint mb-1">
        {d.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" })}{" "}
        {d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })}
      </div>
      {mode === "total" ? (
        <>
          <Row color={SERIES.equity} label="капитал" value={usdt(point.equity)} />
          <Row color={SERIES.result} label="без переводов" value={usdt(point.result)} />
          <Row label="нереализованный PnL" value={signedUsdt(point.unrealized)} />
          <Row label="в позициях" value={usdt(point.notional)} />
          {point.flows !== 0 && <Row label="перевод в этом снимке" value={signedUsdt(point.flows)} />}
        </>
      ) : (
        venues.map((v) =>
          point.venues[v] === undefined ? null : (
            <Row key={v} color={VENUE_COLOR[v]} label={exLabel(v)} value={usdt(point.venues[v])} />
          )
        )
      )}
    </div>
  );
}

function Row({ color, label, value }: { color?: string; label: string; value: string }) {
  return (
    <div className="flex items-center gap-2 justify-between">
      <span className="flex items-center gap-1.5 text-text-dim">
        {color && <span className="inline-block w-2 h-2 rounded-full" style={{ background: color }} />}
        {label}
      </span>
      <span className="num text-text">{value}</span>
    </div>
  );
}
