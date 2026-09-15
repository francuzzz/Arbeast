import type { UniverseFilter } from "./api";

/** Фильтры отбора пар — одна подпись и одно пояснение на всё приложение.
 *
 * Общих пар на боевой сети около 400, а скан всех разом довёл Aster до 429.
 * Поэтому сканер и охотник смотрят на выборку, а фильтр отвечает на вопрос
 * «где искать».
 */
export const UNIVERSE_FILTERS: { id: UniverseFilter; label: string; hint: string }[] = [
  { id: "wide", label: "Весь рынок", hint: "все общие пары: оценка по лучшим ценам раз в секунду, по стакану считаются лучшие" },
  { id: "mixed", label: "Смешанный", hint: "половина — самые ликвидные, половина — где разъехалось сильнее всего за вычетом выхода" },
  { id: "liquidity", label: "Ликвидность", hint: "по объёму на более тонкой бирже — торговать можно только тем, что она вмещает" },
  { id: "divergence", label: "Расхождение", hint: "где цены разъехались прямо сейчас" },
  { id: "funding", label: "Фандинг", hint: "где ставки фандинга расходятся сильнее всего" },
  { id: "cheap_exit", label: "Дешёвый выход", hint: "где переход через спред дешевле всего — окупается и малое расхождение" },
  { id: "volatility", label: "Волатильность", hint: "где цена сильнее всего ходит за сутки" },
  { id: "manual", label: "Свой список", hint: "пары через запятую; порог объёма к ним не применяется" },
];

export const DEFAULT_UNIVERSE_FILTER: UniverseFilter = "mixed";
export const DEFAULT_UNIVERSE_LIMIT = 30;
// Порог объёма в тысячах долларов — так его удобнее вводить
export const DEFAULT_MIN_VOLUME_K = "200";

const QUOTES = ["USDT", "USDC", "USD1", "BUSD", "FDUSD"];

/** «btcusdt, rez;SOLUSDT» → ["BTCUSDT", "REZUSDT", "SOLUSDT"]: тикер без котировки — к USDT */
export function parseSymbols(raw: string): string[] {
  const out = raw
    .split(/[\s,;]+/)
    .map((s) => s.trim().toUpperCase())
    .filter(Boolean)
    .map((s) => (QUOTES.some((q) => s.endsWith(q)) ? s : `${s}USDT`));
  return [...new Set(out)];
}

/** «200» тыс. → "200000"; пусто — без порога */
export function volumeFloorUsd(thousands: string): string {
  const k = parseFloat(thousands);
  return Number.isFinite(k) && k >= 0 ? String(Math.round(k * 1000)) : "0";
}
