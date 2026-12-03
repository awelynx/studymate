import { feedbackSourceLabel } from "../lib/voice";
import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type { SessionRecord } from "../api/types";
import { describe, useStore } from "../store";
import { Badge, Collapsible, DemoBadge, Empty, ErrorLine, Id, JsonView, KeyValues, Loading, SimBadge, Time, ReplayDataBadge } from "../components/ui";
import { isDemoProfile } from "../lib/demo";
import { STATE_LABELS, actionLabel, label } from "../lib/labels";
import { duration, localDay } from "../lib/time";

export function History() {
  const { notify, recordVersion, resolve } = useStore();
  const [day, setDay] = useState(() => localDay(Date.now()));
  const [records, setRecords] = useState<SessionRecord[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [openId, setOpenId] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setRecords(await api.records(day));
      resolve("records");
    } catch (err) {
      setError(describe(err));
      notify("records", err);
    } finally {
      setLoading(false);
    }
  }, [day, notify]);

  useEffect(() => { void load(); }, [load, recordVersion]);

  const open = records?.find((record) => record.session_id === openId) ?? null;
  return (
    <div className="history">
      <div className="history-list">
        <div className="toolbar">
          <label>日期 <input type="date" value={day} onChange={(e) => setDay(e.target.value)} /></label>
          <button type="button" className="button" onClick={() => void load()} disabled={loading}>刷新</button>
          {loading && <span className="spinner small" aria-label="加载中" />}
        </div>
        {error && <ErrorLine>{error}</ErrorLine>}
        {records && records.length === 0 && <Empty>{day} 没有已结束的会话记录。</Empty>}
        {!records && loading && <Loading />}
        <ul className="record-list">
          {records?.slice().reverse().map((record) => (
            <li key={record.session_id}>
              <button type="button" className={`record-item${openId === record.session_id ? " selected" : ""}`}
                onClick={() => setOpenId(record.session_id)}>
                <span className="record-line">
                  <Time ms={record.started_ms} /> – <Time ms={record.ended_ms} />
                  <span className="spacer" />
                  {record.contains_simulated_data && <SimBadge title={`data_origin=${record.data_origin}`} />}
                  {record.contains_replay_data && <ReplayDataBadge />}
                  {isDemoProfile(record.config_profile) && <DemoBadge />}
                  <Badge>{record.mode}</Badge>
                </span>
                <span className="record-line small muted">
                  有效 {duration(record.time.effective_ms)} · 决策 {record.decisions.length} · {record.note ?? "无小目标"}
                </span>
              </button>
            </li>
          ))}
        </ul>
      </div>
      <div className="history-detail">
        {open ? <RecordView record={open} /> : <Empty>选择左侧的一段会话查看记录。</Empty>}
      </div>
    </div>
  );
}

function Proportions({ values }: { values: Record<string, number> }) {
  return (
    <span className="proportions">
      {Object.entries(values).map(([key, value]) => (
        <span key={key} className="num">{label(STATE_LABELS, key)} {(value * 100).toFixed(0)}%</span>
      ))}
    </span>
  );
}

