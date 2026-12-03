import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import {
  adaptComparison, adaptVersions, applyModelChange, contextName, defaultPair, isOlder, modelActionOf, modelChangeNotice,
  probabilityRows, readContributions, readModelChange, readPersonalization, retrainOf, rollbackConsequences, ruleEffect,
  shiftsOf, signed, type Rollback,
} from "./decisionModel";
import { RULE_LABELS } from "./labels";
import { CompareView, ProbabilityChart, VersionCard, compareError, ruleDecidedText, sideNote } from "../sections/DecisionModel";
import { DecisionDetail } from "../sections/DecisionDetail";
import { ApiError, api } from "../api/client";

const T = 1_800_000_000_000;
const replay = (logLoss: number, falseInterruptions: number, agreements: number) =>
  ({ log_loss: logLoss, false_interruptions: falseInterruptions, agreements, labels: 60, silent_labels: 21 });
const wire = {
  current_version: "mvp+p4",
  versions: [
    { version: "mvp", kind: "base" },
    { version: "mvp+p2", kind: "linear", parent_version: "mvp", created_ms: T - 86_400_000, new_labels: 12, changes: [] },
    {
      version: "mvp+p4", kind: "linear", parent_version: "mvp+p2", created_ms: T, new_labels: 18,
      before: replay(0.9124, 4, 41), after: replay(0.8741, 2, 45),
      changes: [
        { context: "co2_rising", action: "ventilate", delta_pp: 12.04, en: "CO₂ rising: ventilate +12.0 percentage points.", zh: "CO₂ 上升时，建议通风的概率变化 +12.0 个百分点。" },
        { context: "focus", action: "silent", delta_pp: 6.5, en: "", zh: "专注模式时，保持安静的概率变化 +6.5 个百分点。" },
        { context: "evening", action: "short_rest", delta_pp: -3.21, en: "", zh: "晚上时，建议短休的概率变化 -3.2 个百分点。" },
        { context: "bias", action: "wrapup", delta_pp: 1, en: "", zh: "fourth change, never shown" },
      ],
    },
  ],
  last_update: null,
};
const versions = adaptVersions(wire)!;
const idle: Rollback = { phase: "idle" };
const noRetrain = { suggested: false, reasons: [] };
const card = (props: Partial<Parameters<typeof VersionCard>[0]> = {}) => renderToStaticMarkup(
  <VersionCard versions={versions} retrain={noRetrain} rollback={idle} onAsk={() => undefined} onCancel={() => undefined}
    onConfirm={() => undefined} {...props} />,
);
const text = (html: string) => html.replace(/<[^>]+>/g, "");

describe("version card", () => {
  it("shows the current version, its new labels, the top three changes and the replay numbers", () => {
    const html = card();
    const plain = text(html);
    expect(html).toContain('<span class="model-version num">mvp+p4</span>');
    expect(plain).toContain("线性修正");
    expect(plain).toContain("新增标注18 条");
    expect(html.match(/<li>/g)?.length).toBe(3);
    expect(plain).toContain("CO₂ 上升时，建议通风的概率变化 +12.0 个百分点。");
    // The panel writes the sentences from delta_pp with a true minus; the service's zh / en are not shown.
    expect(plain).toContain("晚上时，建议短休的概率变化 −3.2 个百分点。");
    expect(plain).not.toContain("-3.2");
    expect(plain).not.toContain("fourth change");
    // Replay: before and after on the same labels, the better side marked in text for screen readers.
    expect(plain).toContain("同一批 60 条标注（其中安静 21 条）");
    expect(plain).toMatch(/对数损失.*0\.912.*0\.874（变好）/);
    expect(plain).toMatch(/误打扰.*4.*2（变好）/);
    expect(plain).toMatch(/与标注一致.*41 \/ 60.*45 \/ 60（变好）/);
    // Older versions are offered for rollback, newest first.
    expect(html.indexOf("回滚到 mvp+p2</button>")).toBeLessThan(html.indexOf("回滚到 mvp</button>"));
    expect(html.indexOf("回滚到 mvp+p2</button>")).toBeGreaterThan(0);
    expect(plain).not.toContain("重新训练");
  });

  it("gives one restrained retrain line when /health suggests it", () => {
    const retrain = retrainOf({ base_retrain_suggested: true, base_retrain_reasons: ["replay_loss_not_improved"] });
    const plain = text(card({ retrain }));
    expect(plain).toContain("可以考虑重新训练底座模型");
    expect(plain).toContain("最近五次整理的回放损失都没有下降");
    expect(retrainOf({ base_retrain_suggested: "yes" }).suggested).toBe(false);
    expect(retrainOf(null).suggested).toBe(false);
  });

  it("says the rules backend has no versions, and says why the last update kept the version", () => {
    expect(text(card({ versions: adaptVersions({ current_version: null, versions: [], last_update: null })! })))
      .toContain("当前用规则决策，没有个人决策模型版本。");
    const held = adaptVersions({ ...wire, last_update: {
      created_ms: T + 1, previous_version: "mvp+p4", current_version: "mvp+p4", new_labels: 3,
      candidates: { linear: { metrics: null, reasons: ["loss_increased"] }, tree: { metrics: null, reasons: ["fit_failed"] } },
    } })!;
    expect(text(card({ versions: held }))).toContain("没有候选通过回放检查，仍用 mvp+p4：线性修正（回放损失上升），树修正（拟合失败）");
  });

  it("a failed refresh keeps the last card and says so", () => {
    const plain = text(card({ loadError: "GET /decision-model/versions 返回 500：boom" }));
    expect(plain).toContain("刷新失败，下面是上次读到的内容");
    expect(plain).toContain("mvp+p4");
  });
});

