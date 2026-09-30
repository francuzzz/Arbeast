import { useState } from "react";
import {
  api,
  ApiError,
  type LegKind,
  type PortfolioLeg,
  type PortfolioLegInput,
  type PortfolioPosition,
  type PortfolioPositionInput,
  type PortfolioVenue,
} from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { PositionsPanel } from "./PositionsPanel";
import { decimalInput, exLabel, n, price, signColor } from "../lib/format";

// Портфель — все позиции в одном месте:
// * с бирж — связки, открытые заливом (и всё, что видно по ключам): их
//   состав и PnL приходят с бирж, закрываются отсюда же;
// * ручные — то, что не подключить по API, — спот в стейкинге, Variational,
//   биржи без ключей. Вносятся руками, а фандинг, цена, комиссии и
//   доходность считаются сами по рыночным данным боевой сети.

// Порядок площадок в списке. Какие из них доступны, говорит бэкенд
// (/portfolio/meta): Hyperliquid — только при HYPERLIQUID_ENABLED=true
const VENUE_ORDER: PortfolioVenue[] = ["variational", "aster", "binance", "gate", "bybit", "hyperliquid"];
const DEFAULT_VENUES: PortfolioVenue[] = VENUE_ORDER.filter((v) => v !== "hyperliquid");
// Тейкерские ставки по умолчанию — те же, что считает бэкенд (portfolio_market.py)
const TAKER: Record<string, number> = {
  "binance:futures": 0.0005,
  "aster:futures": 0.0004,
  "gate:futures": 0.00048,
  "bybit:futures": 0.00055,
  "hyperliquid:futures": 0.00045,
  "variational:futures": 0,
  "binance:spot": 0.001,
  "aster:spot": 0.001,
  "gate:spot": 0.001,
  "bybit:spot": 0.001,
};

const num = (v: string | null | undefined) => (v === null || v === undefined || v === "" ? null : parseFloat(v));
const usd = (v: string | number | null | undefined, digits = 2) => {
  const x = typeof v === "number" ? v : num(v);
  return x === null || !Number.isFinite(x) ? "—" : `${x >= 0 ? "+" : "−"}$${Math.abs(x).toFixed(digits)}`;
};
const plainUsd = (v: string | null | undefined) => {
  const x = num(v);
  return x === null ? "—" : `$${x.toFixed(2)}`;
};
const pctS = (v: string | number | null | undefined, digits = 2) => {
  const x = typeof v === "number" ? v : num(v);
  return x === null || !Number.isFinite(x) ? "—" : `${x >= 0 ? "+" : ""}${x.toFixed(digits)}%`;
};
const age = (days: number) => (days < 1 ? `${Math.max(1, Math.round(days * 24))}ч` : `${Math.floor(days)}д`);

