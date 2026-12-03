/**
 * The service's run mode (`--mode`, GET /health `mode`) in the status bar. Live is the normal case and shows nothing;
 * baseline (shadow) mode records decisions without sending reminders, which is easy to forget, so it is flagged;
 * `shadow` is read as the same mode. A mode the page does not know is flagged in words, never as its raw code.
 */
export interface ModeFlag {
  text: string;
  title: string;
}

export function modeFlag(mode: string | null | undefined): ModeFlag | null {
  if (mode === null || mode === undefined || mode === "live") return null;
  if (mode === "baseline") {
    return {
      text: "影子模式：只记录，不发提醒",
      title: "服务以 --mode baseline 运行：决策照常计算并记录，但不会让主板或语音发出提醒。以 --mode live 重启服务后恢复提醒。",
    };
  }
  if (mode === "shadow") {
    return {
      text: "影子模式：只记录，不发提醒",
      title: "服务在影子模式下运行：决策照常计算并记录，但不会让主板或语音发出提醒。以 --mode live 重启服务后恢复提醒。",
    };
  }
  return { text: "未知运行模式", title: "服务报告的运行模式页面不认识，不能确定是否会发出提醒。以 --mode live 重启服务可回到正常提醒。" };
}
