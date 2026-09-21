import { useEffect, useState } from "react";
import {
  api,
  ApiError,
  type Hunter,
  type OrderStyle,
  type HuntHistory,
  type HuntRound,
  type NetworkState,
  type UniverseFilter,
} from "../lib/api";
import {
  DEFAULT_MIN_VOLUME_K,
  DEFAULT_UNIVERSE_FILTER,
  DEFAULT_UNIVERSE_LIMIT,
  UNIVERSE_FILTERS,
  parseSymbols,
  volumeFloorUsd,
} from "../lib/universe";
import { usePolling } from "../hooks/usePolling";
import { n, pct, signColor, fmtTime, exLabel, decimalInput, dur, defaultFirstLeg } from "../lib/format";

interface Props {
  exchangeA: string;
  exchangeB: string;
  tradeable: boolean;
  onPickSymbol: (symbol: string) => void;
}

// Готовые пороги «дёрганости» пары. По данным 19.09.2026: у половины рынка
// самый большой 15-минутный ход за сутки ниже 1.5%, у GUSDT 2.3%, у AKEUSDT 8%.
const MOVE_PRESETS = [
  { value: "1.5", label: "1.5%", hint: "только спокойные пары — половина рынка" },
  { value: "3", label: "3%", hint: "по умолчанию" },
  { value: "5", label: "5%", hint: "пропускает почти всё, кроме совсем диких" },
  { value: "10", label: "10%", hint: "фильтр почти не мешает" },
  { value: "0", label: "выкл", hint: "без ограничения — как было до 18.09" },
];

const STYLE_LABEL: Record<OrderStyle, string> = {
  IOC: "лимит IOC",
  MARKET: "по рынку",
  MAKER: "мейкер",
};

export function HunterPanel({ exchangeA, exchangeB, tradeable, onPickSymbol }: Props) {
  const list = usePolling<Hunter[]>(() => api.listHunters(), 2000, [], tradeable);
  const hunters = list.data ?? [];
  const active = hunters.find((s) => s.status === "HUNTING");
  const last = hunters[0];

  if (!tradeable) {
    return (
      <div className="p-6 text-sm text-text-faint text-center">
        Охотник торгует сам — для этого нужны две площадки с торговым API.
      </div>
    );
  }

  return (
    <div className="flex flex-col">
      {active ? (
        <Hunting hunter={active} onPickSymbol={onPickSymbol} onStopped={() => {}} />
      ) : (
        <>
          {last && last.status === "FAILED" && last.error && (
            <div className="mx-3 mt-3 text-xs text-down border border-down/40 bg-down/10 rounded px-3 py-2">
              прошлый запуск остановлен: {last.error}
            </div>
          )}
          <HunterForm exchangeA={exchangeA} exchangeB={exchangeB} />
        </>
      )}

      <History onPickSymbol={onPickSymbol} />
    </div>
  );
}

/* ----------------------------- история охоты ----------------------------- */

/** Что охотник сделал и сколько это принесло.
 *
 * Читается из журнала на диске, а не из памяти процесса: состояние охотника
 * умирает вместе с бэкендом, и первую же охоту мы так и потеряли.
 */
