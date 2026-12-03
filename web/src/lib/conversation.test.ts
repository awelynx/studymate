import { describe, expect, it } from "vitest";
import type { StreamEvent } from "../api/types";
import { ApiError } from "../api/client";
import {
  END_REASONS, START_CODES, adaptDetail, adaptPage, applyTurnEvent, conversationChatIds, conversationEngine, conversationStatus,
  currentConversation, endReasonText, endShort, joinPieces, latencyText, replayView, startFailure, type ConvTurn,
} from "./conversation";

let seq = 0;
const ev = (kind: string, data: Record<string, unknown>, turnId: number | null = null): StreamEvent =>
  ({ seq: ++seq, ts_ms: 1_000 + seq, kind, turn_id: turnId, data });
const phase = (id: string, p: string, extra: Record<string, unknown> = {}) =>
  ev("voice_conversation", { conversation_id: id, started_ms: 1_000, phase: p, ...extra });
const tx = (id: string, turn: number, role: string, p: string, text: string) =>
  ev("voice_transcript", { conversation_id: id, turn, role, phase: p, text });
const turnEnd = (id: string, round: number, p = "ended", timings: Record<string, unknown> = { first_audio_ms: 1234 }) =>
  ev("voice_turn", { trigger: "conversation", chain_id: id, conversation_id: id, round, phase: p, voice_turn_id: `v${round}`, chat_turn_id: 40 + round, reason: null, timings });

describe("conversation state machine", () => {
  it("follows the phases of the newest conversation and keeps ended final", () => {
    const events = [phase("a", "started"), phase("a", "listening"), phase("a", "user_speaking"), phase("a", "thinking"), phase("a", "speaking")];
    expect(currentConversation(events, null, null)?.phase).toBe("speaking");
    const ended = [...events, phase("a", "ended", { ended_ms: 9_000, end_reason: "idle" })];
    const view = currentConversation(ended, null, null)!;
    expect(view).toMatchObject({ id: "a", phase: "ended", endReason: "idle", endedMs: 9_000, startedMs: 1_000 });
    // A late phase of the same conversation does not reopen it.
    expect(currentConversation([...ended, phase("a", "listening")], null, null)?.phase).toBe("ended");
    // A new conversation replaces the old one.
    expect(currentConversation([...ended, phase("b", "started")], null, null)).toMatchObject({ id: "b", phase: "started", turns: [] });
  });

  it("takes /health when it is at least as new as the events, by latest_event_seq", () => {
    const events = [phase("a", "started"), phase("a", "listening")];
    const last = events[1].seq;
    const status = { active: true, id: "a", phase: "thinking" as const, startedMs: 1_000, engine: null, limits: null };
    // Older health (missed a later event) loses; newer health wins.
    expect(currentConversation(events, { status, latestSeq: last - 1 }, null)?.phase).toBe("listening");
    expect(currentConversation(events, { status, latestSeq: last + 3 }, null)?.phase).toBe("thinking");
    // Page opened mid-conversation: no events at all, health alone.
    expect(currentConversation([], { status, latestSeq: 50 }, null)).toMatchObject({ id: "a", phase: "thinking" });
    // It ended while the stream was down: health says inactive, the page has no end event.
    const gone = currentConversation(events, { status: { active: false, id: null, phase: null, startedMs: null, engine: null, limits: null }, latestSeq: last + 5 }, null)!;
    expect(gone).toMatchObject({ phase: "ended", endReason: null });
    // An end event is final even if health still lists the conversation for a moment.
    const ended = [...events, phase("a", "ended", { end_reason: "user_stop", ended_ms: 5 })];
    expect(currentConversation(ended, { status, latestSeq: 999 }, null)?.phase).toBe("ended");
  });

  it("reads the /health snapshot shape and tolerates older services", () => {
    expect(conversationStatus({ conversation: { active: true, conversation_id: "x", state: "listening", started_ms: 5 } }))
      .toEqual({ active: true, id: "x", phase: "listening", startedMs: 5, engine: null, limits: null });
    expect(conversationStatus({ conversation: { active: false, conversation_id: null, state: null, started_ms: null } }))
      .toEqual({ active: false, id: null, phase: null, startedMs: null, engine: null, limits: null });
    expect(conversationStatus({ dialogue: {} })).toBeNull();
    expect(conversationStatus(undefined)).toBeNull();
  });
});