export function PortfolioPanel({ onSymbol }: { onSymbol: (symbol: string) => void }) {
  const [status, setStatus] = useState<"open" | "closed">("open");
  const [editing, setEditing] = useState<PortfolioPosition | "new" | null>(null);
  // Счётчик версий: после действия список перечитывается сразу, а не через 15 с
  const [version, setVersion] = useState(0);
  const list = usePolling<PortfolioPosition[]>(() => api.portfolioList(status), 15000, [status, version]);
  const rows = list.data ?? [];

  const refresh = () => setVersion((v) => v + 1);

  return (
    <div className="flex flex-col">
      <div className="flex items-center gap-3 px-3 py-2 border-b border-bg-border flex-wrap">
        <div className="flex rounded-full border border-bg-border p-0.5 text-xs">
          {(["open", "closed"] as const).map((s) => (
            <button
              key={s}
              onClick={() => setStatus(s)}
              className={`px-3 py-1 rounded-full ${status === s ? "bg-bg-raised text-text" : "text-text-faint hover:text-text-dim"}`}
            >
              {s === "open" ? "Открытые" : "Закрытые"}
            </button>
          ))}
        </div>
        {status === "closed" && (
          <span className="text-[11px] text-text-faint">
            закрытые связки с бирж — во вкладке «История PnL»
          </span>
        )}
        <button
          onClick={() => setEditing("new")}
          className="ml-auto rounded-full bg-accent/15 border border-accent/40 text-accent px-3 py-1.5 text-xs hover:bg-accent/25"
        >
          + Ручная позиция
        </button>
      </div>

      {/* Закрытые связки с бирж живут в «Истории PnL», поэтому здесь
          биржевой раздел только у открытых */}
      {status === "open" && (
        <>
          <SectionTitle title="С бирж" hint="залив и всё, что видно по ключам" />
          <PositionsPanel onSymbol={onSymbol} />
        </>
      )}

      <div className="px-3 py-1.5 border-y border-bg-border bg-bg-raised/40 flex items-center gap-x-4 gap-y-1 flex-wrap">
        <span className="text-[11px] uppercase tracking-wide text-text-dim font-medium">Ручные</span>
        <span className="text-[11px] text-text-faint">спот, стейкинг, Variational</span>
        <Totals rows={rows} status={status} />
      </div>

      {editing && (
        <Editor
          initial={editing === "new" ? null : editing}
          onDone={() => {
            setEditing(null);
            refresh();
          }}
        />
      )}

      {!list.data ? (
        <div className="p-4 text-xs text-text-faint">{list.error ?? "загрузка портфеля…"}</div>
      ) : rows.length === 0 ? (
        <div className="p-6 text-sm text-text-faint text-center">
          {status === "open"
            ? "Позиций пока нет — добавьте первую: две ноги, спот или фьючерс, объём и цена входа"
            : "Закрытых позиций нет"}
        </div>
      ) : (
        <div className="p-3 flex flex-col gap-2">
          {rows.map((p) => (
            <Card key={p.id} p={p} onEdit={() => setEditing(p)} onChanged={refresh} />
          ))}
        </div>
      )}
    </div>
  );
}

function SectionTitle({ title, hint }: { title: string; hint: string }) {
  return (
    <div className="px-3 py-1.5 border-b border-bg-border bg-bg-raised/40 flex items-baseline gap-2">
      <span className="text-[11px] uppercase tracking-wide text-text-dim font-medium">{title}</span>
      <span className="text-[11px] text-text-faint">{hint}</span>
    </div>
  );
}

function Totals({ rows, status }: { rows: PortfolioPosition[]; status: string }) {
  const live = rows.filter((r) => !r.draft);
  if (live.length === 0) return null;
  const sum = (f: (r: PortfolioPosition) => string | null) => live.reduce((s, r) => s + (num(f(r)) ?? 0), 0);
  const margin = sum((r) => r.margin);
  const profit = sum((r) => r.profit);
  const income = sum((r) => r.funding) + sum((r) => r.staking);
  const nowApr = margin > 0 ? live.reduce((s, r) => s + (num(r.incomeAprNowPct) ?? 0) * (num(r.margin) ?? 0), 0) / margin : null;
  return (
    <div className="flex items-center gap-4 text-xs text-text-faint flex-wrap">
      <span>
        позиций <b className="text-text num">{live.length}</b>
      </span>
      <span>
        маржа <b className="text-text num">${margin.toFixed(2)}</b>
      </span>
      <span>
        фандинг и стейкинг <b className={`num ${signColor(income)}`}>{usd(income)}</b>
      </span>
      <span>
        итог <b className={`num ${signColor(profit)}`}>{usd(profit)}</b>
      </span>
      {status === "open" && nowApr !== null && (
        <span title="фандинг и стейкинг за сутки по текущим ставкам — к марже, в годовых">
          доход сейчас <b className={`num ${signColor(nowApr)}`}>{pctS(nowApr, 1)}</b>
        </span>
      )}
    </div>
  );
}

// --- карточка ---

