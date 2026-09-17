import { memo, useMemo, useState } from "react";
import {
  Area,
  CartesianGrid,
  ComposedChart,
  Line,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api, type BasisAnalysis, type BasisPairSeries, type BasisRow } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { decimalInput, exLabel, fmtTime, signColor } from "../lib/format";

/** Анализатор спредов: всплески расхождения сверх обычного уровня.
 *
 * У пары на двух биржах расхождение цен бывает устойчивым — висит неделями.
 * Входить в него «на схождение» бессмысленно. Сделка здесь — на возврат
 * всплеска к обычному для пары уровню, и держать её стоит, только если
 * фандинг в сторону сделки всё это время платит нам.
 */

const WINDOWS = [1, 3, 7, 14, 30];
const EXCHANGES = ["binance", "aster", "bybit", "gate"];
const C = { up: "#26a69a", down: "#ef5350", grid: "#22262e", axis: "#5c6470", zero: "#8b93a1", line: "#f0b90b", band: "#8b93a1" };

const signed = (v: string | number | null | undefined, digits = 3) => {
  if (v === null || v === undefined) return "—";
  const x = typeof v === "number" ? v : parseFloat(v);
  if (!Number.isFinite(x)) return "—";
  return `${x > 0 ? "+" : ""}${x.toFixed(digits)}%`;
};

const tooltipStyle = {
  background: "#1a1d23",
  border: "1px solid #22262e",
  borderRadius: 4,
  fontSize: 11,
  color: "#e6e8eb",
};

const rowKey = (r: BasisRow) => `${r.symbol}:${r.exchangeA}:${r.exchangeB}`;

