const pad = (value: number, width = 2) => String(value).padStart(width, "0");

function offset(date: Date): string {
  const minutes = -date.getTimezoneOffset();
  const sign = minutes >= 0 ? "+" : "-";
  const abs = Math.abs(minutes);
  return `UTC${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`;
}

export function localDay(ms: number): string {
  const date = new Date(ms);
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** Short local time; adds the date when it is not today. */
export function shortTime(ms: number, now = Date.now()): string {
  const date = new Date(ms);
  const clock = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  return localDay(ms) === localDay(now) ? clock : `${localDay(ms).slice(5)} ${clock}`;
}

export function fullTime(ms: number): string {
  const date = new Date(ms);
  return `${localDay(ms)} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)} ${offset(date)}（${ms}）`;
}

export function duration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return "—";
  const negative = ms < 0;
  let rest = Math.round(Math.abs(ms) / 1000);
  const hours = Math.floor(rest / 3600);
  rest -= hours * 3600;
  const minutes = Math.floor(rest / 60);
  const seconds = rest - minutes * 60;
  const text = hours ? `${hours} 小时 ${minutes} 分` : minutes ? `${minutes} 分 ${seconds} 秒` : `${seconds} 秒`;
  return negative ? `-${text}` : text;
}

export function ago(ms: number, now: number): string {
  const diff = now - ms;
  // Clocks of different processes differ by a few milliseconds; within a second either way is 「刚刚」.
  if (Math.abs(diff) < 1000) return "刚刚";
  if (diff < 0) return `${duration(-diff)}后`;
  return `${duration(diff)}前`;
}
