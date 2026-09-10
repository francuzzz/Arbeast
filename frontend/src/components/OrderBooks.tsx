import { useEffect, useMemo, useState } from "react";
import { api, type DepthResponse, type OpenOrder } from "../lib/api";
import { n, exLabel, tickDecimals } from "../lib/format";

interface Props {
  symbol: string;
  exchangeA: string;
  exchangeB: string;
  bookA: DepthResponse | null;
  bookB: DepthResponse | null;
  ownOrdersA?: OpenOrder[] | null;
  ownOrdersB?: OpenOrder[] | null;
  levels?: number;
}

// Список инструментов почти не меняется — кэшируем на весь сеанс, чтобы не
// перезапрашивать его при каждом переключении символа.
const symbolsCache = new Map<string, ReturnType<typeof api.symbols>>();

function symbolsFor(exchange: string) {
  let cached = symbolsCache.get(exchange);
  if (!cached) {
    cached = api.symbols(exchange);
    symbolsCache.set(exchange, cached);
  }
  return cached;
}

/** Точность цены по реальному tickSize инструмента, а не по паддингу в ответе биржи. */
function useTickDecimals(exchange: string, symbol: string): number | null {
  const [digits, setDigits] = useState<number | null>(null);
  useEffect(() => {
    let cancelled = false;
    setDigits(null);
    symbolsFor(exchange)
      .then((list) => {
        if (cancelled) return;
        const info = list.find((s) => s.symbol === symbol);
        setDigits(info ? tickDecimals(info.tickSize) : null);
      })
      .catch(() => {
        if (!cancelled) setDigits(null);
      });
    return () => {
      cancelled = true;
    };
  }, [exchange, symbol]);
  return digits;
}

export function OrderBooks({
  symbol,
  exchangeA,
  exchangeB,
  bookA,
  bookB,
  ownOrdersA,
  ownOrdersB,
  levels = 10,
}: Props) {
  const digitsA = useTickDecimals(exchangeA, symbol);
  const digitsB = useTickDecimals(exchangeB, symbol);
  return (
    <div className="grid grid-cols-2 gap-2">
      <OneBook title={exLabel(exchangeA)} book={bookA} levels={levels} tickDigits={digitsA} ownOrders={ownOrdersA} />
      <OneBook title={exLabel(exchangeB)} book={bookB} levels={levels} tickDigits={digitsB} ownOrders={ownOrdersB} />
    </div>
  );
}

// Сколько десятичных знаков дала биржа в сырой строке цены — по нему и форматируем.
// Иначе на дешёвых монетах (ASTERUSDT ~0.73) все уровни округляются в одну цифру
// и стакан превращается в столбец одинаковых чисел.
function decimalsOf(raw: string | undefined): number {
  if (!raw) return 2;
  const dot = raw.indexOf(".");
  return dot === -1 ? 0 : raw.length - dot - 1;
}

interface OwnAtPrice {
  side: "BUY" | "SELL";
  qty: number; // непокрытый остаток (qty - filledQty)
}

