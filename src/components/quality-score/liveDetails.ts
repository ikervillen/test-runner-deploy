import {
  api,
  ApiRequestError,
  type LiveResult,
  type LiveScores,
} from "@/services/api";

const limit = 20;
const priority = new Map([
  ["critical", 0],
  ["bad", 0],
  ["observed", 1],
]);
type Payload = Awaited<ReturnType<typeof api.getLiveDetail>>;
type Target = { key: string; id: string; publication: string };
type Pending = {
  controller: AbortController;
  promise: Promise<Payload>;
  background: boolean;
};

export function detailKey(row: LiveResult, publication: string) {
  return JSON.stringify([row.result_id, row.detail_revision ?? publication]);
}

export class LiveDetails {
  private cache = new Map<string, Payload>();
  private pending = new Map<string, Pending>();
  private attempted = new Set<string>();
  private unavailable = new Map<string, ApiRequestError>();
  private targets: Target[] = [];
  private background?: Pending;
  private timer?: ReturnType<typeof setTimeout>;
  private publication?: string;
  authorization = 0;

  constructor(private readonly onDenied: () => void) {}

  clear() {
    this.authorization++;
    clearTimeout(this.timer);
    this.timer = undefined;
    this.targets = [];
    this.publication = undefined;
    this.cache.clear();
    this.attempted.clear();
    this.unavailable.clear();
    for (const key of this.pending.keys()) this.cancel(key);
  }

  deny() {
    this.clear();
    this.onDenied();
  }

  observe(view: LiveScores) {
    const { publication_id: publication } = view;
    const rows = view.hours
      .filter((hour) => hour.state === "closed")
      .flatMap((hour) => hour.results.filter((row) => row.result_id));
    const valid = new Set(rows.map((row) => detailKey(row, publication)));
    for (const key of this.cache.keys())
      if (!valid.has(key)) this.cache.delete(key);
    for (const key of this.pending.keys())
      if (!valid.has(key)) this.cancel(key);
    for (const key of this.attempted)
      if (!valid.has(key)) this.attempted.delete(key);
    if (this.publication !== publication) this.unavailable.clear();
    for (const key of this.unavailable.keys())
      if (!valid.has(key)) this.unavailable.delete(key);
    this.publication = publication;
    const preferred = (row: LiveResult) =>
      priority.get(row.classification?.toLowerCase() ?? "") ?? Infinity;
    const ordered = view.stale
      ? []
      : rows
          .filter(
            (row) =>
              row.total_penalty !== null && Number.isFinite(preferred(row)),
          )
          .sort(
            (a, b) =>
              preferred(a) - preferred(b) ||
              (b.cutoff ?? b.start).localeCompare(a.cutoff ?? a.start),
          );
    this.targets = [
      ...new Map(
        ordered.map((row) => {
          const key = detailKey(row, publication);
          return [key, { key, id: row.result_id!, publication }] as const;
        }),
      ).values(),
    ].slice(0, limit);
    for (const [key, request] of this.pending) {
      if (
        request.background &&
        !this.targets.some((target) => target.key === key)
      ) {
        this.attempted.delete(key);
        this.cancel(key);
      }
    }
    this.schedule();
  }

  open(publication: string, row: LiveResult) {
    const key = detailKey(row, publication);
    const cached = this.cache.get(key);
    if (cached) {
      this.cache.delete(key);
      this.cache.set(key, cached);
      return Promise.resolve(cached);
    }
    const unavailable = this.unavailable.get(key);
    if (unavailable) return Promise.reject(unavailable);
    const existing = this.pending.get(key);
    if (existing) {
      existing.background = false;
      return existing.promise;
    }
    for (const [other, request] of this.pending) {
      if (request.background) {
        this.attempted.delete(other);
        this.cancel(other);
      }
    }
    return this.fetch({ key, publication, id: row.result_id! }, false);
  }

  private cancel(key: string) {
    const request = this.pending.get(key);
    this.pending.delete(key);
    request?.controller.abort();
  }

  private schedule() {
    if (
      this.timer !== undefined ||
      !this.targets.some(
        ({ key }) => !this.attempted.has(key) && !this.cache.has(key),
      )
    )
      return;
    this.timer = setTimeout(() => {
      this.timer = undefined;
      if (this.background || this.pending.size) return;
      const next = this.targets.find(
        ({ key }) => !this.attempted.has(key) && !this.cache.has(key),
      );
      if (next) void this.fetch(next, true).catch(() => undefined);
    }, 100);
  }

  private fetch({ key, publication, id }: Target, background: boolean) {
    const controller = new AbortController();
    const promise = api
      .getLiveDetail(publication, id, controller.signal)
      .then(
        (payload) => {
          if (controller.signal.aborted) throw controller.signal.reason;
          this.cache.set(key, payload);
          if (this.cache.size > limit)
            this.cache.delete(this.cache.keys().next().value!);
          return payload;
        },
        (error: unknown) => {
          if (!controller.signal.aborted && error instanceof ApiRequestError) {
            if (error.status === 401 || error.status === 403) this.deny();
            if (
              [404, 410].includes(error.status) &&
              this.publication === publication
            ) {
              this.cache.delete(key);
              this.unavailable.set(key, error);
            }
          }
          throw error;
        },
      )
      .finally(() => {
        if (this.pending.get(key) === request) this.pending.delete(key);
        if (this.background === request) this.background = undefined;
        this.schedule();
      });
    const request = { controller, promise, background };
    this.pending.set(key, request);
    this.attempted.add(key);
    if (background) this.background = request;
    return promise;
  }
}
