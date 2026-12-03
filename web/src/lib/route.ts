import { useEffect, useState, useSyncExternalStore } from "react";

/**
 * Pages by URL hash: "#/" (or empty) is 「监控」, "#/devices" is 「设备」. `focus` asks the devices page to scroll to
 * and highlight one card or row ("device:<id>" or "signal:<device>/<signal>"); the page removes it from the URL
 * once handled, so reloading does not highlight again.
 */
export type Page = "home" | "devices";
export interface Route { page: Page; focus: string | null }

export function parseHash(hash: string): Route {
  const body = hash.replace(/^#/, "");
  const [path, query = ""] = body.split("?");
  const page: Page = path.replace(/\/+$/, "") === "/devices" ? "devices" : "home";
  const focus = new URLSearchParams(query).get("focus");
  return { page, focus: page === "devices" && focus ? focus : null };
}

export function hrefFor(page: Page, focus?: string | null): string {
  if (page === "home") return "#/";
  return focus ? `#/devices?focus=${encodeURIComponent(focus)}` : "#/devices";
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

/** Drops the focus request from the URL without adding a history entry. */
export function clearFocus() {
  if (parseHash(window.location.hash).focus === null) return;
  window.history.replaceState(window.history.state, "", hrefFor("devices"));
  // replaceState does not fire hashchange; tell useRoute so the same link works again.
  window.dispatchEvent(new Event("hashchange"));
}

/** A small shared value that survives a page switch (the page components unmount). */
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
  const value = useSyncExternalStore(store.subscribe, store.get);
  return [value, store.set];
}

/**
 * 「打开决策」 from the action log: "#/?decision=<id>" asks the home page to open that decision's detail. Like
 * `focus`, the request is removed from the URL once handled.
 */
export function decisionRequest(hash: string): string | null {
  const body = hash.replace(/^#/, "");
  const [path, query = ""] = body.split("?");
  if (path.replace(/\/+$/, "") !== "") return null;
  return new URLSearchParams(query).get("decision") || null;
}

export function hrefForDecision(decisionId: string): string {
  return `#/?decision=${encodeURIComponent(decisionId)}`;
}

export function clearDecisionRequest() {
  if (decisionRequest(window.location.hash) === null) return;
  window.history.replaceState(window.history.state, "", hrefFor("home"));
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
