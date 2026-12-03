import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { api } from "../api/client";
import type { PreviewStatus } from "../api/types";
import { describe, useStore } from "../store";
import { previewSrc, videoState, type VideoState } from "../lib/video";
import { perceptionView } from "../lib/perception";
import {
  parseSourceList, switchOutcome, switchSettled, switchingLabel, type SourceList, type SourceSwitch,
} from "../lib/videoSources";

const RETRY_MS = 5_000;
export const POLL_MS = 2_000;

/**
 * Runs `tick` every `interval` ms while the page is visible; hidden pages pause and resume at once when shown.
 * `tick` must not throw.
 */
function usePoll(tick: () => Promise<void>, interval: number, enabled: boolean) {
  const latest = useRef(tick);
  latest.current = tick;
  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let timer: number | null = null;
    const run = async () => {
      timer = null;
      if (document.visibilityState !== "visible") return; // resumed by visibilitychange
      await latest.current();
      if (!stopped && timer === null) timer = window.setTimeout(run, interval);
    };
    const onVisibility = () => {
      if (document.visibilityState === "visible" && timer === null) void run();
    };
    document.addEventListener("visibilitychange", onVisibility);
    void run();
    return () => {
      stopped = true;
      if (timer !== null) window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [interval, enabled]);
}

interface Failure { url: string; attempts: number; at: number }

/**
 * The MJPEG img. On unmount it drops its src so the browser closes the multipart connection: a removed img can
 * otherwise keep a stalled stream open, and with six connections per host the next retries would only queue.
 */
