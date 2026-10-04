import { useState } from "react";
import { useEffect } from "react";
import {
  api,
  ApiError,
  type ExchangeInfo,
  type FundingFarmRow,
  type Guard,
  type CapitalReport,
  type Job,
  type MarginMode,
  type OrderStyle,
  type SpreadDirection,
  type SpreadPosition,
  type SpreadQuote,
  type SpreadSide,
} from "../lib/api";
import { n, pct, signColor, decimalInput, exLabel, defaultFirstLeg } from "../lib/format";
import { usePolling } from "../hooks/usePolling";

interface Props {
  symbol: string;
  exchangeA: string;
  exchangeB: string;
  quote: SpreadQuote | null;
  position: SpreadPosition | null;
  triggerPct: string;
  onTriggerChange: (v: string) => void;
  onStarted: (job: Job) => void;
  onGuardStarted: (guard: Guard) => void;
  // План фарма фандинга из вкладки «Фандинг»: задаёт направление входа
  farmPlan?: FundingFarmRow | null;
  onClearFarmPlan?: () => void;
}

type Mode = "open" | "close" | "protect";

const TRIGGER_PRESETS = ["0.03", "0.06", "0.1", "0.2"];
const STYLE_LABEL: Record<OrderStyle, string> = { IOC: "IOC", MARKET: "Рынок", MAKER: "Мейкер" };

