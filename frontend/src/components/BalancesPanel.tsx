import { api } from "../lib/api";
import { usePolling } from "../hooks/usePolling";
import { n, exLabel } from "../lib/format";

export function BalancesPanel({ exchangeA, exchangeB }: { exchangeA: string; exchangeB: string }) {
  const a = usePolling(() => api.balance(exchangeA), 5000, [exchangeA]);
  const b = usePolling(() => api.balance(exchangeB), 5000, [exchangeB]);

  return (
    <div className="grid grid-cols-2 gap-3 p-3">
      <BalanceCard name={exchangeA} data={a.data} error={a.error} loading={a.loading} />
      <BalanceCard name={exchangeB} data={b.data} error={b.error} loading={b.loading} />
    </div>
  );
}

function BalanceCard({
  name,
  data,
  error,
  loading,
}: {
  name: string;
  data: Record<string, string> | null;
  error: string | null;
  loading: boolean;
}) {
  const entries = data ? Object.entries(data).filter(([, v]) => parseFloat(v) !== 0) : [];
  // Aster подписывает запрос через EIP-712 и отвечает заметно дольше Binance —
  // без явного состояния загрузки первая отрисовка после переключения вкладки
  // была неотличима от «баланса действительно нет».
  const showEmpty = !loading && !error && entries.length === 0;
  return (
    <div className="rounded border border-bg-border bg-bg-raised/40">
      <div className="px-3 py-1.5 text-xs font-medium border-b border-bg-border capitalize">{exLabel(name)}</div>
      <div className="p-3">
        {loading && data === null && <div className="text-xs text-text-faint">загрузка…</div>}
        {error && <div className="text-xs text-down">{error}</div>}
        {showEmpty && <div className="text-xs text-text-faint">пусто</div>}
        {entries.map(([asset, amount]) => (
          <div key={asset} className="flex justify-between text-sm py-1">
            <span className="text-text-dim">{asset}</span>
            <span className="num">{n(amount, 4)}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
