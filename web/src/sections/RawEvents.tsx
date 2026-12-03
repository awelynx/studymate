import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { latestOnly } from "../lib/latest";
import { api } from "../api/client";
import type { InputEvent, InputEventPage } from "../api/types";
import { describe, useStore } from "../store";
import { Badge, Empty, ErrorLine, JsonView, Loading, Time } from "../components/ui";

const PAGE = 50;
// Input types from src/studymate/agent/events.py, offered as suggestions; any other value can be typed in.
const KNOWN_TYPES = ["EnvReading", "PersonSignal", "PerceptionSnapshot", "SessionEvent", "SuggestionRecorded", "FeedbackRecorded", "ProbeAnswered"];

type Cursor = { before_seq: number | null };

/** Raw input rows from GET /events, newest first, paged by seq. */
export function RawEvents() {
  const { health, notify, resolve } = useStore();
  const [type, setType] = useState("");
  const [source, setSource] = useState("");
  // cursors[i] is the before_seq that loads page i; page 0 starts from the newest row.
  const [cursors, setCursors] = useState<Cursor[]>([{ before_seq: null }]);
  const [page, setPage] = useState<InputEventPage | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<InputEvent | null>(null);
  const index = cursors.length - 1;

  const sources = useMemo(() => Object.keys(health.value?.sources ?? {}).sort(), [health.value?.sources]);

  const guard = useRef(latestOnly()).current;
  // Loads one page; the page number and rows change together, and only when this is still the newest request.
  // A failed page leaves the current page and rows as they were and shows the error.
  const load = useCallback(async (nextCursors: Cursor[], what: string) => {
    const cursor = nextCursors[nextCursors.length - 1];
    setLoading(true);
    setError(null);
    const result = await guard.run(() =>
      api.inputEvents({ type, source, order: "seq", before_seq: cursor.before_seq, limit: PAGE }));
    if (result.stale) return;
    setLoading(false);
    if (result.error === undefined) resolve("events");
    if (result.error !== undefined) {
      setError(`${what}失败：${describe(result.error)}`);
      notify("events", result.error);
      return;
    }
    setPage(result.value ?? null);
    setCursors(nextCursors);
  }, [type, source, notify, guard]);

  useEffect(() => {
    setOpen(null);
    void load([{ before_seq: null }], "读取原始输入");
  }, [load]);

  const next = () => {
    if (page?.next_before_seq == null) return;
    void load([...cursors, { before_seq: page.next_before_seq }], `读取第 ${index + 2} 页`);
  };
  const previous = () => {
    if (index === 0) return;
    void load(cursors.slice(0, -1), `读取第 ${index} 页`);
  };
  const rows = page?.events ?? [];

  return (
    <div className="raw-events">
      <div className="toolbar">
        <label>类型
          <input type="text" list="raw-event-types" value={type} placeholder="全部" onChange={(e) => setType(e.target.value.trim())} />
          <datalist id="raw-event-types">{KNOWN_TYPES.map((t) => <option key={t} value={t} />)}</datalist>
        </label>
        <label>来源
          <select value={source} onChange={(e) => setSource(e.target.value)}>
            <option value="">全部</option>
            {sources.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </label>
        <button type="button" className="button" onClick={() => void load(cursors, "刷新")} disabled={loading}>刷新</button>
        {loading && <span className="spinner small" aria-label="加载中" />}
        <span className="spacer" />
        <span className="muted small">原始输入（GET /events），按序号倒序，每页 {PAGE} 条</span>
        <button type="button" className="button" disabled={index === 0 || loading} onClick={previous}>上一页</button>
        <span className="num small">第 {index + 1} 页</span>
        <button type="button" className="button" disabled={page?.next_before_seq == null || loading} onClick={next}>下一页</button>
      </div>
      {error && <ErrorLine>{error}（仍显示第 {index + 1} 页）</ErrorLine>}
      <div className="raw-split">
        <div className="raw-table-wrap">
          {!page && loading ? <Loading /> : rows.length === 0 ? <Empty>{type || source ? "没有符合筛选的输入。" : "还没有原始输入。"}</Empty> : (
            <table className="table raw-table">
              <thead><tr><th className="right">seq</th><th>时间</th><th>类型</th><th>来源</th><th>摘要</th></tr></thead>
              <tbody>
                {rows.map((event) => (
                  <tr key={event.seq} className={`clickable${event.seq === open?.seq ? " selected" : ""}`}
                    onClick={() => setOpen(event)} tabIndex={0}
                    onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setOpen(event); } }}>
                    <td className="right num">{event.seq}</td>
                    <td className="nowrap"><Time ms={event.ts_ms} /></td>
                    <td className="nowrap mono-soft">{event.type}</td>
                    <td className="nowrap">
                      <span className="mono-soft">{event.source}</span>
                      {event.data_origin === "simulated" && <> <Badge tone="sim">模拟</Badge></>}
                      {event.applied_ms === null && <> <Badge tone="warn" title="已接收，尚未处理">待处理</Badge></>}
                    </td>
                    <td className="ellipsis mono-soft" title={JSON.stringify(event.payload).slice(0, 1000)}>{JSON.stringify(event.payload).slice(0, 160)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
        <div className="raw-json">
          {open ? <JsonView value={open} /> : <Empty>点开一行查看原文 JSON。</Empty>}
        </div>
      </div>
    </div>
  );
}
