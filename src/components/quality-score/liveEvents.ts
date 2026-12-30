import { api, ApiRequestError, type LiveRevision } from "@/services/api";

export function subscribeLive(events: EventTarget, denied: () => void) {
  let revision: LiveRevision | null | undefined;
  const update = (current: LiveRevision | null) => {
    if (revision === undefined || current?.live !== revision?.live)
      events.dispatchEvent(
        new CustomEvent("live", {
          detail: revision === undefined ? current?.publication_id : undefined,
        }),
      );
    if (revision === undefined || current?.archive !== revision?.archive)
      events.dispatchEvent(
        new CustomEvent("archive", { detail: current?.archive }),
      );
    if (
      revision === undefined ||
      current?.configuration !== revision?.configuration
    )
      events.dispatchEvent(new Event("configuration"));
    revision = current;
  };
  if (typeof EventSource === "undefined") {
    let active = true;
    queueMicrotask(() => {
      if (active) update(null);
    });
    const live = setInterval(() => {
      events.dispatchEvent(new Event("live"));
      events.dispatchEvent(new Event("configuration"));
    }, 30_000);
    const archive = setInterval(
      () => events.dispatchEvent(new Event("archive")),
      300_000,
    );
    return () => {
      active = false;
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
  stream.addEventListener("unavailable", () => {
    if (revision !== undefined) update(null);
  });
  stream.onerror = () => {
    if (controller.signal.aborted) return;
    connected = false;
    timer ??= setTimeout(fallback, 5_000);
  };
  // The panel reads the confirmed pointer independently of the SSE handshake.
  queueMicrotask(() => {
    if (!controller.signal.aborted && revision === undefined)
      events.dispatchEvent(new Event("live"));
  });
  timer = setTimeout(fallback, 750);
  return stop;
}
