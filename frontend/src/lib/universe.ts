import type { UniverseFilter } from "./api";

/** Фильтры отбора пар — одна подпись и одно пояснение на всё приложение.
 *
 * Общих пар на боевой сети около 400, а скан всех разом довёл Aster до 429.
 * Поэтому сканер и охотник смотрят на выборку, а фильтр отвечает на вопрос
 * «где искать».
 */
export const UNIVERSE_FILTERS: { id: UniverseFilter; label: string; hint: string }[] = [
  { id: "liquidity", label: "Ликвидность", hint: "по объёму на более тонкой бирже — торговать можно только тем, что она вмещает" },
  { id: "divergence", label: "Расхождение", hint: "где цены разъехались прямо сейчас" },
  { id: "funding", label: "Фандинг", hint: "где ставки фандинга расходятся сильнее всего" },
  { id: "cheap_exit", label: "Дешёвый выход", hint: "где переход через спред дешевле всего — окупается и малое расхождение" },
  { id: "volatility", label: "Волатильность", hint: "где цена сильнее всего ходит за сутки" },
  { id: "manual", label: "Свой список", hint: "пары через запятую; порог объёма к ним не применяется" },
];

export const DEFAULT_UNIVERSE_LIMIT = 30;

/** «btcusdt, eth usdt;SOLUSDT» → ["BTCUSDT", "ETHUSDT", "SOLUSDT"] */
export function parseSymbols(raw: string): string[] {
  return raw
    .split(/[\s,;]+/)
    .map((s) => s.trim().toUpperCase())
    .filter(Boolean);
}
