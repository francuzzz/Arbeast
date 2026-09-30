import { api, type CapitalReport, type IncomeReport, type PositionList, type VenueCapital } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { n, exLabel, signColor } from "../lib/format";
import { CapitalChart } from "./CapitalChart";
import { IncomePanel, yieldOf } from "./IncomePanel";
import { PairsIncome } from "./PairsIncome";
import { FillsJournal } from "./FillsJournal";

// Капитал и заработок по всем биржам с ключами — независимо от верхнего
// переключателя пары. Здесь же бывшая «История PnL»: итоги по связкам и
// журнал порций.
//
// Связка держит ноги на разных биржах: убыток одной ноги ест маржу своей биржи,
// а прибыль другой копится на чужой. 22.09.2026 по BTWUSDT на Binance было
// свободно 10 USDT из 69 при целой связке. Поэтому главное здесь — не сумма,
// а сравнение бирж: где тесно и откуда перевести маржу.

// Пороги те же, что у бэкенда (app/capital.py)
const LOW_FREE_PCT = 20;
const TARGET_FREE_PCT = 35;

type Level = "ok" | "tight" | "danger";

function level(freePct: number | null): Level {
  if (freePct === null) return "ok";
  if (freePct < LOW_FREE_PCT) return "danger";
  if (freePct < TARGET_FREE_PCT) return "tight";
  return "ok";
}

// Статус несёт и цвет, и слово: цвет в одиночку не читается при дальтонизме
const LEVEL: Record<Level, { label: string; fill: string; track: string; text: string }> = {
  ok: { label: "свободно", fill: "bg-up", track: "bg-up/15", text: "text-up" },
  tight: { label: "тесно", fill: "bg-accent", track: "bg-accent/15", text: "text-accent" },
  danger: { label: "мало маржи", fill: "bg-down", track: "bg-down/15", text: "text-down" },
};

function num(v: string | null | undefined): number | null {
  if (v === null || v === undefined) return null;
  const x = parseFloat(v);
  return Number.isFinite(x) ? x : null;
}

function signed(v: string | null | undefined, digits = 2): string {
  const x = num(v);
  if (x === null) return "—";
  return `${x >= 0 ? "+" : ""}${n(v as string, digits)}`;
}

export function BalancesPanel() {
  const cap = usePolling<CapitalReport>(() => api.capital(), 5000, []);
  // Начисления бирж меняются раз в выплату, бэкенд и так кэширует на 5 минут
  const income = usePolling<IncomeReport>(() => api.income(), 60000, []);
  // Нереализованное по открытым связкам — для строк «по связкам»
  const positions = usePolling<PositionList>(() => api.positionList(), 30000, []);
  const d = cap.data;

  if (!d) {
    return <div className="p-4 text-sm text-text-faint">{cap.error ?? "загрузка капитала…"}</div>;
  }

  return (
    <div className="flex flex-col">
      <Summary d={d} income={income.data} />
      {(d.warnings.length > 0 || d.transfers.length > 0) && <Advice d={d} />}
      {income.data ? (
        <IncomePanel income={income.data} equity={parseFloat(d.equity)} unrealized={parseFloat(d.unrealized)} />
      ) : (
        <div className="px-3 py-3 border-b border-bg-border text-xs text-text-faint">
          {income.error ?? "загрузка начислений за 30 дней…"}
        </div>
      )}
      <CapitalChart />
      <div className="grid gap-3 p-3 border-b border-bg-border [grid-template-columns:repeat(auto-fill,minmax(260px,1fr))]">
        {d.venues.map((v) => (
          <VenueCard key={v.exchange} v={v} />
        ))}
      </div>
      {income.data && <PairsIncome income={income.data} positions={positions.data} />}
      <FillsJournal />
    </div>
  );
}