export function EntryForm({
  symbol,
  exchangeA,
  exchangeB,
  quote,
  position,
  triggerPct,
  onTriggerChange,
  onStarted,
  onGuardStarted,
  farmPlan = null,
  onClearFarmPlan,
}: Props) {
  const [mode, setMode] = useState<Mode>("open");
  const [totalQty, setTotalQty] = useState("");
  const [parts, setParts] = useState("4");
  const [intervalSec, setIntervalSec] = useState("2");
  const [orderStyle, setOrderStyle] = useState<OrderStyle>("IOC");
  const [maxSlippagePct, setMaxSlippagePct] = useState("0.05");
  const [firstLeg, setFirstLeg] = useState<string | null>(() => defaultFirstLeg(exchangeA, exchangeB));
  // Сменили биржи — порядок ног снова по умолчанию: старая нога могла
  // уйти из пары
  useEffect(() => setFirstLeg(defaultFirstLeg(exchangeA, exchangeB)), [exchangeA, exchangeB]);
  const [leverage, setLeverage] = useState("3");
  // Только кросс по умолчанию: 02.10.2026 изолированную ногу UAI на Gate
  // ликвидировало проливом на 33 %, хотя на счёте было 80 свободных USDT
  const [marginMode, setMarginMode] = useState<MarginMode>("cross");
  // Коридор TP/SL на биржах после входа: пролив закрывает обе ноги разом,
  // а не ликвидирует одну
  const [protect, setProtect] = useState(true);
  const [protectPct, setProtectPct] = useState("35");
  const [makerExchange, setMakerExchange] = useState<string>("");
  const [makerTimeoutSec, setMakerTimeoutSec] = useState("30");
  const [repegTicks, setRepegTicks] = useState("1");
  const [timeoutSec, setTimeoutSec] = useState("");
  const [takeProfitPct, setTakeProfitPct] = useState("");
  const [takeProfitUsdt, setTakeProfitUsdt] = useState("");
  const [stopLossPct, setStopLossPct] = useState("");
  const [stopLossUsdt, setStopLossUsdt] = useState("");
  // Отдельно от режима набора: стоп обязан исполниться, поэтому по умолчанию рынок.
  const [guardOrderStyle, setGuardOrderStyle] = useState<OrderStyle>("MARKET");
  const [venues, setVenues] = useState<ExchangeInfo[]>([]);

  useEffect(() => {
    api.exchanges().then(setVenues).catch(() => {});
  }, []);

  // Площадка без торгового API ногой позиции быть не может — предупреждаем
  // здесь, а не ошибкой на середине парного входа.
  const readOnlyLeg = venues.find(
    (v) => (v.name === exchangeA || v.name === exchangeB) && v.readOnly
  );
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const partQty =
    totalQty && parts && Number(parts) > 0 ? (Number(totalQty) / Number(parts)).toString() : "";

  // Фарм фандинга держит лонг там, где ставка ниже. Без явного направления
  // исполнитель взял бы сторону, выгодную по спреду сейчас, — а она бывает
  // обратной, и позиция платила бы фандинг вместо того, чтобы получать.
  const planDirection: SpreadDirection | null = !farmPlan
    ? null
    : farmPlan.longExchange === exchangeA && farmPlan.shortExchange === exchangeB
      ? "A_LONG_B_SHORT"
      : farmPlan.longExchange === exchangeB && farmPlan.shortExchange === exchangeA
        ? "B_LONG_A_SHORT"
        : null;
  // Направление входа без плана фарма. По умолчанию — сторона, в которую
  // платит фандинг: без явного направления исполнитель брал сторону, выгодную
  // по спреду сейчас, и позиция могла платить фандинг вместо того, чтобы
  // получать. «best» — прежнее поведение, по спреду.
  const [dirChoice, setDirChoice] = useState<"funding" | "best" | SpreadDirection>("funding");
  useEffect(() => setDirChoice("funding"), [symbol, exchangeA, exchangeB]);
  const fundingSide =
    quote?.sides.reduce<SpreadSide | null>(
      (best, x) => (best === null || parseFloat(x.funding24hPct) > parseFloat(best.funding24hPct) ? x : best),
      null
    ) ?? null;
  const chosenDirection: SpreadDirection | null =
    planDirection ??
    (dirChoice === "best" ? null : dirChoice === "funding" ? fundingSide?.direction ?? null : dirChoice);
  const planSide = chosenDirection ? quote?.sides.find((s) => s.direction === chosenDirection) ?? null : null;

  const feeHint = planSide ?? quote?.best;
  const netAtTrigger = feeHint ? Number(triggerPct) - Number(feeHint.feePct) : null;

  async function submitGuard() {
    setError(null);
    if (!takeProfitPct && !takeProfitUsdt && !stopLossPct && !stopLossUsdt) {
      setError("задайте хотя бы один порог: тейк или стоп");
      return;
    }
    setSubmitting(true);
    try {
      const guard = await api.startGuard({
        symbol,
        exchangeA,
        exchangeB,
        takeProfitPct: takeProfitPct || null,
        takeProfitUsdt: takeProfitUsdt || null,
        stopLossPct: stopLossPct || null,
        stopLossUsdt: stopLossUsdt || null,
        orderStyle: guardOrderStyle,
      });
      onGuardStarted(guard);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "не удалось поставить защиту");
    } finally {
      setSubmitting(false);
    }
  }

  async function submit() {
    setError(null);
    if (!totalQty || Number(totalQty) <= 0) {
      setError("укажите количество");
      return;
    }
    if (!partQty || Number(partQty) <= 0) {
      setError("некорректное число частей");
      return;
    }
    setSubmitting(true);
    try {
      const job = await api.startJob({
        symbol,
        exchangeA,
        exchangeB,
        totalQty,
        partQty,
        triggerSpreadPct: triggerPct,
        // На закрытии направление определяет позиция, а не план
        direction: mode === "open" ? chosenDirection : null,
        intervalSec: Number(intervalSec) || 0,
        orderStyle,
        firstLeg: orderStyle === "MAKER" ? null : firstLeg,
        maxSlippagePct,
        leverage: leverage ? Number(leverage) : null,
        marginMode,
        protectPct: protect && protectPct.trim() ? protectPct.trim() : null,
        reduceOnly: mode === "close",
        makerExchange: orderStyle === "MAKER" && makerExchange ? makerExchange : null,
        makerTimeoutSec: Number(makerTimeoutSec) || 30,
        repegTicks: Number(repegTicks) || 1,
        timeoutSec: timeoutSec ? Number(timeoutSec) : null,
      });
      onStarted(job);
      setTotalQty("");
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "не удалось запустить задачу");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="rounded border border-bg-border bg-bg-panel flex flex-col">
      {readOnlyLeg && (
        <div className="text-xs text-accent bg-accent/10 border-b border-accent/30 px-3 py-2">
          <b className="capitalize">{readOnlyLeg.name}</b> — площадка только для данных: торгового
          API у неё нет, ногой позиции она быть не может. Спред и фандинг по ней видны,
          но открыть через неё нельзя.
        </div>
      )}

      <div className="grid grid-cols-3 border-b border-bg-border text-sm">
        <TabButton active={mode === "open"} onClick={() => setMode("open")} label="Открыть" />
        <TabButton active={mode === "close"} onClick={() => setMode("close")} label="Закрыть" />
        <TabButton active={mode === "protect"} onClick={() => setMode("protect")} label="TP/SL" />
      </div>

      {farmPlan && mode === "open" && (
        <div className="text-xs bg-accent/10 border-b border-accent/30 px-3 py-2 flex flex-col gap-1">
          <div className="flex items-center justify-between">
            <span className="text-accent font-medium">Фандинг-фарм · {farmPlan.symbol}</span>
            {onClearFarmPlan && (
              <button onClick={onClearFarmPlan} className="text-text-faint hover:text-text">
                сбросить
              </button>
            )}
          </div>
          {planDirection ? (
            <>
              <div className="text-text-dim capitalize">
                лонг {exLabel(farmPlan.longExchange)} · шорт {exLabel(farmPlan.shortExchange)}
              </div>
              <div className="text-text-faint num">
                фандинг {pct(farmPlan.avgDailyPct, 3)}/сут · круг {pct(farmPlan.roundCostPct, 3)}
                {farmPlan.breakevenDays !== null && ` · окупится за ${farmPlan.breakevenDays} дн`}
              </div>
              <div className="text-text-faint num">
                спред входа сейчас{" "}
                {planSide ? (
                  <span className={signColor(planSide.spreadPct)}>{pct(planSide.spreadPct, 3)}</span>
                ) : (
                  "—"
                )}{" "}
                · зайдём, когда он не ниже триггера
              </div>
            </>
          ) : (
            <div className="text-down">
              биржи в терминале не совпадают с планом — направление не задано, выберите пару бирж плана
            </div>
          )}
        </div>
      )}

      {mode === "protect" ? (
        <div className="p-3 flex flex-col gap-3 text-sm">
          <p className="text-[11px] text-text-faint leading-relaxed">
            У парной позиции цена сокращается между ногами, поэтому стоп «по цене»
            бессмысленен. Пороги сравниваются с тем, <b className="text-text-dim">сколько даст
            закрытие прямо сейчас</b> — по стакану и за вычетом комиссий.
          </p>

          {position?.isOpen && position.close ? (
            <div className="rounded bg-bg-raised/50 border border-bg-border px-3 py-2">
              <div className="text-[11px] text-text-faint uppercase tracking-wide">закрытие сейчас</div>
              <div className={`num text-lg mt-0.5 ${signColor(position.close.netPnl)}`}>
                {parseFloat(position.close.netPnl) >= 0 ? "+" : ""}
                {n(position.close.netPnl, 2)} USDT
                <span className="text-sm ml-2">{pct(position.close.netPct, 3)}</span>
              </div>
            </div>
          ) : (
            <div className="text-xs text-accent bg-accent/10 border border-accent/30 rounded px-2 py-1.5">
              Открытой позиции по {symbol} нет — сторожить нечего.
            </div>
          )}

          <div>
            <label className="text-[11px] text-up uppercase tracking-wide">Тейк-профит</label>
            <div className="grid grid-cols-2 gap-2 mt-1">
              <LabeledInput value={takeProfitPct} onChange={setTakeProfitPct} suffix="%" />
              <LabeledInput value={takeProfitUsdt} onChange={setTakeProfitUsdt} suffix="USDT" />
            </div>
          </div>

          <div>
            <label className="text-[11px] text-down uppercase tracking-wide">Стоп-лосс</label>
            <div className="grid grid-cols-2 gap-2 mt-1">
              <LabeledInput value={stopLossPct} onChange={setStopLossPct} suffix="%" />
              <LabeledInput value={stopLossUsdt} onChange={setStopLossUsdt} suffix="USDT" />
            </div>
            <p className="text-[11px] text-text-faint mt-1">
              задаётся положительным числом — это размер убытка
            </p>
          </div>

          <div>
            <label className="text-[11px] text-text-faint uppercase tracking-wide">
              Чем закрывать при срабатывании
            </label>
            <div className="grid grid-cols-3 gap-1.5 mt-1">
              {(Object.keys(STYLE_LABEL) as OrderStyle[]).map((st) => (
                <button
                  key={st}
                  onClick={() => setGuardOrderStyle(st)}
                  className={`rounded border px-2 py-1.5 ${
                    guardOrderStyle === st
                      ? "border-accent text-accent bg-accent/10"
                      : "border-bg-border text-text-dim hover:border-text-faint"
                  }`}
                >
                  {STYLE_LABEL[st]}
                </button>
              ))}
            </div>
            {guardOrderStyle !== "MARKET" && (
              <p className="text-[11px] text-accent mt-1">
                стоп обязан исполниться — лимитка может не налиться и оставить позицию открытой
              </p>
            )}
          </div>

          <p className="text-[11px] text-text-faint leading-relaxed">
            Сторож локальный: ни одна биржа не умеет триггериться на цену на другой бирже.
            Он работает, только пока запущен сервер — перезапуск снимет защиту.
          </p>

          {error && (
            <div className="text-xs text-down bg-down/10 border border-down/30 rounded px-2 py-1.5">
              {error}
            </div>
          )}

          <button
            onClick={submitGuard}
            disabled={submitting || !position?.isOpen || !!readOnlyLeg}
            className="mt-1 rounded bg-accent hover:bg-accent/90 disabled:opacity-50 text-black font-medium py-2.5 text-sm"
          >
            {submitting ? "ставлю…" : "Поставить защиту"}
          </button>
        </div>
      ) : (
      <div className="p-3 flex flex-col gap-3 text-sm">
        <div>
          <label className="text-[11px] text-text-faint uppercase tracking-wide">Плечо</label>
          <div className="flex gap-1.5 mt-1">
            {["1", "3", "5", "10"].map((l) => (
              <button
                key={l}
                onClick={() => setLeverage(l)}
                className={`flex-1 rounded border px-2 py-1 num ${
                  leverage === l
                    ? "border-accent text-accent bg-accent/10"
                    : "border-bg-border text-text-dim hover:border-text-faint"
                }`}
              >
                {l}x
              </button>
            ))}
          </div>
          {mode === "open" && (
            <div className="flex gap-1.5 mt-1.5 text-xs">
              {(["cross", "isolated"] as const).map((m) => (
                <button
                  key={m}
                  onClick={() => setMarginMode(m)}
                  className={`flex-1 rounded border px-2 py-1 ${
                    marginMode === m
                      ? m === "cross"
                        ? "border-accent text-accent bg-accent/10"
                        : "border-down/60 text-down bg-down/10"
                      : "border-bg-border text-text-dim hover:border-text-faint"
                  }`}
                >
                  {m === "cross" ? "Кросс-маржа" : "Изолированная"}
                </button>
              ))}
            </div>
          )}
          {mode === "open" && (
            <label className="flex items-center gap-2 mt-2 text-xs text-text-dim cursor-pointer">
              <input type="checkbox" checked={protect} onChange={(e) => setProtect(e.target.checked)} />
              коридор TP/SL на биржах ±
              <input
                value={protectPct}
                onChange={(e) => setProtectPct(decimalInput(e.target.value))}
                disabled={!protect}
                className="w-12 bg-bg-raised border border-bg-border rounded px-1.5 py-0.5 num disabled:opacity-50"
                inputMode="decimal"
              />
              %
            </label>
          )}
          {mode === "open" && !protect && (
            <div className="text-[11px] text-down mt-1">без коридора пролив может ликвидировать одну ногу</div>
          )}
          {mode === "open" && marginMode === "isolated" && (
            <div className="text-[11px] text-down mt-1">
              ногу держит только её маржа: пролив, который счёт пережил бы, её ликвидирует
            </div>
          )}
        </div>

        {mode === "open" && !planDirection && quote && (
          <div>
            <label className="text-[11px] text-text-faint uppercase tracking-wide">Направление</label>
            <div className="grid grid-cols-2 gap-1.5 mt-1 text-xs">
              {quote.sides.map((x) => {
                const on = chosenDirection === x.direction;
                const fund = parseFloat(x.funding24hPct);
                return (
                  <button
                    key={x.direction}
                    onClick={() => setDirChoice(x.direction)}
                    className={`rounded border px-2 py-1.5 text-left ${
                      on ? "border-accent text-accent bg-accent/10" : "border-bg-border text-text-dim hover:border-text-faint"
                    }`}
                  >
                    <div>
                      шорт {exLabel(x.shortExchange)} / лонг {exLabel(x.longExchange)}
                    </div>
                    <div className="text-[10px] num">
                      <span className={signColor(fund)}>фандинг {pct(fund, 3)}/сут</span>
                      <span className="text-text-faint"> · спред {pct(x.spreadPct, 3)}</span>
                    </div>
                  </button>
                );
              })}
            </div>
            <button
              onClick={() => setDirChoice(dirChoice === "best" ? "funding" : "best")}
              className="text-[11px] text-text-faint hover:text-text-dim mt-1"
            >
              {dirChoice === "best"
                ? "сейчас: любая сторона, где спред дорастёт до триггера — вернуть «по фандингу»"
                : dirChoice === "funding"
                  ? "выбрана сторона, в которую платит фандинг · входить в любую по спреду"
                  : "входить в любую сторону по спреду"}
            </button>
          </div>
        )}

        <div>
          <div className="flex items-center justify-between">
            <label className="text-[11px] text-text-faint uppercase tracking-wide">Триггер спреда</label>
            {netAtTrigger !== null && (
              <span className={`text-[11px] num ${netAtTrigger > 0 ? "text-up" : "text-down"}`}>
                нетто {netAtTrigger >= 0 ? "+" : ""}
                {netAtTrigger.toFixed(3)}%
              </span>
            )}
          </div>
          <div className="flex items-center gap-1.5 mt-1">
            <input
              value={triggerPct}
              onChange={(e) => onTriggerChange(decimalInput(e.target.value))}
              className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num"
              inputMode="decimal"
            />
            <span className="text-text-faint text-xs">%</span>
          </div>
          <div className="flex gap-1 mt-1.5">
            {TRIGGER_PRESETS.map((p) => (
              <button
                key={p}
                onClick={() => onTriggerChange(p)}
                className="text-[11px] px-1.5 py-0.5 rounded bg-bg-raised border border-bg-border text-text-dim hover:text-text num"
              >
                {p}%
              </button>
            ))}
          </div>
          {mode === "open" ? (
            <OpenTriggerAdvice side={planSide ?? quote?.best ?? null} trigger={triggerPct} anySide={!chosenDirection} />
          ) : (
            <CloseTriggerAdvice position={position} trigger={triggerPct} feePct={feeHint?.feePct ?? null} />
          )}
        </div>

        <div>
          <label className="text-[11px] text-text-faint uppercase tracking-wide">Количество</label>
          <input
            value={totalQty}
            onChange={(e) => setTotalQty(decimalInput(e.target.value))}
            placeholder="0.00"
            className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num mt-1"
            inputMode="decimal"
          />
          <QtyHint
            qty={totalQty}
            parts={parts}
            quote={quote}
            leverage={leverage}
            opening={mode === "open"}
            exchanges={[exchangeA, exchangeB]}
          />
        </div>

        <div className="grid grid-cols-2 gap-2">
          <div>
            <label className="text-[11px] text-text-faint uppercase tracking-wide">Разбить на части</label>
            <input
              value={parts}
              onChange={(e) => setParts(e.target.value)}
              className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num mt-1"
              inputMode="numeric"
            />
          </div>
          <div>
            <label className="text-[11px] text-text-faint uppercase tracking-wide">Размер части</label>
            <div className="w-full bg-bg-raised/50 border border-bg-border rounded px-2 py-1.5 num mt-1 text-text-dim">
              {partQty ? Number(partQty).toPrecision(6) : "—"}
            </div>
          </div>
        </div>

        <div>
          <label className="text-[11px] text-text-faint uppercase tracking-wide">Интервал между частями (с)</label>
          <input
            value={intervalSec}
            onChange={(e) => setIntervalSec(decimalInput(e.target.value))}
            className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num mt-1"
            inputMode="decimal"
          />
        </div>

        <div>
          <label className="text-[11px] text-text-faint uppercase tracking-wide">Исполнение</label>
          <div className="grid grid-cols-3 gap-1.5 mt-1">
            {(Object.keys(STYLE_LABEL) as OrderStyle[]).map((s) => (
              <button
                key={s}
                onClick={() => setOrderStyle(s)}
                className={`rounded border px-2 py-1.5 ${
                  orderStyle === s
                    ? "border-accent text-accent bg-accent/10"
                    : "border-bg-border text-text-dim hover:border-text-faint"
                }`}
              >
                {STYLE_LABEL[s]}
              </button>
            ))}
          </div>

          {orderStyle !== "MAKER" && (
            <div className="mt-2">
              <label className="text-[11px] text-text-faint">очерёдность ног</label>
              <div className="grid grid-cols-3 gap-1.5 mt-1 text-xs">
                {[null, exchangeA, exchangeB].map((leg) => (
                  <button
                    key={leg ?? "both"}
                    onClick={() => setFirstLeg(leg)}
                    title={
                      leg
                        ? `сначала ${exLabel(leg)}, вторая нога по рынку на исполненный объём — промах ничего не стоит`
                        : "обе ноги разом: промах одной стоит комиссий на срезание второй"
                    }
                    className={`rounded border px-2 py-1.5 ${
                      firstLeg === leg
                        ? "border-accent text-accent bg-accent/10"
                        : "border-bg-border text-text-dim hover:border-text-faint"
                    }`}
                  >
                    {leg ? `сначала ${exLabel(leg)}` : "разом"}
                  </button>
                ))}
              </div>
            </div>
          )}

          {orderStyle === "IOC" && (
            <div className="mt-2">
              <label className="text-[11px] text-text-faint">допуск к цене, %</label>
              <input
                value={maxSlippagePct}
                onChange={(e) => setMaxSlippagePct(decimalInput(e.target.value))}
                className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num mt-1"
                inputMode="decimal"
              />
            </div>
          )}

          {orderStyle === "MAKER" && (
            <div className="mt-2 grid grid-cols-2 gap-2">
              <div>
                <label className="text-[11px] text-text-faint">лимитка на</label>
                <select
                  value={makerExchange}
                  onChange={(e) => setMakerExchange(e.target.value)}
                  className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 mt-1 capitalize"
                >
                  <option value="">авто (дешевле)</option>
                  <option value={exchangeA}>{exchangeA}</option>
                  <option value={exchangeB}>{exchangeB}</option>
                </select>
              </div>
              <div>
                <label className="text-[11px] text-text-faint">таймаут порции, с</label>
                <input
                  value={makerTimeoutSec}
                  onChange={(e) => setMakerTimeoutSec(decimalInput(e.target.value))}
                  className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num mt-1"
                  inputMode="decimal"
                />
              </div>
              <div className="col-span-2">
                <label className="text-[11px] text-text-faint">переставлять через, тиков</label>
                <input
                  value={repegTicks}
                  onChange={(e) => setRepegTicks(e.target.value)}
                  className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num mt-1"
                  inputMode="numeric"
                />
              </div>
            </div>
          )}
        </div>

        <div>
          <label className="text-[11px] text-text-faint uppercase tracking-wide">
            Таймаут ожидания триггера (с, необязательно)
          </label>
          <input
            value={timeoutSec}
            onChange={(e) => setTimeoutSec(decimalInput(e.target.value))}
            placeholder="без ограничения"
            className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num mt-1"
            inputMode="decimal"
          />
        </div>

        {error && <div className="text-xs text-down bg-down/10 border border-down/30 rounded px-2 py-1.5">{error}</div>}

        <button
          onClick={submit}
          disabled={submitting || !!readOnlyLeg}
          className="mt-1 rounded bg-up hover:bg-up/90 disabled:opacity-50 text-black font-medium py-2.5 text-sm"
        >
          {submitting ? "запуск…" : mode === "open" ? "Открыть спред" : "Закрыть спред"}
        </button>
      </div>
      )}
    </div>
  );
}

