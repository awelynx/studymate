/**
 * Global 「请求失败」 notices. A notice belongs to a key (one request or one kind of request). It stays while that
 * request keeps failing and goes away when the same key succeeds again, or, for notices raised while the event stream
 * was down, once the stream is back and the first loads have been read again. There is no fixed timeout: a failure
 * that persists stays visible. Going away is a short fade: `leavingAt` marks it, the store removes it right after.
 */
export interface Notice {
  id: number;
  key: string;
  message: string;
  /** Page time of the latest failure. */
  at: number;
  count: number;
  /** Set when the failure has been resolved; the notice fades out and is removed. */
  leavingAt: number | null;
}

export const NOTICE_FADE_MS = 200;
/** Notices kept at most; older ones fall off. */
export const NOTICE_CAP = 6;

/** A failure for `key`: the same message again counts up, a new one is added (an existing leaving one comes back). */
export function addNotice(list: Notice[], key: string, message: string, at: number, nextId: () => number): Notice[] {
  const existing = list.find((notice) => notice.key === key && notice.message === message);
  if (existing) {
    return list.map((notice) => notice === existing ? { ...notice, at, count: notice.count + 1, leavingAt: null } : notice);
  }
  return [...list, { id: nextId(), key, message, at, count: 1, leavingAt: null }].slice(-NOTICE_CAP);
}

/** The request behind `key` succeeded: its notices fade out. */
export function resolveNotices(list: Notice[], key: string, at: number): Notice[] {
  if (!list.some((notice) => notice.key === key && notice.leavingAt === null)) return list;
  return list.map((notice) => notice.key === key && notice.leavingAt === null ? { ...notice, leavingAt: at } : notice);
}

/**
 * The event stream is back and the first loads were read again: notices of failures from while it was down
 * (`downSince` up to the reconnect) fade out. A failure raised again after the reconnect has a later `at` and stays.
 */
export function clearAfterReconnect(list: Notice[], downSince: number, reconnectAt: number, at: number): Notice[] {
  const stale = (notice: Notice) => notice.leavingAt === null && notice.at >= downSince && notice.at < reconnectAt;
  if (!list.some(stale)) return list;
  return list.map((notice) => stale(notice) ? { ...notice, leavingAt: at } : notice);
}

/** Drops notices whose fade has finished. */
export function dropFaded(list: Notice[], now: number): Notice[] {
  const kept = list.filter((notice) => notice.leavingAt === null || now - notice.leavingAt < NOTICE_FADE_MS);
  return kept.length === list.length ? list : kept;
}