describe("transcript pieces", () => {
  it("appends assistant deltas as they come and never moves text already shown", () => {
    let turns: ConvTurn[] = [];
    turns = applyTurnEvent(turns, tx("a", 1, "user", "final", "今天学了多久？"));
    turns = applyTurnEvent(turns, tx("a", 1, "assistant", "delta", "你已经学了 25 分钟。"));
    turns = applyTurnEvent(turns, tx("a", 1, "assistant", "delta", " 再坚持一下。"));
    expect(turns[0].pieces).toEqual(["你已经学了 25 分钟。", " 再坚持一下。"]);
    // The final continuing the deltas adds only what is new.
    const before = turns[0].pieces;
    turns = applyTurnEvent(turns, tx("a", 1, "assistant", "final", "你已经学了 25 分钟。 再坚持一下。 加油！"));
    expect(turns[0].pieces.slice(0, 2)).toEqual(before);
    expect(turns[0].pieces[2]).toBe(" 加油！");
    expect(joinPieces(turns[0].pieces)).toBe("你已经学了 25 分钟。 再坚持一下。 加油！");
    // After the final, late deltas are ignored.
    expect(applyTurnEvent(turns, tx("a", 1, "assistant", "delta", "多余"))).toBe(turns);
  });

  it("replaces the pieces when the final disagrees, and keeps English sentence spacing from the deltas", () => {
    let turns = applyTurnEvent([], tx("a", 2, "assistant", "delta", "Hello."));
    turns = applyTurnEvent(turns, tx("a", 2, "assistant", "delta", " You did well."));
    expect(joinPieces(turns[0].pieces)).toBe("Hello. You did well.");
    turns = applyTurnEvent(turns, tx("a", 2, "assistant", "final", "Hi. You did great."));
    expect(turns[0].pieces).toEqual(["Hi. You did great."]);
  });

  it("updates the user line from partial to final and turns interleaved events into separate turns", () => {
    let turns = applyTurnEvent([], tx("a", 1, "user", "partial", "今天"));
    expect(turns[0]).toMatchObject({ user: "今天", userFinal: false });
    turns = applyTurnEvent(turns, tx("a", 2, "assistant", "delta", "下一轮"));
    turns = applyTurnEvent(turns, tx("a", 1, "user", "final", "今天天气"));
    turns = applyTurnEvent(turns, tx("a", 1, "user", "partial", "今天天"));
    expect(turns.map((t) => t.turn)).toEqual([1, 2]);
    expect(turns[0]).toMatchObject({ user: "今天天气", userFinal: true });
  });

  it("sets status and the opening delay from voice_turn", () => {
    let turns = applyTurnEvent([], tx("a", 1, "user", "final", "嗨"));
    turns = applyTurnEvent(turns, turnEnd("a", 1, "ended", { first_audio_ms: 860, recognition_elapsed_ms: 120 }));
    expect(turns[0]).toMatchObject({ status: "completed", timings: { first_audio_ms: 860, recognition_elapsed_ms: 120 } });
    expect(latencyText(turns[0].timings?.first_audio_ms)).toBe("开口 860 毫秒");
    expect(latencyText(1460)).toBe("开口 1.5 秒");
    expect(latencyText(null)).toBeNull();
    expect(applyTurnEvent(turns, turnEnd("a", 1, "cancelled"))[0].status).toBe("cancelled");
  });

  it("builds the current conversation's turns from events and marks open turns when it ends", () => {
    const events = [
      phase("a", "started"), tx("a", 1, "user", "final", "嗨"), tx("a", 1, "assistant", "delta", "你好。"), turnEnd("a", 1),
      tx("a", 2, "user", "final", "再见"), tx("other", 1, "user", "final", "别的对话"),
      phase("a", "ended", { end_reason: "error", ended_ms: 9 }),
    ];
    const view = currentConversation(events, null, null)!;
    expect(view.turns.map((t) => [t.turn, t.user, t.status])).toEqual([[1, "嗨", "completed"], [2, "再见", "error"]]);
  });
});

