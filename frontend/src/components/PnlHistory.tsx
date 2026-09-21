import { useState } from "react";
import { api, type FillEntry, type PnlReport } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { n, pct, signColor, fmtDateTime, exLabel, price } from "../lib/format";

const PERIODS: { hours: number; label: string }[] = [
  { hours: 1, label: "час" },
  { hours: 24, label: "сутки" },
  { hours: 168, label: "неделя" },
];

const ORIGINS: { id: string; label: string }[] = [
  { id: "manual", label: "ручные" },
  { id: "hunter", label: "охотник" },
  { id: "guard", label: "сторож" },
  { id: "", label: "все" },
];

const ORIGIN_LABEL: Record<string, string> = { manual: "ручной", hunter: "охотник", guard: "сторож" };

interface Props {
  exchangeA: string;
  exchangeB: string;
  symbol: string;
}

export function PnlHistory({ exchangeA, exchangeB, symbol }: Props) {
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

  // Порции берём из журнала на диске, а не из задач в памяти: задачи
  // стираются выкладкой, а по ценам ног ручного залива считают вход
  const [origin, setOrigin] = useState<string>("manual");
  const entries = usePolling<FillEntry[]>(
    () =>
      api.fills({
        symbol: onlySymbol ? symbol : undefined,
        origin: origin || undefined,
        limit: 300,
      }),
    5000,
    [origin, onlySymbol, symbol]
  );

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
      <div className="grid grid-cols-2 md:grid-cols-5 gap-3 p-3 border-b border-bg-border">
        {/* Главная цифра — с открытыми позициями. Реализованный итог по одной
            ноге обманывает: Binance считает его от средней цены входа, и
            откуп части шорта «реализует» убыток, зеркальный прибыли лонга на
            другой бирже (BTWUSDT 20.09.2026: −7.32 при связке около +0.2). */}
        <Money
          label="итого с открытыми"
          value={d ? d.total ?? undefined : undefined}
          big
          hint={
            d
              ? d.total === null
                ? "позиции не получены"
                : `закрыто ${sign(d.net)}${n(d.net, 4)} · открыто ${sign(d.unrealized)}${n(d.unrealized ?? "0", 4)}`
              : undefined
          }
        />
        <Money label="закрыто за период" value={d?.net} hint={d ? `${d.trades} сделок` : undefined} />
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

      {d && d.pairs.length > 0 && (
        <div className="px-3 py-2 border-b border-bg-border overflow-x-auto">
          <div className="text-[11px] text-text-faint mb-1">
            По связкам: обе ноги символа вместе. Нереализованное — по открытым позициям сейчас
          </div>
          <table className="w-full text-xs">
            <thead>
              <tr className="text-text-faint text-left">
                <th className="font-normal py-1">символ</th>
                <th className="font-normal py-1 text-right">реализовано</th>
                <th className="font-normal py-1 text-right">фандинг</th>
                <th className="font-normal py-1 text-right">комиссии</th>
                <th className="font-normal py-1 text-right">открыто</th>
                <th className="font-normal py-1 text-right">итог связки</th>
              </tr>
            </thead>
            <tbody>
              {d.pairs.map((x) => (
                <tr key={x.symbol} className="border-t border-bg-border num">
                  <td className="py-1">
                    {x.symbol}
                    {x.openLegs > 0 && <span className="text-text-faint"> · открыта</span>}
                  </td>
                  <td className={`py-1 text-right ${signColor(x.realized)}`}>{n(x.realized, 4)}</td>
                  <td className={`py-1 text-right ${signColor(x.funding)}`}>{n(x.funding, 4)}</td>
                  <td className="py-1 text-right text-down">{n(x.commission, 4)}</td>
                  <td className={`py-1 text-right ${x.openLegs ? signColor(x.unrealized) : "text-text-faint"}`}>
                    {x.openLegs ? n(x.unrealized, 4) : "—"}
                  </td>
                  <td className={`py-1 text-right font-medium ${signColor(x.total)}`}>
                    {sign(x.total)}
                    {n(x.total, 4)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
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

      <div className="p-3">
        <div className="flex items-center gap-3 mb-2 text-[11px] text-text-faint flex-wrap">
          <span>Входы по порциям — цена каждой ноги, из журнала на диске</span>
          {ORIGINS.map((o) => (
            <button
              key={o.id}
              onClick={() => setOrigin(o.id)}
              className={`px-2 py-0.5 rounded border ${
                origin === o.id
                  ? "border-accent text-accent"
                  : "border-bg-border text-text-dim hover:text-text"
              }`}
            >
              {o.label}
            </button>
          ))}
        </div>
        {!entries.data ? (
          <div className="p-4 text-sm text-text-faint text-center">{entries.error ?? "…"}</div>
        ) : entries.data.length === 0 ? (
          <div className="p-4 text-sm text-text-faint text-center">Входов пока не было</div>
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
                  <th className="font-normal py-1">задача</th>
                </tr>
              </thead>
              <tbody>
                {entries.data.map((r) => (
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
                      className="py-1 text-text-faint"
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
      </div>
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

function sign(value: string | null | undefined): string {
  return value && parseFloat(value) >= 0 ? "+" : "";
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
