import { api, type Guard } from "../lib/api";
import { n, pct, signColor, exLabel } from "../lib/format";

const STATUS_LABEL: Record<Guard["status"], string> = {
  WATCHING: "следит",
  CLOSING: "закрывает",
  TRIGGERED: "закрыт",
  STOPPED: "снят",
  FAILED: "ошибка",
};

const STATUS_COLOR: Record<Guard["status"], string> = {
  WATCHING: "text-accent",
  CLOSING: "text-accent",
  TRIGGERED: "text-up",
  STOPPED: "text-text-dim",
  FAILED: "text-down",
};

export function GuardsPanel({ guards, onChanged }: { guards: Guard[]; onChanged: () => void }) {
  if (guards.length === 0) return null;

  async function stop(id: string) {
    await api.stopGuard(id).catch(() => {});
    onChanged();
  }

  return (
    <div className="border-b border-bg-border">
      <div className="px-3 py-1.5 text-[11px] uppercase tracking-wide text-text-faint">
        Защита позиции
      </div>
      <div className="divide-y divide-bg-border">
        {guards.map((g) => (
          <div key={g.id} className="px-3 py-2 flex items-center gap-3 text-sm">
            <span className={`text-xs w-20 shrink-0 ${STATUS_COLOR[g.status]}`}>
              {STATUS_LABEL[g.status]}
            </span>
            <span className="font-medium w-20 shrink-0">{g.symbol}</span>
            <span className="text-xs text-text-dim capitalize w-32 shrink-0">
              {exLabel(g.exchanges[0])} ⇄ {exLabel(g.exchanges[1])}
            </span>

            <span className="text-xs flex gap-2 w-44 shrink-0">
              {(g.takeProfitPct || g.takeProfitUsdt) && (
                <span className="text-up">
                  TP {g.takeProfitPct ? `${g.takeProfitPct}%` : `${g.takeProfitUsdt} USDT`}
                </span>
              )}
              {(g.stopLossPct || g.stopLossUsdt) && (
                <span className="text-down">
                  SL {g.stopLossPct ? `${g.stopLossPct}%` : `${g.stopLossUsdt} USDT`}
                </span>
              )}
            </span>

            <span className="flex-1 text-xs text-text-faint">
              закрытие сейчас{" "}
              <span className={`num ${signColor(g.netPnl)}`}>
                {n(g.netPnl, 2)} USDT
              </span>{" "}
              <span className={`num ${signColor(g.netPct)}`}>{pct(g.netPct, 3)}</span>
            </span>

            {g.reason && <span className="text-xs text-up">{g.reason}</span>}
            {g.error && <span className="text-xs text-down">{g.error}</span>}

            {g.status === "WATCHING" && (
              <button
                onClick={() => stop(g.id)}
                className="text-xs px-2 py-1 rounded border border-down/40 text-down hover:bg-down/10"
              >
                снять
              </button>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
