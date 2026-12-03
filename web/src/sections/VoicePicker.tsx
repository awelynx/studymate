import { useCallback, useEffect, useId, useMemo, useRef, type KeyboardEvent } from "react";
import { ApiError, api } from "../api/client";
import { useStore } from "../store";
import { usePopover } from "../components/usePopover";
import { sharedValue, useShared } from "../lib/route";
import {
  EFFECT_LABELS, EFFECT_PRESETS, PLACE_LABELS, PREVIEW_LINE, adaptEffect, adaptOption, adaptVoices, answerCursor, canSelectVoice,
  cloudGroupNote, conversationNote, currentEffect, currentVoice, effectFailure, effectNote, healthSelection, languageLabel,
  mergeEffectReading, placeGroups, placeOf,
  previewActionId, previewFailure, providerLabel, sameVoice, selectable, shownOptions, switchFailure, unavailableText, voiceId,
  voiceSubtitle, withFailedOption,
  type CurrentVoice, type EffectPreset, type EffectReading, type SwitchAnswer, type VoiceKey, type VoiceOption,
} from "../lib/voices";

const LIST_TIMEOUT_MS = 8_000;
// Starting a synthesis engine for the new voice can take a few seconds.
const SWITCH_TIMEOUT_MS = 20_000;
const DONE_SHOWN_MS = 4_000;
// Synthesis plus playback on the board: a cold engine and a long clip take a while.
const PREVIEW_TIMEOUT_MS = 30_000;
const EFFECT_TIMEOUT_MS = 10_000;

/** GET /voice/voices as last read; shared so closing and reopening the drawer keeps it. */
type ListState = { options: VoiceOption[]; loading: boolean; error: string | null };
export const voiceList = sharedValue<ListState>({ options: [], loading: false, error: null });
/** The answer of this panel's last successful switch, until /health or an event is at least as new. */
export const switchAnswer = sharedValue<SwitchAnswer | null>(null);
/** The switch in flight, then its receipt. */
export type Receipt =
  | { kind: "pending"; key: VoiceKey; label: string }
  | { kind: "done"; key: VoiceKey; label: string; at: number }
  | { kind: "failed"; key: VoiceOption; code: string | null; text: string; uncertain: boolean };
export const receiptValue = sharedValue<Receipt | null>(null);
/** 409 codes a voice was refused with, by voice id: the entry says why until the list is read again. */
export const refusedValue = sharedValue<Record<string, string>>({});
/** The preview in flight, then its receipt; one at a time (the board has one speaker). */
export type PreviewReceipt =
  | { kind: "pending"; key: VoiceKey }
  | { kind: "done"; key: VoiceKey; actionId: string | null }
  | { kind: "failed"; key: VoiceKey; code: string | null; text: string; uncertain: boolean };
export const previewValue = sharedValue<PreviewReceipt | null>(null);
/** GET /voice/effect or this panel's POST answer, the effect switch in flight and its failure. */
export type EffectState = {
  answer: EffectReading | null; loading: boolean; error: string | null; unsupported: boolean;
  pending: EffectPreset | null; failure: { target: EffectPreset; text: string } | null;
};
export const effectValue = sharedValue<EffectState>({
  answer: null, loading: false, error: null, unsupported: false, pending: null, failure: null,
});

let listRequest: AbortController | null = null;

function loadList() {
  listRequest?.abort();
  const controller = new AbortController();
  listRequest = controller;
  const timeout = setTimeout(() => controller.abort(), LIST_TIMEOUT_MS);
  voiceList.set({ ...voiceList.get(), loading: true, error: null });
  api.voices(controller.signal).then((body) => {
    if (listRequest !== controller) return;
    voiceList.set({ options: adaptVoices(body), loading: false, error: null });
    refusedValue.set({});
  }).catch((error: unknown) => {
    if (listRequest !== controller) return;
    const text = controller.signal.aborted ? "服务没有及时回答" : error instanceof Error ? error.message : String(error);
    voiceList.set({ ...voiceList.get(), loading: false, error: text });
  }).finally(() => {
    clearTimeout(timeout);
    if (listRequest === controller) listRequest = null;
  });
}

