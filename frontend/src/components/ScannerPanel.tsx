import { useEffect, useRef, useState } from "react";
import {
  api,
  type AlertHit,
  type ExchangeInfo,
  type ScanRow,
  type SpreadAlert,
  type UniverseFilter,
  type UniverseParams,
  type UniverseSelection,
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
import { n, pct, signColor, fmtTime, exLabel, decimalInput } from "../lib/format";

interface Props {
  exchangeA: string;
  exchangeB: string;
  onPick: (symbol: string) => void;
}

const NOTIONAL_PRESETS = ["50", "100", "250", "500"];

export function ScannerPanel({ exchangeA, exchangeB, onPick }: Props) {
  const [notional, setNotional] = useState("100");
  const [refVenue, setRefVenue] = useState("");
  const [venues, setVenues] = useState<ExchangeInfo[]>([]);

  useEffect(() => {
    api
      .exchanges()
      .then((list) => {
        setVenues(list);
        // По умолчанию сравниваем с площадкой, которая не участвует в паре.
        // Пока площадок всего две, такой не находится и колонки просто нет.
        const spare = list.find((v) => v.name !== exchangeA && v.name !== exchangeB);
        if (spare) setRefVenue((cur) => cur || spare.name);
      })
      .catch(() => {});
  }, [exchangeA, exchangeB]);
  const [minRoundPct, setMinRoundPct] = useState("0.05");
  const [alerts, setAlerts] = useState<SpreadAlert[]>([]);

  const refCandidates = venues.filter((v) => v.name !== exchangeA && v.name !== exchangeB);

  // Какие пары сканировать. На боевой сети общих пар около 400, и скан всех
  // разом довёл Aster до 429 — поэтому всегда выборка, по умолчанию 30 пар.
  const [filter, setFilter] = useState<UniverseFilter>(DEFAULT_UNIVERSE_FILTER);
  const [limit, setLimit] = useState(String(DEFAULT_UNIVERSE_LIMIT));
  const [manual, setManual] = useState("");
  const [minVolumeK, setMinVolumeK] = useState(DEFAULT_MIN_VOLUME_K);
  const [pinnedRaw, setPinnedRaw] = useState("");
  const [usdtOnly, setUsdtOnly] = useState(true);
  const pinned = parseSymbols(pinnedRaw);
  const universeParams: UniverseParams = {
    filter,
    limit: parseInt(limit) || DEFAULT_UNIVERSE_LIMIT,
    symbols: filter === "manual" ? parseSymbols(manual) : undefined,
    minVolumeUsd: volumeFloorUsd(minVolumeK),
    pinned,
    usdtOnly,
  };
  const universeKey = [
    filter,
    universeParams.limit,
    filter === "manual" ? manual : "",
    universeParams.minVolumeUsd,
    pinned.join(","),
    usdtOnly,
  ].join("|");

  const scan = usePolling<ScanRow[]>(
    () => api.scan({ a: exchangeA, b: exchangeB, notional, ref: refVenue || undefined, universe: universeParams }),
    2000,
    [exchangeA, exchangeB, notional, refVenue, universeKey]
  );
  // Счётчики выборки меняются медленно — массовые данные на бэкенде живут минуту
  const selection = usePolling<UniverseSelection>(
    () => api.universe({ a: exchangeA, b: exchangeB, ...universeParams }),
    30000,
    [exchangeA, exchangeB, universeKey]
  );
  const activeFilter = UNIVERSE_FILTERS.find((f) => f.id === filter);

  async function refreshAlerts() {
    setAlerts(await api.listAlerts().catch(() => []));
  }

  useEffect(() => {
    refreshAlerts();
    const t = setInterval(refreshAlerts, 2000);
    return () => clearInterval(t);
  }, []);

  const active = alerts.find((a) => a.status === "WATCHING");
  useBrowserNotifications(alerts);

  async function toggleAlert() {
    if (active) {
      await api.stopAlert(active.id).catch(() => {});
    } else {
      await api
        .createAlert({ minRoundPct, notional, exchangeA, exchangeB })
        .catch(() => {});
      // Разрешение спрашиваем по клику — браузеры игнорируют запрос без жеста.
      if ("Notification" in window && Notification.permission === "default") {
        Notification.requestPermission();
      }
    }
    refreshAlerts();
  }

  const rows = scan.data ?? [];

  return (
    <div className="flex flex-col">
      <div className="flex items-center gap-2 px-3 py-2 border-b border-bg-border text-xs flex-wrap">
        <span className="text-[11px] text-text-faint uppercase">отбор</span>
        {UNIVERSE_FILTERS.map((f) => (
          <button
            key={f.id}
            onClick={() => setFilter(f.id)}
            title={f.hint}
            className={`px-2 py-0.5 rounded border ${
              filter === f.id
                ? "border-accent text-accent"
                : "border-bg-border text-text-dim hover:text-text"
            }`}
          >
            {f.label}
          </button>
        ))}
        {filter === "manual" ? (
          <input
            value={manual}
            onChange={(e) => setManual(e.target.value)}
            placeholder="BTCUSDT, ETHUSDT, SOLUSDT"
            className="flex-1 min-w-[16rem] bg-bg-raised border border-bg-border rounded px-2 py-1 num"
          />
        ) : (
          <span className="flex items-center gap-1.5">
            <span className="text-text-faint">по</span>
            <input
              value={limit}
              onChange={(e) => setLimit(e.target.value.replace(/\D/g, ""))}
              className="w-12 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
              inputMode="numeric"
            />
            <span className="text-text-faint">пар, объём от $</span>
            <input
              value={minVolumeK}
              onChange={(e) => setMinVolumeK(decimalInput(e.target.value))}
              title="суточный объём на более тонкой бирже, тысяч долларов"
              className="w-14 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
              inputMode="decimal"
            />
            <span className="text-text-faint">тыс</span>
            <label className="flex items-center gap-1 ml-1 text-text-dim" title="без BTCUSD1 и других котировок">
              <input type="checkbox" checked={usdtOnly} onChange={(e) => setUsdtOnly(e.target.checked)} />
              только USDT
            </label>
          </span>
        )}
        <span className="flex items-center gap-1.5">
          <span className="text-text-faint" title="всегда в скане сверх выборки, без порога объёма">
            + закрепить
          </span>
          <input
            value={pinnedRaw}
            onChange={(e) => setPinnedRaw(e.target.value)}
            placeholder="REZ, ON, LSK"
            className="w-36 bg-bg-raised border border-bg-border rounded px-2 py-0.5 num"
          />
        </span>
        <span className="ml-auto text-[11px] text-text-faint">
          {selection.data?.wide && !selection.data.note
            ? `оценено ${selection.data.wide.evaluated} из ${selection.data.wide.eligible} пар по лучшим ценам раз в ${selection.data.wide.pollSec} с · по стакану — лучшие ${selection.data.rows.length}`
            : selection.data
              ? `${selection.data.rows.length} из ${selection.data.totalShared} общих · ${activeFilter?.hint ?? ""}`
              : activeFilter?.hint}
          {selection.data?.note && <span className="text-accent ml-1.5">· {selection.data.note}</span>}
          {selection.data && selection.data.mismatched.length > 0 && (
            <span
              className="text-down ml-1.5"
              title="цены на биржах отличаются больше чем на 5% — под одним тикером разные контракты"
            >
              · исключены разные контракты: {selection.data.mismatched.join(", ")}
            </span>
          )}
        </span>
      </div>

      <div className="flex items-center gap-3 px-3 py-2 border-b border-bg-border text-sm flex-wrap">
        <div className="flex items-center gap-1.5">
          <span className="text-[11px] text-text-faint uppercase">номинал</span>
          <input
            value={notional}
            onChange={(e) => setNotional(decimalInput(e.target.value))}
            className="w-20 bg-bg-raised border border-bg-border rounded px-2 py-1 num"
            inputMode="decimal"
          />
          <span className="text-text-faint text-xs">USDT</span>
          {NOTIONAL_PRESETS.map((p) => (
            <button
              key={p}
              onClick={() => setNotional(p)}
              className={`text-[11px] px-1.5 py-0.5 rounded border num ${
                notional === p
                  ? "border-accent text-accent"
                  : "border-bg-border text-text-dim hover:text-text"
              }`}
            >
              {p}
            </button>
          ))}
        </div>

        {/* Выбирать не из чего, пока площадок ровно две: обе уже в паре. */}
        {refCandidates.length > 0 && (
          <div className="flex items-center gap-1.5">
            <span className="text-[11px] text-text-faint uppercase">сравнить с</span>
            <select
              value={refVenue}
              onChange={(e) => setRefVenue(e.target.value)}
              className="bg-bg-raised border border-bg-border rounded px-2 py-1 capitalize"
            >
              <option value="">—</option>
              {refCandidates.map((v) => (
                <option key={v.name} value={v.name}>
                  {v.name}
                </option>
              ))}
            </select>
          </div>
        )}

        <div className="flex items-center gap-1.5 ml-auto">
          <span className="text-[11px] text-text-faint uppercase">алерт от</span>
          <input
            value={minRoundPct}
            onChange={(e) => setMinRoundPct(decimalInput(e.target.value))}
            disabled={!!active}
            className="w-16 bg-bg-raised border border-bg-border rounded px-2 py-1 num disabled:opacity-50"
            inputMode="decimal"
          />
          <span className="text-text-faint text-xs">% за круг</span>
          <button
            onClick={toggleAlert}
            className={`text-xs px-3 py-1 rounded border ${
              active
                ? "border-down/40 text-down hover:bg-down/10"
                : "border-up/40 text-up hover:bg-up/10"
            }`}
          >
            {active ? "выключить" : "включить"}
          </button>
        </div>
      </div>

      {active && <AlertHits alert={active} onPick={onPick} />}

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead>
            <tr className="text-text-faint text-left border-b border-bg-border">
              <th className="font-normal px-3 py-1.5">Пара</th>
              <th className="font-normal py-1.5">Направление</th>
              <th className="font-normal py-1.5 text-right">Объём</th>
              <th className="font-normal py-1.5 text-right">Валовый</th>
              <th className="font-normal py-1.5 text-right">Комиссии</th>
              <th className="font-normal py-1.5 text-right">Нетто</th>
              <th className="font-normal py-1.5 text-right" title="обратный переход через спред при закрытии">
                Выход
              </th>
              <th className="font-normal py-1.5 text-right" title="валовый минус комиссии минус выход — то, что останется, если спред сойдётся">
                За круг
              </th>
              <th className="font-normal py-1.5 text-right">Фандинг/сут</th>
              {refVenue && (
                <th className="font-normal py-1.5 text-right capitalize border-l border-bg-border pl-3">
                  {exLabel(refVenue)}
                </th>
              )}
              <th className="font-normal py-1.5 text-right px-3">Данные</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr
                key={r.symbol}
                onClick={() => onPick(r.symbol)}
                className={`border-b border-bg-border/50 cursor-pointer hover:bg-bg-raised/50 ${
                  r.priceMismatch ? "opacity-50" : parseFloat(r.roundNetPct) > 0 ? "bg-up/5" : ""
                }`}
              >
                <td className="px-3 py-1.5 font-medium">
                  {r.symbol}
                  {pinned.includes(r.symbol) && (
                    <span className="text-accent ml-1" title="закреплена">
                      •
                    </span>
                  )}
                  {r.priceMismatch && (
                    <span
                      className="text-down text-[10px] ml-1.5 font-normal"
                      title="цены на биржах отличаются больше чем на 5% — это разные контракты, спред не настоящий"
                    >
                      разные контракты
                    </span>
                  )}
                </td>
                <td className="py-1.5 text-text-dim capitalize">
                  {exLabel(r.longExchange)} → {exLabel(r.shortExchange)}
                </td>
                <td className="py-1.5 text-right num text-text-dim">
                  {n(r.qty, 4)}
                  {!r.isFillable && (
                    <span className="text-down ml-1" title="стакан не вмещает весь объём">
                      !
                    </span>
                  )}
                </td>
                <td className={`py-1.5 text-right num ${signColor(r.grossPct)}`}>
                  {pct(r.grossPct, 4)}
                </td>
                <td className="py-1.5 text-right num text-text-faint">{pct(r.feePct, 2)}</td>
                <td className={`py-1.5 text-right num ${signColor(r.netPct)}`}>
                  {pct(r.netPct, 4)}
                </td>
                <td className="py-1.5 text-right num text-text-dim">
                  −{pct(r.exitCostPct, 4).replace("-", "")}
                </td>
                <td className={`py-1.5 text-right num font-medium ${signColor(r.roundNetPct)}`}>
                  {pct(r.roundNetPct, 4)}
                </td>
                <td className={`py-1.5 text-right num ${signColor(r.funding24hPct)}`}>
                  {pct(r.funding24hPct, 3)}
                </td>
                {refVenue && (
                  <td className="py-1.5 text-right num border-l border-bg-border pl-3">
                    {r.reference ? (
                      <>
                        <span
                          className={signColor(r.reference.funding24hPct)}
                          title="фандинг справочной площадки, приведённый к суткам"
                        >
                          {pct(r.reference.funding24hPct, 3)}
                        </span>
                        <span
                          className={`text-[11px] ml-1.5 ${signColor(r.reference.priceDiffPct)}`}
                          title="отклонение цены от длинной ноги пары"
                        >
                          {pct(r.reference.priceDiffPct, 2)}
                        </span>
                      </>
                    ) : (
                      <span className="text-text-faint" title="инструмента там нет">—</span>
                    )}
                  </td>
                )}
                <td className="py-1.5 text-right px-3 text-text-faint">
                  {r.source} {r.bookAgeMs}мс
                </td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={refVenue ? 9 : 8} className="px-3 py-6 text-center text-text-faint">
                  {scan.loading ? "сканирую…" : scan.error || "нет данных"}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function AlertHits({ alert, onPick }: { alert: SpreadAlert; onPick: (s: string) => void }) {
  const hits = [...alert.hits].reverse().slice(0, 5);
  return (
    <div className="px-3 py-1.5 border-b border-bg-border bg-bg-raised/30 text-xs">
      <div className="text-[11px] text-text-faint">
        алерт следит от {alert.minRoundPct}% за круг на {alert.notional} USDT
        {alert.error && <span className="text-down ml-2">{alert.error}</span>}
      </div>
      {hits.length === 0 ? (
        <div className="text-text-faint py-1">срабатываний пока не было</div>
      ) : (
        hits.map((h) => (
          <div
            key={`${h.symbol}-${h.ts}`}
            onClick={() => onPick(h.symbol)}
            className="flex items-center gap-2 py-0.5 cursor-pointer hover:text-text"
          >
            <span className="text-text-faint num">{fmtTime(h.ts * 1000)}</span>
            <span className="font-medium">{h.symbol}</span>
            <span className={`num ${signColor(h.roundNetPct)}`}>{pct(h.roundNetPct, 4)}</span>
            <span className="text-text-faint">
              {exLabel(h.longExchange)} → {exLabel(h.shortExchange)}, {n(h.qty, 4)}
            </span>
          </div>
        ))
      )}
    </div>
  );
}

/** Показывает системное уведомление на каждое новое срабатывание алерта. */
function useBrowserNotifications(alerts: SpreadAlert[]) {
  const seen = useRef<Set<string>>(new Set());
  const primed = useRef(false);

  useEffect(() => {
    const hits: AlertHit[] = alerts.flatMap((a) => a.hits);
    const fresh = hits.filter((h) => !seen.current.has(`${h.symbol}-${h.ts}`));
    hits.forEach((h) => seen.current.add(`${h.symbol}-${h.ts}`));

    // Первый проход только запоминает уже накопленное: иначе при открытии
    // вкладки посыплется пачка уведомлений о старых срабатываниях.
    if (!primed.current) {
      primed.current = true;
      return;
    }
    if (!("Notification" in window) || Notification.permission !== "granted") return;

    for (const h of fresh.slice(-3)) {
      new Notification(`Спред ${h.symbol} ${parseFloat(h.roundNetPct).toFixed(3)}% за круг`, {
        body: `${exLabel(h.longExchange)} → ${exLabel(h.shortExchange)}, объём ${h.qty}`,
        tag: `${h.symbol}-${h.ts}`,
      });
    }
  }, [alerts]);
}