export function BasisPanel() {
  const [windowDays, setWindowDays] = useState(7);
  const [exchanges, setExchanges] = useState<string[]>(EXCHANGES);
  const [minZ, setMinZ] = useState("2");
  const [signalsOnly, setSignalsOnly] = useState(false);
  const [fundingOnly, setFundingOnly] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);

  const analysis = usePolling<BasisAnalysis>(
    () =>
      api.basisAnalyze({
        window: windowDays,
        exchanges,
        minZ: parseFloat(minZ) || 0,
        signalsOnly,
        fundingOnly,
      }),
    30000,
    [windowDays, exchanges.join(","), minZ, signalsOnly, fundingOnly]
  );
  const data = analysis.data;
  const rows = data?.rows ?? [];
  const st = data?.status;
  const selectedRow = rows.find((r) => rowKey(r) === selected) ?? null;

  const toggle = (ex: string) =>
    setExchanges((cur) => (cur.includes(ex) ? cur.filter((e) => e !== ex) : [...cur, ex]));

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
        <span className="flex items-center gap-1.5" title="пары бирж только из отмеченных">
          {EXCHANGES.map((ex) => (
            <label key={ex} className="flex items-center gap-1 text-text-dim">
              <input type="checkbox" checked={exchanges.includes(ex)} onChange={() => toggle(ex)} />
              {exLabel(ex)}
            </label>
          ))}
        </span>
        <span className="flex items-center gap-1.5" title="насколько всплеск больше обычного разброса">
          <span className="text-text-faint">всплеск от</span>
          <input
            value={minZ}
            onChange={(e) => setMinZ(decimalInput(e.target.value))}
            className="w-10 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
            inputMode="decimal"
          />
          <span className="text-text-faint">σ</span>
        </span>
        <label className="flex items-center gap-1 text-text-dim" title="фандинг в сторону сделки платит нам за 7 и 30 дней">
          <input type="checkbox" checked={fundingOnly} onChange={(e) => setFundingOnly(e.target.checked)} />
          фандинг за нас
        </label>
        <label
          className="flex items-center gap-1 text-text-dim"
          title={`всплеск от ${data?.minZ ?? 3}σ с запасом после комиссий и фандинг за нас`}
        >
          <input type="checkbox" checked={signalsOnly} onChange={(e) => setSignalsOnly(e.target.checked)} />
          только сигналы
        </label>
        <span className="ml-auto text-[11px] text-text-faint">
          {st
            ? `замер ${st.lastSampleAt ? fmtTime(st.lastSampleAt * 1000) : "—"} · пар бирж ${st.pairs} · корзин записано ${
                st.bucketsWritten
              } · сигналов ${data?.signals ?? 0} из ${data?.analyzed ?? 0}`
            : analysis.loading
              ? "загружаю…"
              : ""}
          {st?.lastError && <span className="text-down ml-1.5">· {st.lastError}</span>}
          {st && Object.keys(st.exchangeErrors).length > 0 && (
            <span className="text-down ml-1.5">· {Object.keys(st.exchangeErrors).join(", ")}: нет данных</span>
          )}
        </span>
      </div>

      {selectedRow && (
        <BasisPairChart row={selectedRow} window={windowDays} onClose={() => setSelected(null)} />
      )}

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead>
            <tr className="text-text-faint text-left border-b border-bg-border">
              <th className="font-normal px-3 py-1.5">Пара</th>
              <th className="font-normal py-1.5">Биржи A · B</th>
              <th className="font-normal py-1.5 text-right" title="обычное расхождение A − B: медиана за окно">
                Обычно
              </th>
              <th className="font-normal py-1.5 text-right" title="расхождение A − B сейчас">
                Сейчас
              </th>
              <th className="font-normal py-1.5 text-right" title="сейчас минус обычно; в скобках — в сигмах разброса">
                Всплеск
              </th>
              <th className="font-normal py-1.5" title="сделка на возврат к обычному уровню">
                Лонг → шорт
              </th>
              <th className="font-normal py-1.5 text-right" title="спред входа в эту сторону сейчас по лучшим ценам">
                Вход
              </th>
              <th
                className="font-normal py-1.5 text-right"
                title="всплеск минус комиссии круга и два перехода через спред — что остаётся при возврате к обычному"
              >
                Запас
              </th>
              <th className="font-normal py-1.5 text-right" title="сколько 15-минутных корзин за окно было с таким же или большим всплеском">
                Так бывало
              </th>
              <th className="font-normal py-1.5 text-right" title="фандинг позиции в сутки за 7 дней">
                Фанд. 7д
              </th>
              <th className="font-normal py-1.5 text-right" title="фандинг позиции в сутки за 30 дней; в скобках — доля дней в плюс">
                Фанд. 30д
              </th>
              <th className="font-normal py-1.5 text-right" title="по текущим ставкам, в сутки">
                Сейчас
              </th>
              <th className="font-normal py-1.5 text-right px-3" title="доля окна, покрытая историей">
                История
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <BasisRowView
                key={rowKey(r)}
                row={r}
                selected={rowKey(r) === selected}
                onSelect={() => setSelected(rowKey(r))}
              />
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={13} className="px-3 py-6 text-center text-text-faint">
                  {analysis.error
                    ? analysis.error
                    : st && st.bucketsWritten === 0 && data?.analyzed === 0
                      ? "история спредов копится: первая корзина пишется через 15 минут, обычный уровень становится надёжным через сутки-другие"
                      : analysis.loading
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

function BasisRowView({ row: r, selected, onSelect }: { row: BasisRow; selected: boolean; onSelect: () => void }) {
  const z = parseFloat(r.z);
  return (
    <tr
      onClick={onSelect}
      className={`border-b border-bg-border/50 cursor-pointer hover:bg-bg-raised/50 ${selected ? "bg-bg-raised/70" : ""}`}
    >
      <td className="px-3 py-1.5 font-medium">
        {r.symbol}
        {r.signal && <span className="text-up text-[10px] ml-1.5 font-normal">сигнал</span>}
      </td>
      <td className="py-1.5 text-text-dim">
        {exLabel(r.exchangeA)} · {exLabel(r.exchangeB)}
      </td>
      <td className="py-1.5 text-right num text-text-dim">{signed(r.baselinePct)}</td>
      <td className="py-1.5 text-right num">{signed(r.nowPct)}</td>
      <td className={`py-1.5 text-right num ${Math.abs(z) >= 3 ? "text-accent font-medium" : "text-text-dim"}`}>
        {signed(r.deviationPct)} <span className="text-text-faint">({z.toFixed(1)}σ)</span>
      </td>
      <td className="py-1.5 text-text-dim">
        {exLabel(r.longExchange)} → {exLabel(r.shortExchange)}
      </td>
      <td className={`py-1.5 text-right num ${signColor(r.entryPct)}`}>{signed(r.entryPct)}</td>
      <td className={`py-1.5 text-right num font-medium ${signColor(r.edgePct)}`}>{signed(r.edgePct)}</td>
      <td className="py-1.5 text-right num text-text-faint">{r.spikesLikeNow}</td>
      <td className={`py-1.5 text-right num ${signColor(r.carry7dPct ?? "0")}`}>{signed(r.carry7dPct, 4)}</td>
      <td className={`py-1.5 text-right num ${signColor(r.carry30dPct ?? "0")}`}>
        {signed(r.carry30dPct, 4)}
        {r.positiveShare30dPct !== null && <span className="text-text-faint"> ({r.positiveShare30dPct}%)</span>}
      </td>
      <td className={`py-1.5 text-right num ${signColor(r.carryNowPct ?? "0")}`}>{signed(r.carryNowPct, 4)}</td>
      <td className="py-1.5 text-right num text-text-faint px-3">{r.coveragePct}%</td>
    </tr>
  );
}

interface Point {
  ts: number;
  mid: number;
  band: [number, number];
}

const BasisPairChart = memo(function BasisPairChart({
  row,
  window,
  onClose,
}: {
  row: BasisRow;
  window: number;
  onClose: () => void;
}) {
  const series = usePolling<BasisPairSeries>(
    () => api.basisPair({ symbol: row.symbol, a: row.exchangeA, b: row.exchangeB, window }),
    60000,
    [row.symbol, row.exchangeA, row.exchangeB, window]
  );
  const points = useMemo<Point[]>(
    () =>
      (series.data?.buckets ?? []).map((b) => ({
        ts: b.ts * 1000,
        mid: parseFloat(b.midPct),
        band: [parseFloat(b.minPct), parseFloat(b.maxPct)],
      })),
    [series.data]
  );
  const baseline = parseFloat(row.baselinePct);
  const sigma = parseFloat(row.sigmaPct);

  return (
    <div className="border-b border-bg-border px-3 py-2 bg-bg-raised/20">
      <div className="flex items-center gap-3 text-xs flex-wrap mb-1">
        <span className="font-medium text-sm">{row.symbol}</span>
        <span className="text-text-dim">
          {exLabel(row.exchangeA)} − {exLabel(row.exchangeB)}
        </span>
        <span className="text-text-faint num">
          обычно <span className="text-text">{signed(row.baselinePct)}</span> · сейчас{" "}
          <span className="text-text">{signed(row.nowPct)}</span> · всплеск{" "}
          <span className="text-accent">
            {signed(row.deviationPct)} ({parseFloat(row.z).toFixed(1)}σ)
          </span>{" "}
          · сделка лонг {exLabel(row.longExchange)} / шорт {exLabel(row.shortExchange)} · запас{" "}
          <span className={signColor(row.edgePct)}>{signed(row.edgePct)}</span>
        </span>
        <button onClick={onClose} className="ml-auto text-text-faint hover:text-text" aria-label="закрыть">
          ✕
        </button>
      </div>
      {points.length === 0 ? (
        <div className="py-6 text-center text-xs text-text-faint">
          {series.loading ? "загружаю…" : "истории по паре пока нет"}
        </div>
      ) : (
        <div className="h-56">
          <ResponsiveContainer width="100%" height="100%">
            <ComposedChart data={points} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
              <CartesianGrid stroke={C.grid} vertical={false} />
              <XAxis
                dataKey="ts"
                type="number"
                domain={["dataMin", "dataMax"]}
                tickFormatter={(ms) =>
                  new Date(ms).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })
                }
                stroke={C.axis}
                fontSize={10}
              />
              <YAxis stroke={C.axis} fontSize={10} width={52} tickFormatter={(v) => `${v.toFixed(2)}%`} domain={["auto", "auto"]} />
              <ReferenceArea y1={baseline - 3 * sigma} y2={baseline + 3 * sigma} fill={C.band} fillOpacity={0.08} />
              <ReferenceLine y={baseline} stroke={C.zero} strokeDasharray="4 3" />
              <ReferenceLine y={0} stroke={C.grid} />
              <Area dataKey="band" stroke="none" fill={C.line} fillOpacity={0.18} isAnimationActive={false} />
              <Line dataKey="mid" stroke={C.line} dot={false} strokeWidth={1.2} isAnimationActive={false} />
              <Tooltip
                content={({ payload }) => {
                  const p = payload?.[0]?.payload as Point | undefined;
                  if (!p) return null;
                  return (
                    <div style={tooltipStyle} className="px-2 py-1.5 num">
                      <div className="text-text-dim mb-0.5">{new Date(p.ts).toLocaleString("ru-RU")}</div>
                      <div>среднее {signed(p.mid)}</div>
                      <div className="text-text-dim">
                        от {signed(p.band[0])} до {signed(p.band[1])}
                      </div>
                      <div className="text-text-dim">от обычного {signed(p.mid - baseline)}</div>
                    </div>
                  );
                }}
              />
            </ComposedChart>
          </ResponsiveContainer>
        </div>
      )}
      <div className="text-[11px] text-text-faint mt-1">
        Линия — среднее расхождение за 15 минут, заливка — его размах внутри корзины. Пунктир — обычный уровень, серая
        полоса — ±3σ разброса. Сделка — на возврат к пунктиру; держать её стоит, пока фандинг в сторону сделки платит.
      </div>
    </div>
  );
});