function Card({ p, onEdit, onChanged }: { p: PortfolioPosition; onEdit: () => void; onChanged: () => void }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const qty = p.legs[0]?.qty;
  const apr = num(p.aprPct);

  async function act(fn: () => Promise<unknown>, confirmText?: string) {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(true);
    setError(null);
    try {
      await fn();
      onChanged();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "не получилось");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rounded-xl border border-bg-border bg-bg-raised/30">
      <div className="flex items-center gap-4 px-4 py-3 flex-wrap cursor-pointer" onClick={() => setOpen(!open)}>
        <div className="min-w-[120px]">
          <div className="flex items-center gap-1.5">
            <span className="font-semibold">{p.base}</span>
            <Badge tone={p.status === "open" ? "up" : "dim"}>{p.status === "open" ? "OPEN" : "CLOSED"}</Badge>
            {p.draft && <Badge tone="accent">ЧЕРНОВИК</Badge>}
          </div>
          <div className="flex items-center gap-2 mt-0.5 text-[11px] text-text-faint">
            {qty && (
              <span className="num">
                # {n(qty, 4)} {p.base}
              </span>
            )}
            <span title={new Date(p.openedAt * 1000).toLocaleString("ru-RU")}>◷ {age(p.days)}</span>
          </div>
        </div>

        <div className="grid grid-cols-[auto_auto_auto] gap-x-5 gap-y-1 text-xs items-center">
          <span className="text-[10px] text-text-faint uppercase">нога</span>
          <span className="text-[10px] text-text-faint uppercase text-right">PnL</span>
          <span className="text-[10px] text-text-faint uppercase text-right">фандинг / доход</span>
          {p.legs.map((l, i) => (
            <LegRow key={i} l={l} draft={p.draft} />
          ))}
        </div>

        {!p.draft && (
          <div className="ml-auto flex items-center gap-5 text-xs">
            {p.status === "open" && (
              <Metric
                label="доход сейчас"
                value={pctS(p.incomeAprNowPct, 2)}
                tone={signColor(p.incomeAprNowPct)}
                hint="фандинг и стейкинг за сутки по текущим ставкам — к марже, в годовых"
              />
            )}
            <Metric label="маржа" value={plainUsd(p.margin)} hint="номинал входа / плечо; спот — целиком" />
            <Metric
              label="итог"
              value={usd(p.profit)}
              tone={signColor(p.profit)}
              hint="цена обеих ног + фандинг + стейкинг − комиссии"
            />
            <div
              className={`rounded-lg px-3 py-1.5 text-center ${
                apr === null ? "bg-bg-raised" : apr >= 0 ? "bg-up/15 text-up" : "bg-down/15 text-down"
              }`}
              title={apr === null ? "позиции меньше суток — APR ещё не показателен" : "итог к марже, растянутый на год"}
            >
              <div className="text-lg font-semibold num leading-tight">{apr === null ? "—" : pctS(apr, 1)}</div>
              <div className="text-[10px] uppercase opacity-80">APR</div>
            </div>
          </div>
        )}

        <div className={`flex items-center gap-1 text-xs ${p.draft ? "ml-auto" : ""}`} onClick={(e) => e.stopPropagation()}>
          <IconBtn title="изменить" onClick={onEdit} disabled={busy}>
            <Icon d="M4 20h4L19 9l-4-4L4 16v4zM14 6l4 4" />
          </IconBtn>
          <IconBtn title="копия" onClick={() => act(() => api.portfolioDuplicate(p.id))} disabled={busy}>
            <Icon d="M9 9h10v10H9zM5 15V5h10" />
          </IconBtn>
          {p.status === "open" ? (
            <IconBtn
              title="закрыть по текущим ценам"
              onClick={() =>
                act(() => api.portfolioClose(p.id), `Закрыть ${p.base} по текущим ценам? Цены выхода потом можно поправить.`)
              }
              disabled={busy || p.draft}
            >
              <span className="flex items-center gap-1">
                <Icon d="M6 6l12 12M18 6L6 18" /> закрыть
              </span>
            </IconBtn>
          ) : (
            <IconBtn title="вернуть в открытые" onClick={() => act(() => api.portfolioReopen(p.id))} disabled={busy}>
              <Icon d="M4 12a8 8 0 1 0 3-6.2M4 4v5h5" />
            </IconBtn>
          )}
          <IconBtn
            title="удалить"
            onClick={() => act(() => api.portfolioDelete(p.id), `Удалить позицию ${p.base} из портфеля?`)}
            disabled={busy}
          >
            <Icon d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13" />
          </IconBtn>
        </div>
      </div>

      {error && <div className="px-4 pb-2 text-xs text-down">{error}</div>}
      {open && <Details p={p} />}
    </div>
  );
}

