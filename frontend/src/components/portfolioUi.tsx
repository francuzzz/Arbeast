import { n, signColor } from "../lib/format";

// Общие кусочки карточек портфеля: у биржевых и ручных позиций один вид

export const num = (v: string | null | undefined) => (v === null || v === undefined || v === "" ? null : parseFloat(v));
export const usd = (v: string | number | null | undefined, digits = 2) => {
  const x = typeof v === "number" ? v : num(v);
  return x === null || !Number.isFinite(x) ? "—" : `${x >= 0 ? "+" : "−"}$${Math.abs(x).toFixed(digits)}`;
};
export const plainUsd = (v: string | null | undefined) => {
  const x = num(v);
  return x === null ? "—" : `$${x.toFixed(2)}`;
};
export const pctS = (v: string | number | null | undefined, digits = 2) => {
  const x = typeof v === "number" ? v : num(v);
  return x === null || !Number.isFinite(x) ? "—" : `${x >= 0 ? "+" : ""}${x.toFixed(digits)}%`;
};
// Объём без хвоста нулей: «1,200» вместо «1,200.0000» — иначе строка под
// монетой не влезает в колонку
export const qtyLabel = (v: string) => n(v, Number.isInteger(parseFloat(v)) ? 0 : 4);
export const age = (days: number) => (days < 1 ? `${Math.max(1, Math.round(days * 24))}ч` : `${Math.floor(days)}д`);

export function SectionTitle({ title, hint, children }: { title: string; hint: string; children?: React.ReactNode }) {
  return (
    <div className="px-3 py-1.5 border-y border-bg-border bg-bg-raised/40 flex items-center gap-x-4 gap-y-1 flex-wrap">
      <span className="text-[11px] uppercase tracking-wide text-text-dim font-medium">{title}</span>
      <span className="text-[11px] text-text-faint">{hint}</span>
      {children}
    </div>
  );
}

/** Сводка раздела — одинаковая у биржевых и ручных позиций. */
export function TotalsLine({
  count,
  margin,
  incomeLabel,
  income,
  profit,
  nowApr,
}: {
  count: number;
  margin: number;
  incomeLabel: string;
  income: number;
  profit: number;
  nowApr: number | null;
}) {
  return (
    <div className="flex items-center gap-4 text-xs text-text-faint flex-wrap">
      <span>
        позиций <b className="text-text num">{count}</b>
      </span>
      <span>
        маржа <b className="text-text num">${margin.toFixed(2)}</b>
      </span>
      <span>
        {incomeLabel} <b className={`num ${signColor(income)}`}>{usd(income)}</b>
      </span>
      <span>
        итог <b className={`num ${signColor(profit)}`}>{usd(profit)}</b>
      </span>
      {nowApr !== null && (
        <span title="фандинг и стейкинг за сутки по текущим ставкам — к марже, в годовых">
          доход сейчас <b className={`num ${signColor(nowApr)}`}>{pctS(nowApr, 1)}</b>
        </span>
      )}
    </div>
  );
}

export function Badge({ tone, children }: { tone: "up" | "dim" | "accent"; children: React.ReactNode }) {
  const cls = tone === "up" ? "text-up border-up/40 bg-up/10" : tone === "accent" ? "text-accent border-accent/40 bg-accent/10" : "text-text-dim border-bg-border";
  return <span className={`text-[9px] font-semibold rounded-full border px-1.5 py-0.5 ${cls}`}>{children}</span>;
}

export function Metric({ label, value, tone, hint }: { label: string; value: string; tone?: string; hint?: string }) {
  return (
    <div className="text-right w-[84px]" title={hint}>
      <div className="text-[10px] text-text-faint uppercase">{label}</div>
      <div className={`num ${tone ?? "text-text"}`}>{value}</div>
    </div>
  );
}

export function Line({ label, value, tone }: { label: string; value: string; tone?: string }) {
  return (
    <div className="flex justify-between gap-3 py-0.5">
      <span className="text-text-faint">{label}</span>
      <span className={`num text-right ${tone ?? "text-text"}`}>{value}</span>
    </div>
  );
}

export function IconBtn({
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
export function Icon({ d }: { d: string }) {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d={d} />
    </svg>
  );
}

// Кнопки карточки — блок одной ширины у биржевых и ручных позиций: иначе
// метрики и APR слева от него съезжают от карточки к карточке
export const CARD_ACTIONS = "w-[250px] shrink-0 flex items-center justify-end gap-1 text-xs";

/** Плашка APR справа в карточке: итог к марже, растянутый на год. */
export function AprBox({ apr, hint }: { apr: number | null; hint: string }) {
  return (
    <div
      className={`w-[92px] rounded-lg px-3 py-1.5 text-center ${
        apr === null ? "bg-bg-raised" : apr >= 0 ? "bg-up/15 text-up" : "bg-down/15 text-down"
      }`}
      title={apr === null ? "позиции меньше суток или вход неизвестен — APR ещё не показателен" : hint}
    >
      <div className="text-lg font-semibold num leading-tight">{apr === null ? "—" : pctS(apr, 1)}</div>
      <div className="text-[10px] uppercase opacity-80">APR</div>
    </div>
  );
}

/** Ставка фандинга как она действует на ногу: лонг платит положительную
 * ставку, шорт её получает. Голая ставка «+0.077%» у лонга читалась как доход. */
export function FundingEffectLine({ side, ratePctDay }: { side: "long" | "short"; ratePctDay: number | null }) {
  if (ratePctDay === null) return <Line label="фандинг сейчас" value="—" />;
  const effect = side === "long" ? -ratePctDay : ratePctDay;
  return (
    <Line
      label="фандинг сейчас"
      value={`${effect >= 0 ? "получаете" : "платите"} ${Math.abs(effect).toFixed(4)}%/сут`}
      tone={signColor(effect)}
    />
  );
}
