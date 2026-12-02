import { api, ApiRequestError, type LiveRevision } from "@/services/api";

export function subscribeLive(events: EventTarget, denied: () => void) {
  let revision: LiveRevision | null | undefined;
  const update = (current: LiveRevision | null) => {
    if (revision !== undefined || current !== null) {
      if (current?.live !== revision?.live)
        events.dispatchEvent(new Event("live"));
      if (current?.archive !== revision?.archive)
        events.dispatchEvent(new Event("archive"));
    }
    if (current?.configuration !== revision?.configuration)
      events.dispatchEvent(new Event("configuration"));
    revision = current;
  };
  if (typeof EventSource === "undefined") {
    const live = setInterval(() => {
      events.dispatchEvent(new Event("live"));
      events.dispatchEvent(new Event("configuration"));
    }, 30_000);
    const archive = setInterval(
      () => events.dispatchEvent(new Event("archive")),
      300_000,
    );
    return () => {
      clearInterval(live);
      clearInterval(archive);
    };
  }

  const controller = new AbortController();
  const stream = new EventSource("/api/live/events");
  let timer: ReturnType<typeof setTimeout> | undefined;
  let connected = false;
  const stop = () => {
    controller.abort();
    clearTimeout(timer);
    stream.close();
  };
  async function fallback() {
    timer = undefined;
    try {
      const current = await api.getLiveRevision(controller.signal);
      if (!controller.signal.aborted && !connected) update(current.revision);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (
        error instanceof ApiRequestError &&
        (error.status === 401 || error.status === 403)
      ) {
        stop();
        denied();
        return;
      }
      // A server without SSE/version support can still serve the existing reads.
      events.dispatchEvent(new Event("live"));
      events.dispatchEvent(new Event("archive"));
      events.dispatchEvent(new Event("configuration"));
    } finally {
      if (!controller.signal.aborted && !connected)
        timer = setTimeout(fallback, 60_000);
    }
  }
  stream.onmessage = ({ data }) => {
    connected = true;
    clearTimeout(timer);
    timer = undefined;
    update(JSON.parse(data));
  };
  stream.addEventListener("unavailable", () => update(null));
  stream.onerror = () => {
    if (controller.signal.aborted) return;
    connected = false;
    timer ??= setTimeout(fallback, 5_000);
  };
  return stop;
}
