import { useState } from "react";
import { api, ApiError, type PositionList, type SpreadPosition } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { n, pct, price, signColor, countdown, exLabel, decimalInput } from "../lib/format";

interface Props {
  onSymbol: (symbol: string) => void;
}

// Позиции — со всех бирж с ключами, каждая связка со своими биржами. Верхний
// переключатель пары выбирает, чем торговать, а не что показывать: связка
// Gate⇄Aster при выбранной Binance⇄Aster выглядела голой ногой Aster.
export function PositionsPanel({ onSymbol }: Props) {
  const list = usePolling<PositionList>(() => api.positionList(), 3000, []);

  const data = list.data;
  if (!data) {
    return (
      <div className="p-4 text-sm text-text-faint">
        {list.error ?? "загрузка позиций…"}
      </div>
    );
  }
  if (data.count === 0) {
    return <div className="px-3 py-3 text-xs text-text-faint">Открытых позиций на биржах нет</div>;
  }

  return (
    <div className="flex flex-col">
      <Verdict data={data} />

      <div className="divide-y divide-bg-border">
        {data.positions.map((p) => (
          <PositionRow key={p.symbol} position={p} onSymbol={onSymbol} />
        ))}
      </div>
    </div>
  );
}

/** Прямой ответ на вопрос «в плюсе ли я».
 *
 * Биржа показывает нереализованный PnL по марк-цене — как будто весь объём
 * можно продать по ней. На тонком стакане это неправда, поэтому решающая
 * цифра здесь одна: сколько останется, если закрыть прямо сейчас.
 */
function Verdict({ data }: { data: PositionList }) {
  const closeNow = parseFloat(data.totalCloseNow);
  const paper = parseFloat(data.totalPnl);
  const good = closeNow >= 0;

  return (
    <div className="px-3 py-2.5 border-b border-bg-border flex items-center gap-5 flex-wrap">
      <div>
        <div className="text-[11px] text-text-faint uppercase tracking-wide">
          если закрыть сейчас
        </div>
        <div className={`num text-xl ${good ? "text-up" : "text-down"}`}>
          {good ? "+" : ""}
          {n(data.totalCloseNow, 2)} USDT
        </div>
        <div className={`text-[11px] ${good ? "text-up" : "text-down"}`}>
          {good ? "вы в плюсе" : "вы в минусе"}
        </div>
      </div>

      <div className="text-xs leading-relaxed">
        <div>
          <span className="text-text-faint">на бумаге (как у биржи) </span>
          <span className={`num ${signColor(data.totalPnl)}`}>
            {paper >= 0 ? "+" : ""}
            {n(data.totalPnl, 2)} USDT
          </span>
        </div>
        <div className="text-text-faint">
          позиций <span className="num text-text">{data.count}</span> · номинал{" "}
          <span className="num text-text">{n(data.totalNotional, 2)} USDT</span>
        </div>
      </div>

      {Math.abs(paper - closeNow) > 0.01 && (
        <div className="text-[11px] text-text-faint max-w-md leading-relaxed">
          Разница <span className="num text-accent">{n(paper - closeNow, 2)} USDT</span> — это
          стоимость выхода: проход по стакану плюс комиссии. Биржа её не показывает, потому
          что считает по марк-цене.
        </div>
      )}
    </div>
  );
}