describe("rollback confirmation", () => {
  it("asks before rolling back and spells out the consequences", () => {
    const html = card({ rollback: { phase: "confirming", target: "mvp+p2" } });
    expect(html).toContain('role="alertdialog"');
    const plain = text(html);
    expect(plain).toContain("回滚到 mvp+p2？");
    expect(plain).toContain("之后的每条决策立即改用 mvp+p2，已经作出的决策不变。");
    expect(plain).toContain("mvp+p4 不会删除，仍在版本列表里，之后可以再切回来。");
    expect(plain).toContain("新的修正从 mvp+p2 出发");
    expect(plain).toContain("确认回滚到 mvp+p2");
    expect(plain).toContain("取消");
    expect(rollbackConsequences("mvp", "mvp+p4", true)[0]).toContain("不带个人修正的底座");
  });

  it("shows the request in progress and blocks a second rollback", () => {
    const html = card({ rollback: { phase: "pending", target: "mvp+p2" } });
    const plain = text(html);
    expect(plain).toContain("正在回滚到…");
    expect(plain).toContain("完成前仍按 mvp+p4 决策");
    expect(html.match(/<button[^>]*disabled/g)?.length).toBe(2);
    expect(html).not.toContain("alertdialog");
  });

  it("a failed rollback says the current version is unchanged and offers a retry", () => {
    const plain = text(card({ rollback: { phase: "failed", target: "mvp+p2", error: "POST /decision-model/rollback 返回 409：base model unavailable" } }));
    expect(plain).toContain("回滚到 mvp+p2 没有成功，仍在用 mvp+p4：POST /decision-model/rollback 返回 409：base model unavailable");
    expect(plain).toContain("再试一次");
  });

  it("a finished rollback reports the version now in use", () => {
    const after = adaptVersions({ ...wire, current_version: "mvp+p2" })!;
    const plain = text(card({ versions: after, rollback: { phase: "done", target: "mvp+p2" } }));
    expect(plain).toContain("已切换到 mvp+p2");
    expect(plain).toContain("切换到 mvp+p4"); // a newer version is offered as a switch, not a rollback
  });
});

