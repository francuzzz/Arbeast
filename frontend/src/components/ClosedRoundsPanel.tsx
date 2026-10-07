import { useRef, useState } from "react";
import { api, type ClosedRound, type ClosedRoundLeg, type ClosedRoundsReport, type RoundExit } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { exLabel, price, signColor } from "../lib/format";
import { AprBox, Badge, CARD_ACTIONS, Line, Metric, SectionTitle, age, num, pctS, plainUsd, qtyLabel, usd } from "./portfolioUi";

// Закрытые связки с бирж — с раскладом, который раньше собирали руками:
// когда и чем закрыта каждая нога, спред входа и выхода, фандинг, комиссии,
// итог. Восстанавливается бэкендом по истории сделок и начислений бирж.

// Чем закрыта нога: цвет и слово вместе
const EXIT: Record<RoundExit, { label: string; tone: string }> = {
  liquidation: { label: "ликвидация", tone: "text-down border-down/50 bg-down/10" },
  orphan: { label: "сторож ноги", tone: "text-accent border-accent/40" },
  stop: { label: "коридор: стоп", tone: "text-accent border-accent/40" },
  take: { label: "коридор: тейк", tone: "text-accent border-accent/40" },
  terminal: { label: "терминал", tone: "text-text-dim border-bg-border" },
  manual: { label: "вручную", tone: "text-text-dim border-bg-border" },
};

const when = (ms: number) =>
  new Date(ms).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });

export function ClosedRoundsPanel() {
  const [refresh, setRefresh] = useState(0);
  // Закрытое не меняется — опрос редкий; кнопка «обновить» пересобирает сразу
  const forced = useRef(0);
  const report = usePolling<ClosedRoundsReport>(
    () => {
      const force = refresh > forced.current;
      forced.current = refresh;
      return api.closedRounds(force);
    },
    120000,
    [refresh]
  );
  const d = report.data;
  const rounds = d?.rounds ?? [];
  const sum = (f: (r: ClosedRound) => string) => rounds.reduce((s, r) => s + (num(f(r)) ?? 0), 0);

  return (
    <>
      <SectionTitle title="С бирж" hint={`закрытые связки за ${d?.windowDays ?? 30} дней, по истории сделок бирж`}>
        {rounds.length > 0 && (
          <span className="flex items-center gap-4 text-xs text-text-faint flex-wrap">
            <span>
              связок <b className="text-text num">{rounds.length}</b>
            </span>
            <span>
              фандинг <b className={`num ${signColor(sum((r) => r.funding))}`}>{usd(sum((r) => r.funding))}</b>
            </span>
            <span>
              комиссии <b className="num text-down">{usd(-sum((r) => r.fees))}</b>
            </span>
            <span>
              итог <b className={`num ${signColor(sum((r) => r.net))}`}>{usd(sum((r) => r.net))}</b>
            </span>
          </span>
        )}
        <button
          onClick={() => setRefresh((x) => x + 1)}
          className="ml-auto text-[11px] text-text-faint hover:text-text-dim"
          title="пересобрать по свежей истории бирж"
        >
          обновить
        </button>
      </SectionTitle>
      {!d ? (
        <div className="px-3 py-3 text-xs text-text-faint">{report.error ?? "собираю историю сделок бирж…"}</div>
      ) : rounds.length === 0 ? (
        <div className="px-3 py-3 text-xs text-text-faint">Закрытых связок за {d.windowDays} дней нет</div>
      ) : (
        <div className="p-3 flex flex-col gap-2">
          {rounds.map((r) => (
            <RoundCard key={`${r.symbol}-${r.closedMs}`} r={r} />
          ))}
        </div>
      )}
      {d && Object.keys(d.errors).length > 0 && (
        <div className="px-3 pb-2 text-[11px] text-down">
          не получено: {Object.entries(d.errors).map(([k, v]) => `${k} — ${v}`).join("; ")}
        </div>
      )}
    </>
  );
}

