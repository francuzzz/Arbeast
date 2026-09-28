import { memo, useMemo, useState } from "react";
import {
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
import { api, type BasisAnalysis, type BasisPairSeries, type BasisRow, type BasisVerdict } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { decimalInput, exLabel, fmtTime, signColor } from "../lib/format";
import { DEFAULT_MIN_VOLUME_K, volumeFloorUsd } from "../lib/universe";

/** Анализатор спредов: стоит ли входить в пару прямо сейчас.
 *
 * Оценка 0–100 складывается из всплеска над обычным для пары уровнем, того,
 * как прошлые всплески возвращались (доля, скорость, насколько уходили
 * дальше), бэктеста правила входа, фандинга в сторону сделки и ликвидности.
 * Цвет — от красного «нет» до зелёного «входить».
 */

const EXCHANGES = ["binance", "aster", "bybit", "gate", "hyperliquid"];
const C = { grid: "#22262e", axis: "#5c6470", zero: "#8b93a1", line: "#f0b90b", band: "#8b93a1" };

const VERDICT: Record<BasisVerdict, { label: string; hint: string }> = {
  go: { label: "входить", hint: "всплеск большой, прошлые возвращались быстро и без глубоких уходов, бэктест в плюсе" },
  maybe: { label: "можно", hint: "часть признаков хорошие, но есть оговорки — смотрите причины" },
  wait: { label: "ждать", hint: "всплеск мал, не покрывает издержки, или история пары рискованная" },
  no: { label: "нет", hint: "заходить незачем или опасно" },
};

const PART_LABELS: Record<string, string> = {
  spike: "всплеск",
  reverts: "возвраты",
  speed: "скорость возврата",
  tail: "уход после входа",
  backtest: "бэктест",
  funding: "фандинг",
  liquidity: "ликвидность",
};

// Красный → жёлтый → зелёный: те же цвета, что у роста и падения в терминале
const STOPS: [number, [number, number, number]][] = [
  [0, [0xef, 0x53, 0x50]],
  [50, [0xf0, 0xb9, 0x0b]],
  [100, [0x26, 0xa6, 0x9a]],
];

export function scoreColor(score: number): string {
  const s = Math.max(0, Math.min(100, score));
  const i = s <= 50 ? 0 : 1;
  const [x0, c0] = STOPS[i];
  const [x1, c1] = STOPS[i + 1];
  const t = (s - x0) / (x1 - x0);
  const mix = c0.map((v, k) => Math.round(v + (c1[k] - v) * t));
  return `rgb(${mix.join(",")})`;
}

const signed = (v: string | number | null | undefined, digits = 3) => {
  if (v === null || v === undefined) return "—";
  const x = typeof v === "number" ? v : parseFloat(v);
  if (!Number.isFinite(x)) return "—";
  return `${x > 0 ? "+" : ""}${x.toFixed(digits)}%`;
};
const hours = (v: string | null) => {
  if (v === null) return "—";
  const h = parseFloat(v);
  return h < 1 ? `${Math.round(h * 60)} мин` : h < 48 ? `${h.toFixed(1)} ч` : `${(h / 24).toFixed(1)} дн`;
};
const usd = (v: string | null) => {
  if (v === null) return "—";
  const x = parseFloat(v);
  return x >= 1e6 ? `$${(x / 1e6).toFixed(1)}M` : `$${Math.round(x / 1e3)}k`;
};

const tooltipStyle = {
  background: "#1a1d23",
  border: "1px solid #22262e",
  borderRadius: 4,
  fontSize: 11,
  color: "#e6e8eb",
};

// Насколько статистика подтверждает, что расхождение тянет назад
const REVERT_COLOR: Record<string, string> = {
  уверенно: "text-up",
  обычно: "text-text",
  слабо: "text-text-dim",
  нет: "text-down",
};

const rowKey = (r: BasisRow) => `${r.symbol}:${r.exchangeA}:${r.exchangeB}`;

export function BasisPanel() {
  const [exchanges, setExchanges] = useState<string[]>(EXCHANGES);
  const [minScore, setMinScore] = useState("40");
  const [minVolumeK, setMinVolumeK] = useState(DEFAULT_MIN_VOLUME_K);
  const [fundingOnly, setFundingOnly] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);

  const analysis = usePolling<BasisAnalysis>(
    () =>
      api.basisAnalyze({
        exchanges,
        minScore: parseInt(minScore) || 0,
        minZ: 0,
        fundingOnly,
        minVolumeUsd: volumeFloorUsd(minVolumeK),
      }),
    30000,
    [exchanges.join(","), minScore, fundingOnly, minVolumeK]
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
        <span className="flex items-center gap-1.5" title="пары бирж только из отмеченных">
          {/* Список — от сборщика на бэкенде: выключенная биржа (Hyperliquid
              без HYPERLIQUID_ENABLED) в нём не появляется */}
          {(st?.exchanges ?? EXCHANGES).map((ex) => (
            <label key={ex} className="flex items-center gap-1 text-text-dim">
              <input type="checkbox" checked={exchanges.includes(ex)} onChange={() => toggle(ex)} />
              {exLabel(ex)}
            </label>
          ))}
        </span>
        <span className="flex items-center gap-1.5">
          <span className="text-text-faint">оценка от</span>
          <input
            value={minScore}
            onChange={(e) => setMinScore(decimalInput(e.target.value))}
            className="w-10 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
            inputMode="numeric"
          />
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
        <label className="flex items-center gap-1 text-text-dim" title="фандинг в сторону сделки платит нам за 7 и 30 дней">
          <input type="checkbox" checked={fundingOnly} onChange={(e) => setFundingOnly(e.target.checked)} />
          фандинг за нас
        </label>
        {data && (
          <span className="flex items-center gap-1.5">
            {(["go", "maybe", "wait", "no"] as BasisVerdict[]).map((v) => (
              <span key={v} className="num" style={{ color: scoreColor(v === "go" ? 85 : v === "maybe" ? 62 : v === "wait" ? 47 : 15) }}>
                {VERDICT[v].label} {data.verdicts[v] ?? 0}
              </span>
            ))}
          </span>
        )}
        <span className="ml-auto text-[11px] text-text-faint">
          {st
            ? `замер ${st.lastSampleAt ? fmtTime(st.lastSampleAt * 1000) : "—"} · пар бирж ${st.pairs} · свечи ${
                st.history.seriesReady
              }/${st.history.seriesTotal}${st.history.busy ? " догружаю…" : ""}`
            : analysis.loading
              ? "загружаю…"
              : ""}
          {st?.lastError && <span className="text-down ml-1.5">· {st.lastError}</span>}
          {st && Object.keys(st.exchangeErrors).length > 0 && (
            <span className="text-down ml-1.5">· {Object.keys(st.exchangeErrors).join(", ")}: нет данных</span>
          )}
        </span>
      </div>

      {selectedRow && <BasisPairDetails row={selectedRow} onClose={() => setSelected(null)} />}

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead>
            <tr className="text-text-faint text-left border-b border-bg-border">
              <th className="font-normal px-3 py-1.5">Оценка</th>
              <th className="font-normal py-1.5">Пара</th>
              <th className="font-normal py-1.5">Лонг → шорт</th>
              <th className="font-normal py-1.5 text-right" title="обычное расхождение A − B за 30 дней → сейчас">
                Обычно → сейчас
              </th>
              <th className="font-normal py-1.5 text-right" title="сейчас минус обычно за месяц; в скобках — в сигмах разброса">
                Всплеск
              </th>
              <th
                className="font-normal py-1.5 text-right"
                title="то же, но относительно среднего за последние два часа: месячное окно сглаживает движения, которые живут минуты"
              >
                За 2 часа
              </th>
              <th className="font-normal py-1.5 text-right" title="всплеск минус комиссии круга и два перехода через спред">
                Запас
              </th>
              <th className="font-normal py-1.5 text-right" title="всплесков от 3σ в эту сторону за 30 дней и сколько из них вернулись к обычному уровню за двое суток">
                Возвраты
              </th>
              <th className="font-normal py-1.5 text-right" title="медианное время возврата к обычному уровню">
                За сколько
              </th>
              <th className="font-normal py-1.5 text-right" title="насколько расхождение уходило дальше после входа — худший случай">
                Уходило ещё
              </th>
              <th className="font-normal py-1.5 text-right" title="правило «вошли на 3σ — вышли при возврате или через 2 суток» с комиссиями и фандингом: доля сделок в плюс и средний итог">
                Бэктест
              </th>
              <th className="font-normal py-1.5 text-right" title="фандинг позиции в сутки за 30 дней; в скобках — доля дней в плюс">
                Фандинг 30д
              </th>
              <th
                className="font-normal py-1.5 text-right"
                title="тянет ли расхождение обратно к своему уровню (проверка Дики–Фуллера) и за сколько уходит половина отклонения. Это статистика, а не обещание: решают эпизоды возвратов"
              >
                Возврат · полураспад
              </th>
              <th
                className="font-normal py-1.5 text-right"
                title="как ноги ходят друг относительно друга: связь движений и бета. У одной монеты на двух биржах обе близки к единице; бета мимо единицы — разный размер контракта под одним тикером"
              >
                Связь · бета
              </th>
              <th className="font-normal py-1.5 text-right px-3">Объём</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <BasisRowView
                key={rowKey(r)}
                row={r}
                selected={rowKey(r) === selected}
                onSelect={() => setSelected(rowKey(r) === selected ? null : rowKey(r))}
              />
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={15} className="px-3 py-6 text-center text-text-faint">
                  {analysis.error
                    ? analysis.error
                    : st && st.history.seriesReady === 0
                      ? "качаю свечи за 30 дней по всем биржам — первый проход минут десять-пятнадцать"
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

function ScoreBadge({ row }: { row: BasisRow }) {
  const color = scoreColor(row.score);
  const breakdown = Object.entries(row.parts)
    .map(([k, v]) => `${PART_LABELS[k] ?? k}: ${Math.round(v * 100)}`)
    .join("\n");
  return (
    <div
      className="flex items-center gap-2"
      title={`${VERDICT[row.verdict].hint}\n\n${breakdown}${row.reasons.length ? `\n\n${row.reasons.join("\n")}` : ""}`}
    >
      <div className="w-14 h-1.5 rounded-full bg-bg-border overflow-hidden">
        <div className="h-full rounded-full" style={{ width: `${row.score}%`, background: color }} />
      </div>
      <span className="num font-medium w-6 text-right" style={{ color }}>
        {row.score}
      </span>
      <span className="text-[10px]" style={{ color }}>
        {VERDICT[row.verdict].label}
      </span>
    </div>
  );
}

function BasisRowView({ row: r, selected, onSelect }: { row: BasisRow; selected: boolean; onSelect: () => void }) {
  const z = parseFloat(r.z);
  const shortZ = r.shortZ === null ? null : parseFloat(r.shortZ);
  return (
    <tr
      onClick={onSelect}
      className={`border-b border-bg-border/50 cursor-pointer hover:bg-bg-raised/50 ${selected ? "bg-bg-raised/70" : ""}`}
    >
      <td className="px-3 py-1.5">
        <ScoreBadge row={r} />
      </td>
      <td className="py-1.5">
        <span className="font-medium">{r.symbol}</span>
        <span className="text-text-faint ml-1.5">
          {exLabel(r.exchangeA)}·{exLabel(r.exchangeB)}
        </span>
      </td>
      <td className="py-1.5 text-text-dim">
        {exLabel(r.longExchange)} → {exLabel(r.shortExchange)}
      </td>
      <td className="py-1.5 text-right num text-text-dim">
        {signed(r.baselinePct, 2)} → <span className="text-text">{signed(r.nowPct, 2)}</span>
      </td>
      <td className={`py-1.5 text-right num ${Math.abs(z) >= 3 ? "text-accent font-medium" : "text-text-dim"}`}>
        {signed(r.deviationPct, 2)} <span className="text-text-faint">({z.toFixed(1)}σ)</span>
      </td>
      <td
        className={`py-1.5 text-right num ${shortZ !== null && Math.abs(shortZ) >= 3 ? "text-accent font-medium" : "text-text-dim"}`}
        title={r.shortPoints ? `замеров в окне: ${r.shortPoints}` : "данных за два часа ещё мало"}
      >
        {shortZ === null ? (
          <span className="text-text-faint">—</span>
        ) : (
          <>
            {signed(r.shortDeviationPct, 2)} <span className="text-text-faint">({shortZ.toFixed(1)}σ)</span>
          </>
        )}
      </td>
      <td className={`py-1.5 text-right num font-medium ${signColor(r.edgePct)}`}>{signed(r.edgePct, 2)}</td>
      <td className="py-1.5 text-right num text-text-dim">
        {r.episodes === 0 ? "—" : `${r.revertedSharePct}% из ${r.episodes}`}
      </td>
      <td className="py-1.5 text-right num text-text-dim">{hours(r.medianHoldH)}</td>
      <td className="py-1.5 text-right num text-text-dim">{r.worstAdversePct === null ? "—" : `${parseFloat(r.worstAdversePct).toFixed(2)}%`}</td>
      <td className="py-1.5 text-right num">
        {r.trades < 3 ? (
          <span className="text-text-faint">мало</span>
        ) : (
          <>
            <span className="text-text-dim">{r.winSharePct}%</span>{" "}
            <span className={signColor(r.avgNetPct ?? "0")}>{signed(r.avgNetPct, 2)}</span>
          </>
        )}
      </td>
      <td className={`py-1.5 text-right num ${signColor(r.carry30dPct ?? "0")}`}>
        {signed(r.carry30dPct, 4)}
        {r.positiveShare30dPct !== null && <span className="text-text-faint"> ({r.positiveShare30dPct}%)</span>}
      </td>
      <td className="py-1.5 text-right num text-text-dim" title={r.adfT ? `статистика теста ${r.adfT}` : ""}>
        <span className={REVERT_COLOR[r.meanReverting] ?? "text-text-faint"}>{r.meanReverting}</span>
        {r.halfLifeH && (
          <>
            <span className="text-text-faint"> · </span>
            {/* Шаг ряда — 15 минут: меньше него оценка упирается в разрешение данных */}
            {parseFloat(r.halfLifeH) < 0.25 ? "<15 мин" : hours(r.halfLifeH)}
          </>
        )}
      </td>
      <td className="py-1.5 text-right num text-text-dim">
        {r.corr === null ? (
          <span className="text-text-faint">—</span>
        ) : (
          <>
            <span className={parseFloat(r.corr) < 0.8 ? "text-down" : ""}>{parseFloat(r.corr).toFixed(2)}</span>
            <span className="text-text-faint"> · </span>
            <span className={r.beta !== null && Math.abs(parseFloat(r.beta) - 1) > 0.25 ? "text-down" : ""}>
              {r.beta === null ? "—" : parseFloat(r.beta).toFixed(2)}
            </span>
          </>
        )}
      </td>
      <td className="py-1.5 text-right num text-text-faint px-3">{usd(r.volumeUsd)}</td>
    </tr>
  );
}

interface Point {
  ts: number;
  pct: number;
}

const BasisPairDetails = memo(function BasisPairDetails({ row, onClose }: { row: BasisRow; onClose: () => void }) {
  const series = usePolling<BasisPairSeries>(
    () => api.basisPair({ symbol: row.symbol, a: row.exchangeA, b: row.exchangeB, window: 30 }),
    300000,
    [row.symbol, row.exchangeA, row.exchangeB]
  );
  const points = useMemo<Point[]>(
    () => (series.data?.candles ?? []).map((c) => ({ ts: c.ts * 1000, pct: parseFloat(c.pct) })),
    [series.data]
  );
  const baseline = parseFloat(row.baselinePct);
  const sigma = parseFloat(row.sigmaPct);
  const color = scoreColor(row.score);

  return (
    <div className="border-b border-bg-border px-3 py-2 bg-bg-raised/20">
      <div className="flex items-center gap-3 text-xs flex-wrap mb-2">
        <span className="font-medium text-sm">{row.symbol}</span>
        <span className="text-text-dim">
          {exLabel(row.exchangeA)} − {exLabel(row.exchangeB)}
        </span>
        <span className="num font-medium" style={{ color }}>
          {row.score} · {VERDICT[row.verdict].label}
        </span>
        <span className="text-text-faint">
          {row.shortZ !== null && (
            <>
              за 2 часа <span className="text-text num">{signed(row.shortDeviationPct, 2)}</span>{" "}
              <span className="text-accent num">({parseFloat(row.shortZ).toFixed(1)}σ)</span> ·{" "}
            </>
          )}
          сделка: лонг {exLabel(row.longExchange)}, шорт {exLabel(row.shortExchange)} · вход сейчас{" "}
          <span className={signColor(row.entryPct)}>{signed(row.entryPct, 2)}</span> · запас{" "}
          <span className={signColor(row.edgePct)}>{signed(row.edgePct, 2)}</span>
        </span>
        <button onClick={onClose} className="ml-auto text-text-faint hover:text-text" aria-label="закрыть">
          ✕
        </button>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-[260px_1fr] gap-4">
        <div className="text-xs space-y-1.5">
          {Object.entries(row.parts).map(([k, v]) => (
            <div key={k} className="flex items-center gap-2">
              <span className="w-32 text-text-dim">{PART_LABELS[k] ?? k}</span>
              <div className="flex-1 h-1.5 rounded-full bg-bg-border overflow-hidden">
                <div className="h-full rounded-full" style={{ width: `${v * 100}%`, background: scoreColor(v * 100) }} />
              </div>
              <span className="num w-7 text-right text-text-faint">{Math.round(v * 100)}</span>
            </div>
          ))}
          {row.reasons.length > 0 && (
            <ul className="pt-1 text-[11px] text-down space-y-0.5">
              {row.reasons.map((r) => (
                <li key={r}>· {r}</li>
              ))}
            </ul>
          )}
          <div className="pt-1 text-[11px] text-text-faint leading-relaxed num">
            за 30 дней: от {signed(row.minPct, 2)} до {signed(row.maxPct, 2)}, у нуля {row.nearZeroSharePct}% времени ·
            всплесков как сейчас и больше: {row.likeNow} · дольше всего держали {hours(row.worstHoldH)} · худшая сделка{" "}
            {signed(row.worstNetPct, 2)} · фандинг сейчас {signed(row.carryNowPct, 4)} в сутки
            {row.historySource !== "candles" && " · свечей ещё нет, статистика по своим корзинам"}
          </div>
        </div>

        {points.length === 0 ? (
          <div className="py-6 text-center text-xs text-text-faint">
            {series.loading ? "загружаю…" : "свечей по паре пока нет"}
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
                  tickFormatter={(ms) => new Date(ms).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" })}
                  stroke={C.axis}
                  fontSize={10}
                />
                <YAxis stroke={C.axis} fontSize={10} width={52} tickFormatter={(v) => `${v.toFixed(1)}%`} domain={["auto", "auto"]} />
                <ReferenceArea y1={baseline - 3 * sigma} y2={baseline + 3 * sigma} fill={C.band} fillOpacity={0.1} />
                <ReferenceLine y={baseline} stroke={C.zero} strokeDasharray="4 3" />
                <ReferenceLine y={parseFloat(row.nowPct)} stroke={color} strokeDasharray="2 2" />
                <Line dataKey="pct" stroke={C.line} dot={false} strokeWidth={1} isAnimationActive={false} />
                <Tooltip
                  content={({ payload }) => {
                    const p = payload?.[0]?.payload as Point | undefined;
                    if (!p) return null;
                    return (
                      <div style={tooltipStyle} className="px-2 py-1.5 num">
                        <div className="text-text-dim mb-0.5">{new Date(p.ts).toLocaleString("ru-RU")}</div>
                        <div>расхождение {signed(p.pct, 3)}</div>
                        <div className="text-text-dim">от обычного {signed(p.pct - baseline, 3)}</div>
                      </div>
                    );
                  }}
                />
              </ComposedChart>
            </ResponsiveContainer>
          </div>
        )}
      </div>
      <div className="text-[11px] text-text-faint mt-1">
        Линия — расхождение цен закрытия 15-минутных свечей за 30 дней. Пунктир — обычный уровень, серая полоса — ±3σ,
        цветной пунктир — сейчас. Сделка — на возврат к обычному уровню. Цена свечи — последняя сделка, а не стакан: вход
        считается по живым лучшим ценам.
      </div>
    </div>
  );
});
