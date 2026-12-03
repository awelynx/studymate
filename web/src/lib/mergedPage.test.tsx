import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { SECTIONS, focusElementId, hrefFor, parseHash } from "./route";
import { modeFlag } from "./mode";
import { DEFAULT_PARAMS, EXPRESSIONS, paramsBody, screenReason } from "./manualControl";
import { NO_SIGNAL_MS, failureText, previewView } from "./cameraPreview";
import { OledPreview } from "../sections/Actions";

describe("one page: old links land on the merged blocks", () => {
  it("sends the old devices page to the device block", () => {
    expect(parseHash("#/devices")).toEqual({ focus: "section:devices" });
    expect(parseHash("#/devices/")).toEqual({ focus: "section:devices" });
    expect(focusElementId("section:devices")).toBe(SECTIONS.devices);
  });

  it("keeps the old devices page's card and row focus", () => {
    expect(parseHash("#/devices?focus=device%3Amain")).toEqual({ focus: "device:main" });
    expect(parseHash("#/devices?focus=signal%3Amain%2Fco2_ppm")).toEqual({ focus: "signal:main/co2_ppm" });
    expect(focusElementId("device:main")).toBe("device-main");
    expect(focusElementId("signal:main/co2_ppm")).toBe("signal-main-co2_ppm");
  });

  it("reads focus on the page itself and ignores unknown paths and blocks", () => {
    expect(parseHash("#/?focus=section%3Aperception")).toEqual({ focus: "section:perception" });
    expect(parseHash("#/")).toEqual({ focus: null });
    expect(parseHash("#/nowhere?focus=device%3Amain")).toEqual({ focus: null });
    expect(focusElementId("section:nowhere")).toBeNull();
    expect(focusElementId("device:")).toBeNull();
    expect(focusElementId("weird")).toBeNull();
  });

  it("links into the page, never to a second page", () => {
    expect(hrefFor("device:local")).toBe("#/?focus=device%3Alocal");
    expect(hrefFor(null)).toBe("#/");
    expect(parseHash(hrefFor("section:signals")).focus).toBe("section:signals");
  });

  it("names every block the page renders under its own id", () => {
    for (const id of Object.values(SECTIONS)) expect(focusElementId(`section:${id}`)).toBe(id);
  });
});

describe("run mode in the status bar", () => {
  it("shows nothing while live or before health has loaded", () => {
    expect(modeFlag("live")).toBeNull();
    expect(modeFlag(undefined)).toBeNull();
    expect(modeFlag(null)).toBeNull();
  });

  it("flags shadow the same way as baseline, hides nothing for live, and never shows a raw mode code", () => {
    expect(modeFlag("live")).toBeNull();
    expect(modeFlag(null)).toBeNull();
    expect(modeFlag("shadow")?.text).toBe("影子模式：只记录，不发提醒");
    expect(modeFlag("shadow")?.title).not.toContain("shadow");
    for (const mode of ["turbo", "Shadow", "debug"]) {
      const flag = modeFlag(mode)!;
      expect(flag.text).toBe("未知运行模式");
      expect(flag.text + flag.title).not.toContain(mode);
    }
  });

  it("flags baseline as shadow mode", () => {
    expect(modeFlag("baseline")?.text).toBe("影子模式：只记录，不发提醒");
    expect(modeFlag("baseline")?.title).toContain("--mode live");
  });

  it("shows an unknown mode in words, not as its code", () => {
    expect(modeFlag("dry_run")?.text).toBe("未知运行模式");
  });
});

describe("screen card: expression or text, never both", () => {
  it("sends only the expression in expression mode", () => {
    for (const { id } of EXPRESSIONS) {
      const body = paramsBody("oled", { ...DEFAULT_PARAMS, screen: "expression", expression: id });
      expect(body).toEqual({ expression: id });
      expect(body).not.toHaveProperty("display");
    }
  });

  it("sends only the text in text mode", () => {
    const body = paramsBody("oled", { ...DEFAULT_PARAMS, screen: "text", expression: "happy" });
    expect(body).toEqual({ display: { lines: ["Short break?", "2-5 min"], hold_s: 20 } });
    expect(body).not.toHaveProperty("expression");
  });

  it("does not block an expression on text the screen cannot show", () => {
    const bad = { ...DEFAULT_PARAMS, lines: ["你好", "x".repeat(17)] as [string, string] };
    expect(screenReason({ ...bad, screen: "text" })).toContain("第 1 行");
    expect(screenReason({ ...bad, screen: "expression" })).toBeNull();
  });

  it("other outputs never carry an expression", () => {
    const params = { ...DEFAULT_PARAMS, screen: "expression" as const };
    expect(paramsBody("servo", params)).not.toHaveProperty("expression");
    expect(paramsBody("all", params)).toEqual({});
  });

  it("previews the chosen expression instead of the text", () => {
    const eyes = renderToStaticMarkup(<OledPreview lines={["Hi", ""]} expression="tired" />);
    expect(eyes).toContain("表情「困倦」");
    expect(eyes).toContain("data-expression=\"tired\"");
    expect(eyes).not.toContain("oled-cell");
    const text = renderToStaticMarkup(<OledPreview lines={["Hi", ""]} />);
    expect(text).toContain("oled-cell");
    expect(text).not.toContain("oled-eyes");
  });
});

describe("camera board preview states", () => {
  it("tells connecting, no signal, failed and off apart", () => {
    expect(previewView("connecting", null, true)).toMatchObject({ label: "连接中", spinner: true, retry: false });
    expect(previewView("waiting", null, true).detail).toContain("等待画面");
    expect(previewView("playing", null, true)).toMatchObject({ label: "直播中", tone: "ok", detail: null });
    expect(previewView("nosignal", null, true)).toMatchObject({ label: "无信号", tone: "warn", retry: true });
    expect(previewView("nosignal", null, true).detail).toContain(`${NO_SIGNAL_MS / 1000} 秒`);
    expect(previewView("failed", "stream_busy", true)).toMatchObject({ label: "连接失败", tone: "bad", retry: true });
    expect(previewView("off", null, false).label).toBe("摄像头板不在线");
  });

  it("explains the service's refusal codes and falls back for unknown ones", () => {
    expect(failureText("stream_busy")).toContain("服务以外");
    // While the service reconnects by itself, the cause no longer asks the reader to act.
    const reconnecting = previewView("reconnecting", "stream_busy", true, 6).detail ?? "";
    expect(reconnecting).toContain("摄像头板正被其他程序取流");
    expect(reconnecting).not.toContain("关掉那一处");
    expect(reconnecting).toContain("服务在自动重连");
    expect(failureText("network")).toContain("服务");
    expect(failureText("something_new")).toBe("预览中断。");
    expect(failureText(null)).toBe("预览中断。");
  });
});