function LabeledInput({
  value,
  onChange,
  suffix,
}: {
  value: string;
  onChange: (v: string) => void;
  suffix: string;
}) {
  return (
    <div className="flex items-center gap-1.5">
      <input
        value={value}
        onChange={(e) => onChange(decimalInput(e.target.value))}
        placeholder="—"
        className="w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num"
        inputMode="decimal"
      />
      <span className="text-text-faint text-xs shrink-0">{suffix}</span>
    </div>
  );
}

function TabButton({ active, onClick, label }: { active: boolean; onClick: () => void; label: string }) {
  return (
    <button
      onClick={onClick}
      className={`py-2 text-center ${
        active ? "text-text border-b-2 border-accent bg-bg-raised/40" : "text-text-faint hover:text-text-dim"
      }`}
    >
      {label}
    </button>
  );
}

// Больше этого срока окупаемость фандингом — уже не фарм, а ставка на спред
const PAYBACK_WARN_DAYS = 14;
// Триггер выше текущего спреда больше чем на столько — может не дождаться
const FAR_TRIGGER_PP = 1;

type Tone = "info" | "warn" | "bad";

function Advice({ lines }: { lines: { tone: Tone; text: React.ReactNode }[] }) {
  return (
    <div className="mt-1.5 space-y-1 text-[11px] leading-relaxed">
      {lines.map((l, i) => (
        <div key={i} className="flex gap-1.5">
          {l.tone !== "info" && (
            <span className={l.tone === "bad" ? "text-down" : "text-accent"} aria-hidden>
              ▲
            </span>
          )}
          <span className={l.tone === "info" ? "text-text-faint" : "text-text"}>{l.text}</span>
        </div>
      ))}
    </div>
  );
}

