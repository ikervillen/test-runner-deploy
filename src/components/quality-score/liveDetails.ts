import {
  api,
  ApiRequestError,
  type LiveResult,
  type LiveScores,
} from "@/services/api";

type Payload = Awaited<ReturnType<typeof api.getLiveDetail>>;
type Pending = { controller: AbortController; promise: Promise<Payload> };

export function detailKey(row: LiveResult, publication: string) {
  return JSON.stringify([row.result_id, row.detail_revision ?? publication]);
}

export class LiveDetails {
  private cache = new Map<string, Payload>();
  private pending = new Map<string, Pending>();
  authorization = 0;

  constructor(private readonly onDenied: () => void) {}

  clear() {
    this.authorization++;
    this.cache.clear();
    for (const key of this.pending.keys()) this.cancel(key);
  }

  deny() {
    this.clear();
    this.onDenied();
  }

  observe(view: LiveScores) {
    const valid = new Set(
      view.hours
        .filter((hour) => hour.state === "closed")
        .flatMap((hour) =>
          hour.results
            .filter((row) => row.result_id)
            .map((row) => detailKey(row, view.publication_id)),
        ),
    );
    for (const key of this.cache.keys())
      if (!valid.has(key)) this.cache.delete(key);
    for (const key of this.pending.keys())
      if (!valid.has(key)) this.cancel(key);
  }

  open(publication: string, row: LiveResult) {
    const key = detailKey(row, publication);
    const cached = this.cache.get(key);
    if (cached) {
      this.cache.delete(key);
      this.cache.set(key, cached);
      return Promise.resolve(cached);
    }
    const existing = this.pending.get(key);
    if (existing) return existing.promise;
    const controller = new AbortController();
    const promise = api
      .getLiveDetail(publication, row.result_id!, controller.signal)
      .then(
        (payload) => {
          if (controller.signal.aborted) throw controller.signal.reason;
          this.cache.set(key, payload);
          if (this.cache.size > 20)
            this.cache.delete(this.cache.keys().next().value!);
          return payload;
        },
        (error: unknown) => {
          if (
            !controller.signal.aborted &&
            error instanceof ApiRequestError &&
            (error.status === 401 || error.status === 403)
          )
            this.deny();
          throw error;
        },
      )
      .finally(() => {
        if (this.pending.get(key) === request) this.pending.delete(key);
      });
    const request = { controller, promise };
    this.pending.set(key, request);
    return promise;
  }

  private cancel(key: string) {
    const request = this.pending.get(key);
    this.pending.delete(key);
    request?.controller.abort();
  }
}
