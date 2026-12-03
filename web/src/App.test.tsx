import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

// The page renders on the server here (no effects run, nothing is fetched); only the first render's markup is read.
beforeAll(() => {
  const storage = { getItem: () => null, setItem: () => undefined, removeItem: () => undefined };
  vi.stubGlobal("window", {
    location: { hash: "" }, localStorage: storage, sessionStorage: storage, innerWidth: 1440,
    matchMedia: () => ({ matches: false, addEventListener: () => undefined, removeEventListener: () => undefined }),
    addEventListener: () => undefined, removeEventListener: () => undefined,
  });
  vi.stubGlobal("localStorage", storage);
  vi.stubGlobal("sessionStorage", storage);
});
afterAll(() => vi.unstubAllGlobals());

describe("one page instead of 「监控」 and 「设备」", () => {
  it("renders every block once, in the order of what is happening now, without page tabs", async () => {
    const { App } = await import("./App");
    const html = renderToStaticMarkup(<App />);
    expect(html).not.toContain("page-tab");
    expect(html).not.toContain(">监控<");
    const order = ["devices", "perception", "sensors", "actions", "decisions", "manual-trigger", "sessions", "records"]
      .map((id) => {
        const matches = html.match(new RegExp(`id="${id}"`, "g")) ?? [];
        expect(matches, id).toHaveLength(1);
        return html.indexOf(`id="${id}"`);
      });
    expect([...order].sort((a, b) => a - b)).toEqual(order);
    // The environment chart is drawn once (it used to be on both pages).
    expect(html.match(/id="device-trends"/g)).toBeNull();
    expect(html).toContain("读取视频配置");
    expect(html).not.toContain('id="camera-preview"');
    // No resident 「模式」 item before health has loaded.
    expect(html).not.toContain("运行模式");
  });

  it("replaces the 「即将提供」 note with a working entry to the continuous conversation", async () => {
    const { App } = await import("./App");
    const html = renderToStaticMarkup(<App />);
    expect(html).not.toContain("即将提供");
    expect(html).not.toContain("chat-upcoming");
    const start = html.indexOf('class="chat-conversation-entry"');
    expect(start).toBeGreaterThan(-1);
    expect(html.slice(start, start + 600)).toMatch(/<button[^>]*>打开<\/button>/);
    // The drawer header offers both ways of talking.
    expect(html).toMatch(/role="radiogroup" aria-label="对话方式"/);
    expect(html).toContain(">连续对话<");
  });
});