function LegRow({ l, draft }: { l: PortfolioLeg; draft: boolean }) {
  const long = l.side === "long";
  const income = l.kind === "spot" ? l.staking : l.funding;
  return (
    <>
      <span className="flex items-center gap-1.5">
        <span className={`h-2 w-2 rounded-full ${long ? "bg-up" : "bg-down"}`} aria-hidden />
        <span className="text-text">{exLabel(l.venue)}</span>
        <span className="text-[10px] text-text-faint">
          {long ? "лонг" : "шорт"} · {l.kind === "spot" ? "спот" : `фьюч ${n(l.leverage ?? "1", 0)}×`}
        </span>
        {l.error && (
          <span className="text-down" title={l.error}>
            ⚠
          </span>
        )}
      </span>
      <span className={`num text-right ${signColor(l.pnl)}`}>
        {draft ? "—" : usd(l.pnl)} {!draft && l.pnlPct && <span className="text-[10px] opacity-80">({pctS(l.pnlPct, 1)})</span>}
      </span>
      <span
        className={`num text-right ${signColor(income)}`}
        title={
          l.kind === "spot"
            ? l.yieldApr
              ? `стейкинг ${l.yieldApr}% годовых`
              : "доход спота не задан"
            : `${l.fundingPayments} выплат${l.fundingEstimated ? " · оценка по текущей ставке: истории у площадки нет" : ""}`
        }
      >
        {draft || (l.kind === "spot" && !l.yieldApr) ? "—" : usd(income)}
        {l.fundingEstimated && <span className="text-accent"> ≈</span>}
      </span>
    </>
  );
}

function Details({ p }: { p: PortfolioPosition }) {
  const delta = num(p.delta);
  return (
    <div className="border-t border-bg-border px-4 py-3 grid gap-4 [grid-template-columns:repeat(auto-fit,minmax(260px,1fr))] text-xs">
      {p.legs.map((l, i) => (
        <div key={i}>
          <div className="text-[11px] text-text-faint mb-1">
            {l.side === "long" ? "Лонг" : "Шорт"} · {exLabel(l.venue)} · {l.kind === "spot" ? "спот" : "фьючерс"}
          </div>
          <Line label="вход → сейчас" value={`${price(l.openPrice)} → ${price(l.price)}${l.priceReference ? ` (цена ${exLabel(l.priceReference)})` : ""}`} />
          <Line label="номинал сейчас" value={plainUsd(l.notional)} />
          <Line label="маржа" value={plainUsd(l.margin)} />
          <Line label="комиссии" value={`${usd(-(num(l.fees) ?? 0), 3)}${l.feesEstimated ? " · по ставке площадки" : ""}`} />
          {l.kind === "futures" ? (
            <FundingNowLine l={l} />
          ) : (
            <Line label="стейкинг" value={l.yieldApr ? `${l.yieldApr}% годовых` : "не задан"} />
          )}
          {l.error && <div className="text-down mt-1">{l.error}</div>}
        </div>
      ))}
      <div>
        <div className="text-[11px] text-text-faint mb-1">Связка</div>
        <Line label="спред входа" value={pctS(p.entrySpreadPct, 3)} tone={signColor(p.entrySpreadPct)} />
        <Line label="спред сейчас" value={pctS(p.spreadNowPct, 3)} />
        <Line label="цена" value={usd(p.pnl)} tone={signColor(p.pnl)} />
        <Line label="фандинг" value={usd(p.funding)} tone={signColor(p.funding)} />
        <Line label="стейкинг" value={usd(p.staking)} tone={signColor(p.staking)} />
        <Line label="комиссии" value={usd(-(num(p.fees) ?? 0))} tone="text-down" />
        <Line label="дней" value={p.days.toFixed(1)} />
        {delta !== null && delta !== 0 && (
          <div className="text-accent mt-1">▲ ноги разного объёма: перекос {n(String(delta), 4)} {p.base}</div>
        )}
        {p.note && <div className="text-text-dim mt-2 whitespace-pre-wrap">{p.note}</div>}
      </div>
    </div>
  );
}