const fmt = (x: number, d = 3) => `${x >= 0 ? "+" : ""}${x.toFixed(d)}%`;

/** Вход: что значит знак триггера для выбранной стороны и чем он кончится.
 *
 * Триггер открытия — спред цен в эту сторону в момент входа: «+» — продаём
 * дороже, чем покупаем, «−» — платим за вход. Круг по такому триггеру — он
 * минус комиссии и выход; минус круга отбивает фандинг за столько-то дней. */
function OpenTriggerAdvice({ side, trigger, anySide }: { side: SpreadSide | null; trigger: string; anySide: boolean }) {
  const t = parseFloat(trigger);
  if (!side || !Number.isFinite(t)) return null;
  const now = parseFloat(side.spreadPct);
  const fee = parseFloat(side.feePct);
  const exit = parseFloat(side.exitCostPct);
  const fund = parseFloat(side.funding24hPct);
  const round = t - fee - exit;
  const payback = round < 0 && fund > 0 ? -round / fund : null;
  const lines: { tone: Tone; text: React.ReactNode }[] = [];

  lines.push({
    tone: "info",
    text: (
      <>
        {anySide ? "Лучшая сторона сейчас" : `Шорт ${exLabel(side.shortExchange)} / лонг ${exLabel(side.longExchange)}`}: спред{" "}
        <b className="num">{fmt(now)}</b>. «+» — продаёте дороже, чем покупаете; «−» — платите за вход.{" "}
        {t <= now
          ? "Триггер уже достигнут — войдёт сразу."
          : `Войдёт, когда спред вырастет ещё на ${(t - now).toFixed(3)} п.п.`}
      </>
    ),
  });
  lines.push({
    tone: "info",
    text: (
      <>
        При входе по {fmt(t)} за круг <b className={`num ${signColor(round)}`}>{fmt(round)}</b> (комиссии{" "}
        {fee.toFixed(3)}%, выход {exit.toFixed(3)}%)
        {round >= 0
          ? " — в плюсе и без фандинга"
          : payback !== null
            ? `, фандинг ${fmt(fund)}/сут окупит за ${payback < 1 ? `${(payback * 24).toFixed(0)} ч` : `${payback.toFixed(1)} сут`}`
            : ""}
      </>
    ),
  });

  if (fund < 0) {
    lines.push({
      tone: "bad",
      text: `В эту сторону фандинг платите вы: ${fmt(fund)}/сут. Для фарма нужна обратная сторона.`,
    });
  }
  if (round < 0 && fund <= 0) {
    lines.push({ tone: "bad", text: `Круг по этому триггеру в минусе (${fmt(round)}), и фандинг его не вернёт.` });
  } else if (payback !== null && payback > PAYBACK_WARN_DAYS) {
    lines.push({
      tone: "warn",
      text: `Окупаемость ${payback.toFixed(0)} сут — больше двух недель. Поднимите триггер или выберите пару с фандингом выше.`,
    });
  }
  if (t - now > FAR_TRIGGER_PP) {
    lines.push({
      tone: "warn",
      text: `Триггер на ${(t - now).toFixed(2)} п.п. выше текущего спреда — может не дождаться. Для фарма обычно ставят около ${fmt(now, 2)} или ниже.`,
    });
  }
  return <Advice lines={lines} />;
}