function History({ onPickSymbol }: { onPickSymbol: (s: string) => void }) {
  const hist = usePolling<HuntHistory>(() => api.hunterHistory(100), 5000, []);
  const data = hist.data;

  if (!data || data.summary.rounds + data.paperSummary.rounds === 0) {
    return (
      <div className="px-3 py-4 border-t border-bg-border text-xs text-text-faint">
        {hist.error ?? "История охоты пуста — охотник ещё не делал входов."}
      </div>
    );
  }

  const s = data.summary;
  const paper = data.paperSummary;
  const net = parseFloat(s.netUsdt);
  const paperNet = parseFloat(paper.netUsdt);
  const otherFees = Object.entries(s.commissions).filter(([a]) => a !== "USDT");

  return (
    <div className="border-t border-bg-border">
      <div className="px-3 py-2.5 flex items-center gap-5 flex-wrap border-b border-bg-border">
        <div>
          <div className="text-[11px] text-text-faint uppercase tracking-wide">
            итог всех кругов
          </div>
          <div className={`num text-xl ${net >= 0 ? "text-up" : "text-down"}`}>
            {net >= 0 ? "+" : ""}
            {n(s.netUsdt, 2)} USDT
          </div>
          {/* Комиссию в токене биржи нельзя сложить с USDT без курса, поэтому
              она стоит отдельной строкой, а не внутри итога. */}
          {otherFees.length > 0 && (
            <div className="text-[11px] text-text-faint">
              плюс комиссии{" "}
              {otherFees.map(([a, v]) => `${n(v, 3)} ${a}`).join(", ")}
            </div>
          )}
        </div>

        <div className="text-xs leading-relaxed">
          <div className="text-text-faint">
            кругов <span className="num text-text">{s.rounds}</span> · закрыто{" "}
            <span className="num text-text">{s.closed}</span>
            {s.unfilled > 0 && (
              <>
                {" "}
                · вход не состоялся <span className="num text-text">{s.unfilled}</span>
              </>
            )}
          </div>
          <div className="text-text-faint">
            в плюс <span className="num text-up">{s.wins}</span> · в минус{" "}
            <span className="num text-down">{s.losses}</span> ·{" "}
            <span className="num text-text">{pct(s.winRatePct, 0)}</span> удачных
          </div>
        </div>

        <div className="text-xs leading-relaxed text-text-faint">
          <div>
            лучший <span className={`num ${signColor(s.bestUsdt)}`}>{n(s.bestUsdt, 2)}</span> ·
            худший <span className={`num ${signColor(s.worstUsdt)}`}>{n(s.worstUsdt, 2)}</span>
          </div>
          <div>
            в позиции в среднем <span className="num text-text">{dur(s.avgDurationSec)}</span>
          </div>
        </div>

        {/* Итог следопыта стоит отдельно и не складывается с настоящим: это
            расчёт, а не деньги. */}
        {paper.rounds > 0 && (
          <div className="text-xs leading-relaxed border-l border-bg-border pl-4">
            <div className="text-[11px] text-accent uppercase tracking-wide">следопыт</div>
            <div>
              <span className={`num ${paperNet >= 0 ? "text-up" : "text-down"}`}>
                {paperNet >= 0 ? "+" : ""}
                {n(paper.netUsdt, 2)} USDT
              </span>
              <span className="text-text-faint"> вхолостую</span>
            </div>
            <div className="text-text-faint">
              кругов <span className="num text-text-dim">{paper.rounds}</span> ·{" "}
              <span className="num text-text-dim">{pct(paper.winRatePct, 0)}</span> удачных
            </div>
          </div>
        )}
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead>
            <tr className="text-text-faint text-left border-b border-bg-border">
              <th className="font-normal px-3 py-1.5">Вход</th>
              <th className="font-normal py-1.5">Пара</th>
              <th className="font-normal py-1.5">Направление</th>
              <th className="font-normal py-1.5 text-right">Объём</th>
              <th
                className="font-normal py-1.5 text-right"
                title="за круг: за вычетом комиссий и обратного перехода через спред"
              >
                Спред входа
              </th>
              <th className="font-normal py-1.5 text-right">В позиции</th>
              <th className="font-normal py-1.5">Чем кончилось</th>
              <th className="font-normal py-1.5 text-right px-3">Итог</th>
            </tr>
          </thead>
          <tbody>
            {data.rounds.map((r) => (
              <Row key={r.id} round={r} onPickSymbol={onPickSymbol} />
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Row({
  round: r,
  onPickSymbol,
}: {
  round: HuntRound;
  onPickSymbol: (s: string) => void;
}) {
  const open = !r.isClosed;
  return (
    <tr className="border-b border-bg-border/50 hover:bg-bg-raised/40">
      <td className="px-3 py-1.5 num text-text-faint">{fmtTime(r.entryTs * 1000)}</td>
      <td className="py-1.5">
        <button onClick={() => onPickSymbol(r.symbol)} className="hover:text-accent">
          {r.symbol}
        </button>
        {r.dry && (
          <span
            className="ml-1.5 text-[10px] text-accent border border-accent/40 rounded px-1"
            title="круг следопыта: посчитан, ордеров не было"
          >
            вхолостую
          </span>
        )}
      </td>
      <td className="py-1.5 text-text-dim">
        {exLabel(r.longExchange)} → {exLabel(r.shortExchange)}
      </td>
      <td className="py-1.5 num text-right">{n(r.qty, 4)}</td>
      {/* У кругов, записанных до появления метрики круга, её нет — показываем
          нетто и помечаем, чтобы цифры разных эпох не сравнивали вслепую. */}
      <td className={`py-1.5 num text-right ${signColor(r.entryRoundPct ?? r.entryNetPct)}`}>
        {pct(r.entryRoundPct ?? r.entryNetPct, 3)}
        {r.entryRoundPct === null && <span className="text-text-faint"> нетто</span>}
      </td>
      <td className="py-1.5 num text-right text-text-dim">
        {open ? <span className="text-accent">идёт</span> : dur(r.durationSec)}
      </td>
      <td className="py-1.5 text-text-faint max-w-[22rem] truncate" title={r.exitReason ?? ""}>
        {open ? "в позиции" : r.exitReason ?? "—"}
      </td>
      <td className="py-1.5 px-3 text-right">
        {r.netUsdt === null ? (
          <span className="text-text-faint">—</span>
        ) : (
          <span className={`num font-medium ${signColor(r.netUsdt)}`}>
            {parseFloat(r.netUsdt) >= 0 ? "+" : ""}
            {n(r.netUsdt, 2)}
          </span>
        )}
      </td>
    </tr>
  );
}

/* ------------------------------- охота идёт ------------------------------- */

function Hunting({
  hunter,
  onPickSymbol,
  onStopped,
}: {
  hunter: Hunter;
  onPickSymbol: (s: string) => void;
  onStopped: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [move, setMove] = useState(hunter.maxMove15mPct);
  const [round, setRound] = useState(hunter.minRoundPct);
  const [tuneError, setTuneError] = useState<string | null>(null);
  const skips = Object.entries(hunter.skips ?? {});

  async function tune(body: { minRoundPct?: string; maxMove15mPct?: string }) {
    setTuneError(null);
    try {
      await api.tuneHunter(hunter.id, body);
    } catch (e) {
      setTuneError(e instanceof ApiError ? e.message : "не удалось изменить");
    }
  }

  async function stop(stopGuards: boolean) {
    setBusy(true);
    await api.stopHunter(hunter.id, stopGuards).catch(() => {});
    setBusy(false);
    onStopped();
  }

  const best = hunter.bestNow;

  return (
    <div className="flex flex-col">
      <div className="px-3 py-2.5 border-b border-bg-border flex items-center gap-5 flex-wrap">
        <div>
          <div className="text-[11px] uppercase tracking-wide">
            {hunter.dryRun ? (
              <span className="text-accent">следопыт — ордеров нет</span>
            ) : (
              <span className="text-text-faint">охота идёт</span>
            )}
          </div>
          <div className="text-sm">
            за круг ≥ <span className="num text-accent">{pct(hunter.minRoundPct, 2)}</span>
            <span className="text-text-faint"> · нога </span>
            <span className="num">{n(hunter.legNotional, 0)} USDT</span>
            <span className="text-text-faint"> · </span>
            <span className="num">{hunter.leverage}x</span>
          </div>
          <div className="text-[11px] text-text-faint">
            {exLabel(hunter.exchanges[0])} ⇄ {exLabel(hunter.exchanges[1])} · до{" "}
            <span className="num">{hunter.maxPositions}</span> позиций
            {hunter.dryRun ? (
              " · маржа не занимается"
            ) : (
              <>
                {" "}
                · маржа под план{" "}
                <span className="num">{n(hunter.marginBudgetPerExchange, 0)} USDT</span> на биржу
              </>
            )}
            {hunter.maxExitCostPct && (
              <>
                {" "}
                · выход не дороже{" "}
                <span className="num">{pct(hunter.maxExitCostPct, 2)}</span>
              </>
            )}
          </div>
        </div>

        {best && (
          <div className="text-xs">
            <div className="text-text-faint uppercase tracking-wide text-[11px]">
              лучший сейчас
            </div>
            <button onClick={() => onPickSymbol(best.symbol)} className="hover:text-accent">
              {best.symbol}
            </button>{" "}
            <span className={`num ${signColor(best.roundNetPct)}`}>{pct(best.roundNetPct, 3)}</span>
            <span className="text-text-faint"> за круг · обновлено {fmtTime(hunter.scannedAt * 1000)}</span>
          </div>
        )}

        {hunter.busy.length > 0 && (
          <div className="text-xs">
            <div className="text-text-faint uppercase tracking-wide text-[11px]">занятые пары</div>
            <span className="num">{hunter.busy.join(", ")}</span>
          </div>
        )}

        {skips.length > 0 && (
          <div className="text-xs" title="сколько кандидатов отсеял каждый фильтр с начала охоты">
            <div className="text-text-faint uppercase tracking-wide text-[11px]">почему не заходит</div>
            <span className="text-text-dim">
              {skips.map(([kind, count]) => `${kind} ${count}`).join(" · ")}
            </span>
          </div>
        )}

        <div className="text-xs flex items-end gap-2" title="меняется у работающего охотника, без остановки">
          <div>
            <div className="text-text-faint uppercase tracking-wide text-[11px]">за круг ≥ %</div>
            <input
              value={round}
              onChange={(e) => setRound(decimalInput(e.target.value))}
              className="w-16 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
              inputMode="decimal"
            />
          </div>
          <div>
            <div className="text-text-faint uppercase tracking-wide text-[11px]">ход ≤ %</div>
            <input
              value={move}
              onChange={(e) => setMove(decimalInput(e.target.value))}
              className="w-16 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
              inputMode="decimal"
            />
          </div>
          <button
            onClick={() => tune({ minRoundPct: round, maxMove15mPct: move })}
            disabled={move === hunter.maxMove15mPct && round === hunter.minRoundPct}
            className="rounded border border-accent/50 text-accent px-2 py-0.5 disabled:opacity-40 hover:bg-accent/10"
          >
            применить
          </button>
          {tuneError && <span className="text-down">{tuneError}</span>}
        </div>

        <div className="ml-auto flex gap-2">
          <button
            onClick={() => stop(false)}
            disabled={busy}
            className="text-xs px-3 py-1 rounded border border-down/40 text-down hover:bg-down/10 disabled:opacity-50"
          >
            {hunter.dryRun ? "Остановить следопыта" : "Прекратить охоту"}
          </button>
          {/* Снять сторожей вместе с охотой просят редко: обычно уже набранные
              позиции должны остаться под защитой. */}
          {!hunter.dryRun && (
            <button
              onClick={() => stop(true)}
              disabled={busy}
              className="text-xs px-3 py-1 rounded border border-bg-border text-text-faint hover:text-text disabled:opacity-50"
              title="остановить и снять защиту с уже открытых позиций"
            >
              и снять защиту
            </button>
          )}
        </div>
      </div>

      {hunter.shots.length > 0 && (
        <div className="px-3 py-2 border-b border-bg-border">
          <div className="text-[11px] text-text-faint uppercase tracking-wide mb-1">
            входы ({hunter.shots.length})
          </div>
          <div className="flex flex-col gap-0.5 text-xs">
            {hunter.shots
              .slice()
              .reverse()
              .map((s) => (
                <div key={s.jobId} className="flex gap-2">
                  <span className="text-text-faint num w-16">{fmtTime(s.ts * 1000)}</span>
                  <button onClick={() => onPickSymbol(s.symbol)} className="w-24 text-left hover:text-accent">
                    {s.symbol}
                  </button>
                  <span className="num w-24">{n(s.qty, 4)}</span>
                  <span className="text-text-faint w-40">
                    {exLabel(s.longExchange)} → {exLabel(s.shortExchange)}
                  </span>
                  <span className={`num ${signColor(s.netPct)}`}>{pct(s.netPct, 3)}</span>
                  {!s.guardId && <span className="text-down">без защиты</span>}
                </div>
              ))}
          </div>
        </div>
      )}

      <div className="px-3 py-2 text-[11px] text-text-faint font-mono flex flex-col gap-0.5 max-h-40 overflow-y-auto">
        {hunter.log
          .slice()
          .reverse()
          .map((line, i) => (
            <div key={i}>{line}</div>
          ))}
      </div>
    </div>
  );
}

/* ------------------------------ настройка ------------------------------ */

function HunterForm({ exchangeA, exchangeB }: { exchangeA: string; exchangeB: string }) {
  const [minRoundPct, setMinRoundPct] = useState("0.40");
  const [margin, setMargin] = useState("100");
  const [leverage, setLeverage] = useState("3");
  const [maxLeverage, setMaxLeverage] = useState("10");
  const [maxPositions, setMaxPositions] = useState("3");
  const [orderStyle, setOrderStyle] = useState<OrderStyle>("IOC");
  const [firstLeg, setFirstLeg] = useState<string | null>(() => defaultFirstLeg(exchangeA, exchangeB));
  // Сменили биржи — порядок ног снова по умолчанию: старая нога могла
  // уйти из пары
  useEffect(() => setFirstLeg(defaultFirstLeg(exchangeA, exchangeB)), [exchangeA, exchangeB]);
  const [exitBuffer, setExitBuffer] = useState("0.2");
  const [maxMove, setMaxMove] = useState("3");
  const [maxSlippagePct, setMaxSlippagePct] = useState("0.05");
  const [dryRunChoice, setDryRun] = useState(false);
  // На боевой сети, пока торговля там не открыта (ALLOW_MAINNET), охотник —
  // только следопыт. Бэкенд откажет и сам, но флажок, который нельзя снять,
  // честнее отказа после нажатия.
  const net = usePolling<NetworkState>(() => api.network(), 10000, []);
  const onMainnet = net.data?.network === "mainnet";
  const paperOnly = onMainnet && !net.data?.mainnetTradingAllowed;
  const dryRun = paperOnly || dryRunChoice;
  const [maxExitCostPct, setMaxExitCostPct] = useState("0.10");
  const [universeFilter, setUniverseFilter] = useState<UniverseFilter>(DEFAULT_UNIVERSE_FILTER);
  const [universeLimit, setUniverseLimit] = useState(String(DEFAULT_UNIVERSE_LIMIT));
  const [manualSymbols, setManualSymbols] = useState("");
  const [minVolumeK, setMinVolumeK] = useState(DEFAULT_MIN_VOLUME_K);
  const [pinnedRaw, setPinnedRaw] = useState("");
  const [usdtOnly, setUsdtOnly] = useState(true);
  const [takeProfitUsdt, setTakeProfitUsdt] = useState("");
  const [takeProfitPct, setTakeProfitPct] = useState("0.20");
  const [stopLossUsdt, setStopLossUsdt] = useState("");
  const [stopLossPct, setStopLossPct] = useState("0.60");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Свободная маржа нужна не для красоты: охотник набирает несколько позиций
  // подряд, и нехватка вылезла бы отказом биржи посреди входа, когда одна нога
  // уже стоит в рынке.
  const balA = usePolling<Record<string, string>>(() => api.balance(exchangeA), 15000, [exchangeA]);
  const balB = usePolling<Record<string, string>>(() => api.balance(exchangeB), 15000, [exchangeB]);
  const freeA = parseFloat(balA.data?.USDT ?? "0");
  const freeB = parseFloat(balB.data?.USDT ?? "0");

  const lev = parseInt(leverage) || 1;
  const maxLev = parseInt(maxLeverage) || 1;
  const positions = parseInt(maxPositions) || 1;
  const marginNum = parseFloat(margin) || 0;

  // Маржа задаётся на позицию целиком, а ног у позиции две — по одной на бирже.
  const marginPerLeg = marginNum / 2;
  const legNotional = marginPerLeg * lev;
  const budget = marginPerLeg * positions;
  const liqMove = 100 / lev;

  const freeMin = Math.min(freeA, freeB);
  const shortOfPlan = budget > freeMin && freeMin > 0;
  const shortOfOne = marginPerLeg > freeMin && freeMin > 0;
  const levTooHigh = lev > maxLev;
  const hasExit = [takeProfitUsdt, takeProfitPct, stopLossUsdt, stopLossPct].some(
    (v) => v.trim() !== ""
  );

  async function start() {
    setError(null);
    setBusy(true);
    try {
      await api.startHunter({
        minRoundPct,
        marginPerPosition: margin,
        exchangeA,
        exchangeB,
        maxPositions: positions,
        orderStyle,
        firstLeg: orderStyle === "MAKER" ? null : firstLeg,
        exitSlippageBufferPct: exitBuffer,
        maxMove15mPct: maxMove,
        maxSlippagePct,
        universeFilter,
        universeLimit: parseInt(universeLimit) || DEFAULT_UNIVERSE_LIMIT,
        symbols: universeFilter === "manual" ? parseSymbols(manualSymbols) : null,
        minVolumeUsd: volumeFloorUsd(minVolumeK),
        pinned: parseSymbols(pinnedRaw),
        usdtOnly,
        dryRun,
        maxExitCostPct: maxExitCostPct.trim() || null,
        leverage: lev,
        maxLeverage: maxLev,
        takeProfitPct: takeProfitPct.trim() || null,
        takeProfitUsdt: takeProfitUsdt.trim() || null,
        stopLossPct: stopLossPct.trim() || null,
        stopLossUsdt: stopLossUsdt.trim() || null,
      });
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "не удалось запустить охотника");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="p-3 grid grid-cols-3 gap-3 text-sm">
      {/* ---------------------------- что ловим ---------------------------- */}
      <Block title="Что ловим">
        <Field
          label="спред за круг от, %"
          hint="за вычетом комиссий и обратного перехода через спред"
        >
          <input
            value={minRoundPct}
            onChange={(e) => setMinRoundPct(decimalInput(e.target.value))}
            className={inputCls}
            inputMode="decimal"
          />
        </Field>

        <Field
          label="выход не дороже, %"
          hint="пропускать пары с широкой книгой"
        >
          <input
            value={maxExitCostPct}
            onChange={(e) => setMaxExitCostPct(decimalInput(e.target.value))}
            placeholder="без предела"
            className={inputCls}
            inputMode="decimal"
          />
        </Field>

        {/* Охотник обходит выборку, а не весь рынок: на бою общих пар около
            400, и полный обход — это сотни запросов за проход. */}
        <Field
          label="какие пары"
          hint={UNIVERSE_FILTERS.find((f) => f.id === universeFilter)?.hint}
        >
          <div className="flex gap-2 mt-1">
            <select
              value={universeFilter}
              onChange={(e) => setUniverseFilter(e.target.value as UniverseFilter)}
              className="flex-1 bg-bg-raised border border-bg-border rounded px-2 py-1.5"
            >
              {UNIVERSE_FILTERS.map((f) => (
                <option key={f.id} value={f.id}>
                  {f.label}
                </option>
              ))}
            </select>
            {universeFilter !== "manual" && (
              <input
                value={universeLimit}
                onChange={(e) => setUniverseLimit(e.target.value.replace(/\D/g, ""))}
                title="сколько пар в выборке"
                className="w-14 bg-bg-raised border border-bg-border rounded px-2 py-1.5 num"
                inputMode="numeric"
              />
            )}
          </div>
          {universeFilter === "manual" ? (
            <input
              value={manualSymbols}
              onChange={(e) => setManualSymbols(e.target.value)}
              placeholder="BTCUSDT, ETHUSDT, SOLUSDT"
              className={inputCls}
            />
          ) : (
            <div className="flex items-center gap-2 mt-1 text-xs">
              <span className="text-text-faint">объём от $</span>
              <input
                value={minVolumeK}
                onChange={(e) => setMinVolumeK(decimalInput(e.target.value))}
                title="суточный объём на более тонкой бирже, тысяч долларов"
                className="w-16 bg-bg-raised border border-bg-border rounded px-2 py-1 num"
                inputMode="decimal"
              />
              <span className="text-text-faint">тыс</span>
              <label className="flex items-center gap-1 ml-auto text-text-dim" title="без BTCUSD1 и других котировок">
                <input type="checkbox" checked={usdtOnly} onChange={(e) => setUsdtOnly(e.target.checked)} />
                только USDT
              </label>
            </div>
          )}
        </Field>

        <Field label="закрепить пары" hint="всегда в скане сверх выборки, без порога объёма">
          <input
            value={pinnedRaw}
            onChange={(e) => setPinnedRaw(e.target.value)}
            placeholder="REZ, ON, LSK"
            className={inputCls}
          />
        </Field>

        <div className="mt-2">
          <div className="text-[11px] text-text-faint mb-1">как заходим</div>
          <div className="grid grid-cols-3 gap-1 text-xs">
            {(["IOC", "MARKET", "MAKER"] as OrderStyle[]).map((s) => (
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
        </div>

        {orderStyle !== "MAKER" && (
          <div className="mt-2">
            <div className="text-[11px] text-text-faint mb-1">очерёдность ног</div>
            <div className="grid grid-cols-3 gap-1 text-xs">
              {[null, exchangeA, exchangeB].map((leg) => (
                <button
                  key={leg ?? "both"}
                  onClick={() => setFirstLeg(leg)}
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
            {firstLeg && (
              <div className="text-[11px] text-text-faint mt-1 leading-relaxed">
                {orderStyle === "IOC" ? "IOC" : "Рыночный"} на {exLabel(firstLeg)}, вторая нога — по
                рынку на исполненный объём. Промах ничего не стоит, но до хеджа позиция открыта с
                одной стороны.
              </div>
            )}
          </div>
        )}

        <div className="grid grid-cols-2 gap-2 mt-2 first:mt-0 [&>*]:mt-0">
          <Field label="запас на выход, %" hint="сверх комиссий и спреда">
            <input
              value={exitBuffer}
              onChange={(e) => setExitBuffer(decimalInput(e.target.value))}
              title="тейк ниже стоимости выхода плюс этот запас — в пару не заходим: выход исполняется хуже стакана"
              className={inputCls}
              inputMode="decimal"
            />
          </Field>
          <Field label="ход за 15 мин, не больше %" hint="0 — не фильтровать">
            <input
              value={maxMove}
              onChange={(e) => setMaxMove(decimalInput(e.target.value))}
              title="самый большой 15-минутный ход пары за сутки; на дёрганых парах выход дороже спреда"
              className={inputCls}
              inputMode="decimal"
            />
            <div className="grid grid-cols-5 gap-1 mt-1 text-[11px]">
              {MOVE_PRESETS.map((p) => (
                <button
                  key={p.value}
                  onClick={() => setMaxMove(p.value)}
                  title={p.hint}
                  className={`rounded border px-1 py-0.5 num ${
                    maxMove === p.value
                      ? "border-accent text-accent"
                      : "border-bg-border text-text-dim hover:text-text"
                  }`}
                >
                  {p.label}
                </button>
              ))}
            </div>
          </Field>
        </div>

        {orderStyle === "IOC" && (
          <Field label="допуск к цене, %">
            <input
              value={maxSlippagePct}
              onChange={(e) => setMaxSlippagePct(decimalInput(e.target.value))}
              className={inputCls}
              inputMode="decimal"
            />
          </Field>
        )}

        <div className="text-[11px] text-text-faint mt-2 leading-relaxed">
          {exLabel(exchangeA)} ⇄ {exLabel(exchangeB)}, выборка общих пар по фильтру. Пары,
          где цены расходятся больше чем на 5%, — разные контракты, в них не входим. Спред живёт секунды,
          поэтому порог проверяется ещё раз в момент постановки ордеров.
        </div>
        {/* Стоимость выхода уже вычтена из метрики круга. Ограничение нужно не
            ради арифметики, а потому что на широкой книге хуже всего известна
            именно цена выхода. */}
        <div className="text-[11px] text-text-faint mt-1.5 leading-relaxed">
          На широкой книге цена выхода известна хуже всего — там позиция и уходит в
          стоп через секунды после входа.
        </div>
      </Block>

      {/* ------------------------ размер и плечо ------------------------ */}
      <Block title="Размер и риск">
        <Field label="маржа на позицию, USDT" hint="своих денег под обе ноги вместе">
          <input
            value={margin}
            onChange={(e) => setMargin(decimalInput(e.target.value))}
            className={inputCls}
            inputMode="decimal"
          />
        </Field>

        <div className="grid grid-cols-2 gap-2 mt-2 first:mt-0 [&>*]:mt-0">
          <Field label="плечо">
            <input
              value={leverage}
              onChange={(e) => setLeverage(e.target.value.replace(/\D/g, ""))}
              className={`${inputCls} ${levTooHigh ? "border-down" : ""}`}
              inputMode="numeric"
            />
          </Field>
          <Field label="потолок плеча">
            <input
              value={maxLeverage}
              onChange={(e) => setMaxLeverage(e.target.value.replace(/\D/g, ""))}
              className={inputCls}
              inputMode="numeric"
            />
          </Field>
        </div>

        <Field label="максимум позиций">
          <input
            value={maxPositions}
            onChange={(e) => setMaxPositions(e.target.value.replace(/\D/g, ""))}
            className={inputCls}
            inputMode="numeric"
          />
        </Field>

        <div className="text-[11px] mt-2 leading-relaxed text-text-faint border-t border-bg-border pt-2">
          <div>
            нога <span className="num text-text">{n(legNotional, 0)} USDT</span> номинала, из них{" "}
            <span className="num text-text">{n(marginPerLeg, 0)}</span> своих
          </div>
          <div>
            под весь план <span className="num text-text">{n(budget, 0)} USDT</span> на каждой
            бирже · свободно{" "}
            <span className={`num ${shortOfPlan ? "text-down" : "text-text"}`}>
              {n(freeA, 0)}
            </span>{" "}
            и <span className={`num ${shortOfPlan ? "text-down" : "text-text"}`}>{n(freeB, 0)}</span>
          </div>
          {/* Главная опасность парной позиции не в направлении рынка, а в том,
              что ноги стоят на разных счетах и не спасают друг друга. */}
          <div className="mt-1">
            ликвидация ноги примерно при движении{" "}
            <span className={`num ${liqMove < 15 ? "text-down" : "text-accent"}`}>
              {n(liqMove, 0)}%
            </span>{" "}
            — прибыль второй ноги в этот момент лежит на другой бирже и не помогает
          </div>
        </div>
      </Block>

      {/* ---------------------------- сторожок ---------------------------- */}
      <Block title="Сторожок на каждую позицию">
        <div className="grid grid-cols-2 gap-2 mt-2 first:mt-0 [&>*]:mt-0">
          <Field label="тейк, %">
            <input
              value={takeProfitPct}
              onChange={(e) => setTakeProfitPct(decimalInput(e.target.value))}
              className={inputCls}
              inputMode="decimal"
            />
          </Field>
          <Field label="тейк, USDT">
            <input
              value={takeProfitUsdt}
              onChange={(e) => setTakeProfitUsdt(decimalInput(e.target.value))}
              placeholder="—"
              className={inputCls}
              inputMode="decimal"
            />
          </Field>
          <Field label="стоп, %">
            <input
              value={stopLossPct}
              onChange={(e) => setStopLossPct(decimalInput(e.target.value))}
              className={inputCls}
              inputMode="decimal"
            />
          </Field>
          <Field label="стоп, USDT">
            <input
              value={stopLossUsdt}
              onChange={(e) => setStopLossUsdt(decimalInput(e.target.value))}
              placeholder="—"
              className={inputCls}
              inputMode="decimal"
            />
          </Field>
        </div>

        <div className="text-[11px] text-text-faint mt-2 leading-relaxed">
          Пороги считаются по тому, что реально даст закрытие по стакану с комиссиями, —
          не по марк-цене. Стоп проверяется раньше тейка. Заполнить достаточно любое поле,
          заданные работают вместе.
        </div>

        {/* Про это молчать нельзя: биржевой стоп пережил бы перезапуск, этот — нет. */}
        <div className="text-[11px] text-accent mt-2 leading-relaxed">
          Сторож живёт в этом процессе, а не на бирже. Перезапуск бэкенда снимает защиту со
          всех позиций.
        </div>
      </Block>

      {/* ----------------------------- запуск ----------------------------- */}
      <div className="col-span-3 flex items-center gap-3 flex-wrap border-t border-bg-border pt-3">
        <label className="flex items-center gap-2 text-xs cursor-pointer select-none">
          <input
            type="checkbox"
            checked={dryRun}
            disabled={paperOnly}
            onChange={(e) => setDryRun(e.target.checked)}
            className="accent-accent disabled:opacity-60"
          />
          <span className={dryRun ? "text-accent" : "text-text-dim"}>
            следопыт — считать, но не торговать
            {paperOnly && <span className="text-down"> · торговля на боевой сети закрыта</span>}
          </span>
        </label>

        <button
          onClick={start}
          disabled={busy || !hasExit || levTooHigh || (!dryRun && shortOfOne)}
          className={`text-sm px-4 py-1.5 rounded border disabled:opacity-40 ${
            dryRun
              ? "border-accent/50 text-accent hover:bg-accent/10"
              : "border-up/50 text-up hover:bg-up/10"
          }`}
        >
          {busy ? "запускаю…" : dryRun ? "Пустить следопыта" : "Начать охоту"}
        </button>

        {dryRun && (
          <span className="text-[11px] text-text-faint max-w-md leading-relaxed">
            Ордеров не будет. Круги пишутся в журнал отдельным итогом — так можно
            проверить порог и характер, ничего не заплатив за проверку.
          </span>
        )}

        {!hasExit && (
          <span className="text-xs text-down">
            задайте хотя бы один порог выхода — иначе позиции набирались бы без плана закрытия
          </span>
        )}
        {levTooHigh && (
          <span className="text-xs text-down">
            плечо {lev}x выше собственного потолка {maxLev}x
          </span>
        )}
        {!dryRun && shortOfOne && (
          <span className="text-xs text-down">
            свободной маржи меньше, чем нужно на одну ногу ({n(marginPerLeg, 0)} USDT)
          </span>
        )}
        {!dryRun && !shortOfOne && shortOfPlan && (
          <span className="text-xs text-accent">
            маржи хватит на {Math.floor(freeMin / marginPerLeg)} позиций из {positions}
          </span>
        )}
        {error && <span className="text-xs text-down">{error}</span>}
      </div>
    </div>
  );
}

const inputCls = "w-full bg-bg-raised border border-bg-border rounded px-2 py-1.5 num mt-1";

function Block({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="border border-bg-border rounded p-3">
      <div className="text-[11px] uppercase tracking-wide text-text-faint mb-2">{title}</div>
      {children}
    </div>
  );
}

function Field({
  label,
  hint,
  children,
}: {
  label: string;
  hint?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="mt-2 first:mt-0">
      <label className="text-[11px] text-text-faint">
        {label}
        {hint && <span className="text-text-faint/70"> — {hint}</span>}
      </label>
      {children}
    </div>
  );
}
