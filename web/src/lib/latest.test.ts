import { describe, expect, it } from "vitest";
import { latestOnly } from "./latest";

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};

describe("latestOnly", () => {
  it("drops a slow earlier response that arrives after a newer one", async () => {
    const guard = latestOnly();
    const a = deferred<string>();
    const b = deferred<string>();
    const first = guard.run(() => a.promise);
    const second = guard.run(() => b.promise);
    b.resolve("B");
    a.resolve("A");
    expect(await second).toEqual({ stale: false, value: "B" });
    expect(await first).toEqual({ stale: true });
  });

  it("reports the error of the newest request and ignores errors of older ones", async () => {
    const guard = latestOnly();
    const a = deferred<string>();
    const first = guard.run(() => a.promise);
    const second = guard.run(() => Promise.reject(new Error("503")));
    a.reject(new Error("old"));
    expect(await first).toEqual({ stale: true });
    expect((await second).error).toBeInstanceOf(Error);
  });
});