// --- редактор ---

function emptyLeg(side: "long" | "short", venue: PortfolioVenue, kind: LegKind): PortfolioLegInput {
  return { side, venue, kind, qty: "", openPrice: "", leverage: kind === "spot" ? "1" : "1", openFee: "", yieldApr: "" };
}

function toLocalInput(ts: number) {
  const d = new Date(ts * 1000);
  const pad = (x: number) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function Editor({ initial, onDone }: { initial: PortfolioPosition | null; onDone: () => void }) {
  const meta = usePolling(() => api.portfolioMeta(), 600000, []);
  const allowed = new Set<PortfolioVenue>(meta.data?.venues ?? DEFAULT_VENUES);
  const VENUES = VENUE_ORDER.filter((v) => allowed.has(v));
  const SPOT_VENUES: PortfolioVenue[] = VENUES.filter((v) => v !== "variational");
  const [base, setBase] = useState(initial?.base ?? "");
  const [openedAt, setOpenedAt] = useState(toLocalInput(initial?.openedAt ?? Date.now() / 1000));
  const [note, setNote] = useState(initial?.note ?? "");
  const [legs, setLegs] = useState<PortfolioLegInput[]>(() =>
    initial
      ? initial.legs.map((l) => ({
          side: l.side,
          venue: l.venue,
          kind: l.kind,
          qty: l.qty ?? "",
          openPrice: l.openPrice ?? "",
          leverage: l.leverage ?? "1",
          openFee: l.openFee ?? "",
          yieldApr: l.yieldApr ?? "",
        }))
      : [emptyLeg("long", "binance", "spot"), emptyLeg("short", "aster", "futures")]
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const setLeg = (i: number, patch: Partial<PortfolioLegInput>) =>
    setLegs((ls) => ls.map((l, j) => (j === i ? { ...l, ...patch } : l)));

  async function fillPrice(i: number) {
    const l = legs[i];
    if (!base.trim()) {
      setError("сначала монета");
      return;
    }
    try {
      const q = await api.portfolioPrice(base.trim(), l.venue, l.kind);
      setLeg(i, { openPrice: q.price });
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "цену не получить");
    }
  }

  async function save() {
    setSaving(true);
    setError(null);
    const body: PortfolioPositionInput = {
      base: base.trim(),
      openedAt: new Date(openedAt).getTime() / 1000,
      note,
      legs: legs.map((l) => ({
        ...l,
        qty: l.qty || null,
        openPrice: l.openPrice || null,
        leverage: l.kind === "spot" ? "1" : l.leverage || "1",
        openFee: l.openFee || null,
        yieldApr: l.kind === "spot" ? l.yieldApr || null : null,
      })),
    };
    try {
      if (initial) await api.portfolioUpdate(initial.id, body);
      else await api.portfolioCreate(body);
      onDone();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "не сохранилось");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="m-3 rounded-xl border border-accent/40 bg-bg-raised/40 p-3 flex flex-col gap-3 text-sm">
      <div className="flex items-center gap-2 flex-wrap">
        <input
          value={base}
          onChange={(e) => setBase(e.target.value.toUpperCase())}
          placeholder="Монета, напр. ATOM"
          className="rounded-full bg-bg-raised border border-bg-border px-3 py-1.5 w-40"
        />
        {legs.map((l, i) => (
          <div key={i} className="flex items-center gap-1 rounded-full bg-bg-raised border border-bg-border pl-3 pr-1 py-0.5">
            <span className={`text-[10px] uppercase ${l.side === "long" ? "text-up" : "text-down"}`}>
              {l.side === "long" ? "лонг" : "шорт"}
            </span>
            <select
              value={l.venue}
              onChange={(e) => {
                const venue = e.target.value as PortfolioVenue;
                // У Variational нет спота
                setLeg(i, { venue, kind: venue === "variational" ? "futures" : l.kind });
              }}
              className="bg-transparent px-1 py-1 text-sm"
            >
              {VENUES.map((v) => (
                <option key={v} value={v} className="bg-bg-panel">
                  {exLabel(v)}
                </option>
              ))}
            </select>
            <div className="flex rounded-full border border-bg-border text-[11px] overflow-hidden">
              {(["spot", "futures"] as const).map((k) => {
                const allowed = k === "futures" || (l.side === "long" && SPOT_VENUES.includes(l.venue));
                return (
                  <button
                    key={k}
                    disabled={!allowed}
                    onClick={() => setLeg(i, { kind: k, leverage: k === "spot" ? "1" : l.leverage })}
                    title={!allowed ? (l.side === "short" ? "спот шортить нельзя" : "у площадки нет спота") : undefined}
                    className={`px-2 py-0.5 ${
                      l.kind === k ? "bg-accent/20 text-accent" : allowed ? "text-text-dim" : "text-text-faint opacity-40"
                    }`}
                  >
                    {k === "spot" ? "спот" : "фьючерс"}
                  </button>
                );
              })}
            </div>
          </div>
        ))}
        {/* Время входа — от него считаются фандинг, стейкинг и APR. По умолчанию
            «сейчас», и позиция 43-дневной давности вносилась часовой */}
        <label className="flex items-center gap-2 rounded-full bg-bg-raised border border-accent/50 pl-3 pr-1 py-0.5">
          <span className="text-[10px] uppercase text-accent">вход</span>
          <input
            type="datetime-local"
            value={openedAt}
            onChange={(e) => setOpenedAt(e.target.value)}
            className="bg-transparent px-1 py-1 text-sm"
            title="время входа: с него считаются фандинг, стейкинг и APR"
          />
        </label>
        <div className="ml-auto flex gap-2">
          <button onClick={onDone} className="rounded-full border border-bg-border px-3 py-1.5 text-xs text-text-dim">
            Отмена
          </button>
          <button
            onClick={save}
            disabled={saving}
            className="rounded-full bg-accent text-black font-medium px-4 py-1.5 text-xs disabled:opacity-50"
          >
            {saving ? "сохраняю…" : "Сохранить"}
          </button>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-4 max-w-2xl">
        {legs.map((l, i) => {
          const qty = num(l.qty);
          const px = num(l.openPrice);
          const autoFee = qty && px ? qty * px * (TAKER[`${l.venue}:${l.kind}`] ?? 0.001) : null;
          return (
            <div key={i} className="flex flex-col gap-2">
              <div className={`text-xs font-medium ${l.side === "long" ? "text-up" : "text-down"}`}>
                {l.side === "long" ? "Лонг" : "Шорт"} · {exLabel(l.venue)} · {l.kind === "spot" ? "спот" : "фьючерс"}
              </div>
              <Field label={`Количество${base ? ` (${base})` : ""}`}>
                <input value={l.qty ?? ""} onChange={(e) => setLeg(i, { qty: decimalInput(e.target.value) })} placeholder="0" className={INPUT} />
              </Field>
              <Field
                label="Цена входа"
                action={
                  <button onClick={() => fillPrice(i)} className="text-[10px] text-accent hover:underline">
                    текущая
                  </button>
                }
              >
                <input value={l.openPrice ?? ""} onChange={(e) => setLeg(i, { openPrice: decimalInput(e.target.value) })} placeholder="0.00" className={INPUT} />
              </Field>
              {l.kind === "futures" ? (
                <Field label="Плечо">
                  <input value={l.leverage ?? ""} onChange={(e) => setLeg(i, { leverage: decimalInput(e.target.value) })} placeholder="1" className={INPUT} />
                </Field>
              ) : (
                <Field label="Стейкинг / доход, % годовых">
                  <input value={l.yieldApr ?? ""} onChange={(e) => setLeg(i, { yieldApr: decimalInput(e.target.value) })} placeholder="напр. 20" className={INPUT} />
                </Field>
              )}
              <Field label="Комиссия входа, $">
                <input
                  value={l.openFee ?? ""}
                  onChange={(e) => setLeg(i, { openFee: decimalInput(e.target.value) })}
                  placeholder={autoFee !== null ? `авто ≈ ${autoFee.toFixed(3)}` : "авто"}
                  className={INPUT}
                />
              </Field>
            </div>
          );
        })}
      </div>

      <textarea
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder="Заметка: где стейкинг, почему такая связка…"
        rows={2}
        className="rounded-lg bg-bg-raised border border-bg-border px-3 py-2 text-sm max-w-2xl"
      />
      <div className="text-[11px] text-text-faint max-w-2xl leading-relaxed">
        Время входа — с него считаются фандинг, стейкинг и APR: для старой позиции поставьте её настоящую дату.
        Без объёма или цены входа позиция сохранится черновиком. Фандинг фьючерсных ног считается сам с момента входа по
        истории выплат площадки (у Variational истории нет — оценка по текущей ставке). Пустая комиссия — по тейкерской
        ставке площадки.
      </div>
      {error && <div className="text-xs text-down">{error}</div>}
    </div>
  );
}

const INPUT = "w-full rounded-full bg-bg-raised border border-bg-border px-3 py-1.5 num";

function Field({ label, action, children }: { label: string; action?: React.ReactNode; children: React.ReactNode }) {
  return (
    <label className="flex flex-col gap-1">
      <span className="flex justify-between text-[11px] text-text-faint">
        {label}
        {action}
      </span>
      {children}
    </label>
  );
}

function Badge({ tone, children }: { tone: "up" | "dim" | "accent"; children: React.ReactNode }) {
  const cls = tone === "up" ? "text-up border-up/40 bg-up/10" : tone === "accent" ? "text-accent border-accent/40 bg-accent/10" : "text-text-dim border-bg-border";
  return <span className={`text-[9px] font-semibold rounded-full border px-1.5 py-0.5 ${cls}`}>{children}</span>;
}

function Metric({ label, value, tone, hint }: { label: string; value: string; tone?: string; hint?: string }) {
  return (
    <div className="text-right" title={hint}>
      <div className="text-[10px] text-text-faint uppercase">{label}</div>
      <div className={`num ${tone ?? "text-text"}`}>{value}</div>
    </div>
  );
}

function Line({ label, value, tone }: { label: string; value: string; tone?: string }) {
  return (
    <div className="flex justify-between gap-3 py-0.5">
      <span className="text-text-faint">{label}</span>
      <span className={`num text-right ${tone ?? "text-text"}`}>{value}</span>
    </div>
  );
}

function IconBtn({
  title,
  onClick,
  disabled,
  children,
}: {
  title: string;
  onClick: () => void;
  disabled?: boolean;
  children: React.ReactNode;
}) {
  return (
    <button
      title={title}
      aria-label={title}
      onClick={onClick}
      disabled={disabled}
      className="rounded px-2 py-1 text-text-dim hover:text-text hover:bg-bg-raised disabled:opacity-40"
    >
      {children}
    </button>
  );
}

// Иконки — простые SVG-контуры: символы вроде ⧉ и 🗑 в браузере без
// эмодзи-шрифта превращались в пустые квадраты
function Icon({ d }: { d: string }) {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d={d} />
    </svg>
  );
}

/** Ставка сейчас — как она действует на ногу: лонг платит положительную
 * ставку, шорт её получает. Голая ставка «+0.077%» у лонга читалась как доход. */
function FundingNowLine({ l }: { l: PortfolioLeg }) {
  const rate = num(l.fundingRateDayPct);
  if (rate === null) return <Line label="фандинг сейчас" value="—" />;
  const effect = l.side === "long" ? -rate : rate;
  return (
    <Line
      label="фандинг сейчас"
      value={`${effect >= 0 ? "получаете" : "платите"} ${Math.abs(effect).toFixed(4)}%/сут`}
      tone={signColor(effect)}
    />
  );
}
