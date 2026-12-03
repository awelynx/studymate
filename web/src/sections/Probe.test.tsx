import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { ProbeCardView, type ProbeCardViewProps } from "./Probe";

const noop = () => undefined;
const props: ProbeCardViewProps = {
  probeId: "probe-1234567890", pendingCount: 1,
  options: { activity: ["studying", "resting"], energy: ["good", "low"], suitability: ["yes", "no"] },
  optionsLoading: false, optionsError: null, answers: { activity: null, energy: null, suitability: null },
  busy: false, error: null, collapsed: false,
  onAnswer: noop, onSubmit: noop, onSkipAll: noop, onLater: noop, onExpand: noop,
};

describe("ProbeCardView", () => {
  it("is a plain region that neither traps nor takes focus", () => {
    const html = renderToStaticMarkup(<ProbeCardView {...props} />);
    expect(html).not.toMatch(/autofocus/i);
    expect(html).not.toContain('role="dialog"');
    expect(html).not.toContain("aria-modal");
    // Reachable for 「探针 N 待回答」 in the status bar, but out of the Tab order.
    expect(html).toContain('tabindex="-1"');
  });

  it("keeps the three questions with per-question skip, skip-all and later", () => {
    const html = renderToStaticMarkup(<ProbeCardView {...props} />);
    expect(html.match(/<fieldset/g)).toHaveLength(3);
    expect(html.match(/>跳过</g)).toHaveLength(3);
    for (const text of ["整次跳过", "提交", "稍后"]) expect(html).toContain(text);
  });

  it("collapses to one line that can be expanded again", () => {
    const html = renderToStaticMarkup(<ProbeCardView {...props} collapsed />);
    expect(html).not.toContain("<fieldset");
    expect(html).toContain("展开");
  });
});