describe("end reasons and 409 codes", () => {
  it("has words for every end reason in the contract, and shows unknown ones as received", () => {
    for (const reason of ["user_stop", "idle", "max_duration", "cost_cap", "error"]) {
      expect(END_REASONS[reason]).toBeTruthy();
      expect(endShort(reason)).not.toBe(reason);
    }
    expect(endReasonText("idle")).toContain("60 秒");
    expect(endReasonText("max_duration")).toContain("10 分钟");
    expect(endReasonText(null)).toBe("对话已结束");
    expect(endReasonText("new_reason")).toBe("对话已结束（new_reason）");
  });

  it("has a plain sentence for every 409 code in the contract", () => {
    const codes = [
      "conversation_active", "no_active_conversation", "voice_input_unavailable", "microphone_permission_denied", "voice_busy",
      "selftest_active", "voice_window_active", "ollama_unavailable", "voicestudio_unavailable", "ollama_tools_unsupported",
      "ollama_local_model_required", "voice_dialogue_disabled", "openai_key_missing", "openai_model_price_unknown", "cloud_cap_reached",
    ];
    for (const code of codes) {
      const failure = startFailure(new ApiError("POST", "/voice/conversation/start", 409, JSON.stringify({ code })));
      expect(failure).toEqual({ code, text: START_CODES[code] });
      expect(failure.text).not.toContain(code);
    }
  });

  it("shows an unknown code, other statuses and network failures as received", () => {
    expect(startFailure(new ApiError("POST", "/x", 409, JSON.stringify({ code: "brand_new" })))).toEqual({ code: "brand_new", text: "服务拒绝了请求（brand_new）。" });
    expect(startFailure(new ApiError("POST", "/x", 500, "Internal Server Error")).text).toBe("服务返回 500：Internal Server Error");
    expect(startFailure(new ApiError("POST", "/x", null, "Failed to fetch")).text).toBe("请求没有送达：Failed to fetch");
  });
});

describe("history and replay", () => {
  const detailBody = {
    conversation_id: "h1", started_ms: 1_000, ended_ms: 61_000, end_reason: "max_duration", turn_count: 2, cost_usd_estimate: 0.012, as_of_seq: 500,
    turns: [
      { turn_id: 8, turn: 2, user_message: "第二句", reply: null, started_ms: 3, ended_ms: 4, status: "cancelled", timings: null },
      { turn_id: 7, turn: 1, user_message: "第一句", reply: "回答。", started_ms: 1, ended_ms: 2, status: "completed", timings: { first_audio_ms: 900, first_synthesis_elapsed_ms: null } },
    ],
  };

  it("reads the list and the record in the contract shape", () => {
    const page = adaptPage({ as_of_seq: 9, conversations: [detailBody, { conversation_id: "bad" }] });
    expect(page.asOfSeq).toBe(9);
    expect(page.conversations).toEqual([{ id: "h1", engine: null, limits: null, startedMs: 1_000, endedMs: 61_000, endReason: "max_duration", turnCount: 2, costUsd: 0.012 }]);
    const detail = adaptDetail(detailBody)!;
    expect(detail.turns.map((t) => t.turn)).toEqual([1, 2]);
    expect(detail.turns[0]).toMatchObject({ user: "第一句", pieces: ["回答。"], assistantFinal: true, timings: { first_audio_ms: 900, first_synthesis_elapsed_ms: null } });
    expect(detail.turns[1]).toMatchObject({ pieces: [], status: "cancelled" });
  });

  it("replays a record in the same view as the live panel", () => {
    const view = replayView(adaptDetail(detailBody)!);
    expect(view).toMatchObject({ id: "h1", phase: "ended", endReason: "max_duration", costUsd: 0.012 });
    expect(view.turns).toHaveLength(2);
  });

  it("joins a record with the events after its as_of_seq only", () => {
    const detail = adaptDetail({ ...detailBody, ended_ms: null, end_reason: null, as_of_seq: 100, turns: [detailBody.turns[1]] })!;
    seq = 90;
    const old = tx("h1", 1, "assistant", "delta", "（已在记录里）");
    seq = 100;
    const events = [old, tx("h1", 2, "user", "final", "新的一句"), tx("h1", 2, "assistant", "delta", "新的回答。")];
    const view = currentConversation(events, { status: { active: true, id: "h1", phase: "speaking", startedMs: 1_000, engine: null, limits: null }, latestSeq: 200 }, detail)!;
    expect(view.phase).toBe("speaking");
    expect(view.turns.map((t) => joinPieces(t.pieces))).toEqual(["回答。", "新的回答。"]);
    // The end reason comes from the record when the page missed the end event.
    const ended = adaptDetail({ ...detailBody, as_of_seq: 300 })!;
    const missed = currentConversation([phase("h1", "listening")], { status: { active: false, id: null, phase: null, startedMs: null, engine: null, limits: null }, latestSeq: 400 }, ended)!;
    expect(missed).toMatchObject({ phase: "ended", endReason: "max_duration" });
  });

  it("keeps the restored conversation when health goes idle and refreshes its end metadata", () => {
    const running = adaptDetail({ ...detailBody, ended_ms: null, end_reason: null })!;
    const inactive = { status: { active: false, id: null, phase: null, startedMs: null, engine: null, limits: null }, latestSeq: 510 };
    const known = { id: running.id, startedMs: running.startedMs };
    expect(currentConversation([], inactive, running, known)).toMatchObject({
      id: "h1", phase: "ended", endReason: null, turns: running.turns,
    });
    expect(currentConversation([], inactive, adaptDetail(detailBody), known)).toMatchObject({
      id: "h1", phase: "ended", endReason: "max_duration", endedMs: 61_000,
    });
  });

  it("uses the successful stop record even while health is stale, and scopes it to the stopped id", () => {
    const running = { status: { active: true, id: "h1", phase: "speaking" as const, startedMs: 1000, engine: null, limits: null }, latestSeq: 510 };
    const stopped = adaptDetail({ ...detailBody, end_reason: "user_stop" });
    expect(currentConversation([], running, null, null, stopped)).toMatchObject({
      id: "h1", phase: "ended", endReason: "user_stop", endedMs: 61_000,
    });
    expect(currentConversation([phase("next", "started")], null, null, null, stopped)).toMatchObject({
      id: "next", phase: "started", endReason: null,
    });
  });
});