let effectRequest: AbortController | null = null;

function loadEffect() {
  effectRequest?.abort();
  const controller = new AbortController();
  effectRequest = controller;
  const timeout = setTimeout(() => controller.abort(), LIST_TIMEOUT_MS);
  effectValue.set({ ...effectValue.get(), loading: true, error: null });
  api.voiceEffect(controller.signal).then((body) => {
    if (effectRequest !== controller) return;
    const reading = adaptEffect(body);
    const state = effectValue.get();
    effectValue.set({ ...state, answer: mergeEffectReading(state.answer, reading, "read"),
      loading: false, error: null, unsupported: false });
  }).catch((error: unknown) => {
    if (effectRequest !== controller) return;
    // An older service has no effect endpoint: the control is left out.
    const unsupported = error instanceof ApiError && (error.status === 404 || error.status === 405);
    const text = controller.signal.aborted ? "服务没有及时回答" : error instanceof Error ? error.message : String(error);
    effectValue.set({ ...effectValue.get(), loading: false, error: unsupported ? null : text, unsupported });
  }).finally(() => {
    clearTimeout(timeout);
    if (effectRequest === controller) effectRequest = null;
  });
}

/** The current voice from /health, voice_changed events and this panel's switch. */
export function useCurrentVoice(): CurrentVoice | null {
  const { health, log } = useStore();
  const [list] = useShared(voiceList);
  const [answer] = useShared(switchAnswer);
  const selection = healthSelection(health.value?.voice);
  const latestSeq = health.value?.seq ?? health.value?.latest_event_seq ?? null;
  const epoch = health.value?.epoch ?? null;
  const current = useMemo(
    () => currentVoice({ selection, latestSeq, epoch }, log.events, list.options, answer),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [selection?.provider, selection?.voice, latestSeq, epoch, log.events, list.options, answer],
  );
  // Without a seq of its own (older services), once health or an event caught up with the answer it is no longer needed.
  useEffect(() => {
    if (answer && answer.seq == null && current?.seq != null && switchAnswer.get() === answer) switchAnswer.set(null);
  }, [answer, current]);
  return current;
}

/** The current voice effect preset: the last answer and voice_effect_changed events after it. */
export function useCurrentEffect(): EffectPreset | null {
  const { health, log } = useStore();
  const [effect] = useShared(effectValue);
  const epoch = health.value?.epoch ?? null;
  return useMemo(() => currentEffect(effect.answer, log.events, epoch)?.preset ?? null, [effect.answer, log.events, epoch]);
}

/**
 * 「声线」 in the chat drawer's header: the current voice, and a small list to switch. The list groups voices by
 * engine and shows availability. Previews are played by the board.
 */