/** Закрытие: триггер — спред за круг, то есть спред входа позиции плюс спред
 * выхода сейчас. «+» — закрыть с прибылью по цене, «−» — готовность закрыть
 * с потерей на цене (её может покрыть набранный фандинг). */
function CloseTriggerAdvice({
  position,
  trigger,
  feePct,
}: {
  position: SpreadPosition | null;
  trigger: string;
  feePct: string | null;
}) {
  const t = parseFloat(trigger);
  if (!Number.isFinite(t)) return null;
  if (!position?.isOpen) {
    return <Advice lines={[{ tone: "bad", text: "Открытой позиции по этой паре бирж нет — закрывать нечего." }]} />;
  }
  const entry = parseFloat(position.entrySpreadPct);
  const exitNow = parseFloat(position.exitSpreadPct);
  const roundNow = entry + exitNow;
  const fee = feePct !== null ? parseFloat(feePct) : null;
  const lines: { tone: Tone; text: React.ReactNode }[] = [
    {
      tone: "info",
      text: (
        <>
          Триггер закрытия — спред <b>за круг</b>: вход позиции <b className="num">{fmt(entry)}</b> плюс выход сейчас{" "}
          <b className="num">{fmt(exitNow)}</b> = <b className={`num ${signColor(roundNow)}`}>{fmt(roundNow)}</b>. «+» —
          закрыть с прибылью по цене, «−» — готовы отдать на цене (фандинг набран отдельно).{" "}
          {t <= roundNow ? "Триггер уже достигнут — закроет сразу." : `Закроет, когда круг вырастет ещё на ${(t - roundNow).toFixed(3)} п.п.`}
        </>
      ),
    },
  ];
  if (fee !== null && t <= roundNow && roundNow - fee < 0) {
    lines.push({
      tone: "warn",
      text: `Закроет сразу, и с комиссиями круг выйдет ${fmt(roundNow - fee)} на цене. Если это не намеренно — поднимите триггер.`,
    });
  }
  if (t - roundNow > FAR_TRIGGER_PP) {
    lines.push({ tone: "warn", text: `Триггер на ${(t - roundNow).toFixed(2)} п.п. выше круга сейчас — может не дождаться.` });
  }
  return <Advice lines={lines} />;
}


