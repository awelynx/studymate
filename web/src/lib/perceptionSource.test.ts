import { describe, expect, it } from "vitest";
import { perceptionOrder } from "./perceptionSource";

describe("perceptionOrder", () => {
  it("drops a query answer that arrives after a newer stream event (late response)", () => {
    const order = perceptionOrder();
    const token = order.begin(); // GET sent while the state was starting
    order.onEvent(); // the stream then delivers failed / port_in_use
    expect(order.accept(token)).toBe(false); // the late GET (starting) must not overwrite it
  });

  it("applies a query answer when no event arrived meanwhile", () => {
    const order = perceptionOrder();
    order.onEvent();
    const token = order.begin();
    expect(order.accept(token)).toBe(true);
  });

  it("only the newest of overlapping queries can win once an event intervened", () => {
    const order = perceptionOrder();
    const first = order.begin();
    order.onEvent();
    const second = order.begin();
    expect(order.accept(first)).toBe(false);
    expect(order.accept(second)).toBe(true);
  });
});