export function VoicePicker({ conversation }: { conversation: { active: boolean; engine: string | null } }) {
  const { log, health, refreshHealth, acceptAnswer } = useStore();
  const pop = usePopover();
  const listId = useId();
  const [list] = useShared(voiceList);
  const [receipt, setReceipt] = useShared(receiptValue);
  const [refused, setRefused] = useShared(refusedValue);
  const current = useCurrentVoice();
  const options = withFailedOption(shownOptions(list.options, current), receipt?.kind === "failed" ? receipt.key : null);
  const pending = receipt?.kind === "pending";

  const effect = useCurrentEffect();
  const [effectState] = useShared(effectValue);
  const [preview, setPreview] = useShared(previewValue);
  const epoch = health.value?.epoch ?? null;

  useEffect(() => {
    if (pop.open) loadList();
  }, [pop.open]);
  // The trigger shows the effect too. Refresh when the picker opens or the service restarts.
  useEffect(() => {
    const answer = effectValue.get().answer;
    if (pop.open || answer === null || (epoch !== null && answer.epoch !== epoch)) loadEffect();
  }, [pop.open, epoch]);

  // 「已生效」 shows for a moment after the switch, then the entry is simply the current one.
  const doneTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    if (receipt?.kind !== "done") return;
    doneTimer.current = setTimeout(() => {
      if (receiptValue.get() === receipt) setReceipt(null);
    }, DONE_SHOWN_MS);
    return () => { if (doneTimer.current) clearTimeout(doneTimer.current); };
  }, [receipt, setReceipt]);

  const choose = useCallback(async (option: VoiceOption) => {
    if (receiptValue.get()?.kind === "pending" || !canSelectVoice(option, current?.key)) return;
    const key = { provider: option.provider, voice: option.voice };
    setReceipt({ kind: "pending", key, label: option.label });
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(new DOMException("timeout", "TimeoutError")), SWITCH_TIMEOUT_MS);
    let accepted: ReturnType<typeof switchAnswer.get> = null;
    try {
      const body = await api.selectVoice(option.provider, option.voice, controller.signal);
      const confirmed = adaptOption(body) ?? option;
      const cursor = answerCursor(body);
      // An answer from another generation: the page starts over and reads the voice again.
      if (acceptAnswer && !acceptAnswer(cursor.epoch, cursor.seq)) {
        setReceipt(null);
        return;
      }
      const seqs = log.events.map((event) => event.seq);
      const afterSeq = Math.max(health.value?.seq ?? health.value?.latest_event_seq ?? -1, ...seqs);
      accepted = { option: confirmed, afterSeq: afterSeq >= 0 ? afterSeq : null, seq: cursor.seq, epoch: cursor.epoch };
      switchAnswer.set(accepted);
      const next = { ...refusedValue.get() };
      delete next[voiceId(key)];
      setRefused(next);
      setReceipt({ kind: "done", key, label: confirmed.label, at: Date.now() });
      if (option.unavailableReason === "synthesis_failed") loadList();
    } catch (error) {
      const failure = switchFailure(controller.signal.aborted ? controller.signal.reason : error);
      if (failure.code) setRefused({ ...refusedValue.get(), [voiceId(key)]: failure.code });
      setReceipt({ kind: "failed", key: option, ...failure });
      if (failure.code === "unknown_voice") loadList();
    } finally {
      clearTimeout(timeout);
      const freshHealth = await refreshHealth();
      const legacy = accepted?.seq == null;
      if (accepted && legacy && switchAnswer.get() === accepted && healthSelection(freshHealth?.voice)) switchAnswer.set(null);
    }
  }, [acceptAnswer, current?.key, health.value?.seq, health.value?.latest_event_seq, log.events, refreshHealth, setReceipt, setRefused]);

  const listen = useCallback(async (option: VoiceOption) => {
    if (previewValue.get()?.kind === "pending" || !selectable(option)) return;
    const key = { provider: option.provider, voice: option.voice };
    setPreview({ kind: "pending", key });
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(new DOMException("timeout", "TimeoutError")), PREVIEW_TIMEOUT_MS);
    try {
      const body = await api.previewVoice(option.provider, option.voice, controller.signal);
      setPreview({ kind: "done", key, actionId: previewActionId(body) });
      // A voice whose last synthesis failed is usable again after a good preview.
      if (option.unavailableReason === "synthesis_failed") loadList();
    } catch (error) {
      const failure = previewFailure(controller.signal.aborted ? controller.signal.reason : error);
      setPreview({ kind: "failed", key, ...failure });
      if (failure.code === "synthesis_failed" || failure.code === "unknown_voice") loadList();
    } finally {
      clearTimeout(timeout);
    }
  }, [setPreview]);

  const groups = useMemo(() => placeGroups(options), [options]);
  // The 云端 group's note already says the engine is off; its rows do not repeat it.
  const cloudOff = cloudGroupNote(options).startsWith("云端引擎没开");

  const name = current?.option?.label ?? current?.key.voice ?? null;
  const triggerState = pending ? "切换中…" : receipt?.kind === "done" && sameVoice(receipt.key, current?.key) ? "已生效" : null;
  const note = conversationNote(conversation);
  const previewing = preview?.kind === "pending";
  // The service refuses a preview while a conversation holds the voice path; said once instead of on every row.
  const previewBlocked = conversation.active ? "连续对话进行中不能试听，结束后再试。" : null;

  return (
    <div className="popover-anchor voice-anchor" ref={pop.root}>
      <button type="button" ref={pop.trigger} className={`voice-trigger${triggerState ? " busy" : ""}`}
        aria-expanded={pop.open} aria-controls={pop.open ? listId : undefined} onClick={pop.toggle}
        title={current ? `当前声线：${name}（${providerLabel(current.key.provider)}，${PLACE_LABELS[placeOf(current.key.provider)]}）` : "选择声线"}>
        <VoiceIcon />
        <span className="voice-trigger-label">声线</span>
        {name && <span className="voice-trigger-name">{name}</span>}
        {effect && effect !== "off" && <span className="voice-trigger-effect">变声{EFFECT_LABELS[effect]}</span>}
        {triggerState && <span className={`voice-trigger-state${receipt?.kind === "done" ? " ok" : ""}`}>{triggerState}</span>}
      </button>
      {pop.open && (
        <div className="popover voice-popover" id={listId} role="dialog" aria-label="声线">
          <div className="voice-head">
            <strong>声线</strong>
            <span className="muted small">{voiceSubtitle(current?.key ?? null)}</span>
          </div>
          {note && <p className="voice-note small">{note}</p>}
          <EffectControl current={effect} state={effectState} conversationActive={conversation.active} />
          <p className="voice-board-note small">
            <span className="badge badge-manual">会让真实主板出声</span>
            <span>「试听」会让<strong>真实的主板扬声器</strong>用当前音量说一句 “{PREVIEW_LINE}”。浏览器里不放声音。</span>
          </p>
          {previewBlocked && <p className="voice-preview-blocked small muted">{previewBlocked}</p>}
          {list.error && (
            <div className="voice-error small" role="alert">
              <span>读不到声线列表：{list.error}</span>
              <button type="button" className="button compact" onClick={loadList}>重试</button>
            </div>
          )}
          {list.loading && list.options.length === 0 && <p className="muted small voice-loading">读取声线…</p>}
          {!list.loading && !list.error && options.length === 0 && <p className="muted small voice-loading">服务没有列出可用的声线。</p>}
          {groups.map(({ place, providers }) => (
            <section key={place} className={`voice-place-group voice-place-group-${place}`} aria-label={`${PLACE_LABELS[place]}声线`}>
              <h4 className="voice-place-title small">
                {PLACE_LABELS[place]}
                {place === "cloud" && <span className="voice-place-note">{cloudGroupNote(options)}</span>}
              </h4>
              {providers.map(([provider, items]) => (
                <div key={provider} className="voice-group" role="radiogroup" aria-label={`${providerLabel(provider)} 声线`}>
                  <div className="voice-group-title small">{providerLabel(provider)}</div>
                  {items.map((option) => (
                    <VoiceRow key={voiceId(option)} option={option} current={sameVoice(option, current?.key)}
                      receipt={receipt && sameVoice(receipt.key, option) ? receipt : null}
                      preview={preview && sameVoice(preview.key, option) ? preview : null}
                      previewLocked={previewing || previewBlocked !== null}
                      refused={refused[voiceId(option)] ?? null} locked={pending} onChoose={() => void choose(option)}
                      onPreview={() => void listen(option)} groupSaysWhy={cloudOff && place === "cloud"} />
                  ))}
                </div>
              ))}
            </section>
          ))}
        </div>
      )}
    </div>
  );
}

