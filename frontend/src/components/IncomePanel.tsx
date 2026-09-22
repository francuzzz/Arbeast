import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { IncomeReport, IncomeTotals } from "../lib/api";
import { exLabel, n, signColor } from "../lib/format";

// Доходность по начислениям бирж: фандинг, закрытый PnL, комиссии — за сутки,
// неделю и 30 дней, к текущему капиталу и в годовых. Счёт в основном фармит
// фандинг, поэтому он отдельной строкой и отдельным графиком по дням.

// Один ряд — синий из категориальной палитры (проверена на фоне #131519)
const C = { bar: "#3987e5", grid: "#22262e", axis: "#5c6470", zero: "#8b93a1" };
const WINDOW_LABEL: Record<string, string> = { "24h": "сутки", "7d": "7 дней", "30d": "30 дней" };

const f = (v: string | number) => (typeof v === "number" ? v : parseFloat(v));
const signed = (v: string | number, digits = 2) => {
  const x = f(v);
  return `${x >= 0 ? "+" : ""}${n(String(x), digits)}`;
};
const pctSigned = (x: number | null, digits = 2) =>
  x === null || !Number.isFinite(x) ? "—" : `${x >= 0 ? "+" : ""}${x.toFixed(digits)}%`;

/** Доля капитала и годовые: доход окна / капитал, растянутый на год. */
export function yieldOf(amount: string | number, days: number, equity: number) {
  if (equity <= 0) return { pct: null, apr: null };
  const pct = (f(amount) / equity) * 100;
  return { pct, apr: (pct * 365) / days };
}

