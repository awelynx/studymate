import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type { ProfileEntry, ProfileVersion, ProfileVersionInfo, ProposalResult } from "../api/types";
import { describe, useStore } from "../store";
import { Badge, Collapsible, Empty, ErrorLine, Id, Loading, Time } from "../components/ui";
import { shortTime } from "../lib/time";
import { CATEGORY_LABELS, PROFILE_SOURCE_LABELS, PROFILE_STATUS_LABELS, label } from "../lib/labels";

export function Profile() {
  const { notify, recordVersion, resolve } = useStore();
  const [entries, setEntries] = useState<ProfileEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [results, setResults] = useState<Record<string, { result?: ProposalResult; error?: string }>>({});

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setEntries(await api.profile());
      resolve("profile");
    } catch (err) {
      setError(describe(err));
      notify("profile", err);
    } finally {
      setLoading(false);
    }
  }, [notify]);
  useEffect(() => { void load(); }, [load, recordVersion]);

  const apply = async (entryId: string, call: () => Promise<ProposalResult>) => {
    try {
      const result = await call();
      resolve("profile-edit");
      setResults((current) => ({ ...current, [entryId]: { result } }));
      await Promise.all([load(), loadVersions()]);
    } catch (err) {
      setResults((current) => ({ ...current, [entryId]: { error: describe(err) } }));
      notify("profile-edit", err);
    }
  };

  const [versions, setVersions] = useState<ProfileVersionInfo[] | null>(null);
  const [versionsError, setVersionsError] = useState<string | null>(null);
  const loadVersions = useCallback(async () => {
    try {
      setVersions(await api.profileVersions());
      setVersionsError(null);
      resolve("profile-versions");
    } catch (err) {
      setVersionsError(describe(err));
      notify("profile-versions", err);
    }
  }, [notify]);
  useEffect(() => { void loadVersions(); }, [loadVersions, recordVersion]);

  return (
    <div className="profile">
      <div className="toolbar">
        <button type="button" className="button" onClick={() => void load()} disabled={loading}>刷新</button>
        {loading && <span className="spinner small" aria-label="加载中" />}
        <span className="muted small">{entries ? `${entries.length} 条` : ""}</span>
      </div>
      {error && <ErrorLine>{error}</ErrorLine>}
      {!entries && loading && <Loading />}
      {entries && entries.length === 0 && <Empty>画像为空。会后整理、对话或用户提议被接受后才会出现条目。</Empty>}
      {entries && entries.length > 0 && (
        <table className="table profile-table">
          <thead>
            <tr><th>正文</th><th>类别</th><th>状态</th><th className="right">样本</th><th>来源</th><th>依据</th><th>更新</th><th /></tr>
          </thead>
          <tbody>
            {entries.map((entry) => (
              <EntryRow key={entry.entry_id} entry={entry} outcome={results[entry.entry_id]}
                onSave={(text) => apply(entry.entry_id, () => api.editProfile(entry.entry_id, text))}
                onDelete={() => apply(entry.entry_id, () => api.deleteProfile(entry.entry_id))} />
            ))}
          </tbody>
        </table>
      )}
      <Versions versions={versions} error={versionsError} />
    </div>
  );
}

