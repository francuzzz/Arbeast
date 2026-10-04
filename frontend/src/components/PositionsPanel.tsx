import { useState } from "react";
import { api, ApiError, type PositionLeg, type PositionList, type SpreadPosition } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { countdown, decimalInput, exLabel, n, price, signColor } from "../lib/format";
import {
  AprBox,
  Badge,
  FundingEffectLine,
  Icon,
  IconBtn,
  Line,
  Metric,
  SectionTitle,
  TotalsLine,
  CARD_ACTIONS,
  age,
  qtyLabel,
  num,
  pctS,
  plainUsd,
  usd,
} from "./portfolioUi";

interface Props {
  onSymbol: (symbol: string) => void;
}

const DAY_MS = 86_400_000;

// Позиции с бирж — со всех бирж с ключами, каждая связка со своими биржами.
// Верхний переключатель пары выбирает, чем торговать, а не что показывать.
// Вид — как у ручных позиций портфеля: те же карточки, итог и APR, плюс
// то, что знает только биржа, — стоимость выхода по стакану и закрытие.
export function PositionsPanel({ onSymbol }: Props) {
  const list = usePolling<PositionList>(() => api.positionList(), 3000, []);
  const data = list.data;
  const rows = (data?.positions ?? []).map(figures);

  return (
    <>
      <SectionTitle title="С бирж" hint="залив и всё, что видно по ключам">
        {rows.length > 0 && <ExchangeTotals rows={rows} />}
      </SectionTitle>
      {!data ? (
        <div className="px-3 py-3 text-xs text-text-faint">{list.error ?? "загрузка позиций…"}</div>
      ) : rows.length === 0 ? (
        <div className="px-3 py-3 text-xs text-text-faint">Открытых позиций на биржах нет</div>
      ) : (
        <div className="p-3 flex flex-col gap-2">
          {rows.map((f) => (
            <ExchangeCard key={f.p.symbol} f={f} onSymbol={onSymbol} />
          ))}
        </div>
      )}
    </>
  );
}

/** Цифры карточки в тех же понятиях, что у ручной позиции. */
interface Figures {
  p: SpreadPosition;
  legs: PositionLeg[];
  base: string;
  margin: number;
  // Цена, если закрыть сейчас по стакану: проскальзывание и комиссии выхода уже внутри
  closeNow: number | null;
  entryFees: number;
  funding: number;
  profit: number | null;
  days: number | null;
  apr: number | null;
  incomeAprNow: number | null;
}

function figures(p: SpreadPosition): Figures {
  const legs = p.legs.filter((l) => l.side !== "FLAT");
  const margin = legs.reduce((s, l) => {
    const lev = num(l.leverage) || 1;
    return s + (Math.abs(num(l.qty) ?? 0) * (num(l.entryPrice) ?? 0)) / lev;
  }, 0);
  const closeNow = p.close ? num(p.close.netPnl) : null;
  const entryFees = num(p.entryFees) ?? 0;
  const funding = num(p.fundingPnl) ?? 0;
  const profit = closeNow === null ? null : closeNow + funding - entryFees;
  const days = p.fundingFromEntry ? (Date.now() - p.fundingSinceMs) / DAY_MS : null;
  const apr =
    profit !== null && days !== null && days >= 1 && margin > 0 ? (profit / margin) * (365 / days) * 100 : null;
  const perDay = num(p.funding24hForecast);
  const incomeAprNow = margin > 0 && perDay !== null ? ((perDay * 365) / margin) * 100 : null;
  return {
    p,
    legs,
    base: p.symbol.replace(/USDT$/, ""),
    margin,
    closeNow,
    entryFees,
    funding,
    profit,
    days,
    apr,
    incomeAprNow,
  };
}

function ExchangeTotals({ rows }: { rows: Figures[] }) {
  const margin = rows.reduce((s, r) => s + r.margin, 0);
  const nowApr = margin > 0 ? rows.reduce((s, r) => s + (r.incomeAprNow ?? 0) * r.margin, 0) / margin : null;
  return (
    <TotalsLine
      count={rows.length}
      margin={margin}
      incomeLabel="фандинг"
      income={rows.reduce((s, r) => s + r.funding, 0)}
      profit={rows.reduce((s, r) => s + (r.profit ?? 0), 0)}
      nowApr={nowApr}
    />
  );
}

