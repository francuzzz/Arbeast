// Тонкий типизированный слой над REST-эндпоинтами бэкенда.
// Все числа с биржи приходят строками (Decimal) — сознательно не парсим их
// во float здесь, чтобы не терять точность раньше времени.

const BASE = "/api";
const TOKEN_KEY = "arbeast-token";
// Ключ до переименования продукта. Читаем его, чтобы открытая вкладка не
// потребовала вводить токен заново.
const LEGACY_TOKEN_KEY = "arbist-token";

/** Токен доступа берётся один раз из ссылки и дальше живёт в браузере.
 *
 * Через туннель приложение публично, поэтому API закрыт общим секретом.
 * Ссылку с `?token=` открывают один раз: токен сохраняется, а из адресной
 * строки убирается, чтобы не светиться в истории и при копировании ссылки.
 */
function readToken(): string {
  try {
    const fromUrl = new URLSearchParams(window.location.search).get("token");
    if (fromUrl) {
      localStorage.setItem(TOKEN_KEY, fromUrl);
      const url = new URL(window.location.href);
      url.searchParams.delete("token");
      window.history.replaceState(null, "", url.toString());
      return fromUrl;
    }
    const saved = localStorage.getItem(TOKEN_KEY);
    if (saved) return saved;
    const legacy = localStorage.getItem(LEGACY_TOKEN_KEY);
    if (legacy) {
      localStorage.setItem(TOKEN_KEY, legacy);
      localStorage.removeItem(LEGACY_TOKEN_KEY);
      return legacy;
    }
    return "";
  } catch {
    return "";
  }
}

let token = typeof window !== "undefined" ? readToken() : "";

export function setToken(value: string): void {
  token = value;
  try {
    localStorage.setItem(TOKEN_KEY, value);
  } catch {
    /* приватный режим — просто держим в памяти */
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (token) headers["X-Arbeast-Token"] = token;

  const res = await fetch(`${BASE}${path}`, { ...init, headers: { ...headers, ...init?.headers } });
  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: res.statusText }));
    throw new ApiError(describeDetail(body.detail) || res.statusText, res.status);
  }
  return res.json();
}

/** FastAPI отвечает на ошибку валидации не строкой, а списком объектов.
 *
 * Такой список молча превращался в «[object Object]» — самая частая причина
 * была безобидной (запятая вместо точки в поле спреда), но по экрану этого
 * было не понять. Разворачиваем в «поле: причина».
 */
function describeDetail(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map(describeDetail).filter(Boolean).join("; ");
  }
  if (detail && typeof detail === "object") {
    const d = detail as { msg?: unknown; loc?: unknown[] };
    if (typeof d.msg === "string") {
      // loc — путь до поля: ["body", "triggerSpreadPct"]; полезен только хвост
      const field = Array.isArray(d.loc) ? d.loc[d.loc.length - 1] : undefined;
      return field ? `${field}: ${d.msg}` : d.msg;
    }
    return JSON.stringify(detail);
  }
  return "";
}

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export type ExchangeName = "binance" | "aster";

export type Network = "testnet" | "mainnet";

export interface NetworkState {
  network: Network;
  // Предохранитель ALLOW_MAINNET. Даже снятый, охотник на бою пока только следопыт
  mainnetTradingAllowed: boolean;
  keys: Record<string, boolean>;
}

export interface ExchangeInfo {
  name: ExchangeName;
  hasCredentials: boolean;
  // Площадка только для данных: торговать через неё нельзя
  readOnly: boolean;
  testnet: boolean;
}

export interface SymbolInfo {
  symbol: string;
  base: string;
  quote: string;
  tickSize: string;
  stepSize: string;
  minQty: string;
  minNotional: string;
}

export interface DepthResponse {
  exchange: string;
  symbol: string;
  bids: [string, string][];
  asks: [string, string][];
}

export interface OpenOrder {
  exchange: string;
  symbol: string;
  orderId: string;
  clientOrderId: string;
  side: "BUY" | "SELL";
  type: string;
  status: string;
  price: string;
  qty: string;
  filledQty: string;
}

export interface StreamBookInfo {
  ageMs: number;
  bid: string;
  ask: string;
}

export interface StreamStatus {
  exchange: string;
  supported: boolean;
  connected?: boolean;
  url?: string;
  symbols?: string[];
  books?: Record<string, StreamBookInfo>;
  lastError?: string | null;
}

export interface FeesInfo {
  makerPct: string;
  takerPct: string;
  estimated: boolean;
}

export interface FundingInfo {
  ratePct: string;
  intervalHours: number;
  nextFundingTime: number;
  rate24hPct: string;
  aprPct: string;
}

export interface LegQuote {
  exchange: string;
  source: "ws" | "rest";
  bookAgeMs: number;
  last: string;
  bestBid: string;
  bestAsk: string;
  markPrice: string;
  indexPrice: string;
  fees: FeesInfo;
  funding: FundingInfo;
}

export type SpreadDirection = "A_LONG_B_SHORT" | "B_LONG_A_SHORT";

export interface SpreadSide {
  direction: SpreadDirection;
  longExchange: string;
  shortExchange: string;
  buyPrice: string;
  sellPrice: string;
  fillableQty: string;
  spreadPct: string;
  feePct: string;
  netSpreadPct: string;
  // Обратный переход через спред при закрытии и итог круга с его учётом
  exitCostPct: string;
  roundNetSpreadPct: string;
  feesEstimated: boolean;
  funding24hPct: string;
}

