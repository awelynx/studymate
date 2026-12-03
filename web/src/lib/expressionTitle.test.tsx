import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { adaptAction, applyActions, emptyActionState } from "./actions";

// The action log reads the store; a plain object stands in.
const state = vi.hoisted(() => ({ actions: null as unknown }));
vi.mock("../store", () => ({
  useNow: () => 2_000,
  useStore: () => ({ actions: { phase: "ready", loaded: true, state: state.actions, hasMore: false }, loadMoreActions: () => undefined }),
}));
const { ActionLog } = await import("../sections/Actions");

describe("expression actions in the action log", () => {
  it("shows the Chinese name in the cell and in its hover title, never expression:*", () => {
    const record = adaptAction({
      action_id: "a1", ts_ms: 1_000, target: "oled", kind: "display", trigger: "manual", group_id: "g1",
      result: "ok", detail: "expression:tired", request_id: "p-1",
    })!;
    state.actions = applyActions(emptyActionState(), [record]);
    const html = renderToStaticMarkup(<ActionLog />);
    expect(html).toContain('title="表情：困倦"');
    expect(html).not.toContain("expression:");
  });
});