function ExchangeCard({ f, onSymbol }: { f: Figures; onSymbol: (s: string) => void }) {
  const { p } = f;
  const [open, setOpen] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const [exitSpread, setExitSpread] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [started, setStarted] = useState<string | null>(null);
  const qty = p.close?.qty ?? f.legs[0]?.qty ?? "0";
  const roundNow = (num(p.entrySpreadPct) ?? 0) + (num(p.exitSpreadPct) ?? 0);

  async function closePosition(mode: "market" | "spread") {
    setError(null);
    if (mode === "spread" && !exitSpread.trim()) {
      setError("укажите спред за круг");
      return;
    }
    if (mode === "market" && !window.confirm(`Закрыть ${p.symbol} по рынку, обе ноги?`)) return;
    setBusy(mode);
    try {
      // Биржи — из ног самой связки: без них бэкенд подставил бы пару по
      // умолчанию и закрывал бы не те ноги
      const [legA, legB] = p.legs.map((l) => l.exchange);
      const job = await api.startJob({
        symbol: p.symbol,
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
      setWaiting(false);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "не удалось запустить закрытие");
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="rounded-xl border border-bg-border bg-bg-raised/30">
      <div className="flex items-center gap-4 px-4 py-3 flex-wrap cursor-pointer" onClick={() => setOpen(!open)}>
        <div className="w-[170px] shrink-0">
          <div className="flex items-center gap-1.5">
            <span className="font-semibold">{f.base}</span>
            <Badge tone="up">OPEN</Badge>
            <Badge tone="dim">API</Badge>
            <BracketBadge p={p} />
          </div>
          <div className="flex items-center gap-2 mt-0.5 text-[11px] text-text-faint whitespace-nowrap">
            <span className="num">
              # {qtyLabel(qty)} {f.base}
            </span>
            {f.days !== null ? (
              <span title={new Date(p.fundingSinceMs).toLocaleString("ru-RU")}>◷ {age(f.days)}</span>
            ) : (
              <span title="позицию открывали не через терминал — время входа неизвестно">◷ ?</span>
            )}
          </div>
        </div>

        <div className="grid grid-cols-[280px_130px_100px] gap-x-4 gap-y-1 text-xs items-center">
          <span className="text-[10px] text-text-faint uppercase">нога</span>
          <span className="text-[10px] text-text-faint uppercase text-right">PnL</span>
          <span className="text-[10px] text-text-faint uppercase text-right">фандинг</span>
          {f.legs.map((l) => (
            <LegRow key={l.exchange} l={l} fromEntry={p.fundingFromEntry} symbol={p.symbol} />
          ))}
        </div>

        <div className="ml-auto flex items-center gap-5 text-xs">
          <Metric
            label="доход сейчас"
            value={pctS(f.incomeAprNow, 2)}
            tone={signColor(f.incomeAprNow ?? 0)}
            hint={`фандинг за сутки по текущим ставкам (${usd(p.funding24hForecast, 3)}) — к марже, в годовых`}
          />
          <Metric label="маржа" value={plainUsd(String(f.margin))} hint="номинал входа / плечо, обе ноги" />
          <Metric
            label="итог"
            value={usd(f.profit)}
            tone={signColor(f.profit ?? 0)}
            hint={
              "если закрыть сейчас по стакану (проскальзывание и комиссии выхода внутри)" +
              ` + фандинг ${p.fundingFromEntry ? "с входа" : "за 7 дней"} − комиссии входа`
            }
          />
          <AprBox apr={f.apr} hint="итог к марже, растянутый на год" />
        </div>

        <div className={CARD_ACTIONS} onClick={(e) => e.stopPropagation()}>
          <IconBtn title="показать пару в терминале" onClick={() => onSymbol(p.symbol)}>
            <Icon d="M3 17l6-6 4 4 8-8M15 7h6v6" />
          </IconBtn>
          <IconBtn title="закрыть, когда спред за круг наберёт заданное" onClick={() => setWaiting(!waiting)} disabled={busy !== null}>
            <span className="flex items-center gap-1">
              <Icon d="M12 7v5l3 3M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z" /> по спреду
            </span>
          </IconBtn>
          <IconBtn title="закрыть обе ноги по рынку" onClick={() => closePosition("market")} disabled={busy !== null}>
            <span className="flex items-center gap-1 text-down">
              <Icon d="M6 6l12 12M18 6L6 18" /> {busy === "market" ? "закрываю…" : "по рынку"}
            </span>
          </IconBtn>
        </div>
      </div>

      {waiting && (
        <div className="px-4 pb-3 flex items-center gap-2 flex-wrap text-xs" onClick={(e) => e.stopPropagation()}>
          <span className="text-text-faint">закрыть при спреде за круг</span>
          <input
            value={exitSpread}
            onChange={(e) => setExitSpread(decimalInput(e.target.value))}
            placeholder="0.30"
            className="w-20 bg-bg-raised border border-bg-border rounded-full px-3 py-1 num"
            inputMode="decimal"
            autoFocus
          />
          <span className="text-text-faint">%</span>
          <button
            onClick={() => closePosition("spread")}
            disabled={busy !== null}
            className="rounded-full bg-accent/15 border border-accent/40 text-accent px-3 py-1 hover:bg-accent/25 disabled:opacity-50"
          >
            {busy === "spread" ? "ставлю…" : "Ждать спред"}
          </button>
          {/* Спред за круг = спред входа плюс спред закрытия: подсказываем базу */}
          <span className="text-[11px] text-text-faint">
            вход был {pctS(p.entrySpreadPct, 3)}, сейчас за круг <span className="num">{pctS(roundNow, 3)}</span>
          </span>
        </div>
      )}

      {(started || error) && (
        <div className="px-4 pb-2 text-xs">
          {started && <span className="text-up">задача закрытия {started} запущена — ход во вкладке «Активные триггеры»</span>}
          {error && <span className="text-down">{error}</span>}
        </div>
      )}
      {open && <Details f={f} roundNow={roundNow} />}
    </div>
  );
}

// Плечо неизвестно (0) — не пишем «0×»; маржа тогда считается без плеча
const lev = (l: PositionLeg) => ((num(l.leverage) ?? 0) > 0 ? ` ${n(l.leverage, 0)}×` : "");

function LegRow({ l, fromEntry, symbol }: { l: PositionLeg; fromEntry: boolean; symbol: string }) {
  const long = l.side === "LONG";
  const margin = (Math.abs(num(l.qty) ?? 0) * (num(l.entryPrice) ?? 0)) / (num(l.leverage) || 1);
  const pnl = num(l.unrealizedPnl);
  return (
    <>
      <span className="flex items-center gap-1.5">
        <span className={`h-2 w-2 rounded-full ${long ? "bg-up" : "bg-down"}`} aria-hidden />
        <span className="text-text">{exLabel(l.exchange)}</span>
        <span className="text-[10px] text-text-faint">
          {long ? "лонг" : "шорт"} · фьюч{lev(l)}
        </span>
        <MarginChip l={l} symbol={symbol} />
        <LiqChip l={l} />
      </span>
      <span className={`num text-right ${signColor(l.unrealizedPnl)}`} title="по марк-цене, как показывает биржа">
        {usd(l.unrealizedPnl)}{" "}
        {pnl !== null && margin > 0 && <span className="text-[10px] opacity-80">({pctS((pnl / margin) * 100, 1)})</span>}
      </span>
      <span
        className={`num text-right ${signColor(l.fundingPaid)}`}
        title={fromEntry ? "с входа" : "за последние 7 дней: время входа неизвестно"}
      >
        {usd(l.fundingPaid, 3)}
      </span>
    </>
  );
}

// Ширина коридора по умолчанию — та же, что у бэкенда (brackets.DEFAULT_PCT)
const DEFAULT_BRACKET_PCT = "35";

/** Коридор TP/SL: есть — спокойный значок, нет — красная кнопка «поставить».
 * Без коридора пролив ликвидирует одну ногу, а вторая остаётся висеть. */
function BracketBadge({ p }: { p: SpreadPosition }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const br = p.bracket;
  if (br && Object.keys(br.errors).length === 0) {
    return (
      <span
        className="text-[9px] font-semibold rounded-full border px-1.5 py-0.5 text-up border-up/40"
        title={bracketTitle(p)}
      >
        TP/SL ±{n(br.pct, 0)}%
      </span>
    );
  }
  async function place(e: React.MouseEvent) {
    e.stopPropagation();
    setBusy(true);
    setError(null);
    try {
      await api.setBracket(p.symbol, p.legs.map((l) => l.exchange), DEFAULT_BRACKET_PCT);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "не получилось");
    } finally {
      setBusy(false);
    }
  }
  return (
    <button
      onClick={place}
      disabled={busy}
      className="text-[9px] font-semibold rounded-full border px-1.5 py-0.5 text-down border-down/50 bg-down/10 hover:bg-down/20 disabled:opacity-50"
      title={error ?? (br ? `коридор с ошибками: ${Object.values(br.errors).join("; ")}` : `коридора TP/SL нет — поставить ±${DEFAULT_BRACKET_PCT}% от цены входа`)}
    >
      {busy ? "…" : br ? "TP/SL ⚠" : "без TP/SL"}
    </button>
  );
}

function bracketTitle(p: SpreadPosition): string {
  const br = p.bracket;
  if (!br) return "";
  return (
    `коридор ±${br.pct}% ${br.base === "mark" ? "от текущей цены" : "от цены входа"}, на биржах, по марк-цене\n` +
    Object.entries(br.levels)
      .map(([ex, lv]) => `${exLabel(ex)}: стоп ${lv.sl ? price(lv.sl) : "—"} · тейк ${lv.tp ? price(lv.tp) : "—"}`)
      .join("\n")
  );
}

/** Уровни коридора в подробностях и управление им. */
function BracketLines({ p }: { p: SpreadPosition }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const br = p.bracket;
  async function act(fn: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "не получилось");
    } finally {
      setBusy(false);
    }
  }
  const exchanges = p.legs.map((l) => l.exchange);
  return (
    <div className="mt-2 pt-2 border-t border-bg-border">
      <div className="text-[11px] text-text-faint mb-1">
        Коридор TP/SL на биржах
        {br && ` ±${n(br.pct, 0)}% ${br.base === "mark" ? "от текущей цены — цена уже далеко от входа" : "от цены входа"}`}
      </div>
      {br ? (
        <>
          {Object.entries(br.levels).map(([ex, lv]) => (
            <Line key={ex} label={exLabel(ex)} value={`стоп ${lv.sl ? price(lv.sl) : "—"} · тейк ${lv.tp ? price(lv.tp) : "—"}`} />
          ))}
          {Object.entries(br.errors).map(([ex, err]) => (
            <div key={ex} className="text-down">{exLabel(ex)}: {err}</div>
          ))}
        </>
      ) : (
        <div className="text-down">не стоит — пролив может ликвидировать одну ногу</div>
      )}
      <div className="flex gap-2 mt-1" onClick={(e) => e.stopPropagation()}>
        <button
          disabled={busy}
          onClick={() => act(() => api.setBracket(p.symbol, exchanges, br?.pct ?? DEFAULT_BRACKET_PCT))}
          className="text-[11px] rounded-full border border-accent/40 text-accent px-2 py-0.5 hover:bg-accent/10 disabled:opacity-50"
        >
          {br ? "переставить" : `поставить ±${DEFAULT_BRACKET_PCT}%`}
        </button>
        {br && (
          <button
            disabled={busy}
            onClick={() => window.confirm(`Снять коридор TP/SL с ${p.symbol}?`) && act(() => api.dropBracket(p.symbol))}
            className="text-[11px] rounded-full border border-bg-border text-text-dim px-2 py-0.5 hover:text-text disabled:opacity-50"
          >
            снять
          </button>
        )}
      </div>
      {error && <div className="text-down mt-1">{error}</div>}
    </div>
  );
}