describe("engine badge and chat separation", () => {
  it("only assigns an engine when the contract establishes it", () => {
    expect(conversationEngine({ dialogue: { backend: "ollama" } })).toBe("local");
    expect(conversationEngine({ dialogue: { backend: "none" } })).toBe("local");
    expect(conversationEngine({ dialogue: { backend: "openai_realtime" } })).toBeNull();
    expect(conversationEngine({ dialogue: { backend: "openai_realtime" } }, { costUsd: 0 })).toBeNull();
    expect(conversationEngine({ dialogue: { backend: "ollama" } }, { costUsd: 0 })).toBeNull();
    expect(conversationEngine({ dialogue: { backend: "ollama" } }, { costUsd: 0.02 })).toBe("openai_realtime");
    expect(conversationEngine(undefined)).toBeNull();
  });

  it("finds the chat turns of a conversation so the message list leaves them out", () => {
    const events = [
      ev("chat_start", { message: "嗨", source: "voice", conversation_id: "a", turn: 1 }, 41),
      ev("chat_start", { message: "typed", source: "text" }, 50),
      turnEnd("a", 2),
      ev("voice_turn", { trigger: "ptt", chat_turn_id: 60, phase: "ended", voice_turn_id: "p" }),
    ];
    expect([...conversationChatIds(events)].sort()).toEqual([41, 42]);
  });
});

describe("push-to-talk views ignore conversation rounds", () => {
  it("leaves voice_turn events with trigger conversation out of the push-to-talk rounds", async () => {
    const { voiceRounds } = await import("./voiceDialogue");
    const rounds = voiceRounds([turnEnd("a", 1), ev("voice_turn", { trigger: "ptt", voice_turn_id: "p1", phase: "started" })]);
    expect([...rounds.keys()]).toEqual(["p1"]);
  });
});

describe("display of pieces", () => {
  it("drops the sentence space only after Chinese punctuation", async () => {
    const { displayPiece } = await import("./conversation");
    expect(displayPiece("你好。", " 再见。")).toBe("再见。");
    expect(displayPiece("Hello.", " Bye.")).toBe(" Bye.");
    expect(displayPiece(undefined, " 第一句")).toBe(" 第一句");
    expect(displayPiece("令 u 等于 2x 加 1，", " x 从 0 到 1")).toBe("x 从 0 到 1");
    // A reply read back from the record is one piece.
    expect(displayPiece(undefined, "你好。 再见。 Bye. See you.")).toBe("你好。再见。 Bye. See you.");
  });
});
