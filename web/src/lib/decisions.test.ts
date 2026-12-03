import { describe, expect, it } from "vitest";
import { anchorScroll, filterDecisions, freezeAt, holdNewer, isQuiet, upsertDecisions } from "./decisions";

const d = (id: string, ts: number) => ({ decision_id: id, ts_ms: ts });

describe("holdNewer", () => {
  it("passes the list through while following live", () => {
    const list = [d("c", 3), d("b", 2), d("a", 1)];
    expect(holdNewer(list, null)).toEqual({ shown: list, held: 0 });
  });

  it("keeps the rows the reader is looking at and counts newer ones", () => {
    const before = [d("b", 2), d("a", 1)];
    const cutoff = freezeAt(before);
    const after = [d("d", 4), d("c", 3), ...before];
    const { shown, held } = holdNewer(after, cutoff);
    expect(shown.map((x) => x.decision_id)).toEqual(["b", "a"]);
    expect(held).toBe(2);
  });

  it("treats a decision with the same timestamp as new unless it was already shown", () => {
    const cutoff = freezeAt([d("b", 2), d("a", 1)]);
    const { shown, held } = holdNewer([d("b2", 2), d("b", 2), d("a", 1)], cutoff);
    expect(shown.map((x) => x.decision_id)).toEqual(["b", "a"]);
    expect(held).toBe(1);
  });

  it("freezes an empty feed so the first arrivals are still held", () => {
    expect(holdNewer([d("a", 1)], freezeAt([]))).toEqual({ shown: [], held: 1 });
  });
});

describe("isQuiet and filterDecisions", () => {
  it("treats silent and deferred as quiet, suggestions (emitted or shadow) as not quiet", () => {
    expect(isQuiet({ action: "silent" })).toBe(true);
    expect(isQuiet({ action: "deferred" })).toBe(true);
    expect(isQuiet({ action: "suggest_break" })).toBe(false);
    expect(isQuiet({ action: "selfcheck" })).toBe(false);
  });

  it("leaves no quiet row once 「只看非安静」 is on", () => {
    const rows = [
      { decision_id: "a", action: "silent", ts_ms: 1, session_id: "s" },
      { decision_id: "b", action: "deferred", ts_ms: 2, session_id: "s" },
      { decision_id: "c", action: "suggest_break", ts_ms: 3, session_id: "s" },
      { decision_id: "d", action: "suggest_wrapup", ts_ms: 4, session_id: "old" },
    ];
    const shown = filterDecisions(rows, { onlyActive: true, currentOnly: false, sessionId: "s" });
    expect(shown.map((d) => d.decision_id)).toEqual(["d", "c"]);
    expect(shown.some(isQuiet)).toBe(false);
    expect(filterDecisions(rows, { onlyActive: true, currentOnly: true, sessionId: "s" }).map((d) => d.decision_id)).toEqual(["c"]);
  });
});

describe("upsertDecisions", () => {
  it("replaces a known decision with its republished version and appends new ones", () => {
    const current = [{ decision_id: "a", feedback_answered: false }, { decision_id: "b", feedback_answered: false }];
    const next = upsertDecisions(current, [{ decision_id: "b", feedback_answered: true }, { decision_id: "c", feedback_answered: false }]);
    expect(next).toEqual([
      { decision_id: "a", feedback_answered: false },
      { decision_id: "b", feedback_answered: true },
      { decision_id: "c", feedback_answered: false },
    ]);
  });
});

describe("anchorScroll", () => {
  const rows = [0, 50, 100, 150, 200, 250, 300, 350];
  it("keeps rows in place when the row being read stays inside the feed", () => {
    // Reading the row at 300 while scrolled to 250: a 40 px card above shifts by 40 -> 290, row 300 still visible.
    expect(anchorScroll(250, 40, rows)).toBe(250);
    expect(anchorScroll(240, 5, rows)).toBe(245);
  });

  it("stops short so the first fully visible row is not pushed above the feed's top edge", () => {
    // Scrolled to 250 (row 250 at the top), a 300 px probe would move it out of view; stop at 250.
    expect(anchorScroll(250, 300, rows)).toBe(250);
    expect(anchorScroll(230, 300, rows)).toBe(250);
  });

  it("compensates fully when the area above shrinks", () => {
    expect(anchorScroll(250, -40, rows)).toBe(210);
    expect(anchorScroll(20, -40, rows)).toBe(0);
  });
});