/** Режим маржи ноги. Изолированная — красным и с кнопкой перевода в кросс:
 * 02.10.2026 такую ногу UAI на Gate ликвидировало проливом на 33 %, хотя
 * свободных денег на счёте хватило бы. */
function MarginChip({ l, symbol }: { l: PositionLeg; symbol: string }) {
  const [busy, setBusy] = useState(false);
  // Переключили — показываем новый режим сразу, не дожидаясь опроса позиций
  const [switched, setSwitched] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const shown = switched ?? l.marginType;
  if (!shown) return null;
  if (shown === "cross") {
    return (
      <span className="text-[9px] rounded border border-bg-border px-1 text-text-faint" title="кросс-маржа: ногу держит весь счёт биржи">
        кросс
      </span>
    );
  }
  async function toCross(e: React.MouseEvent) {
    e.stopPropagation();
    if (!window.confirm(`Перевести ногу ${exLabel(l.exchange)} по ${symbol} в кросс-маржу?`)) return;
    setBusy(true);
    setError(null);
    try {
      const res = await api.positionMarginMode(l.exchange, symbol, "cross");
      setSwitched(res.mode ?? "cross");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "не получилось");
    } finally {
      setBusy(false);
    }
  }
  return (
    <button
      onClick={toCross}
      disabled={busy}
      className="text-[9px] rounded border border-down/50 bg-down/10 px-1 text-down hover:bg-down/20 disabled:opacity-50"
      title={error ?? "изолированная маржа: ногу держит только её маржа. Нажмите, чтобы перевести в кросс"}
    >
      {busy ? "…" : error ? "изол. ⚠" : "изол. → кросс"}
    </button>
  );
}

