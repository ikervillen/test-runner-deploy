import { afterEach, expect, it, vi } from "vitest";
import { api, ApiRequestError } from "@/services/api";
import { subscribeLive } from "./liveEvents";

class Stream extends EventTarget {
  static current: Stream;
  onmessage?: (message: MessageEvent) => void;
  onerror?: () => void;
  close = vi.fn();
  constructor() {
    super();
    Stream.current = this;
  }
  send(live: string, archive: string) {
    this.onmessage?.(
      new MessageEvent("message", { data: JSON.stringify({ live, archive }) }),
    );
  }
}
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("refreshes only the changed surface and purges authorization on fallback", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", Stream);
  const versions = vi
    .spyOn(api, "getLiveRevision")
    .mockResolvedValueOnce({ revision: { live: "c", archive: "x" } })
    .mockRejectedValue(new ApiRequestError("denied", 403));
  const events = new EventTarget();
  const live = vi.fn(),
    archive = vi.fn(),
    denied = vi.fn();
  events.addEventListener("live", live);
  events.addEventListener("archive", archive);
  const stop = subscribeLive(events, denied);

  Stream.current.send("a", "x");
  Stream.current.send("b", "x");
  Stream.current.send("b", "x");
  expect(live).toHaveBeenCalledTimes(2);
  expect(archive).toHaveBeenCalledOnce();

  Stream.current.onerror?.();
  await vi.advanceTimersByTimeAsync(5000);
  expect(live).toHaveBeenCalledTimes(3);
  expect(versions).toHaveBeenCalledOnce();
  Stream.current.send("c", "y");
  expect(archive).toHaveBeenCalledTimes(2);

  Stream.current.onerror?.();
  await vi.advanceTimersByTimeAsync(5000);
  expect(denied).toHaveBeenCalledOnce();
  expect(Stream.current.close).toHaveBeenCalledOnce();
  stop();
});

it("starts exactly one read when SSE starts with unavailable before its first revision", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", Stream);
  const version = vi.spyOn(api, "getLiveRevision");
  const events = new EventTarget();
  const start = vi.fn();
  events.addEventListener("configuration", start);
  const stop = subscribeLive(events, vi.fn());
  Stream.current.dispatchEvent(new Event("unavailable"));
  expect(start).not.toHaveBeenCalled();
  Stream.current.send("a", "x");
  await vi.advanceTimersByTimeAsync(800);
  expect(start).toHaveBeenCalledOnce();
  expect(version).not.toHaveBeenCalled();
  stop();
});
