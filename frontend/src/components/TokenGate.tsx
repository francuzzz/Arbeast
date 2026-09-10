import { useState } from "react";
import { setToken } from "../lib/api";

/** Просит токен, если API ответил 401.
 *
 * Без этого приложение просто сыпало ошибками на каждом опросе, и было
 * непонятно, что именно не так — особенно при открытии на другом устройстве,
 * где сохранённого токена нет.
 */
export function TokenGate({ onDone }: { onDone: () => void }) {
  const [value, setValue] = useState("");

  function submit() {
    const trimmed = value.trim();
    if (!trimmed) return;
    setToken(trimmed);
    onDone();
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-bg/95 p-4">
      <div className="w-full max-w-md rounded border border-bg-border bg-bg-panel p-5">
        <h2 className="text-sm font-medium mb-1">Нужен токен доступа</h2>
        <p className="text-xs text-text-faint leading-relaxed mb-4">
          Приложение открыто снаружи, поэтому API закрыт общим секретом. Токен лежит в{" "}
          <span className="num">.env</span> в переменной <span className="num">WEB_TOKEN</span> —
          вставьте его сюда или откройте ссылку с <span className="num">?token=…</span>
        </p>
        <div className="flex gap-2">
          <input
            autoFocus
            value={value}
            onChange={(e) => setValue(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && submit()}
            placeholder="токен"
            className="flex-1 bg-bg-raised border border-bg-border rounded px-3 py-2 num text-sm"
          />
          <button
            onClick={submit}
            className="rounded bg-accent hover:bg-accent/90 text-black font-medium px-4 text-sm"
          >
            Войти
          </button>
        </div>
      </div>
    </div>
  );
}
