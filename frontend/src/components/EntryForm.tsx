import { useState } from "react";
import { useEffect } from "react";
import {
  api,
  ApiError,
  type ExchangeInfo,
  type FundingFarmRow,
  type Guard,
  type Job,
  type OrderStyle,
  type SpreadDirection,
  type SpreadPosition,
  type SpreadQuote,
} from "../lib/api";
import { n, pct, signColor, decimalInput, exLabel, defaultFirstLeg } from "../lib/format";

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
  const planSide = planDirection ? quote?.sides.find((s) => s.direction === planDirection) ?? null : null;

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
        direction: mode === "open" ? planDirection : null,
        intervalSec: Number(intervalSec) || 0,
        orderStyle,
        firstLeg: orderStyle === "MAKER" ? null : firstLeg,
        maxSlippagePct,
        leverage: leverage ? Number(leverage) : null,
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
        </div>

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
          {feeHint && (
            <p className="text-[11px] text-text-faint mt-1">
              комиссия круга сейчас {Number(feeHint.feePct).toFixed(3)}% — триггер ниже неё
              будет убыточным даже при мгновенном закрытии
            </p>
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
