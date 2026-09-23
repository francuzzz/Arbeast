import type { SpreadQuote } from "../lib/api";
import { n, pct, signColor, countdown, exLabel } from "../lib/format";

export function SpreadTable({ quote }: { quote: SpreadQuote | null }) {
  if (!quote) {
    return (
      <div className="rounded border border-bg-border bg-bg-panel p-4 text-sm text-text-dim">
        Загрузка спреда…
      </div>
    );
  }

  const legs = [quote.legs.a, quote.legs.b];
  const best = quote.best;

  return (
    <div className="rounded border border-bg-border bg-bg-panel overflow-hidden">
      <div className="grid grid-cols-[1fr_1fr_1fr_1fr_1fr_1fr] gap-x-3 px-3 py-1.5 text-[11px] uppercase tracking-wide text-text-faint border-b border-bg-border">
        <div>Спред</div>
        <div>Биржа</div>
        <div>Цена</div>
        <div>Индекс</div>
        <div>Фандинг</div>
        <div>Ф 24ч / APR</div>
      </div>

      {legs.map((leg, i) => (
        <div
          key={leg.exchange}
          className="grid grid-cols-[1fr_1fr_1fr_1fr_1fr_1fr] gap-x-3 px-3 py-1.5 text-sm items-center border-b border-bg-border last:border-0"
        >
          <div className="num text-text-dim">
            {i === 0 ? (
              <span className={signColor(best.spreadPct)}>{pct(best.spreadPct, 4)}</span>
            ) : (
              <span className="text-text-faint">
                нетто {pct(best.netSpreadPct, 4)} · за круг{" "}
                <span className={signColor(best.roundNetSpreadPct)}>
                  {pct(best.roundNetSpreadPct, 4)}
                </span>
              </span>
            )}
          </div>
          <div className="flex items-center gap-1.5 capitalize">
            <span className={leg.exchange === best.longExchange ? "text-up" : "text-down"}>
              {leg.exchange === best.longExchange ? "▲" : "▼"}
            </span>
            {exLabel(leg.exchange)}
            <StreamDot source={leg.source} ageMs={leg.bookAgeMs} />
          </div>
          <div className="num">${n(leg.last, 4)}</div>
          <div className="num text-text-dim">${n(leg.indexPrice, 4)}</div>
          <div className={`num ${signColor(leg.funding.ratePct)}`}>
            {pct(leg.funding.ratePct, 4)}{" "}
            <span className="text-text-faint">/{leg.funding.intervalHours}ч</span>
          </div>
          <div className="num text-text-dim">
            {pct(leg.funding.rate24hPct, 3)}{" "}
            <span className="text-text-faint">apr {n(leg.funding.aprPct, 1)}%</span>
          </div>
        </div>
      ))}

      <div className="flex items-center justify-between gap-4 flex-wrap px-3 py-1.5 text-xs bg-bg-raised/50 text-text-dim">
        <span>
          комиссия круга <span className="num text-text">{pct(best.feePct, 2)}</span>
          {best.feesEstimated && <span className="text-accent ml-1">оценка</span>}
        </span>
        <BundleFunding legs={legs} sides={quote.sides} />
        <span>
          след. фандинг через{" "}
          <span className="num text-text">{countdown(legs[0].funding.nextFundingTime)}</span>
        </span>
      </div>
    </div>
  );
}

/** Фандинг связки: шорт там, где ставка за сутки выше, лонг — где ниже.
 *
 * Ставки ног в таблице — по отдельности, и доход связки приходилось вычитать
 * в уме, да ещё приводя 4-часовые выплаты к 8-часовым. Здесь разница уже за
 * сутки: шорт получает свою ставку, лонг платит свою. Доля — от номинала
 * одной ноги, как у ставок бирж.
 *
 * Рядом — во что обходится вход именно в эту сторону по ценам сейчас и за
 * сколько дней фандинг это вернёт. Раньше было «спред против», и непонятно
 * было, против чего — цены или фандинга. */
function BundleFunding({ legs, sides }: { legs: SpreadQuote["legs"]["a"][]; sides: SpreadQuote["sides"] }) {
  const [a, b] = legs;
  const ra = parseFloat(a.funding.rate24hPct);
  const rb = parseFloat(b.funding.rate24hPct);
  if (!Number.isFinite(ra) || !Number.isFinite(rb)) return null;
  const [short, long] = ra >= rb ? [a, b] : [b, a];
  const day = Math.max(ra, rb) - Math.min(ra, rb);
  const apr = day * 365;
  // Сторона входа, в которую платит фандинг: лонг там же, где у фандинга
  const side = sides.find((x) => x.longExchange === long.exchange);
  const entry = side ? parseFloat(side.spreadPct) : null;
  const round = side ? parseFloat(side.roundNetSpreadPct) : null;
  const payback = round !== null && round < 0 && day > 0 ? -round / day : null;
  return (
    <span className="flex items-center gap-x-3 gap-y-0.5 flex-wrap">
      <span title="шорт получает свою ставку, лонг платит свою; за сутки и в годовых, от номинала одной ноги">
        фандинг связки: шорт {exLabel(short.exchange)} / лонг {exLabel(long.exchange)}{" "}
        <span className={`num ${signColor(day)}`}>{pct(day, 3)}</span>
        <span className="text-text-faint">/сут</span>{" "}
        <span className={`num ${signColor(apr)}`}>apr {n(String(apr), 1)}%</span>
      </span>
      {side && entry !== null && round !== null && (
        <span
          className="text-text-faint"
          title="вход в сторону фандинга по текущим ценам: спред цен, и итог круга с комиссиями и выходом"
        >
          вход в эту сторону: цена <span className={`num ${signColor(entry)}`}>{pct(entry, 3)}</span>, за круг{" "}
          <span className={`num ${signColor(round)}`}>{pct(round, 3)}</span>
          {payback !== null && (
            <>
              {" · "}
              окупится фандингом за{" "}
              <span className={`num ${payback <= 3 ? "text-up" : payback <= 10 ? "text-accent" : "text-down"}`}>
                {payback < 1 ? `${(payback * 24).toFixed(0)} ч` : `${payback.toFixed(1)} сут`}
              </span>
            </>
          )}
          {round >= 0 && <span className="text-up"> · круг в плюсе и без фандинга</span>}
        </span>
      )}
    </span>
  );
}

function StreamDot({ source, ageMs }: { source: string; ageMs: number }) {
  const fresh = source === "ws" && ageMs < 2000;
  return (
    <span
      className={`h-1.5 w-1.5 rounded-full ${fresh ? "bg-up" : "bg-accent"}`}
      title={source === "ws" ? `ws, ${ageMs}мс` : "rest (откат со стрима)"}
    />
  );
}
