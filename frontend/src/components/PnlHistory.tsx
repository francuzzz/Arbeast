import { useState } from "react";
import { api, type Job, type PnlReport } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { n, pct, signColor, fmtTime, exLabel } from "../lib/format";

const PERIODS: { hours: number; label: string }[] = [
  { hours: 1, label: "час" },
  { hours: 24, label: "сутки" },
  { hours: 168, label: "неделя" },
];

interface Props {
  jobs: Job[];
  exchangeA: string;
  exchangeB: string;
  symbol: string;
}

export function PnlHistory({ jobs, exchangeA, exchangeB, symbol }: Props) {
  const [hours, setHours] = useState(24);
  const [onlySymbol, setOnlySymbol] = useState(false);

  const report = usePolling<PnlReport>(
    () =>
      api.pnl({
        symbol: onlySymbol ? symbol : undefined,
        a: exchangeA,
        b: exchangeB,
        hours,
      }),
    5000,
    [hours, onlySymbol, symbol, exchangeA, exchangeB]
  );

  const fills = jobs
    .flatMap((job) =>
      job.fills.map((f) => ({
        jobId: job.id,
        symbol: job.symbol,
        orderStyle: job.orderStyle,
        reduceOnly: job.reduceOnly,
        ...f,
      }))
    )
    .sort((a, b) => b.ts - a.ts);

  const d = report.data;

  return (
    <div className="flex flex-col">
      <div className="flex items-center gap-3 px-3 py-2 border-b border-bg-border text-xs flex-wrap">
        <span className="text-[11px] text-text-faint uppercase">период</span>
        {PERIODS.map((p) => (
          <button
            key={p.hours}
            onClick={() => setHours(p.hours)}
            className={`px-2 py-0.5 rounded border ${
              hours === p.hours
                ? "border-accent text-accent"
                : "border-bg-border text-text-dim hover:text-text"
            }`}
          >
            {p.label}
          </button>
        ))}
        <label className="flex items-center gap-1.5 ml-3 cursor-pointer text-text-dim">
          <input
            type="checkbox"
            checked={onlySymbol}
            onChange={(e) => setOnlySymbol(e.target.checked)}
          />
          только {symbol}
        </label>
      </div>

      {/* Деньги по данным бирж — это и есть ответ на «сколько заработал».
          Проценты спреда ниже показывают качество входов, но не заработок. */}
      <div className="grid grid-cols-4 gap-3 p-3 border-b border-bg-border">
        <Money
          label="итого"
          value={d?.net}
          big
          hint={d ? `${d.trades} сделок` : undefined}
        />
        <Money label="реализованный PnL" value={d?.realized} />
        <Money label="фандинг" value={d?.funding} />
        <div className="rounded bg-bg-raised/50 border border-bg-border px-3 py-2">
          <div className="text-[11px] text-text-faint uppercase tracking-wide">комиссии</div>
          {d ? (
            Object.entries(d.commissionByAsset).length === 0 ? (
              <div className="num text-sm mt-0.5 text-text-dim">—</div>
            ) : (
              Object.entries(d.commissionByAsset).map(([asset, amount]) => (
                <div key={asset} className="num text-sm mt-0.5 text-down">
                  {n(amount, 4)} <span className="text-text-faint text-xs">{asset}</span>
                  {/* Токен биржи сразу показываем и в деньгах: иначе расход
                      выглядит абстрактной цифрой рядом с долларами. */}
                  {asset !== "USDT" && d.rates[asset] && (
                    <span className="text-text-faint text-xs">
                      {" ≈ "}
                      {n(parseFloat(amount) * parseFloat(d.rates[asset]), 4)} USDT
                    </span>
                  )}
                </div>
              ))
            )
          ) : (
            <div className="num text-sm mt-0.5 text-text-faint">…</div>
          )}
        </div>
      </div>

      {d && parseFloat(d.commissionConverted) !== 0 && (
        <div className="px-3 py-1.5 text-[11px] text-text-faint border-b border-bg-border">
          Комиссия в токене биржи пересчитана в USDT по текущему курсу (
          {Object.entries(d.rates).map(([a, v]) => `${a} ${n(v, 4)}`).join(", ")}
          ) и входит в итог: <span className="num text-down">{n(d.commissionConverted, 4)} USDT</span>.
          Курс берётся на момент запроса, а не на момент списания — исторических цен у
          нас нет.
        </div>
      )}
      {d && Object.keys(d.commissionUnpriced).length > 0 && (
        <div className="px-3 py-1.5 text-[11px] text-down border-b border-bg-border">
          Не удалось узнать курс:{" "}
          {Object.entries(d.commissionUnpriced).map(([a, v]) => `${n(v, 4)} ${a}`).join(", ")} —
          этот расход в итог не вошёл.
        </div>
      )}

      <div className="grid grid-cols-2 gap-3 px-3 py-2 border-b border-bg-border">
        {d?.legs.map((leg) => (
          <div key={leg.exchange} className="text-xs flex items-center gap-2">
            <span className="capitalize w-16 text-text-dim">{exLabel(leg.exchange)}</span>
            <span className={`num ${signColor(leg.netQuote)}`}>
              {n(leg.netQuote, 4)} {leg.quote}
            </span>
            <span className="text-text-faint">
              PnL {n(leg.realized, 4)}
              {Object.entries(leg.commissionByAsset).map(([a, v]) => (
                <span key={a}> · комиссия {n(v, 4)} {a}</span>
              ))}
            </span>
          </div>
        ))}
      </div>

      {fills.length === 0 ? (
        <div className="p-6 text-sm text-text-faint text-center">Порций пока не было</div>
      ) : (
        <div className="p-3">
          <div className="text-[11px] text-text-faint mb-2">
            Порции текущей сессии — качество входов, не заработок
          </div>
          <table className="w-full text-xs">
            <thead>
              <tr className="text-text-faint text-left">
                <th className="font-normal py-1">время</th>
                <th className="font-normal py-1">символ</th>
                <th className="font-normal py-1">что</th>
                <th className="font-normal py-1">режим</th>
                <th className="font-normal py-1">buy</th>
                <th className="font-normal py-1">sell</th>
                <th className="font-normal py-1 text-right">спред</th>
                <th className="font-normal py-1 text-right">комиссии</th>
                <th className="font-normal py-1 text-right">нетто</th>
              </tr>
            </thead>
            <tbody>
              {fills.map((r) => (
                <tr key={`${r.jobId}-${r.index}`} className="border-t border-bg-border num">
                  <td className="py-1">{fmtTime(r.ts * 1000)}</td>
                  <td className="py-1">{r.symbol}</td>
                  <td className="py-1">
                    <span className={r.reduceOnly ? "text-down" : "text-up"}>
                      {r.reduceOnly ? "выход" : "залив"}
                    </span>
                  </td>
                  <td className="py-1 text-text-dim">{r.orderStyle}</td>
                  <td className="py-1">
                    {exLabel(r.longExchange)} {n(r.buyQty, 4)}@{n(r.buyPrice, 4)}
                  </td>
                  <td className="py-1">
                    {exLabel(r.shortExchange)} {n(r.sellQty, 4)}@{n(r.sellPrice, 4)}
                  </td>
                  <td className={`py-1 text-right ${signColor(r.realizedSpreadPct)}`}>
                    {pct(r.realizedSpreadPct, 3)}
                  </td>
                  <td className="py-1 text-right text-text-faint">{pct(r.feePct, 2)}</td>
                  <td className={`py-1 text-right font-medium ${signColor(r.realizedNetSpreadPct)}`}>
                    {pct(r.realizedNetSpreadPct, 3)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function Money({
  label,
  value,
  big,
  hint,
}: {
  label: string;
  value?: string;
  big?: boolean;
  hint?: string;
}) {
  return (
    <div className="rounded bg-bg-raised/50 border border-bg-border px-3 py-2">
      <div className="text-[11px] text-text-faint uppercase tracking-wide">{label}</div>
      <div
        className={`num ${big ? "text-lg" : "text-sm"} mt-0.5 ${
          value === undefined ? "text-text-faint" : signColor(value)
        }`}
      >
        {value === undefined ? "…" : `${parseFloat(value) >= 0 ? "+" : ""}${n(value, 4)} USDT`}
      </div>
      {hint && <div className="text-[11px] text-text-faint mt-0.5">{hint}</div>}
    </div>
  );
}