export interface SpreadQuote {
  symbol: string;
  qty: string;
  midSpreadPct: string;
  legs: { a: LegQuote; b: LegQuote };
  sides: SpreadSide[];
  best: SpreadSide;
}

export type OrderStyle = "IOC" | "MARKET" | "MAKER";
export type MarginMode = "cross" | "isolated";
export type JobStatus = "WAITING" | "FILLING" | "DONE" | "STOPPED" | "FAILED";

export interface StartJobRequest {
  // null — ноги разом; имя биржи — сначала на ней, потом рыночный хедж
  firstLeg?: string | null;
  symbol: string;
  totalQty: string;
  partQty: string;
  exchangeA?: string;
  exchangeB?: string;
  intervalSec?: number;
  triggerSpreadPct?: string;
  direction?: SpreadDirection | null;
  orderStyle?: OrderStyle;
  maxSlippagePct?: string;
  leverage?: number | null;
  // Кросс по умолчанию: изолированная нога ликвидируется проливом, который счёт пережил бы
  marginMode?: MarginMode;
  // Коридор TP/SL на биржах после входа, ±%; null — не ставить
  protectPct?: string | null;
  pollIntervalSec?: number;
  timeoutSec?: number | null;
  reduceOnly?: boolean;
  makerExchange?: string | null;
  makerTimeoutSec?: number;
  makerPollSec?: number;
  repegTicks?: number;
  maxEmptyParts?: number;
}

export interface JobFill {
  index: number;
  ts: number;
  direction: SpreadDirection;
  longExchange: string;
  shortExchange: string;
  buyPrice: string;
  buyQty: string;
  sellPrice: string;
  sellQty: string;
  spreadPct: string;
  realizedSpreadPct: string;
  realizedNetSpreadPct: string;
  feePct: string;
  residualDelta: string;
}

export interface Job {
  id: string;
  status: JobStatus;
  // Перекос между ногами не устранён даже сверкой — нужна ручная проверка
  unhedged: boolean;
  symbol: string;
  exchanges: [string, string];
  totalQty: string;
  partQty: string;
  triggerSpreadPct: string;
  orderStyle: OrderStyle;
  reduceOnly: boolean;
  direction: SpreadDirection | null;
  // Живой замер метрики, по которой ждём триггер (null, пока не было опроса)
  metricLabel: string;
  lastMetricPct: string | null;
  lastMetricNetPct: string | null;
  makerExchange: string | null;
  filledQty: string;
  progressPct: string;
  avgBuyPrice: string;
  avgSellPrice: string;
  avgSpreadPct: string;
  avgFeePct: string;
  avgNetSpreadPct: string;
  residualDelta: string;
  parts: number;
  error: string | null;
  startedAt: number;
  finishedAt: number | null;
  fills: JobFill[];
  log: string[];
}

export interface PositionLeg {
  exchange: string;
  side: "LONG" | "SHORT" | "FLAT";
  qty: string;
  entryPrice: string;
  markPrice: string;
  notional: string;
  unrealizedPnl: string;
  fundingPaid: string;
  fundingNext: string;
  funding24h: string;
  fundingRatePct: string;
  fundingIntervalHours: number;
  leverage: string;
  // Поля из сырого ответа биржи — набор у Binance и Aster разный, любое может быть null
  liquidationPrice: string | null;
  liquidationDistancePct: string | null;
  breakEvenPrice: string | null;
  marginType: string | null;
  updateTime: number;
}

/** Результат немедленного закрытия по стакану, с комиссиями. */
export interface CloseEstimate {
  qty: string;
  sellPrice: string;
  buyPrice: string;
  fillableQty: string;
  isPartial: boolean;
  // «Бумажный» PnL по марк-цене — та цифра, что показывает биржа
  markPnl: string;
  // Во сколько обходится проход по стакану
  slippageCost: string;
  slippageDominates: boolean;
  grossPnl: string;
  feeCost: string;
  netPnl: string;
  netPct: string;
}

export type RoundExit = "liquidation" | "terminal" | "orphan" | "stop" | "take" | "manual";

export interface ClosedRoundLeg {
  exchange: string;
  side: "LONG" | "SHORT";
  qty: string;
  entryPrice: string;
  exitPrice: string;
  openedMs: number;
  closedMs: number;
  // Открыта раньше окна истории — вход неполный
  beforeWindow: boolean;
  realized: string;
  funding: string;
  fees: string;
  net: string;
  exit: RoundExit;
  exitNote: string;
}

export interface ClosedRound {
  symbol: string;
  openedMs: number;
  closedMs: number;
  days: number;
  legs: ClosedRoundLeg[];
  realized: string;
  funding: string;
  fees: string;
  net: string;
  // Спред, взятый на входе и на выходе; null — входы и выходы шли волнами
  entrySpread: string | null;
  exitSpread: string | null;
  notional: string;
  pct: string | null;
  aprPct: string | null;
}

export interface ClosedRoundsReport {
  windowDays: number;
  rounds: ClosedRound[];
  errors: Record<string, string>;
}