const base = { silent: 0.52, ventilate: 0.18, short_rest: 0.2, wrapup: 0.06, selfcheck: 0.04 };
const personal = { silent: 0.38, ventilate: 0.4512, short_rest: 0.11, wrapup: 0.0538, selfcheck: 0.005 };
const decision = {
  decision_id: "d1", backend: "xgboost", model_version: "mvp+p4", action: "suggest_break", variant: "ventilate",
  base_probabilities: base, personalized_probabilities: personal, probabilities: personal,
  personalization: { kind: "linear", features: ["bias", "co2_rising", "afternoon"], margin_changes: { bias: 0.1, co2_rising: 0.82, afternoon: -0.05 } },
  contributions: {
    silent: { delta_pp: -14.0, corrections: [{ context: "bias", action: "silent", delta_logit: -0.31 }] },
    ventilate: {
      delta_pp: 27.12,
      corrections: [
        { context: "bias", action: "ventilate", delta_logit: 0.1 },
        { context: "co2_rising", action: "ventilate", delta_logit: 0.82 },
        { context: "afternoon", action: "ventilate", delta_logit: -0.05 },
      ],
    },
    short_rest: { delta_pp: -9.0, corrections: [{ context: "co2_rising", action: "short_rest", delta_logit: -0.2 }] },
    wrapup: { delta_pp: -0.62, corrections: [] },
    selfcheck: { delta_pp: -3.5, corrections: [{ context: "afternoon", action: "selfcheck", delta_logit: -0.4 }] },
  },
};