/** Сколько это в деньгах: номинал ноги, маржа при выбранном плече и хватит ли
 * свободной маржи на каждой бирже. Количество задаётся в монетах, а думают о
 * позиции в USDT — без подсказки 1000 монет по 0.07 и по 7 выглядят одинаково. */
function QtyHint({
  qty,
  parts,
  quote,
  leverage,
  opening,
  exchanges,
}: {
  qty: string;
  parts: string;
  quote: SpreadQuote | null;
  leverage: string;
  opening: boolean;
  exchanges: string[];
}) {
  // Свободная маржа меняется медленно, а капитал бэкенд и так кэширует
  const cap = usePolling<CapitalReport>(() => api.capital(), 15000, []);
  const amount = parseFloat(qty);
  if (!quote || !Number.isFinite(amount) || amount <= 0) return null;
  const marks = [quote.legs.a.markPrice, quote.legs.b.markPrice].map(parseFloat).filter((x) => x > 0);
  if (marks.length === 0) return null;
  const price = marks.reduce((s, x) => s + x, 0) / marks.length;
  const notional = amount * price;
  const lev = parseFloat(leverage) || 1;
  const margin = notional / lev;
  const count = parseInt(parts, 10);
  const short = opening
    ? exchanges
        .map((ex) => ({ ex, free: cap.data?.venues.find((v) => v.exchange === ex)?.available }))
        .filter((x) => x.free != null && parseFloat(x.free) < margin)
    : [];

  return (
    <div className="text-[11px] text-text-faint mt-1 leading-relaxed num">
      <div>
        нога ≈ <span className="text-text">{n(String(notional), 2)} USDT</span>
        {count > 1 && <> · часть ≈ {n(String(notional / count), 2)}</>}
        <span> по {n(String(price), price < 1 ? 6 : price < 100 ? 4 : 2)}</span>
      </div>
      {opening && (
        <div>
          маржа при {lev}× ≈ <span className="text-text">{n(String(margin), 2)} USDT</span> на ногу · обе ≈{" "}
          {n(String(margin * 2), 2)}
        </div>
      )}
      {opening && cap.data && (
        <div>
          свободно:{" "}
          {exchanges.map((ex, i) => {
            const free = cap.data!.venues.find((v) => v.exchange === ex)?.available;
            const lack = free != null && parseFloat(free) < margin;
            return (
              <span key={ex}>
                {i > 0 && " · "}
                {exLabel(ex)} <span className={lack ? "text-down" : "text-text-dim"}>{free == null ? "—" : n(free, 2)}</span>
              </span>
            );
          })}
          {short.length > 0 && (
            <div className="text-down">
              не хватит маржи на {short.map((x) => exLabel(x.ex)).join(" и ")} — уменьшите объём или поднимите плечо
            </div>
          )}
        </div>
      )}
    </div>
  );
}
