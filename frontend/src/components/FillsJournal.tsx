import { useState } from "react";
import { api, type FillEntry } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { n, pct, signColor, fmtDateTime, exLabel, price } from "../lib/format";

// Журнал входов и выходов по порциям — цена каждой ноги, из журнала на диске.
// Порции берём из журнала, а не из задач в памяти: задачи стираются
// выкладкой, а по ценам ног ручного залива считают вход.

const ORIGINS: { id: string; label: string }[] = [
  { id: "manual", label: "ручные" },
  { id: "hunter", label: "охотник" },
  { id: "guard", label: "сторож" },
  { id: "", label: "все" },
];

const ORIGIN_LABEL: Record<string, string> = { manual: "ручной", hunter: "охотник", guard: "сторож" };
const PAGE = 25;

export function FillsJournal() {
  const [origin, setOrigin] = useState<string>("");
  const [coin, setCoin] = useState("");
  const [limit, setLimit] = useState(PAGE);
  const symbol = coin.trim() ? `${coin.trim().toUpperCase().replace(/USDT$/, "")}USDT` : undefined;
  const entries = usePolling<FillEntry[]>(
    () => api.fills({ symbol, origin: origin || undefined, limit: limit + 1 }),
    15000,
    [origin, symbol, limit]
  );
  const rows = entries.data?.slice(0, limit);
  const more = (entries.data?.length ?? 0) > limit;

  return (
    <div className="px-3 py-3">
      <div className="flex items-center gap-3 mb-2 flex-wrap">
        <span className="text-[11px] text-text-faint uppercase tracking-wide">журнал заливов и выходов</span>
        <div className="flex rounded-full border border-bg-border p-0.5 text-xs">
          {ORIGINS.map((o) => (
            <button
              key={o.id}
              onClick={() => setOrigin(o.id)}
              className={`px-3 py-0.5 rounded-full ${origin === o.id ? "bg-bg-raised text-text" : "text-text-faint hover:text-text-dim"}`}
            >
              {o.label}
            </button>
          ))}
        </div>
        <input
          value={coin}
          onChange={(e) => setCoin(e.target.value)}
          placeholder="монета"
          className="w-28 bg-bg-raised border border-bg-border rounded-full px-3 py-0.5 text-xs"
        />
        <span className="text-[11px] text-text-faint">цена каждой ноги по каждой порции</span>
      </div>
        {!rows ? (
          <div className="p-4 text-sm text-text-faint text-center">{entries.error ?? "…"}</div>
        ) : rows.length === 0 ? (
          <div className="p-4 text-sm text-text-faint text-center">Порций пока нет</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-text-faint text-left">
                  <th className="font-normal py-1">дата и время</th>
                  <th className="font-normal py-1">символ</th>
                  <th className="font-normal py-1">что</th>
                  <th className="font-normal py-1">покупка</th>
                  <th className="font-normal py-1">продажа</th>
                  <th className="font-normal py-1 text-right">спред</th>
                  <th className="font-normal py-1 text-right">нетто</th>
                  <th className="font-normal py-1 text-right">комиссии</th>
                  <th className="font-normal py-1 pl-4">задача</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.id} className="border-t border-bg-border num">
                    <td className="py-1 whitespace-nowrap">{fmtDateTime(r.ts * 1000)}</td>
                    <td className="py-1">{r.symbol}</td>
                    <td className="py-1 whitespace-nowrap">
                      <span className={r.reduceOnly ? "text-down" : "text-up"}>
                        {r.reduceOnly ? "выход" : "залив"}
                      </span>
                      <span className="text-text-faint"> · {ORIGIN_LABEL[r.origin] ?? r.origin}</span>
                    </td>
                    <td className="py-1 whitespace-nowrap">
                      <span className="text-text-dim">{exLabel(r.longExchange)}</span> {n(r.buyQty, 4)} @{" "}
                      <span className="text-up">{price(r.buyPrice)}</span>
                    </td>
                    <td className="py-1 whitespace-nowrap">
                      <span className="text-text-dim">{exLabel(r.shortExchange)}</span> {n(r.sellQty, 4)} @{" "}
                      <span className="text-down">{price(r.sellPrice)}</span>
                    </td>
                    <td className={`py-1 text-right ${signColor(r.spreadPct)}`}>{pct(r.spreadPct, 3)}</td>
                    <td className={`py-1 text-right font-medium ${signColor(r.netPct)}`}>{pct(r.netPct, 3)}</td>
                    <td className="py-1 text-right whitespace-nowrap" title={commissionTitle(r)}>
                      {!r.commissionsReady ? (
                        <span className="text-text-faint">…</span>
                      ) : r.commissionUsdt === null ? (
                        <span className="text-text-faint">нет курса</span>
                      ) : (
                        <span className="text-down">{n(r.commissionUsdt, 4)} USDT</span>
                      )}
                      {r.commissionsReady && <CommissionLegs r={r} />}
                    </td>
                    <td
                      className="py-1 pl-4 text-text-faint"
                      title={r.backfilled ? "восстановлено из журнала событий и сделок биржи" : undefined}
                    >
                      {r.jobId.slice(0, 8)}
                      {r.backfilled && " · восст."}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {more && (
          <button onClick={() => setLimit(limit + PAGE * 4)} className="text-[11px] text-text-faint hover:text-text-dim mt-1">
            показать ещё
          </button>
        )}
    </div>
  );
}

// Разбивка комиссии по ногам под суммой: по какой бирже сколько списано
function CommissionLegs({ r }: { r: FillEntry }) {
  const legs = Object.entries(r.commissions);
  if (legs.length === 0) return null;
  return (
    <div className="text-[10px] text-text-faint">
      {legs
        .map(([ex, byAsset]) =>
          `${exLabel(ex)} ${Object.entries(byAsset).map(([a, v]) => `${n(v, 4)}${a === "USDT" ? "" : " " + a}`).join(" + ")}`
        )
        .join(" · ")}
    </div>
  );
}

function commissionTitle(r: FillEntry): string {
  if (!r.commissionsReady) return "биржа ещё не показала начисления — подбираются в фоне";
  if (Object.keys(r.commissions).length === 0) return "начислений комиссии по этой порции не нашлось";
  const foreign = Object.values(r.commissions).some((m) => Object.keys(m).some((a) => a !== "USDT"));
  return foreign
    ? "фактические комиссии по данным бирж; токен биржи пересчитан в USDT по текущему курсу"
    : "фактические комиссии по данным бирж";
}