describe("probability chart", () => {
  it("rows carry both probabilities on one scale and the shift in percentage points", () => {
    const rows = probabilityRows(decision)!;
    expect(rows.map((r) => r.action)).toEqual(["silent", "ventilate", "short_rest", "wrapup", "selfcheck"]);
    expect(rows[1].deltaPp).toBe(27.12);
    expect(shiftsOf(rows).map((s) => [s.action, s.direction, Number(s.deltaPp.toFixed(1))])).toEqual([
      ["ventilate", "up", 27.1], ["silent", "down", -14], ["short_rest", "down", -9], ["selfcheck", "down", -3.5], ["wrapup", "down", -0.6],
    ]);
    // Below the 0.5 pp floor the chart does not show a directional arrow.
    expect(shiftsOf(probabilityRows({
      base_probabilities: base, personalized_probabilities: { ...base, wrapup: 0.064 },
      contributions: { wrapup: { delta_pp: 0.4, corrections: [] } },
    })!)).toEqual([]);
  });

  it("takes the rise and fall from contributions, never from subtracting the two probabilities", () => {
    const rows = probabilityRows({ ...decision, contributions: { ...decision.contributions, ventilate: { delta_pp: 3, corrections: [] } } })!;
    expect(rows[1].deltaPp).toBe(3);
    // Without contributions (lists, SSE, old records) there is no shift at all.
    const bare = probabilityRows({ ...decision, contributions: null })!;
    expect(bare.every((r) => r.deltaPp === null)).toBe(true);
    expect(shiftsOf(bare)).toEqual([]);
  });

  it("renders readable values, the legend and the corrections that mattered", () => {
    const html = renderToStaticMarkup(<ProbabilityChart rows={probabilityRows(decision)!}
      personalization={readPersonalization(decision.personalization)} modelVersion="mvp+p4"
      contributions={readContributions(decision.contributions)} />);
    const plain = text(html);
    expect(plain).toContain("底座个人化后（mvp+p4）");
    expect(plain).toContain("18.0% → 45.1%");
    expect(plain).toContain("52.0% → 38.0%");
    expect(plain).toContain("+27.1");
    expect(plain).toContain("−14.0");
    // Same scale: bar widths are the probabilities themselves.
    expect(html).toContain('class="prob-bar base" style="width:18%"');
    expect(html).toContain('class="prob-bar personal" style="width:45.12%"');
    expect(plain).toContain("建议通风选中");
    expect(plain).toContain("建议通风被抬高 27.1 个百分点18.0% → 45.1%3 条情境");
    expect(plain).toContain("保持安静被压低 14.0 个百分点52.0% → 38.0%1 条情境");
    expect(plain).toContain("当时的情境：总体、CO₂ 上升、下午");
    // Units: percentage points lead, logit corrections are the secondary explanation.
    expect(plain).toContain("主数字是概率变化（百分点）");
    expect(plain).toContain("分数修正（logit）");
  });

  it("opens each action into its contexts' logit corrections, largest first, the biggest shift open", () => {
    const html = renderToStaticMarkup(<ProbabilityChart rows={probabilityRows(decision)!}
      personalization={readPersonalization(decision.personalization)} modelVersion="mvp+p4"
      contributions={readContributions(decision.contributions)} />);
    expect(html.match(/<details class="contrib" open=""/g)).toHaveLength(1);
    expect(html.match(/<details class="contrib"/g)).toHaveLength(5);
    const ventilate = text(html.slice(html.indexOf("建议通风</strong>"), html.indexOf("保持安静</strong>")));
    expect(ventilate).toContain("CO₂ 上升推高+0.82 logit动作偏置推高+0.10 logit下午压低−0.05 logit合计+0.87 logit");
    const silent = text(html.slice(html.indexOf("保持安静</strong>"), html.indexOf("建议短休</strong>")));
    expect(silent).toContain("动作偏置压低−0.31 logit");
    expect(silent).not.toContain("合计"); // one line needs no total
    // wrapup moved 0.62 pp with no corrections listed.
    expect(text(html)).toContain("建议收尾被压低 0.6 个百分点6.0% → 5.4%无逐项修正");
  });

  it("shows context corrections for small or zero percentage point shifts", () => {
    const corrections = [{ context: "co2_rising", action: "ventilate", delta_logit: 0.12 }];
    for (const delta of [0, 0.4]) {
      const input = {
        ...decision,
        personalized_probabilities: { ...base, ventilate: base.ventilate + delta / 100 },
        contributions: { ventilate: { delta_pp: delta, corrections } },
      };
      const html = renderToStaticMarkup(<ProbabilityChart rows={probabilityRows(input)!}
        personalization={readPersonalization(decision.personalization)} modelVersion="mvp+p4"
        contributions={readContributions(input.contributions)} />);
      expect(html).toContain('class="contrib"');
      expect(text(html)).toContain(`${delta.toFixed(1)} 个百分点`);
      expect(text(html)).toContain("CO₂ 上升推高+0.12 logit");
    }
  });

  it("while contributions load it says so; without them it falls back to the chosen action's margins", () => {
    const rows = probabilityRows({ ...decision, contributions: null })!;
    const props = { rows, personalization: readPersonalization(decision.personalization), modelVersion: "mvp+p4" };
    expect(text(renderToStaticMarkup(<ProbabilityChart {...props} contributionsLoading />))).toContain("正在读取每个动作的修正…");
    const legacy = text(renderToStaticMarkup(<ProbabilityChart {...props} />));
    expect(legacy).toContain("这条记录没有逐项修正（较早的记录无法补算）");
    expect(legacy).toContain("对模型所选动作的分数修正（logit）：CO₂ 上升 +0.82，动作偏置 +0.10，下午 −0.05");
    expect(legacy).not.toContain("被抬高");
  });

  it("reads contributions defensively", () => {
    expect(readContributions(null)).toBeNull();
    expect(readContributions({ ventilate: { delta_pp: "x" } })).toBeNull();
    expect(readContributions({ ventilate: { delta_pp: 1, corrections: [{ context: "co2_high" }, { context: "x", delta_logit: 0.2 }, 7] } }))
      .toEqual({ ventilate: { deltaPp: 1, corrections: [{ context: "x", deltaLogit: 0.2 }] } });
    expect(contextName("tree_bias")).toBe("树修正基线");
    expect(contextName("new_context")).toBe("new_context");
  });

  it("notes a run-time limit that changed the model's pick, keeping the model's probabilities", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={{
      ...decision, action: "silent", variant: null, model_action: "ventilate", rule: "same_pause",
    }} />);
    const plain = text(html);
    expect(plain).toContain("模型选的是「建议通风」，决定被运行限制改为「保持安静」（这次停顿已经建议过）。上面的概率仍是模型的输出。");
    expect(html).toContain('class="prob-bar personal" style="width:45.12%"');
    // A decision that followed the model has no such note.
    expect(text(renderToStaticMarkup(<DecisionDetail decision={decision} />))).not.toContain("运行限制");
  });

  it("a hard rule before inference shows 「被规则直接决定」 instead of probabilities", () => {
    const plain = text(renderToStaticMarkup(<DecisionDetail decision={{
      decision_id: "d9", backend: "xgboost", model_version: "mvp+p4", action: "silent", hard_rule: "person_stale",
      base_probabilities: null, personalized_probabilities: null, probabilities: null, contributions: null,
    }} />));
    expect(plain).toContain("动作概率被规则直接决定：个人状态信号过期或还没收到。模型没有推理，所以没有概率。");
    expect(ruleDecidedText("brand_new_rule")).toBe("被规则直接决定");
  });

  it("a base-only decision shows one series and says there was no personal correction", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={{ ...decision, model_version: "mvp", personalized_probabilities: base, personalization: null }} />);
    const plain = text(html);
    expect(plain).toContain("动作概率");
    expect(plain).toContain("这条决策只用了底座，没有个人修正。");
    expect(html).not.toContain("prob-bar personal");
    expect(plain).not.toContain("类别概率");
  });

  it("the detail falls back to class probabilities for records without the two objects", () => {
    const plain = text(renderToStaticMarkup(<DecisionDetail decision={{ decision_id: "d0", probabilities: base }} />));
    expect(plain).toContain("类别概率");
    expect(plain).not.toContain("动作概率");
    expect(probabilityRows({ base_probabilities: null, personalized_probabilities: "x" })).toBeNull();
  });
});