function VoiceRow({ option, current, receipt, preview, previewLocked, refused, locked, onChoose, onPreview, groupSaysWhy = false }: {
  option: VoiceOption; current: boolean; receipt: Receipt | null; preview: PreviewReceipt | null; previewLocked: boolean;
  refused: string | null; locked: boolean; onChoose: () => void; onPreview: () => void; groupSaysWhy?: boolean;
}) {
  const canChoose = selectable(option);
  const failed = receipt?.kind === "failed" ? receipt : null;
  // The list's reason, or the reason an earlier switch to it was refused; a failure just now is said instead.
  const reason = failed || (groupSaysWhy && !refused && option.unavailableReason === "cloud_engine_disabled")
    ? null : unavailableText(option, refused);
  const language = languageLabel(option.language);
  const state = receipt?.kind === "pending" ? "pending" : receipt?.kind === "done" && current ? "done" : null;
  const greyed = !canChoose || (!current && refused !== null);
  const previewing = preview?.kind === "pending";
  return (
    <div className={`voice-row${current ? " current" : ""}${greyed ? " unavailable" : ""}`}>
      <div className="voice-line-row">
      <button type="button" role="radio" aria-checked={current} disabled={!canChoose || (!current && locked)}
        className="voice-choice" onClick={onChoose}
        title={`${option.label} · ${option.provider}:${option.voice}${option.unavailableReason ? ` · ${option.unavailableReason}` : ""}`}>
        <span className={`voice-dot${state === "pending" ? " spinning" : ""}`} aria-hidden />
        <span className="voice-name">{option.label}</span>
        {language && <span className="voice-lang small">{language}</span>}
        <span className={`voice-status small${state === "done" ? " ok" : ""}`} aria-live="polite">
          {state === "pending" ? "切换中…" : state === "done" ? "已生效" : current ? "当前" : ""}
        </span>
      </button>
      <button type="button" className={`voice-preview${previewing ? " busy" : ""}`} disabled={!canChoose || previewLocked}
        aria-busy={previewing || undefined} onClick={() => { if (!previewing) onPreview(); }}
        aria-label={`在主板上试听 ${option.label}`} title={`在主板扬声器上播一句 “${PREVIEW_LINE}”`}>
        {previewing ? <><span className="spinner small" aria-hidden />播放中</> : "试听"}
      </button>
      </div>
      {reason && (
        <p className={`voice-reason small${refused ? " refused" : ""}`}
          title={refused ? `原因 ${refused}` : option.unavailableReason ? `原因 ${option.unavailableReason}` : undefined}>{reason}</p>
      )}
      {preview && preview.kind !== "pending" && <PreviewLine preview={preview} />}
      {failed && (
        <p className="voice-reason small refused" role="alert" title={failed.code ? `原因 ${failed.code}` : undefined}>
          {!failed.uncertain && <strong>没有切换，仍用原来的声线。</strong>}{failed.text}
        </p>
      )}
    </div>
  );
}

