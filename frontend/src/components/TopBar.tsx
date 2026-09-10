import { useEffect, useState } from "react";
import { api, type ExchangeInfo, type StreamStatus, type SymbolInfo } from "../lib/api";

interface Props {
  symbol: string;
  onSymbol: (s: string) => void;
  exchangeA: string;
  exchangeB: string;
  onExchangeA: (v: string) => void;
  onExchangeB: (v: string) => void;
  onSwap: () => void;
}

export function TopBar({
  symbol,
  onSymbol,
  exchangeA,
  exchangeB,
  onExchangeA,
  onExchangeB,
  onSwap,
}: Props) {
  const [symbols, setSymbols] = useState<SymbolInfo[]>([]);
  const [exchanges, setExchanges] = useState<ExchangeInfo[]>([]);
  const [streams, setStreams] = useState<StreamStatus[]>([]);

  useEffect(() => {
    api.exchanges().then(setExchanges).catch(() => {});
  }, []);

  useEffect(() => {
    // Список инструментов — пересечение того, что реально торгуется на обеих биржах.
    Promise.all([api.symbols(exchangeA), api.symbols(exchangeB)])
      .then(([a, b]) => {
        const bSet = new Set(b.map((x) => x.symbol));
        setSymbols(a.filter((x) => bSet.has(x.symbol)));
      })
      .catch(() => {});
  }, [exchangeA, exchangeB]);

  useEffect(() => {
    const load = () => api.streams().then(setStreams).catch(() => {});
    load();
    const t = setInterval(load, 3000);
    return () => clearInterval(t);
  }, []);

  const streamFor = (ex: string) => streams.find((s) => s.exchange === ex);

  return (
    <div className="flex items-center gap-3 border-b border-bg-border bg-bg-panel px-4 py-2">
      <div className="flex items-center gap-2 pr-3 border-r border-bg-border">
        <img src="/logo.svg" alt="" className="h-6 w-6" />
        <span className="font-semibold tracking-tight text-sm">Arbeast</span>
      </div>

      <select
        value={symbol}
        onChange={(e) => onSymbol(e.target.value)}
        className="bg-bg-raised border border-bg-border rounded px-2 py-1 text-sm num min-w-[130px]"
      >
        {symbols.length === 0 && <option value={symbol}>{symbol}</option>}
        {symbols.map((s) => (
          <option key={s.symbol} value={s.symbol}>
            {s.base}/{s.quote}
          </option>
        ))}
      </select>

      <div className="flex items-center gap-1.5 text-sm">
        <ExchangePicker
          value={exchangeA}
          exclude={exchangeB}
          exchanges={exchanges}
          status={streamFor(exchangeA)}
          onChange={onExchangeA}
        />
        <button
          onClick={onSwap}
          title="Поменять биржи местами"
          className="px-1.5 py-1 rounded hover:bg-bg-raised text-text-dim"
        >
          ⇄
        </button>
        <ExchangePicker
          value={exchangeB}
          exclude={exchangeA}
          exchanges={exchanges}
          status={streamFor(exchangeB)}
          onChange={onExchangeB}
        />
      </div>

      <div className="ml-auto flex items-center gap-2 text-xs text-text-dim">
        {exchanges.map((e) => (
          <span key={e.name} className="flex items-center gap-1">
            <span
              className={`h-1.5 w-1.5 rounded-full ${e.hasCredentials ? "bg-up" : "bg-text-faint"}`}
            />
            {e.name} {e.hasCredentials ? "" : "(нет ключей)"}
          </span>
        ))}
      </div>
    </div>
  );
}

function ExchangePicker({
  value,
  exclude,
  exchanges,
  status,
  onChange,
}: {
  value: string;
  exclude: string;
  exchanges: ExchangeInfo[];
  status?: StreamStatus;
  onChange: (v: string) => void;
}) {
  const info = exchanges.find((e) => e.name === value);
  const connected = status?.connected;
  const options = exchanges.length ? exchanges : [{ name: value } as ExchangeInfo];

  return (
    <span className="flex items-center gap-1.5 rounded bg-bg-raised border border-bg-border pl-2 py-1">
      <span
        className={`h-1.5 w-1.5 rounded-full shrink-0 ${
          connected ? "bg-up" : status?.supported ? "bg-down" : "bg-text-faint"
        }`}
        title={connected ? "стрим подключён" : status?.lastError || "нет стрима"}
      />
      <select
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="bg-transparent capitalize outline-none pr-1"
      >
        {options.map((e) => (
          <option key={e.name} value={e.name} disabled={e.name === exclude}>
            {e.name}
          </option>
        ))}
      </select>
      {info?.readOnly && (
        <span
          className="text-[10px] text-accent bg-accent/15 rounded px-1 mr-1.5 shrink-0"
          title="площадка только для данных: торгового API нет, ногой позиции быть не может"
        >
          данные
        </span>
      )}
    </span>
  );
}
