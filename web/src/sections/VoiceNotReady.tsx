/**
 * /health without a voice object (missing, or null from an older service or a proxy): nothing about voice can be
 * read, so the drawer says so once and keeps typed messages working. Only a loaded health answer counts.
 */
export function voiceReady(health: { voice?: unknown } | null): boolean | null {
  if (health === null) return null;
  const voice = health.voice;
  return voice !== null && voice !== undefined && typeof voice === "object" && !Array.isArray(voice);
}

export function VoiceNotReady({ conversation = false }: { conversation?: boolean }) {
  return (
    <div className="voice-not-ready" role="status">
      <strong>语音服务未就绪</strong>
      <span>{conversation
        ? "服务没有报告语音状态，暂时不能开始连续对话。历史记录仍可查看。"
        : "服务没有报告语音状态，按住说话和连续对话先不可用；文字消息照常发送。"}</span>
    </div>
  );
}
