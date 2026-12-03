import { describe, expect, it } from "vitest";
import { NOTICE_FADE_MS, addNotice, clearAfterReconnect, dropFaded, resolveNotices, type Notice } from "./notices";

let id = 0;
const next = () => (id += 1);
const add = (list: Notice[], key: string, message: string, at: number) => addNotice(list, key, message, at, next);

describe("failure notices", () => {
  it("repeats count up; a new message adds a notice", () => {
    let list = add([], "health", "GET /health 请求失败：Failed to fetch", 1_000);
    list = add(list, "health", "GET /health 请求失败：Failed to fetch", 2_000);
    expect(list).toHaveLength(1);
    expect(list[0]).toMatchObject({ count: 2, at: 2_000, leavingAt: null });
    list = add(list, "state", "GET /state 返回 503", 2_100);
    expect(list).toHaveLength(2);
  });

  it("a success of the same key removes its notice (after a short fade); other keys stay", () => {
    let list = add(add([], "health", "down", 1_000), "records", "GET /records 返回 500", 1_100);
    list = resolveNotices(list, "health", 5_000);
    expect(list.find((n) => n.key === "health")?.leavingAt).toBe(5_000);
    expect(list.find((n) => n.key === "records")?.leavingAt).toBeNull();
    expect(dropFaded(list, 5_000 + NOTICE_FADE_MS - 1)).toHaveLength(2);
    expect(dropFaded(list, 5_000 + NOTICE_FADE_MS)).toEqual([expect.objectContaining({ key: "records" })]);
    // Nothing to resolve: the same list comes back.
    expect(resolveNotices(list, "nothing", 6_000)).toBe(list);
  });

  it("a failure that continues stays; one that fails again while fading comes back", () => {
    let list = add([], "health", "down", 1_000);
    for (let t = 2_000; t < 60_000; t += 3_000) list = add(list, "health", "down", t);
    expect(dropFaded(list, 10_000_000)).toHaveLength(1);
    list = resolveNotices(list, "health", 70_000);
    list = add(list, "health", "down", 70_050);
    expect(list[0].leavingAt).toBeNull();
  });

  it("after a reconnect and the first loads, notices from the outage go; newer and older ones stay", () => {
    let list = add([], "profile-edit", "PATCH /profile 返回 409", 500);
    list = add(list, "health", "down", 10_000);
    list = add(list, "decisions", "GET /decisions 请求失败", 12_000);
    list = add(list, "state", "GET /state 返回 500", 20_500);
    list = clearAfterReconnect(list, 9_000, 20_000, 21_000);
    const leaving = Object.fromEntries(list.map((n) => [n.key, n.leavingAt]));
    expect(leaving).toEqual({ "profile-edit": null, health: 21_000, decisions: 21_000, state: null });
  });
});