/** Капитал — одна главная цифра, рядом то, из чего он сложен и во что вложен. */
function Summary({ d, income }: { d: CapitalReport; income: IncomeReport | null }) {
  const leverage = num(d.leverage);
  const equity = parseFloat(d.equity);
  const week = income?.windows["7d"];
  const month = income?.windows["30d"];
  const funding = week ? yieldOf(week.funding, week.days, equity) : null;
  // С открытыми: начисления за 30 дней плюс нереализованный PnL сейчас. Без
  // него связка выглядела бы убыточной — Binance «реализует» убыток шорта от
  // средней цены, а зеркальная прибыль лежит нереализованной на другой ноге
  const withOpen = month ? parseFloat(month.net) + parseFloat(d.unrealized) : null;
  const total = withOpen !== null ? yieldOf(withOpen, month!.days, equity) : null;
  return (
    <div className="px-3 py-3 border-b border-bg-border flex items-end gap-x-8 gap-y-3 flex-wrap">
      <div>
        <div className="text-[11px] text-text-faint uppercase tracking-wide">капитал</div>
        <div className="text-5xl font-medium leading-none mt-1">
          {n(d.equity, 2)} <span className="text-lg text-text-faint font-normal">USDT</span>
        </div>
        <div className="text-[11px] text-text-faint mt-1">
          кошельки плюс нереализованный PnL, по {d.venues.length} биржам
        </div>
      </div>

      <Stat label="кошельки" value={`${n(d.wallet, 2)} USDT`} />
      <Stat
        label="нереализованный PnL"
        value={`${signed(d.unrealized)} USDT`}
        tone={signColor(d.unrealized)}
        hint="у связок убыток одной ноги гасит прибыль другой"
      />
      <Stat
        label="в позициях"
        value={`${n(d.notional, 2)} USDT`}
        hint={`номинал всех ног · связки ≈ ${n(String(parseFloat(d.notional) / 2), 0)} USDT`}
      />
      <Stat
        label="плечо"
        value={leverage === null ? "—" : `${leverage.toFixed(2)}×`}
        hint="номинал ног / капитал"
      />
      <Stat label="свободно" value={`${n(d.available, 2)} USDT`} hint={`занято ${n(d.used, 2)} USDT`} />
      {/* Фарм фандинга: сколько он принёс и сколько это к капиталу */}
      <Stat
        label="фандинг за 7 дней"
        value={week ? `${signed(week.funding)} USDT` : "…"}
        tone={week ? signColor(week.funding) : undefined}
        hint={funding?.apr != null ? `${funding.apr >= 0 ? "+" : ""}${funding.apr.toFixed(1)}% годовых к капиталу` : undefined}
      />
      <Stat
        label="PnL к капиталу, 30 дней"
        value={total?.pct != null ? `${total.pct >= 0 ? "+" : ""}${total.pct.toFixed(2)}%` : "…"}
        tone={withOpen !== null ? signColor(withOpen) : undefined}
        hint={withOpen !== null ? `${signed(String(withOpen))} USDT с открытыми связками` : undefined}
      />
    </div>
  );
}

function Stat({ label, value, tone, hint }: { label: string; value: string; tone?: string; hint?: string }) {
  return (
    <div>
      <div className="text-[11px] text-text-faint uppercase tracking-wide">{label}</div>
      <div className={`text-base mt-0.5 ${tone ?? "text-text"}`}>{value}</div>
      {hint && <div className="text-[11px] text-text-faint">{hint}</div>}
    </div>
  );
}

function Advice({ d }: { d: CapitalReport }) {
  return (
    <div className="px-3 py-2 border-b border-bg-border text-xs space-y-1">
      {d.warnings.map((w) => (
        <div key={w} className="flex gap-2">
          <span className="text-down" aria-hidden>
            ▲
          </span>
          <span className="text-text">{w}</span>
        </div>
      ))}
      {d.transfers.map((t) => (
        <div key={`${t.from}-${t.to}`} className="flex gap-2">
          <span className="text-accent" aria-hidden>
            ⇄
          </span>
          <span className="text-text">
            Перевести ≈ <span className="num">{n(t.amount, 0)} USDT</span>: {exLabel(t.from)} →{" "}
            {exLabel(t.to)}
            <span className="text-text-faint"> — {t.reason}</span>
          </span>
        </div>
      ))}
    </div>
  );
}