function PositionRow({
  position,
  onSymbol,
}: {
  position: SpreadPosition;
  onSymbol: (s: string) => void;
}) {
  const [exitSpread, setExitSpread] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [started, setStarted] = useState<string | null>(null);

  const close = position.close;
  const qty = close?.qty ?? "0";
  const netDelta = parseFloat(position.netDelta);

  async function closePosition(mode: "market" | "spread") {
    setError(null);
    if (mode === "spread" && !exitSpread.trim()) {
      setError("укажите спред выхода");
      return;
    }
    setBusy(mode);
    try {
      // Биржи — из ног самой связки: без них бэкенд подставил бы пару по
      // умолчанию и закрывал бы не те ноги
      const [legA, legB] = position.legs.map((l) => l.exchange);
      const job = await api.startJob({
        symbol: position.symbol,
        exchangeA: legA,
        exchangeB: legB,
        totalQty: qty,
        partQty: qty,
        reduceOnly: true,
        // По рынку — закрываем немедленно, поэтому порог заведомо достижим.
        // По спреду — ждём, пока за круг наберётся заданное значение.
        triggerSpreadPct: mode === "market" ? "-1000" : exitSpread.trim(),
        orderStyle: mode === "market" ? "MARKET" : "IOC",
      });
      setStarted(job.id.slice(0, 8));
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "не удалось запустить закрытие");
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="px-3 py-2.5">
      <div className="flex items-center gap-3 flex-wrap">
        <button
          onClick={() => onSymbol(position.symbol)}
          className="text-sm font-medium hover:text-accent"
          title="показать эту пару в терминале"
        >
          {position.symbol}
        </button>

        {position.legs
          .filter((l) => l.side !== "FLAT")
          .map((l) => (
            <span
              key={l.exchange}
              className="text-xs"
              title={`средняя цена входа ${l.entryPrice} — биржа пересчитывает её при доливе; сейчас ${l.markPrice}; номинал ${l.notional} USDT`}
            >
              <span className="text-text-dim capitalize">{exLabel(l.exchange)} </span>
              <span className={l.side === "LONG" ? "text-up" : "text-down"}>{l.side}</span>{" "}
              <span className="num">{n(l.qty, 4)}</span>
              <span className="text-text-faint"> вход </span>
              <span className="num">{price(l.entryPrice)}</span>
              <span className="text-text-faint num"> → {price(l.markPrice)}</span>
              <span className="text-text-faint num"> · {n(l.notional, 2)} USDT</span>
            </span>
          ))}

        {Math.abs(netDelta) > 0 && (
          <span className="text-[11px] text-accent bg-accent/10 rounded px-1.5 py-0.5">
            дельта {position.netDelta}
          </span>
        )}

        <span className="ml-auto text-xs flex items-center gap-3">
          <span>
            <span className="text-text-faint">вход </span>
            <span className={`num ${signColor(position.entrySpreadPct)}`}>
              {pct(position.entrySpreadPct, 3)}
            </span>
          </span>
          <span title="по марк-цене, как показывает биржа">
            <span className="text-text-faint">на бумаге </span>
            <span className={`num ${signColor(close?.markPnl ?? "0")}`}>
              {close ? n(close.markPnl, 2) : "—"}
            </span>
          </span>
          <span>
            <span className="text-text-faint">закрыть сейчас </span>
            <span className={`num font-medium ${signColor(close?.netPnl ?? "0")}`}>
              {close ? `${parseFloat(close.netPnl) >= 0 ? "+" : ""}${n(close.netPnl, 2)}` : "—"} USDT
            </span>
          </span>
          <span
            title={
              (position.fundingFromEntry
                ? `накоплено с входа (${new Date(position.fundingSinceMs).toLocaleString("ru-RU")})`
                : "накоплено за последние 7 дней: время входа неизвестно, позицию открывали не мы") +
              "\n" +
              position.legs
                .filter((l) => l.side !== "FLAT")
                .map((l) => `${exLabel(l.exchange)}: ${n(l.fundingPaid, 4)} USDT`)
                .join("\n")
            }
          >
            <span className="text-text-faint">фандинг </span>
            <span className={`num font-medium ${signColor(position.fundingPnl)}`}>
              {parseFloat(position.fundingPnl) >= 0 ? "+" : ""}
              {n(position.fundingPnl, 3)}
            </span>
            <span className="text-text-faint">
              {" "}
              {position.fundingFromEntry ? "с входа" : "за 7 дн"} · прогноз{" "}
            </span>
            <span className={`num ${signColor(position.funding24hForecast)}`}>
              {n(position.funding24hForecast, 3)}/сут
            </span>
            <span className="text-text-faint"> · {countdown(position.nextFundingTime)}</span>
          </span>
        </span>
      </div>

      {close && parseFloat(close.slippageCost) > 0.01 && (
        <div className="text-[11px] mt-1.5 text-text-faint">
          стоимость выхода: проскальзывание{" "}
          <span className={`num ${close.slippageDominates ? "text-down" : "text-text-dim"}`}>
            {n(close.slippageCost, 2)}
          </span>{" "}
          + комиссии <span className="num text-text-dim">{n(close.feeCost, 2)}</span> USDT
          {close.slippageDominates && (
            <span className="text-down">
              {" "}
              — позиция крупнее стакана, выход дороже комиссий
            </span>
          )}
        </div>
      )}

      <div className="flex items-center gap-2 mt-2 flex-wrap">
        <button
          onClick={() => closePosition("market")}
          disabled={busy !== null}
          className="text-xs px-3 py-1 rounded border border-down/40 text-down hover:bg-down/10 disabled:opacity-50"
        >
          {busy === "market" ? "закрываю…" : "Закрыть по рынку"}
        </button>

        <span className="text-text-faint text-xs">или при спреде за круг</span>
        <input
          value={exitSpread}
          onChange={(e) => setExitSpread(decimalInput(e.target.value))}
          placeholder="0.30"
          className="w-20 bg-bg-raised border border-bg-border rounded px-2 py-1 num text-xs"
          inputMode="decimal"
        />
        <span className="text-text-faint text-xs">%</span>
        <button
          onClick={() => closePosition("spread")}
          disabled={busy !== null}
          className="text-xs px-3 py-1 rounded border border-accent/40 text-accent hover:bg-accent/10 disabled:opacity-50"
        >
          {busy === "spread" ? "ставлю…" : "Ждать спред"}
        </button>

        {/* Спред за круг = спред входа плюс спред закрытия; сравнивать порог
            с обратным входом бессмысленно, поэтому подсказываем базу. */}
        <span className="text-[11px] text-text-faint">
          вход был {pct(position.entrySpreadPct, 3)}, сейчас за круг{" "}
          <span className="num">
            {pct(
              (
                parseFloat(position.entrySpreadPct) + parseFloat(position.exitSpreadPct)
              ).toString(),
              3
            )}
          </span>
        </span>

        {started && <span className="text-[11px] text-up">задача {started} запущена</span>}
        {error && <span className="text-[11px] text-down">{error}</span>}
      </div>
    </div>
  );
}
