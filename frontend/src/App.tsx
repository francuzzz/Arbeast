import { useEffect, useState } from "react";
import { api, type ExchangeInfo, type FundingFarmRow, type Guard, type Job, type SpreadQuote, type DepthResponse, type SpreadPosition, type OpenOrder } from "./lib/api";
import { usePolling } from "./hooks/usePolling";
import { TopBar } from "./components/TopBar";
import { SpreadTable } from "./components/SpreadTable";
import { SpreadChart } from "./components/SpreadChart";
import { OrderBooks } from "./components/OrderBooks";
import { EntryForm } from "./components/EntryForm";
import { BottomPanel } from "./components/BottomPanel";
import { TokenGate } from "./components/TokenGate";

// Триггер для входа в фарм: текущий спред входа с допуском на движение цены.
// Зайдём по нему или лучше, но не ждать же, пока спред станет ровно таким.
const FARM_TRIGGER_SLACK_PCT = 0.02;

function farmTrigger(entrySpreadPct: string): string {
  const value = Math.floor((parseFloat(entrySpreadPct) - FARM_TRIGGER_SLACK_PCT) * 1000) / 1000;
  return value.toFixed(3);
}

export default function App() {
  const [symbol, setSymbol] = useState("BTCUSDT");
  const [exchangeA, setExchangeA] = useState("binance");
  const [exchangeB, setExchangeB] = useState("aster");
  const [triggerPct, setTriggerPct] = useState("0.06");
  const [jobs, setJobs] = useState<Job[]>([]);
  const [guards, setGuards] = useState<Guard[]>([]);
  const [venues, setVenues] = useState<ExchangeInfo[]>([]);
  const [needsToken, setNeedsToken] = useState(false);
  // План фарма фандинга, открытый из вкладки «Фандинг». Действует, пока в
  // терминале та же пара: выбрали другую — план к ней отношения не имеет.
  const [farmPlan, setFarmPlan] = useState<FundingFarmRow | null>(null);
  const activeFarmPlan = farmPlan && farmPlan.symbol === symbol ? farmPlan : null;

  function openFarm(row: FundingFarmRow) {
    setSymbol(row.symbol);
    setFarmPlan(row);
    if (row.entrySpreadPct !== null) setTriggerPct(farmTrigger(row.entrySpreadPct));
  }

  useEffect(() => {
    api
      .exchanges()
      .then((list) => {
        setVenues(list);
        setNeedsToken(false);
      })
      // 401 означает, что секрет не задан или не подошёл — просим его явно,
      // иначе интерфейс просто молча сыпет ошибками на каждом опросе.
      .catch((e) => setNeedsToken(e?.status === 401));
  }, [needsToken]);

  // У неторговой площадки нет ни счёта, ни позиций — спрашивать их бессмысленно.
  // Без этой проверки интерфейс сыпал 502-ми на каждом опросе.
  // Пока список площадок не загружен, приватные опросы не начинаем: иначе
  // первые запросы успевают уйти на неторговую площадку и вернуть 502.
  const venuesLoaded = venues.length > 0;
  const isReadOnly = (name: string) => venues.some((v) => v.name === name && v.readOnly);
  const readOnlyA = isReadOnly(exchangeA);
  const readOnlyB = isReadOnly(exchangeB);
  const tradeable = venuesLoaded && !readOnlyA && !readOnlyB;

  const quotePoll = usePolling<SpreadQuote>(
    () => api.spreadQuote({ symbol, a: exchangeA, b: exchangeB }),
    600,
    [symbol, exchangeA, exchangeB]
  );

  const depthA = usePolling<DepthResponse>(() => api.depth(exchangeA, symbol, 12), 700, [exchangeA, symbol]);
  const depthB = usePolling<DepthResponse>(() => api.depth(exchangeB, symbol, 12), 700, [exchangeB, symbol]);

  // Свои открытые ордера — реже, чем стакан: это не то, что должно моргать раз в 700мс.
  const ordersA = usePolling<OpenOrder[]>(
    () => api.openOrders(exchangeA, symbol),
    1500,
    [exchangeA, symbol],
    venuesLoaded && !readOnlyA
  );
  const ordersB = usePolling<OpenOrder[]>(
    () => api.openOrders(exchangeB, symbol),
    1500,
    [exchangeB, symbol],
    venuesLoaded && !readOnlyB
  );

  const positionPoll = usePolling<SpreadPosition>(
    () => api.spreadPosition({ symbol, a: exchangeA, b: exchangeB }),
    2500,
    [symbol, exchangeA, exchangeB],
    tradeable
  );

  async function refreshJobs() {
    const [jobsData, guardsData] = await Promise.all([
      api.listJobs().catch(() => []),
      api.listGuards().catch(() => []),
    ]);
    setJobs(jobsData);
    setGuards(guardsData);
  }

  useEffect(() => {
    refreshJobs();
    const t = setInterval(refreshJobs, 1500);
    return () => clearInterval(t);
  }, []);

  function swapExchanges() {
    setExchangeA(exchangeB);
    setExchangeB(exchangeA);
  }

  if (needsToken) return <TokenGate onDone={() => setNeedsToken(false)} />;

  return (
    <div className="min-h-screen flex flex-col">
      <TopBar
        symbol={symbol}
        onSymbol={setSymbol}
        exchangeA={exchangeA}
        exchangeB={exchangeB}
        onExchangeA={setExchangeA}
        onExchangeB={setExchangeB}
        onSwap={swapExchanges}
      />

      <div className="flex-1 p-3 flex flex-col gap-3">
        <SpreadTable quote={quotePoll.data} />

        <div className="grid grid-cols-[1fr_1fr_320px] gap-3 flex-1 min-h-0">
          <div className="min-h-[280px]">
            <SpreadChart symbol={symbol} exchangeA={exchangeA} exchangeB={exchangeB} />
          </div>
          <OrderBooks
            symbol={symbol}
            exchangeA={exchangeA}
            exchangeB={exchangeB}
            bookA={depthA.data}
            bookB={depthB.data}
            ownOrdersA={ordersA.data}
            ownOrdersB={ordersB.data}
          />
          <EntryForm
            symbol={symbol}
            exchangeA={exchangeA}
            exchangeB={exchangeB}
            quote={quotePoll.data}
            position={positionPoll.data}
            triggerPct={triggerPct}
            onTriggerChange={setTriggerPct}
            farmPlan={activeFarmPlan}
            onClearFarmPlan={() => setFarmPlan(null)}
            onStarted={(job) => {
              setJobs((prev) => [job, ...prev]);
              refreshJobs();
            }}
            onGuardStarted={(guard) => {
              setGuards((prev) => [guard, ...prev]);
              refreshJobs();
            }}
          />
        </div>

        <BottomPanel
          tradeable={tradeable}
          jobs={jobs}
          guards={guards}
          onJobsChanged={refreshJobs}
          exchangeA={exchangeA}
          exchangeB={exchangeB}
          onPickSymbol={setSymbol}
          onOpenFarm={openFarm}
          symbol={symbol}
        />
      </div>

      {(quotePoll.error || (tradeable && positionPoll.error)) && (
        <div className="fixed bottom-3 right-3 max-w-sm text-xs bg-down/10 border border-down/40 text-down rounded px-3 py-2">
          {quotePoll.error || positionPoll.error}
        </div>
      )}
    </div>
  );
}
