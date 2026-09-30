import { useState } from "react";
import type { IncomeReport, IncomeTotals, PositionList } from "../lib/api";
import { n, signColor } from "../lib/format";

// Заработок по связкам: обе ноги символа вместе, по всем биржам с ключами.
// Закрытый PnL одной ноги обманчив — Binance считает его от средней цены, и
// откуп части шорта «реализует» убыток, зеркальный прибыли лонга на другой
// бирже. Поэтому итог связки — вместе с нереализованным по открытым ногам.

type Window = "24h" | "7d" | "30d";
const WINDOWS: { id: Window; label: string }[] = [
  { id: "24h", label: "сутки" },
  { id: "7d", label: "7 дней" },
  { id: "30d", label: "30 дней" },
];
const ZERO: IncomeTotals = { funding: "0", realized: "0", commission: "0", net: "0" };
const TOP = 12;

const f = (v: string | number | null | undefined) => (v === null || v === undefined ? 0 : typeof v === "number" ? v : parseFloat(v));
const signed = (v: number, digits = 3) => (v === 0 ? "—" : `${v >= 0 ? "+" : ""}${n(String(v), digits)}`);

export function PairsIncome({ income, positions }: { income: IncomeReport; positions: PositionList | null }) {
  const [win, setWin] = useState<Window>("7d");
  const [all, setAll] = useState(false);

  const open = new Map((positions?.positions ?? []).map((p) => [p.symbol, f(p.pricePnl)]));
  const bySymbol = new Map((income.pairs ?? []).map((p) => [p.symbol, p.windows[win]]));
  // Открытая связка без начислений в окне тоже строка: у неё есть нереализованное
  for (const sym of open.keys()) if (!bySymbol.has(sym)) bySymbol.set(sym, ZERO);

  const rows = [...bySymbol.entries()]
    .map(([symbol, t]) => {
      const unrealized = open.get(symbol) ?? null;
      return {
        symbol,
        funding: f(t.funding),
        realized: f(t.realized),
        commission: f(t.commission),
        unrealized,
        total: f(t.net) + (unrealized ?? 0),
      };
    })
    .filter((r) => r.unrealized !== null || r.funding || r.realized || r.commission)
    // Открытые сверху, дальше — по величине итога
    .sort((a, b) => Number(b.unrealized !== null) - Number(a.unrealized !== null) || Math.abs(b.total) - Math.abs(a.total));
  const shown = all ? rows : rows.slice(0, TOP);
  const sum = rows.reduce((s, r) => s + r.total, 0);

  return (
    <div className="px-3 py-3 border-b border-bg-border">
      <div className="flex items-center gap-3 mb-2 flex-wrap">
        <span className="text-[11px] text-text-faint uppercase tracking-wide">по связкам</span>
        <div className="flex rounded-full border border-bg-border p-0.5 text-xs">
          {WINDOWS.map((w) => (
            <button
              key={w.id}
              onClick={() => setWin(w.id)}
              className={`px-3 py-0.5 rounded-full ${win === w.id ? "bg-bg-raised text-text" : "text-text-faint hover:text-text-dim"}`}
            >
              {w.label}
            </button>
          ))}
        </div>
        <span className="text-xs text-text-faint">
          итог <b className={`num ${signColor(sum)}`}>{signed(sum, 2)} USDT</b>
        </span>
        <span className="text-[11px] text-text-faint">
          обе ноги вместе, по всем биржам · открыто — нереализованный PnL сейчас
        </span>
      </div>
      {rows.length === 0 ? (
        <div className="text-xs text-text-faint py-2">за это окно начислений нет</div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead>
              <tr className="text-text-faint text-left">
                <th className="font-normal py-1">связка</th>
                <th className="font-normal py-1 text-right">фандинг</th>
                <th className="font-normal py-1 text-right">закрытый PnL</th>
                <th className="font-normal py-1 text-right">комиссии</th>
                <th className="font-normal py-1 text-right">открыто</th>
                <th className="font-normal py-1 text-right">итог</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r) => (
                <tr key={r.symbol} className="border-t border-bg-border num">
                  <td className="py-1 font-sans">
                    {r.symbol.replace(/USDT$/, "")}
                    {r.unrealized !== null && <span className="text-up text-[10px]"> · открыта</span>}
                  </td>
                  <td className={`py-1 text-right ${signColor(r.funding)}`}>{signed(r.funding)}</td>
                  <td className={`py-1 text-right ${signColor(r.realized)}`}>{signed(r.realized)}</td>
                  <td className="py-1 text-right text-down">{signed(r.commission)}</td>
                  <td className={`py-1 text-right ${r.unrealized === null ? "text-text-faint" : signColor(r.unrealized)}`}>
                    {r.unrealized === null ? "—" : signed(r.unrealized)}
                  </td>
                  <td className={`py-1 text-right font-medium ${signColor(r.total)}`}>{signed(r.total)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {rows.length > TOP && (
            <button onClick={() => setAll(!all)} className="text-[11px] text-text-faint hover:text-text-dim mt-1">
              {all ? "свернуть" : `ещё связок: ${rows.length - TOP}`}
            </button>
          )}
        </div>
      )}
    </div>
  );
}