export interface PositionBracket {
  pct: string;
  // От чего отсчитан: «entry» — цены входа ног, «mark» — текущие марки
  base: "entry" | "mark";
  // биржа → цены стопа и тейка
  levels: Record<string, { sl?: string; tp?: string }>;
  errors: Record<string, string>;
  updatedAt: number;
}

export interface SpreadPosition {
  symbol: string;
  // Коридор TP/SL на биржах; null — не стоит
  bracket: PositionBracket | null;
  isOpen: boolean;
  legs: PositionLeg[];
  netDelta: string;
  notional: string;
  pricePnl: string;
  fundingPnl: string;
  totalPnl: string;
  fundingNext: string;
  funding24hForecast: string;
  // С какого момента посчитан fundingPnl
  fundingSinceMs: number;
  fundingFromEntry: boolean;
  // Комиссии входа по журналу порций, USDT; null — вход неизвестен
  entryFees: string | null;
  entryFeesEstimated: boolean;
  nextFundingTime: number;
  entrySpreadPct: string;
  exitSpreadPct: string;
  hoursToFundingBreakeven: string | null;
  openedAt: number;
  close: CloseEstimate | null;
}

export interface PositionList {
  count: number;
  totalNotional: string;
  totalPnl: string;
  totalCloseNow: string;
  positions: SpreadPosition[];
}

export type GuardStatus = "WATCHING" | "CLOSING" | "TRIGGERED" | "STOPPED" | "FAILED";

export interface Guard {
  id: string;
  status: GuardStatus;
  symbol: string;
  exchanges: [string, string];
  takeProfitPct: string | null;
  takeProfitUsdt: string | null;
  stopLossPct: string | null;
  stopLossUsdt: string | null;
  orderStyle: OrderStyle;
  netPnl: string;
  netPct: string;
  qty: string;
  reason: string | null;
  jobId: string | null;
  error: string | null;
  startedAt: number;
  finishedAt: number | null;
  log: string[];
}

export interface GuardRequest {
  symbol: string;
  exchangeA?: string;
  exchangeB?: string;
  takeProfitPct?: string | null;
  takeProfitUsdt?: string | null;
  stopLossPct?: string | null;
  stopLossUsdt?: string | null;
  orderStyle?: OrderStyle;
  partQty?: string | null;
  intervalSec?: number;
  pollIntervalSec?: number;
}

export type UniverseFilter =
  | "wide"
  | "mixed"
  | "liquidity"
  | "divergence"
  | "funding"
  | "cheap_exit"
  | "volatility"
  | "manual";

export interface UniverseRow {
  symbol: string;
  // Суточный объём на более тонкой бирже
  volumeUsd: string;
  divergencePct: string;
  fundingGapPct: string;
  exitCostPct: string;
  movePct: string;
  // Закреплена человеком сверх выборки
  pinned: boolean;
  // Цены так далеко, что это разные контракты под одним тикером
  mismatch: boolean;
  // Оценка за круг по лучшим ценам — только в широком отборе
  estimateRoundPct: string | null;
}

export interface WideStatus {
  running: boolean;
  network: Network | null;
  pollSec: number;
  // Прошли порог объёма / оценены по свежим ценам
  eligible: number;
  evaluated: number;
  evaluatedAgoMs: number | null;
  exchanges: { exchange: string; instruments: number; polls: number; ageMs: number | null; error: string | null }[];
}

export interface UniverseSelection {
  filter: UniverseFilter;
  limit: number;
  totalShared: number;
  // Прошли порог объёма
  eligible: number;
  rows: UniverseRow[];
  // Исключены из фильтров как разные контракты
  mismatched: string[];
  // Что пошло не так, как просили: например, широкий отбор ещё прогревается
  note: string | null;
  wide: WideStatus | null;
}

export interface UniverseParams {
  filter: UniverseFilter;
  limit: number;
  minVolumeUsd?: string;
  symbols?: string[];
  pinned?: string[];
  usdtOnly?: boolean;
}

function universeQuery(q: URLSearchParams, u: UniverseParams): void {
  q.set("filter", u.filter);
  q.set("limit", String(u.limit));
  if (u.minVolumeUsd) q.set("minVolumeUsd", u.minVolumeUsd);
  if (u.filter === "manual" && u.symbols?.length) q.set("symbols", u.symbols.join(","));
  if (u.pinned?.length) q.set("pinned", u.pinned.join(","));
  if (u.usdtOnly === false) q.set("usdtOnly", "false");
}

export interface FundingCollectorStatus {
  network: Network;
  running: boolean;
  // Сейчас идёт проход сборщика
  busy: boolean;
  pairsTotal: number;
  // Пары, по которым есть история на обеих биржах
  pairsReady: number;
  requests: number;
  lastCycleAt: number | null;
  lastError: string | null;
  historyDays: number;
}

export interface FundingFarmRow {
  symbol: string;
  longExchange: string;
  shortExchange: string;
  // Полных дней общей истории в окне
  days: number;
  avgDailyPct: string;
  aprPct: string;
  positiveSharePct: string;
  stdevDailyPct: string;
  worstDayPct: string;
  worstStreakDays: number;
  totalPct: string;
  nowDailyPct: string | null;
  // Вход и выход: комиссии и два перехода через спред
  roundCostPct: string;
  breakevenDays: string | null;
  intervalLongH: number;
  intervalShortH: number;
  volumeUsd: string;
  exitCostPct: string;
  anomaly: boolean;
  // Спред входа сейчас по лучшим ценам в направлении позиции: плюс — шорт дороже лонга
  entrySpreadPct: string | null;
}

