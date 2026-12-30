import type {
  ApiErrorResponse,
  Catalog,
  CustomerQualityQuery,
  CustomerQualityResponse,
  GoldStatus,
  ProductionQualityScoreQuery,
  ProductionQualityScoreResponse,
} from "@/types/api";

export class ApiRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly retryAfter?: string | null,
    readonly code?: string,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  if (!response.ok) {
    const body = (await response.json().catch(() => ({}))) as ApiErrorResponse;
    const requestId = body.error?.request_id
      ? ` (request_id: ${body.error.request_id})`
      : "";
    throw new ApiRequestError(
      `${body.error?.message ?? `Error HTTP ${response.status}`}${requestId}`,
      response.status,
      response.headers?.get("Retry-After"),
      body.error?.code,
    );
  }
  return (await response.json()) as T;
}

async function readLive<T>(
  path: string,
  signal?: AbortSignal,
  init?: RequestInit,
  retries = 2,
): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await request<T>(path, { ...init, signal, cache: "no-store" });
    } catch (error) {
      const retryable =
        error instanceof ApiRequestError
          ? [429, 502, 503, 504].includes(error.status) &&
            ![
              "SIMULATION_ATOMIC_SCOPE_UNAVAILABLE",
              "ANALYTICAL_QUERY_BUDGET",
              "SCORE_QUERY_TIMEOUT",
            ].includes(error.code ?? "")
          : error instanceof TypeError;
      if (!retryable || signal?.aborted || attempt >= retries) throw error;
      const after = error instanceof ApiRequestError && error.retryAfter;
      const delay =
        Math.min(
          1500,
          Math.max(
            0,
            after && /^\d+$/.test(after)
              ? Number(after) * 1000
              : 250 * 2 ** attempt,
          ),
        ) +
        Math.random() * 150;
      await new Promise<void>((resolve, reject) => {
        const cancel = () => {
          clearTimeout(timer);
          reject(signal?.reason);
        };
        const timer = setTimeout(() => {
          signal?.removeEventListener("abort", cancel);
          resolve();
        }, delay);
        signal?.addEventListener("abort", cancel, { once: true });
        if (signal?.aborted) cancel();
      });
    }
  }
}

export type LiveRevision = {
  publication_id?: string;
  live: string;
  archive: string;
  configuration?: string;
};

export type LiveResult = {
  production: string;
  line: string;
  machine: number | null;
  start: string;
  cutoff: string | null;
  state: string;
  reason: string | null;
  result_id: string | null;
  detail_revision?: string | null;
  total_penalty: number | null;
  normalized_score: number | null;
  classification: string | null;
  partial_subtotal?: number | null;
  evaluated_weight?: number | null;
  component_states?: Partial<
    Record<string, "READY" | "WAITING_DEPENDENCY" | "NOT_APPLICABLE">
  >;
  model?: string | null;
  configuration_version?: string | null;
  contributions: Partial<Record<string, number>>;
};

export type LiveScores = {
  publication_id: string;
  published_at: string;
  stale: boolean;
  mia_provisional: boolean;
  active_productions?: {
    line: string;
    machine: number;
    state: "active" | "ambiguous" | "unavailable";
    production: string | null;
    model: string | null;
    start: string | null;
    zf_production?: string | null;
    zf_model?: string | null;
    zf_ambiguous?: boolean;
  }[];
  production_changes?: {
    line: string;
    machine: number;
    zone: "ZC" | "ZF";
    at: string;
    kind: "model" | "production";
  }[];
  hours: { start: string; end: string; state: string; results: LiveResult[] }[];
};

export type ArchivedShift = {
  start: string;
  end: string;
  name: string;
  partial_t0: boolean;
  accruing: boolean;
  hours: LiveScores["hours"];
};

export type LiveArchive = {
  t0: string;
  eligible_until: string;
  publication: string;
  shifts: ArchivedShift[];
  next_before: string | null;
};
export type HistoryBounds = {
  plant_today?: string;
  t0: string;
  until: string;
  shifts: { name: string; hour: number }[];
};
export type HistoryPage = {
  publication: string;
  hours: LiveScores["hours"];
  changes: SimulationChange[];
  next_before: string | null;
};