function OneBook({
  title,
  book,
  levels,
  tickDigits,
  ownOrders,
}: {
  title: string;
  book: DepthResponse | null;
  levels: number;
  tickDigits: number | null;
  ownOrders?: OpenOrder[] | null;
}) {
  const { asks, bids, maxQty, priceDigits } = useMemo(() => {
    const rawAsks = (book?.asks ?? []).slice(0, levels);
    const rawBids = (book?.bids ?? []).slice(0, levels);
    // tickSize инструмента — источник истины; пока он не подтянулся, берём
    // приблизительную оценку по сырой строке цены (лучше, чем жёсткие 2 знака).
    const priceDigits =
      tickDigits ?? Math.max(decimalsOf(rawAsks[0]?.[0]), decimalsOf(rawBids[0]?.[0]), 2);
    const asks = rawAsks.map(([p, q]) => ({ p: parseFloat(p), q: parseFloat(q) }));
    const bids = rawBids.map(([p, q]) => ({ p: parseFloat(p), q: parseFloat(q) }));
    const maxQty = Math.max(1e-9, ...asks.map((r) => r.q), ...bids.map((r) => r.q));
    return { asks: asks.reverse(), bids, maxQty, priceDigits };
  }, [book, levels, tickDigits]);

  // Свои заявки сводим по цене (округлённой до той же точности, что и стакан),
  // чтобы найти совпадающие строки — округление у биржи и у нас должно сойтись,
  // так как оба берут его из одного tickSize.
  const ownByPrice = useMemo(() => {
    const map = new Map<string, OwnAtPrice>();
    for (const o of ownOrders ?? []) {
      const remaining = parseFloat(o.qty) - parseFloat(o.filledQty);
      if (remaining <= 0) continue;
      const key = n(parseFloat(o.price), priceDigits);
      const prev = map.get(key);
      map.set(key, { side: o.side, qty: (prev?.qty ?? 0) + remaining });
    }
    return map;
  }, [ownOrders, priceDigits]);

  // Свои заявки, не попавшие ни в одну отображённую строку — цена ушла глубже,
  // чем показанная глубина стакана. Без этого пропавшая с экрана заявка выглядела
  // бы так, будто её сняли.
  const shownKeys = useMemo(() => {
    const set = new Set<string>();
    for (const r of asks) set.add(n(r.p, priceDigits));
    for (const r of bids) set.add(n(r.p, priceDigits));
    return set;
  }, [asks, bids, priceDigits]);
  const offScreen = useMemo(
    () => [...ownByPrice.entries()].filter(([price]) => !shownKeys.has(price)),
    [ownByPrice, shownKeys]
  );

  return (
    <div className="rounded border border-bg-border bg-bg-panel overflow-hidden">
      <div className="px-3 py-1.5 text-xs font-medium border-b border-bg-border flex items-center justify-between">
        <span>{title}</span>
        <span className="text-text-faint">объём</span>
      </div>
      <div className="text-xs">
        {asks.map((row, i) => {
          const own = ownByPrice.get(n(row.p, priceDigits));
          return <Row key={`a${i}`} price={row.p} qty={row.q} maxQty={maxQty} side="ask" digits={priceDigits} own={own} />;
        })}
        {bids.length > 0 && asks.length > 0 && (
          <div className="px-3 py-1 text-[11px] text-text-faint border-y border-bg-border/60 bg-bg-raised/40">
            спред {n(asks.length ? asks[asks.length - 1].p - bids[0].p : 0, priceDigits)}
          </div>
        )}
        {bids.map((row, i) => {
          const own = ownByPrice.get(n(row.p, priceDigits));
          return <Row key={`b${i}`} price={row.p} qty={row.q} maxQty={maxQty} side="bid" digits={priceDigits} own={own} />;
        })}
        {!book && <div className="px-3 py-4 text-text-faint text-center">нет данных</div>}
      </div>

      {offScreen.length > 0 && (
        <div className="border-t border-bg-border px-3 py-1.5 text-[11px] text-text-faint bg-bg-raised/40">
          {offScreen.map(([price, own]) => (
            <div key={price} className="flex items-center gap-1.5 py-0.5">
              <span className="h-1.5 w-1.5 rounded-full bg-accent shrink-0" />
              <span className={own.side === "BUY" ? "text-up" : "text-down"}>
                {own.side === "BUY" ? "покупка" : "продажа"}
              </span>
              <span className="num text-text-dim">{n(own.qty, 4)}</span>
              <span>@</span>
              <span className="num text-text-dim">{price}</span>
              <span>— вне видимой глубины</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function Row({
  price,
  qty,
  maxQty,
  side,
  digits,
  own,
}: {
  price: number;
  qty: number;
  maxQty: number;
  side: "ask" | "bid";
  digits: number;
  own?: OwnAtPrice;
}) {
  const width = Math.max(2, (qty / maxQty) * 100);
  return (
    <div
      className={`relative px-3 py-[3px] flex justify-between num ${
        own ? "ring-1 ring-inset ring-accent bg-accent/10" : ""
      }`}
      title={own ? `своя заявка: ${own.side === "BUY" ? "покупка" : "продажа"} ${own.qty}` : undefined}
    >
      <div
        className={`absolute inset-y-0 right-0 ${side === "ask" ? "bg-down/10" : "bg-up/10"}`}
        style={{ width: `${width}%` }}
      />
      <span className="relative flex items-center gap-1.5">
        {own && <span className="h-1.5 w-1.5 rounded-full bg-accent shrink-0" />}
        <span className={side === "ask" ? "text-down" : "text-up"}>{n(price, digits)}</span>
      </span>
      <span className="relative flex items-center gap-1.5">
        {own && <span className="text-accent">своя {n(own.qty, 4)}</span>}
        <span className="text-text-dim">{n(qty, 4)}</span>
      </span>
    </div>
  );
}