function RoundCard({ r }: { r: ClosedRound }) {
  const [open, setOpen] = useState(false);
  const base = r.symbol.replace(/USDT$/, "");
  const qty = r.legs.reduce((m, l) => Math.max(m, num(l.qty) ?? 0), 0);
  return (
    <div className="rounded-xl border border-bg-border bg-bg-raised/30">
      <div className="flex items-center gap-4 px-4 py-3 flex-wrap cursor-pointer" onClick={() => setOpen(!open)}>
        <div className="w-[170px] shrink-0">
          <div className="flex items-center gap-1.5">
            <span className="font-semibold">{base}</span>
            <Badge tone="dim">CLOSED</Badge>
            <Badge tone="dim">API</Badge>
          </div>
          <div className="flex items-center gap-2 mt-0.5 text-[11px] text-text-faint whitespace-nowrap">
            <span className="num"># {qtyLabel(String(qty))}</span>
            <span title={`${when(r.openedMs)} → ${when(r.closedMs)}`}>
              ◷ {age(r.days)} · {when(r.closedMs)}
            </span>
          </div>
        </div>

        <div className="grid grid-cols-[280px_130px_100px] gap-x-4 gap-y-1 text-xs items-center">
          <span className="text-[10px] text-text-faint uppercase">нога · чем закрыта</span>
          <span className="text-[10px] text-text-faint uppercase text-right">PnL</span>
          <span className="text-[10px] text-text-faint uppercase text-right">фандинг</span>
          {r.legs.map((l, i) => (
            <LegRow key={i} l={l} />
          ))}
        </div>

        <div className="ml-auto flex items-center gap-5 text-xs">
          <Metric label="комиссии" value={usd(-(num(r.fees) ?? 0))} tone="text-down" />
          <Metric label="номинал" value={plainUsd(r.notional)} hint="наибольшая нога по цене входа" />
          <Metric
            label="итог"
            value={usd(r.net)}
            tone={signColor(r.net)}
            hint="закрытый PnL обеих ног + фандинг − комиссии, по начислениям бирж"
          />
          <AprBox apr={num(r.aprPct)} hint="итог к номиналу, растянутый на год" />
        </div>
        <div className={CARD_ACTIONS} />
      </div>
      {open && <Details r={r} />}
    </div>
  );
}

function LegRow({ l }: { l: ClosedRoundLeg }) {
  const long = l.side === "LONG";
  const ex = EXIT[l.exit];
  return (
    <>
      <span className="flex items-center gap-1.5">
        <span className={`h-2 w-2 rounded-full ${long ? "bg-up" : "bg-down"}`} aria-hidden />
        <span className="text-text">{exLabel(l.exchange)}</span>
        <span className="text-[10px] text-text-faint">{long ? "лонг" : "шорт"}</span>
        <span className={`text-[9px] rounded border px-1 ${ex.tone}`} title={l.exitNote}>
          {ex.label}
        </span>
      </span>
      <span className={`num text-right ${signColor(l.realized)}`}>{usd(l.realized)}</span>
      <span className={`num text-right ${signColor(l.funding)}`}>{usd(l.funding, 3)}</span>
    </>
  );
}

function Details({ r }: { r: ClosedRound }) {
  const entry = num(r.entrySpread);
  const exit = num(r.exitSpread);
  const realized = num(r.realized) ?? 0;
  return (
    <div className="border-t border-bg-border px-4 py-3 grid gap-4 [grid-template-columns:repeat(auto-fit,minmax(260px,1fr))] text-xs">
      {r.legs.map((l, i) => (
        <div key={i}>
          <div className="text-[11px] text-text-faint mb-1">
            {l.side === "LONG" ? "Лонг" : "Шорт"} · {exLabel(l.exchange)} · {qtyLabel(l.qty)}
          </div>
          <Line
            label={l.beforeWindow ? "вход (до окна истории)" : `вход ${when(l.openedMs)}`}
            value={num(l.entryPrice) ? price(l.entryPrice) : "—"}
          />
          <Line label={`выход ${when(l.closedMs)}`} value={price(l.exitPrice)} />
          <Line label="чем закрыта" value={l.exitNote} tone={l.exit === "liquidation" ? "text-down" : "text-text"} />
          <Line label="закрытый PnL" value={usd(l.realized, 3)} tone={signColor(l.realized)} />
          <Line label="фандинг" value={usd(l.funding, 3)} tone={signColor(l.funding)} />
          <Line label="комиссии" value={usd(-(num(l.fees) ?? 0), 3)} tone="text-down" />
          <Line label="итог ноги" value={usd(l.net, 3)} tone={signColor(l.net)} />
        </div>
      ))}
      <div>
        <div className="text-[11px] text-text-faint mb-1">Расклад связки</div>
        {entry !== null && exit !== null ? (
          <>
            <Line label="спред на входе" value={usd(entry, 3)} tone={signColor(entry)} />
            <Line label="спред на выходе" value={usd(exit, 3)} tone={signColor(exit)} />
            {Math.abs(realized - entry - exit) >= 0.005 && (
              <Line
                label="прочее (средние бирж)"
                value={usd(realized - entry - exit, 3)}
                tone={signColor(realized - entry - exit)}
              />
            )}
          </>
        ) : (
          <div className="text-text-faint mb-1">входы и выходы шли волнами — спред входа и выхода не разделить</div>
        )}
        <Line label="= закрытый PnL" value={usd(r.realized, 3)} tone={signColor(r.realized)} />
        <Line label="фандинг" value={usd(r.funding, 3)} tone={signColor(r.funding)} />
        <Line label="комиссии" value={usd(-(num(r.fees) ?? 0), 3)} tone="text-down" />
        <Line label="итог" value={usd(r.net, 3)} tone={signColor(r.net)} />
        <Line label="к номиналу" value={pctS(r.pct, 2)} tone={signColor(num(r.pct) ?? 0)} />
        <Line label="открыта" value={`${when(r.openedMs)} → ${when(r.closedMs)}, ${r.days.toFixed(1)} д`} />
      </div>
    </div>
  );
}