const side = (version: string, action: string, variant: string | null, probabilities: Record<string, number> | null, rule: string | null = null) =>
  ({ version, action, variant, rule, base_probabilities: probabilities && base, personalized_probabilities: probabilities });

describe("same-situation comparison", () => {
  const names = ["mvp", "mvp+p2", "mvp+p4"];
  const view = (raw: unknown, extra: Partial<Parameters<typeof CompareView>[0]> = {}) => renderToStaticMarkup(
    <CompareView names={names} current="mvp+p4" pair={["mvp", "mvp+p4"]} comparison={adaptComparison(raw)} onPick={() => undefined} {...extra} />,
  );

  it("marks different decisions on both sides", () => {
    const raw = { decision_id: "d1", left: side("mvp", "silent", null, base), right: side("mvp+p4", "suggest_break", "ventilate", personal) };
    expect(adaptComparison(raw)!.same).toBe(false);
    const html = view(raw);
    const plain = text(html);
    expect(plain).toContain("两个版本的决定不同");
    expect(html.match(/compare-decision differs/g)).toHaveLength(2);
    expect(plain).toContain("保持安静");
    expect(plain).toContain("建议通风");
    expect(plain).toContain("52.0%");
    expect(plain).toContain("45.1%");
    expect(html).toContain('class="compare-fill" style="width:45.12%"');
  });

  it("says when both versions decide the same, without the difference marks", () => {
    const raw = { decision_id: "d1", left: side("mvp+p2", "silent", null, base), right: side("mvp+p4", "silent", null, { ...base, silent: 0.61 }) };
    const html = view(raw, { pair: ["mvp+p2", "mvp+p4"] });
    expect(text(html)).toContain("两个版本的决定相同");
    expect(html).not.toContain("compare-decision differs");
    expect(text(html)).toContain("61.0%");
  });

  it("keeps the previous pair in place while a new one loads, and reports a failed recompute", () => {
    const raw = adaptComparison({ decision_id: "d1", left: side("mvp", "silent", null, base), right: side("mvp+p4", "silent", null, base) });
    const loading = view(null, { stale: raw, loading: true, pair: ["mvp+p2", "mvp+p4"] });
    expect(loading).toContain("compare stale");
    expect(text(loading)).toContain("正在按 mvp+p2 和 mvp+p4 重算…");
    expect(text(loading)).toContain("52.0%"); // old numbers stay until the new ones arrive: no jump to empty
    expect(loading).toContain('class="compare-rule small muted">mvp</span>');
    const failed = view(null, {
      stale: raw, pair: ["mvp+p2", "mvp+p4"],
      error: compareError(new ApiError("GET", "/decisions/d1/compare", 409, "historical decision lacks replay conditions")),
      onRetry: () => undefined,
    });
    expect(failed).toContain('role="alert"');
    expect(failed).toContain("compare-decision placeholder");
    expect(failed).not.toContain("52.0%");
    expect(text(failed)).toContain("这条决策没法按别的版本重算：historical decision lacks replay conditions");
    expect(text(failed)).toContain("重试");
    expect(compareError(new ApiError("GET", "/x", 404, "unknown adapter version"))).toContain("服务找不到这条决策或这个版本");
  });

  it("reads malformed answers as missing and picks the base against the version the decision used", () => {
    expect(adaptComparison({ decision_id: "d1", left: { version: "mvp" } })).toBeNull();
    expect(adaptVersions({ versions: "x" })).toBeNull();
    expect(adaptVersions({ current_version: "mvp", versions: [{ kind: "base" }, { version: "mvp" }] })!.versions).toHaveLength(1);
    expect(defaultPair(names, "mvp+p2")).toEqual(["mvp", "mvp+p2"]);
    expect(defaultPair(names, "mvp")).toEqual(["mvp", "mvp+p4"]);
    expect(defaultPair(["mvp"], "mvp")).toBeNull();
    expect(signed(-0.04)).toBe("0.0");
  });

  it("a hard rule before inference: both sides empty and 「被规则直接决定：…」", () => {
    const raw = {
      decision_id: "d1", left: side("mvp", "silent", null, null, "pause_too_short"),
      right: side("mvp+p4", "silent", null, null, "pause_too_short"),
    };
    const html = view(raw);
    expect(text(html).match(/被规则直接决定：停顿不到 10 秒/g)).toHaveLength(2);
    expect(html).not.toContain('style="width:5');
    expect(text(html)).not.toMatch(/\d+\.\d%/);
  });

  it("a run-time limit after inference: model probabilities stay, the note names the change", () => {
    const raw = {
      decision_id: "d1", left: side("mvp", "silent", null, base),
      right: side("mvp+p4", "silent", null, personal, "suggestion_spacing"),
    };
    const html = view(raw);
    const plain = text(html);
    expect(plain).toContain("模型选「建议通风」，决定被运行限制改为「保持安静」：离上次建议太近");
    expect(plain).toContain("45.1%");
    expect(adaptComparison(raw)!.same).toBe(true);
    expect(sideNote(adaptComparison(raw)!.left)).toBeNull();
    // A rule that did not change the pick only names the rule.
    expect(sideNote({ version: "v", action: "silent", variant: null, rule: "goal_engaged", probabilities: base })).toBe("已达目标，仍在投入，等下一次停顿");
    expect(modelActionOf("suggest_break", "short_rest")).toBe("short_rest");
    expect(modelActionOf("suggest_wrapup", null)).toBe("wrapup");
    expect(ruleEffect(personal, "suggest_break", "ventilate", null)).toEqual({ kind: "none" });
  });

  it("accepts only the requested decision and the versions in the requested order", () => {
    const raw = { decision_id: "d1", left: side("mvp", "silent", null, base), right: side("mvp+p4", "silent", null, base) };
    expect(adaptComparison(raw, { decisionId: "d1", pair: ["mvp", "mvp+p4"] })).not.toBeNull();
    expect(adaptComparison(raw, { decisionId: "d2", pair: ["mvp", "mvp+p4"] })).toBeNull();
    expect(adaptComparison(raw, { decisionId: "d1", pair: ["mvp+p4", "mvp"] })).toBeNull();
  });
});

