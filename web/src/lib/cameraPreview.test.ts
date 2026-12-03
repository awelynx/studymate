import { describe, expect, it, vi } from "vitest";
import { jpegFrames } from "./cameraPreview";

const encode = (value: string) => new TextEncoder().encode(value);

describe("XIAO MJPEG preview", () => {
  it("decodes parts across split headers and image data", async () => {
    const input = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const chunk of ["--frame\r\nContent-Len", "gth: 3\r\n\r\na", "bc\r\n--frame\r\nContent-Length: 2\r\n\r\nde", "\r\n--frame--\r\n"]) {
          controller.enqueue(encode(chunk));
        }
        controller.close();
      },
    });
    const frames = [];
    for await (const frame of jpegFrames(input)) frames.push(new TextDecoder().decode(frame));
    expect(frames).toEqual(["abc", "de"]);
  });

  it("cancels the upstream reader when playback stops early", async () => {
    const cancel = vi.fn();
    const input = new ReadableStream<Uint8Array>({
      start(controller) { controller.enqueue(encode("--frame\r\nContent-Length: 1\r\n\r\na")); },
      cancel,
    });
    for await (const _frame of jpegFrames(input)) break;
    expect(cancel).toHaveBeenCalledOnce();
    expect(input.locked).toBe(false);
  });
});