/** The receipt of a preview under its row: the board spoke, or why it did not. */
function PreviewLine({ preview }: { preview: Exclude<PreviewReceipt, { kind: "pending" }> }) {
  if (preview.kind === "done") {
    return (
      <p className="voice-preview-receipt small ok" role="status" title={preview.actionId ? `动作 ${preview.actionId}` : undefined}>
        主板已播完 “{PREVIEW_LINE}”{preview.actionId ? "，动作记录里可查" : ""}
      </p>
    );
  }
  return (
    <p className="voice-preview-receipt small refused" role="alert" title={preview.code ? `原因 ${preview.code}` : undefined}>
      {!preview.uncertain && <strong>试听没有成功。</strong>}{preview.text}
    </p>
  );
}

/**
 * 「变声」: off / light / medium / strong as a segmented control. The highlighted segment is the service's preset (the
 * last answer and voice_effect_changed events); a change in flight shows on its segment, a refusal says why and keeps
 * the preset the service still has. Left out for services without the endpoint.
 */
function EffectControl({ current, state, conversationActive }: {
  current: EffectPreset | null; state: EffectState; conversationActive: boolean;
}) {
  const { acceptAnswer } = useStore();
  const group = useRef<HTMLDivElement>(null);
  if (state.unsupported) return null;
  const locked = state.pending !== null || current === null;
  const choose = async (target: EffectPreset) => {
    if (effectValue.get().pending !== null || target === current) return;
    effectValue.set({ ...effectValue.get(), pending: target, failure: null });
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(new DOMException("timeout", "TimeoutError")), EFFECT_TIMEOUT_MS);
    try {
      const body = await api.setVoiceEffect(target, controller.signal);
      const reading = adaptEffect(body);
      if (reading && acceptAnswer && !acceptAnswer(reading.epoch, reading.seq)) return;
      const latest = effectValue.get();
      effectValue.set({ ...latest, answer: mergeEffectReading(latest.answer, reading, "write"), pending: null, failure: null });
    } catch (error) {
      effectValue.set({ ...effectValue.get(), pending: null, failure: { target, text: effectFailure(error) } });
    } finally {
      clearTimeout(timeout);
      if (effectValue.get().pending === target) effectValue.set({ ...effectValue.get(), pending: null });
    }
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const index = current ? EFFECT_PRESETS.indexOf(current) : 0;
    const step = event.key === "ArrowRight" || event.key === "ArrowDown" ? 1 : event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 0;
    const target = event.key === "Home" ? EFFECT_PRESETS[0] : event.key === "End" ? EFFECT_PRESETS[EFFECT_PRESETS.length - 1]
      : step ? EFFECT_PRESETS[Math.min(EFFECT_PRESETS.length - 1, Math.max(0, index + step))] : null;
    if (!target) return;
    event.preventDefault();
    void choose(target);
    requestAnimationFrame(() => group.current?.querySelector<HTMLButtonElement>(`[data-value="${target}"]`)?.focus());
  };
  return (
    <div className="voice-effect">
      <div className="voice-effect-row">
        <span className="voice-effect-label small" id="voice-effect-label">变声</span>
        <div className="segmented voice-effect-seg" role="radiogroup" aria-labelledby="voice-effect-label"
          aria-busy={state.pending !== null} ref={group} onKeyDown={onKeyDown}>
          {EFFECT_PRESETS.map((preset) => {
            const checked = current === preset;
            return (
              <button key={preset} type="button" role="radio" aria-checked={checked} data-value={preset}
                tabIndex={checked || (current === null && preset === "off") ? 0 : -1}
                className={checked ? "active" : state.pending === preset ? "pending" : ""}
                aria-disabled={locked || undefined} onClick={() => { if (!locked) void choose(preset); }}>
                {state.pending === preset && <span className="spinner small" aria-hidden />}
                {EFFECT_LABELS[preset]}
              </button>
            );
          })}
        </div>
      </div>
      <p className="voice-effect-status small" role="status">
        {state.pending ? <span className="muted">正在换到{EFFECT_LABELS[state.pending]}…</span>
          : state.failure ? (
            <span className="text-bad">没换到{EFFECT_LABELS[state.failure.target]}{current ? `，仍是${EFFECT_LABELS[current]}` : ""}：{state.failure.text}</span>
          ) : current === null ? (
            state.error ? (
              <span className="text-bad">读不到变声档位：{state.error} <button type="button" className="button compact" onClick={loadEffect}>重试</button></span>
            ) : <span className="muted">读取变声档位…</span>
          ) : <span className="muted">{effectNote(conversationActive)}</span>}
      </p>
    </div>
  );
}

function VoiceIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden className="voice-icon">
      <path d="M2 6.5v3M5 4v8M8 2.5v11M11 5v6M14 7v2" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" fill="none" />
    </svg>
  );
}