describe("decision model requests", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("calls the contract paths and surfaces failures as ApiError", async () => {
    const calls: [string, RequestInit | undefined][] = [];
    vi.stubGlobal("fetch", async (path: string, init?: RequestInit) => {
      calls.push([path, init]);
      if (path.startsWith("/decision-model/rollback")) {
        return new Response(JSON.stringify({ detail: "unknown adapter version" }), { status: 404 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    await api.decisionModelVersions();
    await api.compareDecision("d/1", "mvp", "mvp+p4");
    await api.decisionDetail("d/1");
    await expect(api.rollbackDecisionModel("mvp+p9")).rejects.toMatchObject({ status: 404, detail: "unknown adapter version" });
    expect(calls.map(([path]) => path)).toEqual([
      "/decision-model/versions", "/decisions/d%2F1/compare?left=mvp&right=mvp%2Bp4", "/decisions/d%2F1", "/decision-model/rollback",
    ]);
    expect(calls[3][1]?.method).toBe("POST");
    expect(calls[3][1]?.body).toBe(JSON.stringify({ version: "mvp+p9" }));
  });
});

describe("version ordinals and decision_model_changed", () => {
  // Listed out of order on purpose: rollback vs switch must follow ordinal, not the list position.
  const shuffled = adaptVersions({
    current_version: "mvp+p2", current_ordinal: 2,
    versions: [
      { version: "mvp+p4", ordinal: 4, kind: "linear", changes: [] },
      { version: "mvp", ordinal: 0, kind: "base" },
      { version: "mvp+p2", ordinal: 2, kind: "tree", changes: [] },
    ],
    last_update: null,
  })!;

  it("reads ordinal and current_ordinal and orders rollback against switch by them", () => {
    expect(shuffled.currentOrdinal).toBe(2);
    expect(shuffled.versions.map((v) => v.ordinal)).toEqual([4, 0, 2]);
    expect(isOlder(shuffled, "mvp", "mvp+p2")).toBe(true);
    expect(isOlder(shuffled, "mvp+p4", "mvp+p2")).toBe(false);
    const plain = text(card({ versions: shuffled }));
    expect(plain).toContain("回滚到 mvp");
    expect(plain).toContain("切换到 mvp+p4");
    expect(plain).not.toContain("回滚到 mvp+p4");
    expect(card({ versions: shuffled })).toContain('<span class="model-ordinal num" title="版本序号">#2</span>');
    // Bad ordinals read as missing; then the list order is the fallback.
    const legacy = adaptVersions({ current_version: "b", versions: [{ version: "a", ordinal: -1 }, { version: "b", ordinal: 1.5 }] })!;
    expect(legacy.versions.map((v) => v.ordinal)).toEqual([null, null]);
    expect(isOlder(legacy, "a", "b")).toBe(true);
  });

  it("reads decision_model_changed and applies the active version at once", () => {
    expect(readModelChange({ version: "mvp", ordinal: 0, reason: "cli" }, 7)).toEqual({ version: "mvp", ordinal: 0, reason: "cli", seq: 7 });
    expect(readModelChange({ version: "mvp", ordinal: 0, reason: "other" }, 7)).toBeNull();
    expect(readModelChange({ version: "mvp", reason: "update" }, 7)).toBeNull();
    const next = applyModelChange(shuffled, { version: "mvp+p4", ordinal: 4, reason: "rollback", seq: 9 })!;
    expect(next.current).toBe("mvp+p4");
    expect(next.currentOrdinal).toBe(4);
    const fresh = { version: "mvp+p5", ordinal: 5, reason: "update", seq: 10 } as const;
    expect(applyModelChange(shuffled, fresh)).toEqual({ ...shuffled, current: fresh.version, currentOrdinal: 5 });
    const beforeList = applyModelChange(null, fresh);
    expect(beforeList.versions).toEqual([]);
    const html = card({ versions: beforeList, notice: modelChangeNotice(fresh) });
    expect(text(html)).toContain("mvp+p5#5");
    expect(text(html)).toContain("会后整理生成并启用了新版本 mvp+p5。");
    expect(html).not.toContain("model-base-note");
  });

  it("gives a CLI switch and a new version one line on the card", () => {
    expect(modelChangeNotice({ version: "mvp", ordinal: 0, reason: "cli", seq: 1 })).toBe("命令行把决策模型切换到 mvp，之后的决策用这个版本。");
    expect(modelChangeNotice({ version: "mvp+p5", ordinal: 5, reason: "update", seq: 1 })).toBe("会后整理生成并启用了新版本 mvp+p5。");
    const html = card({ versions: shuffled, notice: modelChangeNotice({ version: "mvp+p2", ordinal: 2, reason: "cli", seq: 1 }) });
    expect(html).toContain('role="status">命令行把决策模型切换到 mvp+p2，之后的决策用这个版本。</p>');
    expect(card()).not.toContain('model-change"');
  });
});

describe("rule codes", () => {
  it("covers every rule value in the contract", () => {
    const contract = [
      "person_stale", "not_in_pause", "rejection_cooldown", "repeated_rejection_cooldown", "pause_too_short",
      "suggestion_spacing", "session_limit", "goal_engaged", "goal_away", "goal_unknown", "same_pause", "selfcheck_limit",
      "environment_missing", "conversation_active", "active_exploration", "state_engaged", "state_away", "state_unknown",
      "no_goal", "score_below_threshold",
    ];
    expect(contract.filter((rule) => !Object.hasOwn(RULE_LABELS, rule))).toEqual([]);
  });
});