function VenueCard({ v }: { v: VenueCapital }) {
  if (v.error || v.equity === null) {
    return (
      <div className="rounded border border-bg-border bg-bg-raised/40 p-3">
        <div className="text-xs font-medium">{exLabel(v.exchange)}</div>
        <div className="text-xs text-down mt-2">{v.error ?? "счёт не получен"}</div>
      </div>
    );
  }

  const equity = num(v.equity) ?? 0;
  const used = num(v.used) ?? 0;
  const freePct = num(v.freePct);
  const usedPct = equity > 0 ? Math.min(100, Math.max(0, (used / equity) * 100)) : 0;
  const lv = v.positions > 0 ? level(freePct) : "ok";
  const style = LEVEL[lv];
  const maint = num(v.maintenanceRatioPct);
  const leverage = num(v.leverage);

  return (
    <div className="rounded border border-bg-border bg-bg-raised/40">
      <div className="px-3 py-1.5 border-b border-bg-border flex items-center justify-between">
        <span className="text-xs font-medium">{exLabel(v.exchange)}</span>
        <span className="text-[11px] text-text-faint">
          {v.positions ? `позиций ${v.positions}` : "позиций нет"}
        </span>
      </div>
      <div className="p-3">
        <div className="text-[11px] text-text-faint">капитал</div>
        <div className="text-2xl leading-tight">
          {n(v.equity, 2)} <span className="text-xs text-text-faint">USDT</span>
        </div>

        {/* Шкала: сколько капитала занято маржой. Заливка — занятое, дорожка
            того же тона — свободное; цвет и слово говорят, тесно ли */}
        <div
          className={`mt-2 h-2 rounded-full ${style.track} overflow-hidden`}
          role="meter"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(usedPct)}
          aria-label={`занято ${usedPct.toFixed(0)}% капитала`}
          title={`занято ${n(v.used, 2)} USDT из ${n(v.equity, 2)} (${usedPct.toFixed(0)}%)`}
        >
          <div className={`h-full rounded-full ${style.fill}`} style={{ width: `${usedPct}%` }} />
        </div>
        <div className="flex justify-between gap-2 text-[11px] mt-1 whitespace-nowrap">
          <span className="text-text-faint">занято {usedPct.toFixed(0)}%</span>
          <span className={style.text}>
            {style.label}
            {freePct !== null ? ` · ${freePct.toFixed(0)}%` : ""}
          </span>
        </div>

        <dl className="mt-3 grid grid-cols-[1fr_auto] gap-y-1 text-xs">
          <dt className="text-text-faint">свободно</dt>
          <dd className={`num text-right ${style.text}`}>{n(v.available ?? "0", 2)}</dd>
          <dt className="text-text-faint">кошелёк</dt>
          <dd className="num text-right">{n(v.wallet ?? "0", 2)}</dd>
          <dt className="text-text-faint">нереализованный PnL</dt>
          <dd className={`num text-right ${signColor(v.unrealized ?? "0")}`}>{signed(v.unrealized)}</dd>
          <dt className="text-text-faint">номинал позиций</dt>
          <dd className="num text-right">{n(v.notional, 2)}</dd>
          <dt className="text-text-faint">плечо</dt>
          <dd className="num text-right">{leverage === null ? "—" : `${leverage.toFixed(2)}×`}</dd>
          {maint !== null && (
            <>
              <dt className="text-text-faint" title="при 100% — ликвидация">
                поддерживающая маржа
              </dt>
              <dd className={`num text-right ${maint >= 50 ? "text-down" : "text-text"}`}>
                {maint.toFixed(0)}% капитала
              </dd>
            </>
          )}
        </dl>
      </div>
    </div>
  );
}
