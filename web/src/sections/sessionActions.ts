import { useState } from "react";
import { api } from "../api/client";
import { describe, useStore } from "../store";

export interface SessionAction {
  action: string;
  text: string;
  enabled: (phase: string | null) => boolean;
  primary?: boolean;
}

/** Session commands in display order; enabled() mirrors what the service accepts in each phase. */
export const SESSION_ACTIONS: SessionAction[] = [
  { action: "pause", text: "暂停", enabled: (p) => p === "active" },
  { action: "resume", text: "继续", enabled: (p) => p === "paused" },
  { action: "break_start", text: "休息", enabled: (p) => p === "active" || p === "paused" },
  { action: "break_end", text: "结束休息", enabled: (p) => p === "break" },
  { action: "stop", text: "结束", enabled: () => true },
];

export interface StartFields {
  goal: string;
  note: string;
}

/** One request path for session commands, shared by the status bar and the 「当前会话」 tab. */
export function useSessionActions() {
  const { notify, refreshState } = useStore();
  const [busy, setBusy] = useState<string | null>(null);
  const [result, setResult] = useState<{ text: string; ok: boolean } | null>(null);

  const run = async (action: string, text: string, start?: StartFields): Promise<boolean> => {
    setBusy(action);
    setResult(null);
    try {
      let payload;
      if (action === "start") {
        const goal = start?.goal.trim() ?? "";
        const minutes = goal ? Number(goal) : null;
        if (minutes !== null && (!Number.isFinite(minutes) || minutes <= 0)) throw new Error("目标分钟数要是正数");
        payload = { goal_minutes: minutes, note: start?.note.trim() || null };
      }
      const response = await api.session(action, payload);
      setResult({ ok: true, text: `${text}：记录 ${response.record_id.slice(0, 12)}，会话 ${response.session_id?.slice(0, 12) ?? "—"}` });
      await refreshState();
      return true;
    } catch (error) {
      setResult({ ok: false, text: `${text}失败：${describe(error)}` });
      notify(`session-${action}`, error);
      return false;
    } finally {
      setBusy(null);
    }
  };

  return { busy, result, setResult, run };
}