function PreviewImg({ src, hidden, onLoad, onError }: { src: string; hidden: boolean; onLoad: () => void; onError: () => void }) {
  const ref = useRef<HTMLImageElement>(null);
  const gone = useRef(false);
  useEffect(() => {
    gone.current = false;
    const element = ref.current;
    // Development StrictMode runs this cleanup once right after mounting; put the address back.
    if (element && !element.getAttribute("src")) element.setAttribute("src", src);
    return () => {
      // Dropping src can fire an error on this element; it is no longer the preview, so ignore it.
      gone.current = true;
      element?.removeAttribute("src");
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <img ref={ref} src={src} alt="视频预览" draggable={false} referrerPolicy="no-referrer"
      className={hidden ? "hidden" : undefined}
      onLoad={() => { if (!gone.current) onLoad(); }} onError={() => { if (!gone.current) onError(); }} />
  );
}

export interface VideoContextValue {
  url: string | null;
  state: VideoState;
  /** Managed perception is not running (its state name); preview and source messages then point to that row. */
  perceptionDown: string | null;
  status: PreviewStatus | null;
  statusError: string | null;
  failure: Failure | null;
  /** The preview img; `hidden` keeps it loading (for the state) without showing frames. */
  image: (hidden: boolean) => ReactNode;
  sources: {
    list: SourceList | null;
    loadError: string | null;
    /** Name of the target while a switch runs (this page's or one perception reports). */
    switching: string | null;
    message: string | null;
    dismiss: () => void;
    switchTo: (id: string) => Promise<void>;
  };
}

const Context = createContext<VideoContextValue | null>(null);

export function useVideo(): VideoContextValue {
  const value = useContext(Context);
  if (!value) throw new Error("VideoProvider missing");
  return value;
}

/**
 * One video state for the whole page, shared by the full 「视频和感知」 column and the narrow strip, so switching
 * layouts keeps the retry counter (it only increases: every remount is a new request), the source list and an
 * in-flight switch. The page never reads, stores or uploads frames; the browser only renders them.
 */
export function VideoProvider({ children }: { children: ReactNode }) {
  const { config, notify, perception, resolve } = useStore();
  const url = config.value?.video_preview_url ?? null;
  const perceptionView_ = perception.value ? perceptionView(perception.value) : null;
  const perceptionDown = perceptionView_?.blocksVideo ? perceptionView_.label : null;

  // Preview status, about every 2 s while visible; one notice per failure streak.
  const [status, setStatus] = useState<PreviewStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const statusFailing = useRef(false);
  usePoll(async () => {
    try {
      setStatus(await api.previewStatus());
      setStatusError(null);
      statusFailing.current = false;
      resolve("preview-status");
    } catch (err) {
      setStatus(null);
      setStatusError(describe(err));
      if (!statusFailing.current) notify("preview-status", err);
      statusFailing.current = true;
    }
  }, POLL_MS, url !== null);
  useEffect(() => {
    if (url === null) {
      setStatus(null);
      setStatusError(null);
    }
  }, [url]);

  // The img and its retries.
  const [failure, setFailure] = useState<Failure | null>(null);
  const [loaded, setLoaded] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const remount = useCallback(() => {
    setFailure(null);
    setLoaded(null);
    setAttempt((value) => value + 1);
  }, []);
  const imgFailed = failure !== null && failure.url === url;
  // One derived state for both layouts: when managed perception blocks the preview, both say so.
  const state = videoState({ url, status, imgFailed, imgLoaded: loaded === url, statusError, perceptionBlocks: perceptionDown !== null });
  const retrying = imgFailed || state === "stalled";
  useEffect(() => {
    if (!retrying) return;
    const timer = window.setInterval(() => setAttempt((value) => value + 1), RETRY_MS);
    return () => window.clearInterval(timer);
  }, [retrying]);
  // Coming back from unreachable or stalled: reconnect at once instead of waiting for the next retry.
  const previousState = useRef(state);
  useEffect(() => {
    const before = previousState.current;
    if ((before === "stalled" || before === "unreachable") && (state === "live" || state === "connecting")) remount();
    previousState.current = state;
  }, [state, remount]);
  // Not mounted while blocked: no hidden stream connection in either layout.
  // Wait for the perception status (or its failure) before connecting, so a blocked preview never opens briefly.
  const perceptionKnown = !perception.loading || perception.value !== null || perception.error !== null;
  const mount = perceptionKnown && url !== null && state !== "unconfigured" && state !== "blocked" && !(status && !status.reachable);
  const image = (hidden: boolean) => mount && (
    <PreviewImg key={attempt} src={previewSrc(url!, attempt)} hidden={hidden || imgFailed}
      onError={() => {
        setLoaded(null);
        setFailure((current) => ({ url: url!, at: Date.now(), attempts: current && current.url === url ? current.attempts + 1 : 1 }));
      }}
      onLoad={() => { setFailure(null); setLoaded(url); }} />
  );

  // Video sources: polled like the preview status, so perception dropping out, a switch started elsewhere and a
  // switch that finishes after a timeout all show up without waiting for a snapshot.
  const [list, setList] = useState<SourceList | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busyTarget, setBusyTarget] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const busy = useRef(false);
  // Current source when a switch failed or timed out; a later list that moved on clears the message.
  const failedFrom = useRef<string | null | undefined>(undefined);
  const listFailing = useRef(false);
  const lastCurrent = useRef<string | null | undefined>(undefined);
  const load = useCallback(async () => {
    try {
      const next = parseSourceList(await api.videoSources());
      setList(next);
      setLoadError(null);
      listFailing.current = false;
      resolve("video-sources");
      if (failedFrom.current !== undefined && switchSettled(next, failedFrom.current)) {
        failedFrom.current = undefined;
        setMessage(null);
      }
      // The selection follows the service; a new current source remounts the preview.
      if (next.reachable && !next.switching && next.current_id !== null) {
        if (lastCurrent.current !== undefined && lastCurrent.current !== next.current_id) remount();
        lastCurrent.current = next.current_id;
      }
    } catch (err) {
      setLoadError(describe(err));
      if (!listFailing.current) notify("video-sources", err);
      listFailing.current = true;
    }
  }, [notify, remount]);
  usePoll(load, POLL_MS, true);

  const switchTo = async (id: string) => {
    if (busy.current || list?.switching || id === list?.current_id) return;
    busy.current = true;
    const target = list?.sources.find((source) => source.id === id);
    setBusyTarget(target ? target.label : id);
    setMessage(null);
    const before = list?.current_id ?? null;
    let result: SourceSwitch | null = null;
    let requestError: string | null = null;
    try {
      result = await api.switchVideoSource(id);
      resolve("video-source");
    } catch (err) {
      requestError = describe(err);
      notify("video-source", err);
    }
    const outcome = switchOutcome(result, requestError);
    if (!outcome.ok) {
      failedFrom.current = before;
      setMessage(outcome.message);
    }
    await load();
    setBusyTarget(null);
    busy.current = false;
  };

  const value: VideoContextValue = {
    url, state, perceptionDown, status, statusError, failure: imgFailed ? failure : null, image,
    sources: {
      list, loadError, message, switchTo,
      switching: busyTarget ?? switchingLabel(list),
      dismiss: () => { failedFrom.current = undefined; setMessage(null); },
    },
  };
  return <Context.Provider value={value}>{children}</Context.Provider>;
}