export interface BasisStatus {
  network: string;
  running: boolean;
  samples: number;
  lastSampleAt: number | null;
  pairs: number;
  bucketsWritten: number;
  lastError: string | null;
  exchangeErrors: Record<string, string>;
  exchanges: string[];
  bucketSec: number;
  shortWindowSec: number;
  retentionDays: number;
  history: {
    running: boolean;
    busy: boolean;
    seriesTotal: number;
    seriesReady: number;
    requests: number;
    lastCycleAt: number | null;
    errors: Record<string, string>;
  };
}

export type BasisVerdict = "go" | "maybe" | "wait" | "no";

// Оценка пары на паре бирж: стоит ли входить в спред сейчас
export interface BasisRow {
  symbol: string;
  exchangeA: string;
  exchangeB: string;
  score: number;
  verdict: BasisVerdict;
  parts: Record<string, number>;
  reasons: string[];
  historyPoints: number;
  historySource: "candles" | "buckets";
  baselinePct: string;
  sigmaPct: string;
  nearZeroSharePct: string;
  minPct: string;
  maxPct: string;
  nowPct: string;
  deviationPct: string;
  z: string;
  // Короткое окно: отклонение от среднего за последние два часа
  shortMeanPct: string | null;
  shortSigmaPct: string | null;
  shortDeviationPct: string | null;
  shortZ: string | null;
  shortPoints: number;
  // Связь ног: корреляция движений и бета
  corr: string | null;
  beta: string | null;
  // Возвратность ряда: тест Дики–Фуллера, полураспад отклонения и вердикт
  adfT: string | null;
  halfLifeH: string | null;
  meanReverting: string;
  longExchange: string;
  shortExchange: string;
  entryPct: string;
  exitCostPct: string;
  edgePct: string;
  episodes: number;
  revertedSharePct: string | null;
  medianHoldH: string | null;
  worstHoldH: string | null;
  worstAdversePct: string | null;
  likeNow: number;
  trades: number;
  winSharePct: string | null;
  avgNetPct: string | null;
  worstNetPct: string | null;
  carry7dPct: string | null;
  carry30dPct: string | null;
  positiveShare30dPct: string | null;
  carryNowPct: string | null;
  volumeUsd: string | null;
  fundingOk: boolean;
  spikeOk: boolean;
  signal: boolean;
}

export interface BasisAnalysis {
  status: BasisStatus;
  minZ: number;
  analyzed: number;
  verdicts: Record<BasisVerdict, number>;
  rows: BasisRow[];
}

export interface BasisPairSeries {
  symbol: string;
  exchangeA: string;
  exchangeB: string;
  candles: { ts: number; pct: string }[];
  buckets: { ts: number; midPct: string; minPct: string; maxPct: string }[];
}

export interface FundingFarm {
  status: FundingCollectorStatus;
  window: number;
  minDays: number;
  analyzed: number;
  eligible: number;
  rows: FundingFarmRow[];
}

export interface FundingDay {
  day: number;
  longPct: string;
  shortPct: string;
  gapPct: string;
  cumPct: string;
}

export interface FundingPairSeries {
  symbol: string;
  longExchange: string;
  shortExchange: string;
  days: FundingDay[];
}

export interface ReferenceQuote {
  exchange: string;
  markPrice: string;
  funding24hPct: string;
  fundingRatePct: string;
  fundingIntervalHours: number;
  priceDiffPct: string;
}

export interface ScanRow {
  symbol: string;
  direction: SpreadDirection;
  longExchange: string;
  shortExchange: string;
  qty: string;
  notional: string;
  grossPct: string;
  feePct: string;
  netPct: string;
  exitCostPct: string;
  roundNetPct: string;
  // Спред в обратную сторону: что дало бы немедленное закрытие
  reversePct: string;
  funding24hPct: string;
  fillableQty: string;
  isFillable: boolean;
  // Разные контракты под одним тикером: «спред» — ошибка, входить нельзя
  priceMismatch: boolean;
  source: "ws" | "rest" | "mixed";
  bookAgeMs: number;
  // Третья площадка для сравнения; null, если инструмента там нет
  reference: ReferenceQuote | null;
}

export type HunterStatus = "HUNTING" | "STOPPED" | "FAILED";

export interface HunterShot {
  ts: number;
  symbol: string;
  netPct: string;
  grossPct: string;
  qty: string;
  longExchange: string;
  shortExchange: string;
  jobId: string;
  guardId: string | null;
}