type ScorePolicyEvent = {
  id: string;
  config_id: string;
  base: string;
  effective_from: string;
  requested_at?: string;
  restore?: string | null;
  actor?: string;
  reason?: string;
};
export type ScorePolicyView = {
  publication_pending?: boolean;
  effective: {
    config_id: string;
    publication_id: string;
    cutoff: string | null;
    activation?: string | null;
  };
  head: string | null;
  next_hour?: string;
  history_until?: string;
  history_from?: string | null;
  score: Record<string, unknown>;
  editable: string[];
  can_activate: boolean;
  events: ScorePolicyEvent[];
};
type ComparedScore = {
  total_penalty: number;
  normalized_score: number;
  estado_interpretacion: string;
};
type ComparedComponent = { componente: string; contribucion: number };
export type ScoreComparison = {
  original_config_id: string;
  official: ComparedScore;
  simulated: ComparedScore;
  official_components: ComparedComponent[];
  simulated_components: ComparedComponent[];
};
type ScoreProposal = {
  base: string;
  head: string | null;
  changes: Record<string, number>;
  effective_from: string;
  reason: string;
  restore: string | null;
};
export type SimulationFilters = {
  start: string;
  end: string;
  line: string | null;
  machine: number | null;
  model: string | null;
  production: string | null;
  mode?: "interval" | "production";
};
export type SimulationChange = {
  line: string;
  machine: number;
  at: string;
  zone: string;
  kind: string;
  before_production: string | null;
  after_production: string | null;
  before_model: string | null;
  after_model: string | null;
};
export type SimulationSlot = {
  hour: string;
  line: string;
  machine: number | null;
  production: string;
  state: string;
};
export type SimulationProduction = {
  production: string;
  model: string | null;
  segment: string | null;
  line: string;
  machine: number | null;
  started: string;
  ended: string | null;
  state: string;
  duration_hours: number;
  partial_t0: boolean;
  start: string;
  end: string;
};
export type SimulationCatalog = {
  publication: string;
  rows: SimulationProduction[];
  next_offset: number | null;
};
export type SimulationPoint = {
  result_id: string;
  hour: string;
  cutoff: string | null;
  line: string;
  machine: number | null;
  model: string | null;
  production: string;
  official: ComparedScore;
  simulated: ComparedScore;
  components?: Record<"official" | "simulated", Record<string, number>>;
};
export type SimulationPage = {
  publication: string;
  results: SimulationPoint[];
  complete: number;
  incomplete: number;
  unavailable: number;
  through: string;
  next_start: string | null;
  next_offset: number | null;
  batch_hours?: number;
  batch_size?: number;
  slots?: SimulationSlot[];
  changes?: SimulationChange[];
};

export const api = {
  getHistoryBounds: (signal: AbortSignal) =>
    readLive<HistoryBounds>("/api/live/archive/analysis/bounds", signal),
  getHistoryAnalysis: (params: URLSearchParams, signal: AbortSignal) =>
    readLive<HistoryPage>(
      `/api/live/archive/analysis?${params}`,
      signal,
      undefined,
      4,
    ),
  getSimulationProductions: (params: URLSearchParams, signal?: AbortSignal) =>
    readLive<SimulationCatalog>(
      `/api/live/configuration/productions?${params}`,
      signal,
    ),
  simulateScoreRange: (
    filters: SimulationFilters,
    changes: Record<string, number>,
    publication: string | null,
    offset: number,
    cursor: string | null,
    signal?: AbortSignal,
    batch = { hours: 4, size: 16 },
  ) =>
    readLive<SimulationPage>(
      "/api/live/configuration/simulate",
      signal,
      {
        method: "POST",
        body: JSON.stringify({
          ...filters,
          changes,
          publication,
          offset,
          cursor,
          batch_hours: batch.hours,
          batch_size: batch.size,
        }),
      },
      4,
    ),
  getScorePolicy: (signal?: AbortSignal) =>
    readLive<ScorePolicyView>("/api/live/configuration", signal),
  activateScorePolicy: (proposal: ScoreProposal) =>
    request<{ event: ScorePolicyEvent }>("/api/live/configuration/activate", {
      method: "POST",
      body: JSON.stringify(proposal),
    }),
  simulateScorePolicy: (
    publication: string,
    result: string,
    changes: Record<string, number>,
  ) =>
    request<ScoreComparison>(
      `/api/live/configuration/simulate/${encodeURIComponent(publication)}/${encodeURIComponent(result)}`,
      { method: "POST", body: JSON.stringify({ changes }) },
    ),
  getLiveArchive: (
    before: string | null,
    signal: AbortSignal,
    shifts?: 21,
    publication?: string,
  ) => {
    const params = new URLSearchParams();
    if (before) params.set("before", before);
    if (shifts) params.set("shifts", String(shifts));
    if (publication) params.set("publication", publication);
    return readLive<LiveArchive>(
      `/api/live/archive${params.size ? `?${params}` : ""}`,
      signal,
    );
  },
  getArchiveDetail: (publication: string, result: string) =>
    readLive<Record<string, unknown>>(
      `/api/live/archive/${encodeURIComponent(publication)}/${encodeURIComponent(result)}`,
    ),

  getHistoryCatalog: () => request<Catalog>("/api/history/catalog"),
  getLiveScores: (signal: AbortSignal) =>
    readLive<LiveScores>("/api/live/scores", signal),
  getLiveRevision: (signal: AbortSignal) =>
    request<{ revision: LiveRevision | null }>("/api/live/version", {
      signal,
      cache: "no-store",
    }),
  getLiveDetail: (publication: string, result: string, signal?: AbortSignal) =>
    readLive<Record<string, Record<string, unknown>[]>>(
      `/api/live/scores/${encodeURIComponent(publication)}/${encodeURIComponent(result)}`,
      signal,
    ),
  queryHistoryScore: (payload: ProductionQualityScoreQuery) =>
    request<ProductionQualityScoreResponse>(
      "/api/history/customer-score/query",
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    ),
  queryHistoryQuality: (payload: CustomerQualityQuery) =>
    request<CustomerQualityResponse>("/api/history/customer-quality/query", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getCatalog: () => request<Catalog>("/api/catalog"),
  getGoldStatus: () => request<GoldStatus>("/api/gold/status"),
  queryCustomerQuality: (payload: CustomerQualityQuery) =>
    request<CustomerQualityResponse>("/api/customer-quality/query", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  queryProductionQualityScore: (payload: ProductionQualityScoreQuery) =>
    request<ProductionQualityScoreResponse>("/api/customer-score/query", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};
