import type { StreamEvent } from "../api/types";

/** Incremental parser for text/event-stream bodies. Only `data:` lines carry StreamEvent JSON. */
export class SseParser {
  private buffer = "";

  push(chunk: string): StreamEvent[] {
    this.buffer += chunk.replace(/\r\n?/g, "\n");
    const events: StreamEvent[] = [];
    let boundary = this.buffer.indexOf("\n\n");
    while (boundary !== -1) {
      const frame = this.buffer.slice(0, boundary);
      this.buffer = this.buffer.slice(boundary + 2);
      const data = frame
        .split("\n")
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(line.startsWith("data: ") ? 6 : 5))
        .join("\n");
      if (data) events.push(JSON.parse(data) as StreamEvent);
      boundary = this.buffer.indexOf("\n\n");
    }
    return events;
  }
}

export async function readStream(
  response: Response, onEvents: (events: StreamEvent[]) => void,
): Promise<void> {
  if (!response.body) throw new Error("响应没有正文");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const parser = new SseParser();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    const events = parser.push(decoder.decode(value, { stream: true }));
    if (events.length) onEvents(events);
  }
}