function EntryRow({ entry, outcome, onSave, onDelete }: {
  entry: ProfileEntry;
  outcome?: { result?: ProposalResult; error?: string };
  onSave: (text: string) => Promise<void>;
  onDelete: () => Promise<void>;
}) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(entry.text);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const run = async (call: () => Promise<void>) => {
    setBusy(true);
    await call();
    setBusy(false);
  };
  return (
    <tr className={entry.status === "retired" ? "retired" : ""}>
      <td className="profile-text">
        {editing ? (
          <div className="edit-box">
            <textarea value={text} rows={2} onChange={(e) => setText(e.target.value)} />
            <div className="button-row">
              <button type="button" className="button primary" disabled={busy || !text.trim()}
                onClick={() => run(async () => { await onSave(text); setEditing(false); })}>保存</button>
              <button type="button" className="button" disabled={busy} onClick={() => { setEditing(false); setText(entry.text); }}>取消</button>
            </div>
          </div>
        ) : entry.text}
        {outcome?.result && (
          <div className={`small ${outcome.result.status === "accepted" ? "text-ok" : "text-bad"}`}>
            {outcome.result.status === "accepted" ? "已接受" : "被拒绝"}
            {outcome.result.reason && `：${outcome.result.reason}`}（提议 {outcome.result.proposal_id.slice(0, 8)}）
          </div>
        )}
        {outcome?.error && <ErrorLine>{outcome.error}</ErrorLine>}
      </td>
      <td>{label(CATEGORY_LABELS, entry.category)}</td>
      <td><Badge tone={entry.status === "active" ? "ok" : entry.status === "watching" ? "warn" : "neutral"}>{label(PROFILE_STATUS_LABELS, entry.status)}</Badge></td>
      <td className="right num">{entry.sample_count}</td>
      <td>{label(PROFILE_SOURCE_LABELS, entry.source)}</td>
      <td>
        <Collapsible summary={`${entry.evidence.length} 条`}>
          <ul className="plain-list">{entry.evidence.map((id) => <li key={id}><code className="mono">{id}</code></li>)}</ul>
        </Collapsible>
      </td>
      <td><Time ms={entry.updated_ms} /></td>
      <td className="row-actions">
        {!editing && entry.status !== "retired" && (
          confirming ? (
            <span className="confirm">
              确认删除？
              <button type="button" className="button danger" disabled={busy}
                onClick={() => run(async () => { await onDelete(); setConfirming(false); })}>删除</button>
              <button type="button" className="button" disabled={busy} onClick={() => setConfirming(false)}>取消</button>
            </span>
          ) : (
            <>
              <button type="button" className="button" onClick={() => setEditing(true)}>改正文</button>
              <button type="button" className="button" onClick={() => setConfirming(true)}>删除</button>
            </>
          )
        )}
      </td>
    </tr>
  );
}

function versionLabel(info: ProfileVersionInfo): string {
  const cutoff = info.cutoff_ms ? shortTime(info.cutoff_ms) : "—";
  if (!info.frozen) return `${info.version.slice(0, 12)}（当前，未冻结）`;
  return `${info.version.slice(0, 12)} · ${cutoff}${info.session_id ? ` · 会话 ${info.session_id.slice(0, 8)}` : ""}`;
}

function Versions({ versions, error: listError }: { versions: ProfileVersionInfo[] | null; error: string | null }) {
  const { notify, resolve } = useStore();
  const [selected, setSelected] = useState("");
  const [snapshot, setSnapshot] = useState<ProfileVersion | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const show = async (version: string) => {
    setSelected(version);
    if (!version.trim()) return;
    setLoading(true);
    setError(null);
    try {
      setSnapshot(await api.profileVersion(version.trim()));
      resolve("profile-version");
    } catch (err) {
      setSnapshot(null);
      setError(describe(err));
      notify("profile-version", err);
    } finally {
      setLoading(false);
    }
  };
  return (
    <section className="versions">
      <h3 className="subhead">历史版本</h3>
      <div className="toolbar">
        <select value={versions?.some((v) => v.version === selected) ? selected : ""} onChange={(e) => void show(e.target.value)}
          aria-label="画像版本" disabled={!versions}>
          <option value="">{versions ? `选择版本（${versions.length}）` : "读取版本列表…"}</option>
          {versions?.map((v) => <option key={v.version} value={v.version}>{versionLabel(v)}</option>)}
        </select>
        <form onSubmit={(e) => { e.preventDefault(); void show(selected); }} className="inline-form">
          <input type="text" placeholder="或输入版本号" value={selected} onChange={(e) => setSelected(e.target.value)} />
          <button type="submit" className="button">查看</button>
        </form>
        {loading && <span className="spinner small" aria-label="加载中" />}
      </div>
      <div className="small muted">版本列表来自 /profile/versions：当前版本在首位，其余是会话开始时冻结的版本。</div>
      {listError && <ErrorLine>读取版本列表失败：{listError}</ErrorLine>}
      {error && <ErrorLine>{error}</ErrorLine>}
      {snapshot && (
        <div className="version-view">
          <div className="small muted">
            版本 <Id value={snapshot.version} keep={16} />，会话 <Id value={snapshot.session_id} />，截止 <Time ms={snapshot.cutoff_ms || null} />，{snapshot.entries.length} 条
          </div>
          {snapshot.entries.length === 0 ? <Empty>这个版本没有条目。</Empty> : (
            <ul className="plain-list">
              {snapshot.entries.map((entry) => (
                <li key={entry.entry_id}>
                  <Badge>{label(CATEGORY_LABELS, entry.category)}</Badge> {entry.text}
                  <span className="muted small"> · {label(PROFILE_STATUS_LABELS, entry.status)} · 样本 {entry.sample_count}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}
