import { useEffect, useState, useSyncExternalStore } from "react";

/**
 * One page. The hash only carries a request to scroll to and highlight one block, card or row:
 * "#/?focus=device:<id>", "#/?focus=signal:<device>/<signal>" or "#/?focus=section:<id>". The page removes it from the
 * URL once handled, so reloading does not highlight again.
 *
 * Links from before the 「监控」 and 「设备」 pages were merged keep working: "#/devices" goes to the device block and
 * "#/devices?focus=…" to the same card or row as before.
 */
export interface Route { focus: string | null }

/** Block ids on the page that a section focus may name. */
export const SECTIONS = {
  devices: "devices",
  perception: "perception",
  sensors: "sensors",
  decisions: "decisions",
  manual: "manual-trigger",
  actions: "actions",
  session: "sessions",
  signals: "signals",
  records: "records",
} as const;

/** Old page paths and the block each one lands on now. */
const OLD_PAGES: Record<string, string> = { "/devices": SECTIONS.devices };

function split(hash: string): { path: string; query: URLSearchParams } {
  const body = hash.replace(/^#/, "");
  const [path, query = ""] = body.split("?");
  return { path: path.replace(/\/+$/, ""), query: new URLSearchParams(query) };
}

export function parseHash(hash: string): Route {
  const { path, query } = split(hash);
  const focus = query.get("focus") || null;
  if (path === "") return { focus };
  const old = Object.prototype.hasOwnProperty.call(OLD_PAGES, path) ? OLD_PAGES[path] : null;
  if (old === null) return { focus: null };
  return { focus: focus ?? `section:${old}` };
}

/** Link to a card, row or block on the page; without a focus, the top of the page. */
export function hrefFor(focus?: string | null): string {
  return focus ? `#/?focus=${encodeURIComponent(focus)}` : "#/";
}

/** The element a focus request names: a device card, a signal row or a block. */
export function focusElementId(focus: string): string | null {
  const [kind, ...rest] = focus.split(":");
  const target = rest.join(":");
  if (!target) return null;
  if (kind === "device") return `device-${target}`;
  if (kind === "signal") return `signal-${target.replace(/[^a-zA-Z0-9_-]/g, "-")}`;
  if (kind === "section") return Object.values(SECTIONS).includes(target as never) ? target : null;
  return null;
}

export function useRoute(): Route {
  const [hash, setHash] = useState(() => window.location.hash);
  useEffect(() => {
    const onChange = () => setHash(window.location.hash);
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return parseHash(hash);
}

/** Drops the focus request (and an old page path) from the URL without adding a history entry. */
export function clearFocus() {
  const { path } = split(window.location.hash);
  if (parseHash(window.location.hash).focus === null && path === "") return;
  window.history.replaceState(window.history.state, "", hrefFor());
  // replaceState does not fire hashchange; tell useRoute so the same link works again.
  window.dispatchEvent(new Event("hashchange"));
}

/** A small shared value that survives a component remount (for example the narrow layout switch). */
export function sharedValue<T>(initial: T) {
  let value = initial;
  const listeners = new Set<() => void>();
  const store = {
    get: () => value,
    set(next: T) {
      if (Object.is(next, value)) return;
      value = next;
      listeners.forEach((listener) => listener());
    },
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
  return store;
}

export function useShared<T>(store: ReturnType<typeof sharedValue<T>>): [T, (value: T) => void] {
  const value = useSyncExternalStore(store.subscribe, store.get, store.get);
  return [value, store.set];
}

/**
 * 「打开决策」 from the action log: "#/?decision=<id>" asks the page to open that decision's detail. Like `focus`,
 * the request is removed from the URL once handled.
 */
export function decisionRequest(hash: string): string | null {
  const { path, query } = split(hash);
  if (path !== "") return null;
  return query.get("decision") || null;
}

export function hrefForDecision(decisionId: string): string {
  return `#/?decision=${encodeURIComponent(decisionId)}`;
}

export function clearDecisionRequest() {
  if (decisionRequest(window.location.hash) === null) return;
  window.history.replaceState(window.history.state, "", hrefFor());
  window.dispatchEvent(new Event("hashchange"));
}

export function useDecisionRequest(): string | null {
  const [hash, setHash] = useState(() => window.location.hash);
  useEffect(() => {
    const onChange = () => setHash(window.location.hash);
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return decisionRequest(hash);
}