export function RecordView({ record }: { record: SessionRecord }) {
  const { probeOptions } = useStore();
  const optionLabels = probeOptions.value?.option_labels ?? {};
  const env = record.environment;
  const summary = record.summary;
  return (
    <div className="record-view">
      <header className="record-head">
        <h3>会话记录 <Id value={record.session_id} keep={16} /></h3>
        {record.contains_simulated_data && <SimBadge title={`含模拟数据（data_origin=${record.data_origin}）`} />}
        {record.contains_replay_data && <ReplayDataBadge />}
        {isDemoProfile(record.config_profile) && <DemoBadge />}
      </header>
      <section className="detail-block">
        <h4>小结</h4>
        {summary ? (
          <>
            <p className="reason">{summary.summary || <span className="muted">{summary.method === "skipped" ? "有效学习时长不足，未生成小结。" : "（空）"}</span>}</p>
            <div className="small muted">
              方法 <span className="mono-soft">{summary.method}</span>
              {summary.error && <> · 错误 <span className="text-bad mono-soft">{summary.error}</span></>}
              {summary.model_elapsed_ms !== null && <> · 模型耗时 {duration(summary.model_elapsed_ms)}</>}
              {" "}· 生成于 <Time ms={summary.created_ms} />
            </div>
          </>
        ) : <span className="muted">小结尚未生成（会后整理在后台进行）。</span>}
      </section>
      <section className="detail-block">
        <h4>概况</h4>
        <dl className="kv compact">
          <div className="kv-row"><dt>时间</dt><dd><Time ms={record.started_ms} /> – <Time ms={record.ended_ms} />（{record.timezone}）</dd></div>
          <div className="kv-row"><dt>目标</dt><dd className="num">{record.goal_minutes !== null ? `${record.goal_minutes} 分钟` : "未设定"}</dd></div>
          <div className="kv-row"><dt>小目标</dt><dd>{record.note ?? <span className="muted">—</span>}</dd></div>
          <div className="kv-row"><dt>模式</dt><dd className="mono-soft">{record.mode}</dd></div>
          <div className="kv-row"><dt>data_origin</dt><dd className="mono-soft">{record.data_origin}</dd></div>
          <div className="kv-row"><dt>配置版本</dt><dd className="mono-soft">{record.config_version}</dd></div>
          <div className="kv-row"><dt>画像版本</dt><dd><Id value={record.profile_version} keep={16} /></dd></div>
        </dl>
      </section>
      <section className="detail-block">
        <h4>时间</h4>
        <dl className="kv compact">
          <div className="kv-row"><dt>有效学习</dt><dd className="num">{duration(record.time.effective_ms)}</dd></div>
          <div className="kv-row"><dt>休息</dt><dd className="num">{record.time.break_count} 次，共 {duration(record.time.break_ms)}</dd></div>
          <div className="kv-row"><dt>状态占比</dt><dd><Proportions values={record.time.state_proportions} /></dd></div>
          <div className="kv-row"><dt>状态切换</dt><dd className="num">{record.time.state_changes}</dd></div>
        </dl>
      </section>
      <section className="detail-block">
        <h4>环境</h4>
        <dl className="kv compact">
          <div className="kv-row"><dt>CO₂ 均值 / 峰值 / 变化</dt><dd className="num">{fmt(env.co2_mean_ppm, 0)} / {fmt(env.co2_peak_ppm, 0)} / {fmt(env.co2_change_ppm, 0)} ppm</dd></div>
          <div className="kv-row"><dt>温度范围</dt><dd className="num">{env.temperature_range_c ? `${env.temperature_range_c[0]}–${env.temperature_range_c[1]} °C` : "—"}</dd></div>
          <div className="kv-row"><dt>湿度范围</dt><dd className="num">{env.humidity_range_pct ? `${env.humidity_range_pct[0]}–${env.humidity_range_pct[1]} %` : "—"}</dd></div>
          <div className="kv-row"><dt>缺失时长</dt><dd className="num">{duration(env.missing_ms)}</dd></div>
        </dl>
      </section>
      <section className="detail-block">
        <h4>决策（{record.decisions.length}）</h4>
        {record.decisions.length === 0 ? <span className="muted">无</span> : (
          <table className="table">
            <thead><tr><th>时间</th><th>动作</th><th>输出</th><th>反馈</th><th>依据</th></tr></thead>
            <tbody>
              {record.decisions.map((d) => (
                <tr key={d.decision_id}>
                  <td><Time ms={d.ts_ms} /></td>
                  <td>{actionLabel(d.action, d.variant)}{d.contains_replay_data && <> <ReplayDataBadge /></>}{isDemoProfile(d.config_profile) && <> <DemoBadge /></>}</td>
                  <td>{d.emitted ? "是" : "否"}</td>
                  <td className="mono-soft">{d.feedback ?? "—"}{d.feedback && feedbackSourceLabel(d.feedback_source) && <span className="muted"> · {feedbackSourceLabel(d.feedback_source)}</span>}</td>
                  <td className="ellipsis" title={d.reason}>{d.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      <section className="detail-block">
        <h4>探针（{record.probes.length}）</h4>
        {record.probes.length === 0 ? <span className="muted">无</span> : (
          <table className="table">
            <thead><tr><th>提示</th><th>状态</th><th>在做什么</th><th>精力</th><th>适合提醒</th></tr></thead>
            <tbody>
              {record.probes.map((p) => (
                <tr key={p.probe_id}>
                  <td><Time ms={p.prompted_ms} /></td>
                  <td className="mono-soft">{p.status}</td>
                  <td>{label(optionLabels, p.activity)}</td>
                  <td>{label(optionLabels, p.energy)}</td>
                  <td>{label(optionLabels, p.suitability)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      <section className="detail-block">
        <h4>画像提议（{record.profile_proposals.length}）</h4>
        {record.profile_proposals.length === 0 ? <span className="muted">无</span> : (
          <ul className="plain-list">
            {record.profile_proposals.map((p) => (
              <li key={p.proposal_id}>
                <Badge tone={p.status === "accepted" ? "ok" : "bad"}>{p.status}</Badge> <Id value={p.proposal_id} />
                {p.entry_id && <> → <Id value={p.entry_id} /></>} {p.reason && <span className="muted">{p.reason}</span>}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section className="detail-block">
        <h4>数据质量</h4>
        <KeyValues data={record.quality as unknown as Record<string, unknown>} />
      </section>
      <Collapsible summary="原始记录 JSON"><JsonView value={record} /></Collapsible>
    </div>
  );
}

function fmt(value: number | null, digits: number) {
  return value === null ? "—" : value.toFixed(digits);
}
