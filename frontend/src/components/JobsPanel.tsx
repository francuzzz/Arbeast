import { useState } from "react";
import { api, type Job } from "../lib/api";
import { n, pct, signColor, fmtTime, exLabel } from "../lib/format";

const STATUS_COLOR: Record<Job["status"], string> = {
  WAITING: "text-accent",
  FILLING: "text-up",
  DONE: "text-up",
  STOPPED: "text-text-dim",
  FAILED: "text-down",
};

const STATUS_LABEL: Record<Job["status"], string> = {
  WAITING: "ждёт триггер",
  FILLING: "заливается",
  DONE: "готово",
  STOPPED: "остановлено",
  FAILED: "ошибка",
};

/** Сколько осталось до срабатывания триггера — главное, чего не хватало в строке. */
function TriggerGauge({ job }: { job: Job }) {
  const trigger = parseFloat(job.triggerSpreadPct);
  const current = job.lastMetricPct === null ? null : parseFloat(job.lastMetricPct);
  const waiting = job.status === "WAITING";

  if (!waiting && job.parts > 0) {
    // Задача уже заливается — порог ждать больше не нужно
    return (
      <span className="text-[11px] text-text-faint w-56 shrink-0">
        порог {pct(job.triggerSpreadPct, 3)}
      </span>
    );
  }

  const gap = current === null ? null : trigger - current;
  return (
    <span className="text-[11px] w-56 shrink-0 flex items-center gap-1.5">
      <span className="text-text-faint">{job.metricLabel}</span>
      <span className={`num ${current === null ? "text-text-faint" : signColor(current)}`}>
        {current === null ? "…" : pct(current, 3)}
      </span>
      <span className="text-text-faint">→ порог</span>
      <span className="num text-text-dim">{pct(job.triggerSpreadPct, 3)}</span>
      {gap !== null && gap > 0 && (
        <span className="num text-accent" title="сколько не хватает до срабатывания">
          (−{gap.toFixed(3)})
        </span>
      )}
    </span>
  );
}

export function JobsPanel({ jobs, onChanged }: { jobs: Job[]; onChanged: () => void }) {
  const [expanded, setExpanded] = useState<string | null>(null);

  if (jobs.length === 0) {
    return <div className="p-6 text-sm text-text-faint text-center">Активных триггеров нет</div>;
  }

  async function stop(id: string) {
    await api.stopJob(id).catch(() => {});
    onChanged();
  }

  return (
    <div className="flex flex-col divide-y divide-bg-border">
      {jobs.map((job) => (
        <div key={job.id} className="p-3">
          <div
            className="flex items-center gap-3 cursor-pointer"
            onClick={() => setExpanded(expanded === job.id ? null : job.id)}
          >
            <span className={`text-xs font-medium ${STATUS_COLOR[job.status]} w-24 shrink-0`}>
              {STATUS_LABEL[job.status]}
            </span>
            <span
              className={`text-[11px] px-1.5 py-0.5 rounded shrink-0 ${
                job.reduceOnly ? "bg-down/15 text-down" : "bg-up/15 text-up"
              }`}
            >
              {job.reduceOnly ? "выход" : "залив"}
            </span>
            <span className="text-sm font-medium w-20 shrink-0">{job.symbol}</span>
            <span className="text-xs text-text-dim capitalize w-32 shrink-0">
              {exLabel(job.exchanges[0])} ⇄ {exLabel(job.exchanges[1])}
            </span>
            <span className="text-xs num text-text-dim w-14 shrink-0">{job.orderStyle}</span>

            <TriggerGauge job={job} />

            <div className="flex-1 flex items-center gap-2 min-w-[140px]">
              <div className="flex-1 h-1.5 rounded-full bg-bg-raised overflow-hidden">
                <div
                  className={`h-full ${job.status === "FAILED" ? "bg-down" : "bg-up"}`}
                  style={{ width: `${Math.min(100, Number(job.progressPct))}%` }}
                />
              </div>
              <span className="num text-xs text-text-dim w-28 text-right">
                {n(job.filledQty, 4)} / {n(job.totalQty, 4)}
              </span>
            </div>

            <span
              className={`num text-xs w-20 text-right ${signColor(job.avgNetSpreadPct)}`}
              title="средний нетто-спред набранных порций"
            >
              {job.parts > 0 ? pct(job.avgNetSpreadPct, 3) : "—"}
            </span>

            {(job.status === "WAITING" || job.status === "FILLING") && (
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  stop(job.id);
                }}
                className="text-xs px-2 py-1 rounded border border-down/40 text-down hover:bg-down/10"
              >
                стоп
              </button>
            )}
          </div>

          {expanded === job.id && (
            <div className="mt-3 pl-2 border-l-2 border-bg-border">
              {job.error && (
                <div className="text-xs text-down bg-down/10 rounded px-2 py-1 mb-2">{job.error}</div>
              )}
              {job.residualDelta !== "0" && job.residualDelta !== "0.0000" && (
                <div className="text-xs text-accent bg-accent/10 rounded px-2 py-1 mb-2">
                  непокрытый остаток: {job.residualDelta}
                </div>
              )}
              {job.fills.length > 0 && (
                <table className="w-full text-xs mb-2">
                  <thead>
                    <tr className="text-text-faint text-left">
                      <th className="font-normal py-0.5">#</th>
                      <th className="font-normal py-0.5">buy</th>
                      <th className="font-normal py-0.5">sell</th>
                      <th className="font-normal py-0.5 text-right">спред</th>
                      <th className="font-normal py-0.5 text-right">нетто</th>
                    </tr>
                  </thead>
                  <tbody>
                    {job.fills.map((f) => (
                      <tr key={f.index} className="num">
                        <td className="py-0.5">{f.index}</td>
                        <td className="py-0.5">{n(f.buyQty, 4)} @ {n(f.buyPrice, 2)}</td>
                        <td className="py-0.5">{n(f.sellQty, 4)} @ {n(f.sellPrice, 2)}</td>
                        <td className={`py-0.5 text-right ${signColor(f.realizedSpreadPct)}`}>
                          {pct(f.realizedSpreadPct, 3)}
                        </td>
                        <td className={`py-0.5 text-right ${signColor(f.realizedNetSpreadPct)}`}>
                          {pct(f.realizedNetSpreadPct, 3)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              <div className="text-[11px] text-text-faint font-mono leading-relaxed max-h-32 overflow-y-auto">
                {job.log.map((line, i) => (
                  <div key={i}>{line}</div>
                ))}
              </div>
              <div className="text-[11px] text-text-faint mt-1">
                старт {fmtTime(job.startedAt * 1000)}
                {job.finishedAt && <> · завершено {fmtTime(job.finishedAt * 1000)}</>}
              </div>
            </div>
          )}
        </div>
      ))}
    </div>
  );
}