export interface Hunter {
  id: string;
  status: HunterStatus;
  minRoundPct: string;
  notional: string;
  legNotional: string;
  marginPerPosition: string | null;
  marginPerLeg: string;
  marginBudgetPerExchange: string;
  leverage: number;
  maxLeverage: number;
  liquidationMovePct: string;
  exchanges: [string, string];
  maxPositions: number;
  orderStyle: OrderStyle;
  firstLeg: string | null;
  exitSlippageBufferPct: string;
  maxMove15mPct: string;
  // Сколько кандидатов отсеял каждый фильтр с начала охоты
  skips: Record<string, number>;
  guardOrderStyle: OrderStyle;
  // Следопыт: считает и пишет в журнал, ордеров не ставит
  dryRun: boolean;
  universeFilter: UniverseFilter;
  universeLimit: number;
  minVolumeUsd: string;
  pinned: string[];
  usdtOnly: boolean;
  maxExitCostPct: string | null;
  takeProfitPct: string | null;
  takeProfitUsdt: string | null;
  stopLossPct: string | null;
  stopLossUsdt: string | null;
  scannedAt: number;
  bestNow: ScanRow | null;
  busy: string[];
  error: string | null;
  startedAt: number;
  finishedAt: number | null;
  shots: HunterShot[];
  log: string[];
}

export interface HunterRequest {
  minRoundPct: string;
  marginPerPosition?: string;
  notional?: string;
  exchangeA?: string;
  exchangeB?: string;
  symbols?: string[] | null;
  maxPositions?: number;
  orderStyle?: OrderStyle;
  // null — ноги разом; имя биржи — сначала на ней, потом рыночный хедж
  firstLeg?: string | null;
  exitSlippageBufferPct?: string;
  maxMove15mPct?: string;
  maxSlippagePct?: string;
  // Какие пары обходить: фильтр выборки и её размер
  universeFilter?: UniverseFilter;
  universeLimit?: number;
  minVolumeUsd?: string;
  pinned?: string[] | null;
  usdtOnly?: boolean;
  dryRun?: boolean;
  maxExitCostPct?: string | null;
  leverage?: number;
  maxLeverage?: number;
  parts?: number;
  intervalSec?: number;
  pollIntervalSec?: number;
  takeProfitPct?: string | null;
  takeProfitUsdt?: string | null;
  stopLossPct?: string | null;
  stopLossUsdt?: string | null;
  guardOrderStyle?: OrderStyle;
}

export interface SpreadHistoryPoint {
  t: number;
  // Расхождение середин стаканов, со знаком: >0 — дороже на первой бирже
  divPct: string;
  // Цена одного перехода через спред; круг требует двух
  costPct: string;
  feePct: string;
  grossPct: string;
  roundNetPct: string;
}

export interface SpreadHistory {
  symbol: string;
  exchanges: [string, string];
  minutes: number;
  points: SpreadHistoryPoint[];
}

export interface HuntRound {
  id: string;
  hunterId: string;
  symbol: string;
  longExchange: string;
  shortExchange: string;
  qty: string;
  legNotional: string;
  leverage: number;
  entryTs: number;
  entryNetPct: string;
  entryGrossPct: string;
  // null у кругов, записанных до появления метрики
  entryRoundPct: string | null;
  exitTs: number | null;
  exitReason: string | null;
  isClosed: boolean;
  // Круг следопыта: посчитан, но ордеров не было
  dry: boolean;
  filled: boolean;
  durationSec: number | null;
  // null, если итог не удалось посчитать (биржа не ответила) или вход не состоялся
  netUsdt: string | null;
  realizedUsdt: string | null;
  fundingUsdt: string | null;
  commissions: Record<string, string>;
}

export interface HuntSummary {
  rounds: number;
  closed: number;
  unfilled: number;
  wins: number;
  losses: number;
  winRatePct: string;
  netUsdt: string;
  bestUsdt: string | null;
  worstUsdt: string | null;
  commissions: Record<string, string>;
  avgDurationSec: number | null;
}

export interface HuntHistory {
  rounds: HuntRound[];
  summary: HuntSummary;
  // Круги следопыта считаются отдельно — складывать их с настоящими нельзя
  paperSummary: HuntSummary;
}

export interface AlertHit {
  ts: number;
  symbol: string;
  grossPct: string;
  netPct: string;
  roundNetPct: string;
  qty: string;
  longExchange: string;
  shortExchange: string;
}

export interface SpreadAlert {
  id: string;
  status: "WATCHING" | "STOPPED" | "FAILED";
  minRoundPct: string;
  notional: string;
  exchanges: [string, string];
  cooldownSec: number;
  requireFillable: boolean;
  scannedAt: number;
  bestNow: ScanRow | null;
  error: string | null;
  startedAt: number;
  hits: AlertHit[];
}

export interface PnlLeg {
  exchange: string;
  quote: string;
  realized: string;
  funding: string;
  commissionByAsset: Record<string, string>;
  netQuote: string;
  rows: { ts: number; exchange: string; symbol: string; type: string; amount: string; asset: string }[];
}

// Исполненная порция из журнала на диске: цены обеих ног по каждому входу
export interface FillEntry {
  id: string;
  jobId: string;
  origin: "manual" | "hunter" | "guard" | string;
  symbol: string;
  ts: number;
  reduceOnly: boolean;
  longExchange: string;
  shortExchange: string;
  buyQty: string;
  buyPrice: string;
  sellQty: string;
  sellPrice: string;
  spreadPct: string;
  feePct: string;
  netPct: string;
  orderStyle: string;
  // Восстановлена задним числом из журнала событий и сделок биржи
  backfilled: boolean;
  // Фактические комиссии по данным биржи: {биржа: {актив: сумма}}, со знаком минус
  commissions: Record<string, Record<string, string>>;
  // Все комиссии порции в USDT; чужой актив — по текущему курсу. null — курса нет
  commissionUsdt: string | null;
  // false — биржа ещё не показала начисления, подбираются в фоне
  commissionsReady: boolean;
}

