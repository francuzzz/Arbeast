/** Цена как её показывает биржа: точность по величине, без потери знаков.
 *
 * Фиксированные четыре знака врали на дешёвых монетах: вход по 0.026250
 * превращался в 0.0263, и посчитать по такой цене результат было нельзя.
 */
export function price(v: string | number | null | undefined): string {
  if (v === null || v === undefined) return "—";
  const num = typeof v === "string" ? parseFloat(v) : v;
  if (!Number.isFinite(num)) return "—";
  const abs = Math.abs(num);
  const digits = abs === 0 ? 2 : abs >= 1000 ? 2 : abs >= 1 ? 4 : abs >= 0.01 ? 6 : 8;
  return num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: digits });
}

export function n(v: string | number | null | undefined, digits = 2): string {
  if (v === null || v === undefined) return "—";
  const num = typeof v === "string" ? parseFloat(v) : v;
  if (Number.isNaN(num)) return "—";
  // Крошечное отрицательное значение после округления даёт "-0.00" — знак минуса
  // при нуле выглядит как ошибка, поэтому нормализуем.
  const rounded = Math.abs(num) < 0.5 / 10 ** digits ? 0 : num;
  return rounded.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function pct(v: string | number | null | undefined, digits = 4): string {
  return `${n(v, digits)}%`;
}

/** Русская раскладка даёт запятую, а Decimal на бэкенде принимает только точку.
 * Без нормализации «0,15» уезжало на сервер как есть, тот отвечал 422, и в
 * интерфейсе вместо ошибки появлялось «[object Object]».
 */
export function decimalInput(raw: string): string {
  return raw.replace(",", ".");
}

export function signColor(v: string | number | null | undefined): string {
  const num = typeof v === "string" ? parseFloat(v) : v;
  if (num === null || num === undefined || Number.isNaN(num) || num === 0) return "text-text-dim";
  return num > 0 ? "text-up" : "text-down";
}

export function fmtTime(tsMs: number): string {
  if (!tsMs) return "—";
  const d = new Date(tsMs);
  return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

// Дата и время с секундами: журнал входов тянется на дни, одного времени мало
export function fmtDateTime(tsMs: number): string {
  if (!tsMs) return "—";
  const d = new Date(tsMs);
  return (
    d.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" }) +
    " " +
    d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" })
  );
}

export function countdown(tsMs: number): string {
  if (!tsMs) return "—";
  const diff = tsMs - Date.now();
  if (diff <= 0) return "сейчас";
  const h = Math.floor(diff / 3_600_000);
  const m = Math.floor((diff % 3_600_000) / 60_000);
  return h > 0 ? `${h}ч ${m}м` : `${m}м`;
}

/** Длительность круга: секунды у быстрых входов, минуты у остальных. */
export function dur(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 60) return `${Math.round(seconds)}с`;
  const m = Math.floor(seconds / 60);
  if (m < 60) return `${m}м ${Math.round(seconds % 60)}с`;
  return `${Math.floor(m / 60)}ч ${m % 60}м`;
}

const EXCHANGE_LABELS: Record<string, string> = {
  binance: "Binance",
  aster: "Aster",
  bybit: "Bybit",
  gate: "Gate",
  hyperliquid: "Hyperliquid",
  variational: "Variational",
};

export function exLabel(ex: string): string {
  return EXCHANGE_LABELS[ex] ?? ex;
}

// Ликвидность площадок: чем выше число, тем тоньше стакан и тем чаще на нём
// промахивается IOC.
const THINNESS: Record<string, number> = { binance: 0, bybit: 1, hyperliquid: 1, gate: 2, aster: 3 };

// Какую ногу ставить первой по умолчанию: ту, что тоньше. Промах первой ноги
// ничего не стоит, а при постановке разом промах тонкой оставлял исполненную
// ногу на толстой, и её приходилось откупать (BTWUSDT, 20.09.2026).
export function defaultFirstLeg(a: string, b: string): string {
  return (THINNESS[a] ?? 1) > (THINNESS[b] ?? 1) ? a : b;
}

// Значащих десятичных знаков в шаге цены. Биржи присылают tickSize с
// паддингом ("0.0001000"), а сырые строки цены в стакане — с ещё большим
// паддингом ("0.7347000") никак не связанным с реальным тиком, поэтому
// точность нужно брать именно из tickSize, обрезав хвостовые нули.
export function tickDecimals(tickSize: string): number {
  const trimmed = tickSize.replace(/0+$/, "");
  const dot = trimmed.indexOf(".");
  return dot === -1 ? 0 : trimmed.length - dot - 1;
}