/** Сколько цене идти до ликвидации ноги. У Binance в кроссе её не видно:
 * счёт покрывает позицию, биржа отдаёт ноль. */
function LiqChip({ l }: { l: PositionLeg }) {
  const dist = num(l.liquidationDistancePct);
  if (dist === null) return null;
  const tone = dist < 35 ? "text-down border-down/50" : dist < 60 ? "text-accent border-accent/40" : "text-text-faint border-bg-border";
  return (
    <span
      className={`text-[9px] rounded border px-1 num ${tone}`}
      title={`ликвидация по ${price(l.liquidationPrice ?? "0")}: цене идти ${dist.toFixed(1)}%`}
    >
      ликв {dist.toFixed(0)}%
    </span>
  );
}

function Details({ f, roundNow }: { f: Figures; roundNow: number }) {
  const { p } = f;
  const close = p.close;
  const delta = num(p.netDelta);
  return (
    <div className="border-t border-bg-border px-4 py-3 grid gap-4 [grid-template-columns:repeat(auto-fit,minmax(260px,1fr))] text-xs">
      {f.legs.map((l) => {
        const rate = num(l.fundingRatePct);
        const perDay = rate === null ? null : (rate * 24) / (l.fundingIntervalHours || 8);
        return (
          <div key={l.exchange}>
            <div className="text-[11px] text-text-faint mb-1">
              {l.side === "LONG" ? "Лонг" : "Шорт"} · {exLabel(l.exchange)} · фьючерс{lev(l)}
            </div>
            <Line label="вход → сейчас" value={`${price(l.entryPrice)} → ${price(l.markPrice)}`} />
            <Line label="номинал сейчас" value={plainUsd(l.notional)} />
            {l.liquidationPrice && (
              <Line
                label="ликвидация"
                value={`${price(l.liquidationPrice)}${l.liquidationDistancePct ? ` · ${n(l.liquidationDistancePct, 1)}% до неё` : ""}`}
              />
            )}
            <FundingEffectLine side={l.side === "LONG" ? "long" : "short"} ratePctDay={perDay} />
            <Line label="следующая выплата" value={usd(l.fundingNext, 4)} tone={signColor(l.fundingNext)} />
          </div>
        );
      })}
      <div>
        <div className="text-[11px] text-text-faint mb-1">Связка</div>
        <Line label="спред входа" value={pctS(p.entrySpreadPct, 3)} tone={signColor(p.entrySpreadPct)} />
        <Line label="спред за круг сейчас" value={pctS(roundNow, 3)} tone={signColor(roundNow)} />
        <Line label="цена на бумаге" value={usd(close?.markPnl ?? p.pricePnl)} tone={signColor(close?.markPnl ?? p.pricePnl)} />
        {close && (
          <Line
            label="выход по стакану"
            value={`${usd(-(num(close.slippageCost) ?? 0))} проскальз. ${usd(-(num(close.feeCost) ?? 0))} комиссии`}
            tone={close.slippageDominates ? "text-down" : "text-text-dim"}
          />
        )}
        <Line label="если закрыть сейчас" value={usd(f.closeNow)} tone={signColor(f.closeNow ?? 0)} />
        <Line
          label={`фандинг ${p.fundingFromEntry ? "с входа" : "за 7 дн"}`}
          value={usd(p.fundingPnl, 3)}
          tone={signColor(p.fundingPnl)}
        />
        <Line
          label="комиссии входа"
          value={p.entryFees === null ? "неизвестны" : `${usd(-f.entryFees, 3)}${p.entryFeesEstimated ? " · часть по ставке" : ""}`}
          tone="text-down"
        />
        <Line
          label="фандинг прогноз"
          value={`${usd(p.funding24hForecast, 3)}/сут · выплата через ${countdown(p.nextFundingTime)}`}
          tone={signColor(p.funding24hForecast)}
        />
        {f.days !== null && <Line label="дней" value={f.days.toFixed(1)} />}
        <BracketLines p={p} />
        {close?.slippageDominates && (
          <div className="text-down mt-1">позиция крупнее стакана: выход дороже комиссий</div>
        )}
        {delta !== null && delta !== 0 && (
          <div className="text-accent mt-1">▲ ноги разного объёма: перекос {p.netDelta} {f.base}</div>
        )}
      </div>
    </div>
  );
}
