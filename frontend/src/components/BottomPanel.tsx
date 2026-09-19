import { useState } from "react";
import type { FundingFarmRow, Guard, Job } from "../lib/api";
import { PositionsPanel } from "./PositionsPanel";
import { JobsPanel } from "./JobsPanel";
import { GuardsPanel } from "./GuardsPanel";
import { PnlHistory } from "./PnlHistory";
import { BalancesPanel } from "./BalancesPanel";
import { ScannerPanel } from "./ScannerPanel";
import { HunterPanel } from "./HunterPanel";
import { FundingPanel } from "./FundingPanel";
import { BasisPanel } from "./BasisPanel";

type Tab = "scanner" | "hunter" | "funding" | "basis" | "positions" | "jobs" | "pnl" | "balances";

const TABS: { id: Tab; label: string; badge?: (jobs: Job[], guards: Guard[]) => number }[] = [
  { id: "scanner", label: "Сканер" },
  { id: "hunter", label: "Охотник" },
  { id: "funding", label: "Фандинг" },
  { id: "basis", label: "Анализатор" },
  { id: "positions", label: "Позиции" },
  {
    id: "jobs",
    label: "Активные триггеры",
    badge: (jobs, guards) =>
      jobs.filter((j) => j.status === "WAITING" || j.status === "FILLING").length +
      guards.filter((g) => g.status === "WATCHING" || g.status === "CLOSING").length,
  },
  { id: "pnl", label: "История PnL" },
  { id: "balances", label: "Балансы" },
];

interface Props {
  // Обе ноги торгуемые: у неторговой площадки позиций не бывает
  tradeable: boolean;
  jobs: Job[];
  guards: Guard[];
  onJobsChanged: () => void;
  exchangeA: string;
  exchangeB: string;
  onPickSymbol: (symbol: string) => void;
  // Открыть пару фарма в терминале: пара, направление и триггер входа
  onOpenFarm: (row: FundingFarmRow) => void;
  symbol: string;
}

export function BottomPanel({
  tradeable,
  jobs,
  guards,
  onJobsChanged,
  exchangeA,
  exchangeB,
  onPickSymbol,
  onOpenFarm,
  symbol,
}: Props) {
  // Первым показываем охотника: с него начинается работа, а позиции и так
  // видны в верхней части терминала
  const [tab, setTab] = useState<Tab>("hunter");

  return (
    <div className="rounded border border-bg-border bg-bg-panel flex flex-col min-h-[220px]">
      <div className="flex border-b border-bg-border text-sm">
        {TABS.map((t) => {
          const badge = t.badge?.(jobs, guards) ?? 0;
          return (
            <button
              key={t.id}
              onClick={() => setTab(t.id)}
              className={`px-4 py-2 flex items-center gap-1.5 ${
                tab === t.id ? "text-text border-b-2 border-accent -mb-px" : "text-text-faint hover:text-text-dim"
              }`}
            >
              {t.label}
              {badge > 0 && (
                <span className="text-[10px] bg-up/20 text-up rounded-full px-1.5 py-0.5 num">{badge}</span>
              )}
            </button>
          );
        })}
      </div>
      <div className="flex-1 overflow-y-auto">
        {tab === "scanner" && (
          <ScannerPanel exchangeA={exchangeA} exchangeB={exchangeB} onPick={onPickSymbol} />
        )}
        {tab === "hunter" && (
          <HunterPanel
            exchangeA={exchangeA}
            exchangeB={exchangeB}
            tradeable={tradeable}
            onPickSymbol={onPickSymbol}
          />
        )}
        {tab === "funding" && (
          <FundingPanel exchangeA={exchangeA} exchangeB={exchangeB} onOpenFarm={onOpenFarm} />
        )}
        {tab === "basis" && <BasisPanel />}
        {tab === "positions" && (
          <PositionsPanel
            exchangeA={exchangeA}
            exchangeB={exchangeB}
            tradeable={tradeable}
            onSymbol={onPickSymbol}
          />
        )}
        {tab === "jobs" && (
          <>
            <GuardsPanel guards={guards} onChanged={onJobsChanged} />
            <JobsPanel jobs={jobs} onChanged={onJobsChanged} />
          </>
        )}
        {tab === "pnl" && (
          <PnlHistory jobs={jobs} exchangeA={exchangeA} exchangeB={exchangeB} symbol={symbol} />
        )}
        {tab === "balances" && <BalancesPanel exchangeA={exchangeA} exchangeB={exchangeB} />}
      </div>
    </div>
  );
}