export function IncomePanel({
  income,
  equity,
  unrealized,
}: {
  income: IncomeReport;
  equity: number;
  unrealized: number;
}) {
  const rows: { key: keyof IncomeTotals; label: string }[] = [
    { key: "funding", label: "фандинг" },
    { key: "realized", label: "закрытый PnL" },
    { key: "commission", label: "комиссии" },
    { key: "net", label: "итого" },
  ];
  const windows = (["24h", "7d", "30d"] as const).map((w) => ({ w, t: income.windows[w] }));

  return (
    <div className="px-3 py-3 border-b border-bg-border">
      <div className="text-[11px] text-text-faint uppercase tracking-wide mb-2">
        доходность по начислениям бирж
      </div>
      <div className="grid gap-4 [grid-template-columns:repeat(auto-fit,minmax(300px,1fr))]">
        {/* Таблица: окна по столбцам, статьи по строкам */}
        <div>
          <table className="w-full text-xs">
            <thead>
              <tr className="text-text-faint">
                <th className="font-normal text-left py-1" />
                {windows.map(({ w }) => (
                  <th key={w} className="font-normal text-right py-1">
                    {WINDOW_LABEL[w]}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map(({ key, label }) => (
                <tr key={key} className={`border-t border-bg-border num ${key === "net" ? "font-medium" : ""}`}>
                  <td className="py-1 text-text-dim font-sans">{label}</td>
                  {windows.map(({ w, t }) => (
                    <td key={w} className={`py-1 text-right ${signColor(t[key])}`}>
                      {signed(t[key], key === "net" || key === "funding" ? 2 : 3)}
                    </td>
                  ))}
                </tr>
              ))}
              {/* Для связок честна только сумма с открытыми: Binance «реализует»
                  убыток шорта от средней цены, а зеркальная прибыль лежит
                  нереализованной на другой ноге. Точна, пока открытые связки
                  открыты внутри окна, — поэтому только для 30 дней */}
              <tr className="border-t border-bg-border num font-medium">
                <td
                  className="py-1 text-text-dim font-sans"
                  title="итого за 30 дней плюс нереализованный PnL открытых позиций сейчас"
                >
                  итого с открытыми
                </td>
                <td className="py-1 text-right text-text-faint">—</td>
                <td className="py-1 text-right text-text-faint">—</td>
                <td className={`py-1 text-right ${signColor(f(income.windows["30d"].net) + unrealized)}`}>
                  {signed(f(income.windows["30d"].net) + unrealized)}
                </td>
              </tr>
              <tr className="border-t border-bg-border num">
                <td className="py-1 text-text-dim font-sans" title="итого окна / текущий капитал">
                  к капиталу
                </td>
                {windows.map(({ w, t }) => (
                  <td key={w} className={`py-1 text-right ${signColor(t.net)}`}>
                    {pctSigned(yieldOf(t.net, t.days, equity).pct, 3)}
                  </td>
                ))}
              </tr>
              <tr className="border-t border-bg-border num">
                <td className="py-1 text-text-dim font-sans" title="итого окна, растянутое на год">
                  годовых
                </td>
                {windows.map(({ w, t }) => (
                  <td key={w} className={`py-1 text-right ${signColor(t.net)}`}>
                    {pctSigned(yieldOf(t.net, t.days, equity).apr, 1)}
                  </td>
                ))}
              </tr>
              <tr className="border-t border-bg-border num">
                <td className="py-1 text-text-dim font-sans" title="только фандинг, растянутый на год">
                  фандинг, годовых
                </td>
                {windows.map(({ w, t }) => (
                  <td key={w} className={`py-1 text-right ${signColor(t.funding)}`}>
                    {pctSigned(yieldOf(t.funding, t.days, equity).apr, 1)}
                  </td>
                ))}
              </tr>
            </tbody>
          </table>
          <div className="text-[10px] text-text-faint mt-1 leading-relaxed">
            По истории начислений бирж, к текущему капиталу. Закрытый PnL у связок обманчив: при
            частичном откупе биржа считает его от средней цены, и зеркальная прибыль остаётся
            нереализованной на другой ноге — поэтому смотрите «итого с открытыми».
            {Object.keys(income.errors).length > 0 && (
              <span className="text-down">
                {" "}Не получено: {Object.keys(income.errors).map(exLabel).join(", ")}.
              </span>
            )}
            {income.truncated.length > 0 && (
              <span className="text-accent"> История обрезана: {income.truncated.map(exLabel).join(", ")}.</span>
            )}
          </div>
        </div>

        <FundingByDay daily={income.daily} />
        <FundingBySymbol rows={income.bySymbol} />
      </div>
    </div>
  );
}

function FundingByDay({ daily }: { daily: IncomeReport["daily"] }) {
  const data = daily.map((d) => ({ ...d, fundingNum: f(d.funding) }));
  const total = data.reduce((s, d) => s + d.fundingNum, 0);
  return (
    <div>
      <div className="flex justify-between text-[11px] mb-1">
        <span className="text-text-dim">фандинг по дням, 30 дней</span>
        <span className={signColor(total)}>{signed(total)} USDT</span>
      </div>
      <div className="h-40">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={data} margin={{ top: 4, right: 4, bottom: 0, left: 0 }} barCategoryGap={2}>
            <CartesianGrid stroke={C.grid} vertical={false} />
            <XAxis
              dataKey="day"
              tickFormatter={(ms: number) =>
                new Date(ms).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" })
              }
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
              width={40}
              tickFormatter={(v: number) => v.toFixed(2)}
            />
            <ReferenceLine y={0} stroke={C.zero} />
            <Tooltip
              cursor={{ fill: "rgba(139,147,161,0.08)" }}
              content={({ payload }) => {
                const d = payload?.[0]?.payload as (IncomeTotals & { day: number }) | undefined;
                if (!d) return null;
                return (
                  <div className="rounded border border-bg-border bg-bg-panel px-2.5 py-1.5 text-[11px] shadow-lg">
                    <div className="text-text-faint mb-1">
                      {new Date(d.day).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" })} (UTC)
                    </div>
                    <TipRow label="фандинг" value={d.funding} />
                    <TipRow label="закрытый PnL" value={d.realized} />
                    <TipRow label="комиссии" value={d.commission} />
                    <TipRow label="итого" value={d.net} />
                  </div>
                );
              }}
            />
            {/* Скругление только у конца столбца, основание у нуля */}
            <Bar dataKey="fundingNum" fill={C.bar} radius={[3, 3, 0, 0]} isAnimationActive={false} />
          </BarChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}

function TipRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex justify-between gap-4">
      <span className="text-text-dim">{label}</span>
      <span className="num text-text">{signed(value, 4)} USDT</span>
    </div>
  );
}

function FundingBySymbol({ rows }: { rows: IncomeReport["bySymbol"] }) {
  const top = rows.slice(0, 8);
  return (
    <div>
      <div className="text-[11px] text-text-dim mb-1">фандинг по монетам</div>
      {top.length === 0 ? (
        <div className="text-xs text-text-faint py-4">начислений фандинга за 30 дней нет</div>
      ) : (
        <table className="w-full text-xs">
          <thead>
            <tr className="text-text-faint">
              <th className="font-normal text-left py-1">монета</th>
              <th className="font-normal text-right py-1">сутки</th>
              <th className="font-normal text-right py-1">7 дней</th>
              <th className="font-normal text-right py-1">30 дней</th>
            </tr>
          </thead>
          <tbody>
            {top.map((r) => (
              <tr key={r.symbol} className="border-t border-bg-border num">
                <td className="py-1 font-sans">{r.symbol}</td>
                {(["24h", "7d", "30d"] as const).map((w) => (
                  <td key={w} className={`py-1 text-right ${signColor(r[w])}`}>
                    {f(r[w]) === 0 ? "—" : signed(r[w], 3)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {rows.length > top.length && (
        <div className="text-[10px] text-text-faint mt-1">ещё монет: {rows.length - top.length}</div>
      )}
    </div>
  );
}
