import { useEffect, useRef, useState } from "react";

interface PollState<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
}

/**
 * Опрашивает fn с заданным интервалом. Следующий запрос ждёт завершения
 * предыдущего, чтобы медленный ответ биржи не породил очередь параллельных
 * запросов — это то же правило, что и в исполнителе на бэкенде.
 */
export function usePolling<T>(
  fn: () => Promise<T>,
  intervalMs: number,
  deps: React.DependencyList,
  enabled = true
): PollState<T> {
  const [state, setState] = useState<PollState<T>>({ data: null, error: null, loading: true });
  const fnRef = useRef(fn);
  fnRef.current = fn;

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;

    async function tick() {
      try {
        const data = await fnRef.current();
        if (!cancelled) setState({ data, error: null, loading: false });
      } catch (e) {
        if (!cancelled) {
          setState((s) => ({ data: s.data, error: (e as Error).message, loading: false }));
        }
      } finally {
        if (!cancelled) timer = setTimeout(tick, intervalMs);
      }
    }

    setState((s) => ({ ...s, loading: true }));
    tick();

    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [intervalMs, enabled, ...deps]);

  return state;
}
