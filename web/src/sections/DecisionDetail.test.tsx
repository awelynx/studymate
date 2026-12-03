import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { DecisionDetail } from "./DecisionDetail";

const full = {
  decision_id: "d1", session_id: "s1", ts_ms: 1_800_000_000_000, mode: "live", candidate: "entered_pause",
  action: "suggest_break", variant: "short_rest", score: 0.42, rule: null, benefit: 0.6, acceptance_probability: 0.82,
  config_version: "generic-v3", reason: "已连续学习 30 分钟", emitted: true, contains_simulated_data: true,
  snapshot: { state: "pause", continuous_ms: 1_800_000, profile_version: "abc123", profile_entry_ids: [] },
};

describe("DecisionDetail", () => {
  it("renders every block for a complete rule decision", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={full} />);
    for (const title of ["概况", "依据", "得分", "配置和画像版本", "条件快照"]) expect(html).toContain(title);
    expect(html).not.toContain("命中的硬规则");
    expect(html).not.toContain("类别概率");
  });

  it("omits blocks whose fields are missing instead of failing", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={{ decision_id: "d2", action: "silent" }} />);
    expect(html).toContain("概况");
    for (const title of ["依据", "得分", "类别概率", "命中的硬规则", "配置和画像版本", "条件快照"]) {
      expect(html).not.toContain(title);
    }
  });

  it("tolerates null scores, a non-object snapshot and draws class probabilities when present", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={{
      ...full, score: null, benefit: null, acceptance_probability: null, snapshot: "broken" as unknown as Record<string, unknown>,
      rule: "state_engaged", backend: "model",
      probabilities: { engaged: 0.7, pause: 0.1, away: 0.1, unknown: 0.05, distracted: 0.05 },
    }} />);
    expect(html).not.toContain("得分");
    expect(html).not.toContain("条件快照");
    expect(html).toContain("命中的硬规则");
    expect(html).toContain("state_engaged");
    expect(html).toContain("类别概率");
    expect(html.match(/class="bar-row"/g)).toHaveLength(5);
  });
});