// Капитал по всем биржам с ключами — независимо от выбранной пары
export interface VenueCapital {
  exchange: string;
  error: string | null;
  wallet: string | null;
  unrealized: string | null;
  // Капитал: кошелёк плюс нереализованный PnL
  equity: string | null;
  available: string | null;
  used: string | null;
  maintenanceMargin: string | null;
  // Доля капитала, съеденная поддерживающей маржой; 100% — ликвидация
  maintenanceRatioPct: string | null;
  freePct: string | null;
  // Номинал позиций биржи: сумма |qty|·mark
  notional: string;
  leverage: string | null;
  positions: number;
}

export interface CapitalReport {
  wallet: string;
  unrealized: string;
  equity: string;
  available: string;
  used: string;
  // Номинал всех ног: у связки обе ноги, поэтому вдвое больше её размера
  notional: string;
  leverage: string | null;
  venues: VenueCapital[];
  warnings: string[];
  transfers: { from: string; to: string; amount: string; reason: string }[];
}

// Снимок капитала раз в 15 минут
export interface CapitalPoint {
  ts: number;
  equity: number;
  // Капитал без переводов: только торговля, фандинг и комиссии
  result: number;
  wallet: number;
  unrealized: number;
  available: number;
  notional: number;
  // Переводы с прошлого снимка: + внесено, − выведено
  flows: number;
  venues: Record<string, number>;
}

export interface CapitalHistory {
  stepSec: number;
  points: CapitalPoint[];
}

export interface IncomeTotals {
  funding: string;
  realized: string;
  // Со знаком минус; токен биржи пересчитан в USDT по текущему курсу
  commission: string;
  net: string;
}

// Доходность по начислениям бирж за 30 дней: окна, дни, монеты
export interface IncomeReport {
  windows: Record<"24h" | "7d" | "30d", IncomeTotals & { days: number }>;
  byExchange: Record<string, IncomeTotals>;
  bySymbol: { symbol: string; "24h": string; "7d": string; "30d": string }[];
  // Связки: обе ноги символа по всем биржам, статьи по окнам
  pairs: { symbol: string; windows: Record<"24h" | "7d" | "30d", IncomeTotals> }[];
  daily: (IncomeTotals & { day: number })[];
  errors: Record<string, string>;
  truncated: string[];
}

// Портфель: позиции, внесённые руками (спот в стейкинге, Variational и т. п.)
export type PortfolioVenue = "binance" | "aster" | "gate" | "bybit" | "hyperliquid" | "variational";
export type LegKind = "spot" | "futures";

export interface PortfolioLegInput {
  side: "long" | "short";
  venue: PortfolioVenue;
  kind: LegKind;
  qty: string | null;
  openPrice: string | null;
  leverage: string | null;
  // $; null — по тейкерской ставке площадки
  openFee: string | null;
  // Годовые спота (стейкинг), %
  yieldApr: string | null;
  closePrice?: string | null;
  closeFee?: string | null;
}

export interface PortfolioLeg extends PortfolioLegInput {
  price: string | null;
  // Цена — ориентир с другой площадки (у биржи нет такого спота)
  priceReference: string | null;
  notional: string | null;
  margin: string | null;
  pnl: string | null;
  pnlPct: string | null;
  funding: string | null;
  // Истории ставок нет (Variational) — оценка по текущей ставке
  fundingEstimated: boolean;
  fundingPayments: number;
  fundingRateDayPct: string | null;
  staking: string | null;
  fees: string | null;
  feesEstimated: boolean;
  error: string | null;
}

export interface PortfolioPositionInput {
  base: string;
  openedAt: number;
  note: string;
  legs: PortfolioLegInput[];
}

export interface PortfolioPosition {
  id: string;
  base: string;
  symbol: string;
  openedAt: number;
  closedAt: number | null;
  status: "open" | "closed";
  draft: boolean;
  note: string;
  days: number;
  legs: PortfolioLeg[];
  pnl: string;
  funding: string;
  staking: string;
  fees: string;
  margin: string;
  profit: string;
  aprPct: string | null;
  // Фандинг и стейкинг за сутки по текущим ставкам — к марже, в годовых
  incomeAprNowPct: string | null;
  entrySpreadPct: string | null;
  spreadNowPct: string | null;
  delta: string | null;
}

export interface PnlReport {
  symbol: string | null;
  sinceMs: number;
  realized: string;
  funding: string;
  commissionByAsset: Record<string, string>;
  // Комиссии в чужих активах, приведённые к USDT, и курсы пересчёта
  commissionConverted: string;
  commissionUnpriced: Record<string, string>;
  rates: Record<string, string>;
  net: string;
  // С открытыми позициями: реализованное за период плюс нереализованное
  // сейчас. null — позиции узнать не удалось
  unrealized: string | null;
  total: string | null;
  pairs: PnlPair[];
  trades: number;
  legs: PnlLeg[];
}

