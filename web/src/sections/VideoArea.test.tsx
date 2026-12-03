import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { emptyDeviceState } from "../lib/devices";
import { VideoArea } from "./Perception";

const config = vi.hoisted(() => ({
  value: null as { video_preview_url: string | null } | null,
  loading: false,
  error: null,
}));

vi.mock("../store", () => ({
  useStore: () => ({ config, devices: { state: emptyDeviceState() }, perception: { value: null } }),
  useNow: () => 0,
}));

vi.mock("./videoContext", () => ({
  useVideo: () => ({
    url: config.value?.video_preview_url,
    state: "unconfigured",
    image: () => config.value?.video_preview_url ? <img src={config.value.video_preview_url} alt="" /> : null,
    sources: {},
  }),
}));

describe("dashboard preview in both layouts", () => {
  beforeEach(() => {
    config.value = null;
    config.loading = false;
  });

  it("keeps the camera board switch unavailable while loading config", () => {
    config.loading = true;
    expect(renderToStaticMarkup(<VideoArea />)).toContain("读取视频配置");
    expect(renderToStaticMarkup(<VideoArea narrow />)).toBe("");
  });

  it("uses the configured preview without adding a camera board panel in the narrow layout", () => {
    config.value = { video_preview_url: "/perception-preview" };
    const wide = renderToStaticMarkup(<VideoArea />);
    expect(wide).toContain('src="/perception-preview"');
    expect(wide).not.toContain('id="camera-preview"');
    expect(renderToStaticMarkup(<VideoArea narrow />)).toBe("");
  });

  it("places the camera board preview inline or in its narrow-layout panel when no other preview is configured", () => {
    config.value = { video_preview_url: null };
    expect(renderToStaticMarkup(<VideoArea />)).toContain('class="camera-inline" id="camera-preview"');
    expect(renderToStaticMarkup(<VideoArea narrow />)).toContain('<section class="panel camera-preview" id="camera-preview"');
  });
});