// Итог по связке: обе ноги символа вместе, вместе с открытыми позициями.
// Биржа считает реализованное от средней цены входа, и по одной ноге связка
// может выглядеть убыточной, когда зеркальная прибыль лежит на другой
export interface PnlPair {
  symbol: string;
  realized: string;
  funding: string;
  commission: string;
  unrealized: string;
  openLegs: number;
  closedNet: string;
  total: string;
}

export interface DataDirState {
  path: string;
  // Можно ли писать журнал и состояние сторожей
  writable: boolean;
  // Папка новая и пустая: первый запуск — или хранилище не подключилось
  fresh: boolean;
  error: string | null;
}

export interface Health {
  status: "ok" | "degraded";
  network: Network;
  binance: { testnet: boolean; keys: boolean };
  aster: { testnet: boolean; keys: boolean };
  data: DataDirState | null;
}

export const api = {
  portfolioMeta: () =>
    request<{ venues: PortfolioVenue[]; spotVenues: PortfolioVenue[]; takerFees: Record<string, string> }>(
      "/portfolio/meta"
    ),
  portfolioList: (status: "open" | "closed") => request<PortfolioPosition[]>(`/portfolio?status=${status}`),
  portfolioCreate: (body: PortfolioPositionInput) =>
    request<PortfolioPosition>("/portfolio", { method: "POST", body: JSON.stringify(body) }),
  portfolioUpdate: (id: string, body: PortfolioPositionInput) =>
    request<PortfolioPosition>(`/portfolio/${id}`, { method: "PUT", body: JSON.stringify(body) }),
  portfolioDelete: (id: string) => request<{ deleted: string }>(`/portfolio/${id}`, { method: "DELETE" }),
  portfolioDuplicate: (id: string) => request<PortfolioPosition>(`/portfolio/${id}/duplicate`, { method: "POST" }),
  portfolioClose: (id: string, legs?: { closePrice?: string; closeFee?: string }[]) =>
    request<PortfolioPosition>(`/portfolio/${id}/close`, { method: "POST", body: JSON.stringify({ legs }) }),
  portfolioReopen: (id: string) => request<PortfolioPosition>(`/portfolio/${id}/reopen`, { method: "POST" }),
  portfolioPrice: (base: string, venue: string, kind: string) =>
    request<{ price: string; reference: string | null }>(
      `/portfolio/price?${new URLSearchParams({ base, venue, kind }).toString()}`
    ),
  health: () => request<Health>("/health"),
  exchanges: () => request<ExchangeInfo[]>("/market/exchanges"),
  network: () => request<NetworkState>("/network"),
  setNetwork: (network: Network) =>
    request<NetworkState>("/network", { method: "POST", body: JSON.stringify({ network }) }),
  streams: () => request<StreamStatus[]>("/market/streams"),
  symbols: (exchange: string) => request<SymbolInfo[]>(`/market/${exchange}/symbols`),
  depth: (exchange: string, symbol: string, limit = 12) =>
    request<DepthResponse>(`/market/${exchange}/depth?symbol=${symbol}&limit=${limit}`),

  balance: (exchange: string) => request<Record<string, string>>(`/account/${exchange}/balance`),
  positions: (exchange: string, symbol?: string) =>
    request<unknown[]>(`/account/${exchange}/positions${symbol ? `?symbol=${symbol}` : ""}`),
  openOrders: (exchange: string, symbol?: string) =>
    request<OpenOrder[]>(`/account/${exchange}/orders${symbol ? `?symbol=${symbol}` : ""}`),

  spreadQuote: (params: { symbol: string; a: string; b: string; qty?: string; depth?: number }) => {
    const q = new URLSearchParams({ symbol: params.symbol, a: params.a, b: params.b });
    if (params.qty) q.set("qty", params.qty);
    if (params.depth) q.set("depth", String(params.depth));
    return request<SpreadQuote>(`/spread/quote?${q.toString()}`);
  },

  startJob: (body: StartJobRequest) =>
    request<Job>("/executor/start", { method: "POST", body: JSON.stringify(body) }),
  listJobs: () => request<Job[]>("/executor/jobs"),
  getJob: (id: string) => request<Job>(`/executor/jobs/${id}`),
  stopJob: (id: string) => request<{ stopped: string }>(`/executor/jobs/${id}/stop`, { method: "POST" }),

  startGuard: (body: GuardRequest) =>
    request<Guard>("/protection/start", { method: "POST", body: JSON.stringify(body) }),
  listGuards: () => request<Guard[]>("/protection/guards"),
  stopGuard: (id: string) =>
    request<{ stopped: string }>(`/protection/guards/${id}/stop`, { method: "POST" }),

  fills: (params: { symbol?: string; origin?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (params.symbol) q.set("symbol", params.symbol);
    if (params.origin) q.set("origin", params.origin);
    if (params.limit) q.set("limit", String(params.limit));
    return request<FillEntry[]>(`/executor/fills?${q.toString()}`);
  },
  capital: () => request<CapitalReport>("/account/capital"),
  income: () => request<IncomeReport>("/account/income"),
  capitalHistory: (hours: number) => request<CapitalHistory>(`/account/capital/history?hours=${hours}`),
  pnl: (params: { symbol?: string; a: string; b: string; hours: number }) => {
    const q = new URLSearchParams({ a: params.a, b: params.b, hours: String(params.hours) });
    if (params.symbol) q.set("symbol", params.symbol);
    return request<PnlReport>(`/pnl?${q.toString()}`);
  },
  scan: (params: { a: string; b: string; notional: string; ref?: string; universe: UniverseParams }) => {
    const q = new URLSearchParams({ a: params.a, b: params.b, notional: params.notional });
    if (params.ref) q.set("ref", params.ref);
    universeQuery(q, params.universe);
    return request<ScanRow[]>(`/scanner/spreads?${q.toString()}`);
  },
  fundingFarm: (p: {
    a: string;
    b: string;
    window: number;
    minSharePct: number;
    minVolumeUsd: string;
    anomalies: boolean;
  }) => {
    const q = new URLSearchParams({
      a: p.a,
      b: p.b,
      window: String(p.window),
      minSharePct: String(p.minSharePct),
      minVolumeUsd: p.minVolumeUsd,
      anomalies: String(p.anomalies),
    });
    return request<FundingFarm>(`/funding/farm?${q.toString()}`);
  },
  basisAnalyze: (p: { exchanges: string[]; minScore: number; minZ: number; fundingOnly: boolean; minVolumeUsd: string }) => {
    const q = new URLSearchParams({
      exchanges: p.exchanges.join(","),
      minScore: String(p.minScore),
      minZ: String(p.minZ),
      fundingOnly: String(p.fundingOnly),
      minVolumeUsd: p.minVolumeUsd,
    });
    return request<BasisAnalysis>(`/basis/analyze?${q.toString()}`);
  },
  basisPair: (p: { symbol: string; a: string; b: string; window: number }) => {
    const q = new URLSearchParams({ symbol: p.symbol, a: p.a, b: p.b, window: String(p.window) });
    return request<BasisPairSeries>(`/basis/pair?${q.toString()}`);
  },
  fundingPair: (p: { symbol: string; a: string; b: string; days: number }) => {
    const q = new URLSearchParams({ symbol: p.symbol, a: p.a, b: p.b, days: String(p.days) });
    return request<FundingPairSeries>(`/funding/pair?${q.toString()}`);
  },
  universe: (params: { a: string; b: string } & UniverseParams) => {
    const q = new URLSearchParams({ a: params.a, b: params.b });
    universeQuery(q, params);
    return request<UniverseSelection>(`/universe?${q.toString()}`);
  },
  createAlert: (body: { minRoundPct: string; notional: string; exchangeA?: string; exchangeB?: string }) =>
    request<SpreadAlert>("/scanner/alerts", { method: "POST", body: JSON.stringify(body) }),
  listAlerts: () => request<SpreadAlert[]>("/scanner/alerts"),
  stopAlert: (id: string) =>
    request<{ stopped: string }>(`/scanner/alerts/${id}/stop`, { method: "POST" }),

  // sinceMs — догрузка: без него график каждый опрос забирал всё окно заново
  spreadHistory: (params: {
    symbol: string;
    a: string;
    b: string;
    minutes: number;
    sinceMs?: number;
  }) => {
    const q = new URLSearchParams({
      symbol: params.symbol,
      a: params.a,
      b: params.b,
      minutes: String(params.minutes),
    });
    if (params.sinceMs) q.set("sinceMs", String(params.sinceMs));
    return request<SpreadHistory>(`/spread/history?${q.toString()}`);
  },

  startHunter: (body: HunterRequest) =>
    request<Hunter>("/hunter/start", { method: "POST", body: JSON.stringify(body) }),
  listHunters: () => request<Hunter[]>("/hunter/list"),
  hunterHistory: (limit = 100) => request<HuntHistory>(`/hunter/history?limit=${limit}`),
  tuneHunter: (id: string, body: { minRoundPct?: string; maxMove15mPct?: string; maxExitCostPct?: string }) =>
    request<Hunter>(`/hunter/${id}/settings`, { method: "POST", body: JSON.stringify(body) }),
  stopHunter: (id: string, stopGuards = false) =>
    request<{ stopped: string }>(`/hunter/${id}/stop?stopGuards=${stopGuards}`, {
      method: "POST",
    }),

  closedRounds: (refresh = false) =>
    request<ClosedRoundsReport>(`/position/closed${refresh ? "?refresh=true" : ""}`),
  setBracket: (symbol: string, exchanges: string[], pct: string) =>
    request<PositionBracket>("/position/bracket", {
      method: "POST",
      body: JSON.stringify({ symbol, exchanges, pct }),
    }),
  dropBracket: (symbol: string) =>
    request<{ removed: string }>(`/position/bracket/${encodeURIComponent(symbol)}`, { method: "DELETE" }),
  positionMarginMode: (exchange: string, symbol: string, mode: MarginMode) =>
    request<{ exchange: string; symbol: string; mode: MarginMode | null }>("/position/margin-mode", {
      method: "POST",
      body: JSON.stringify({ exchange, symbol, mode }),
    }),
  positionList: (params: { a?: string; b?: string } = {}) =>
    request<PositionList>(params.a && params.b ? `/position/list?a=${params.a}&b=${params.b}` : `/position/list`),
  spreadPosition: (params: { symbol: string; a: string; b: string }) =>
    request<SpreadPosition>(
      `/position/spread?symbol=${params.symbol}&a=${params.a}&b=${params.b}`
    ),
};
