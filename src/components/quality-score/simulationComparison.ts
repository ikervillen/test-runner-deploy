import {
  api,
  ApiRequestError,
  type SimulationChange,
  type SimulationFilters,
  type SimulationPoint,
  type SimulationProduction,
  type SimulationSlot,
} from "@/services/api";

export const positions = [
  ["AV21", 4, "AV21"],
  ["AV22", 5, "AV22"],
  ["AV23", 6, "AV23"],
  ["AV31", 7, "AV31A"],
  ["AV31", 8, "AV31B"],
  ["AV32", 9, "AV32A"],
  ["AV32", 10, "AV32B"],
] as const;
export const hourMs = 3_600_000;
export const clock = (value: string) =>
  Date.parse(value.replace(/Z$/, "") + "Z");
export const localHour = (value: number) =>
  new Date(value).toISOString().slice(0, 19);
export const spanish = (value: string) =>
  `${value.slice(0, 10).split("-").reverse().join("/")} ${value.slice(11, 16)}`;
export const physical = (line: string, machine: number | null) =>
  positions.find(
    ([code, id]) => code.toLowerCase() === line.toLowerCase() && id === machine,
  )?.[2] ?? [line, machine].filter(Boolean).join(" / ");
export const positionFilter = (value: string) => {
  const match = positions.find(([, , position]) => value === position);
  return { line: match?.[0] ?? null, machine: match?.[1] ?? null };
};

export type ComparisonRun = {
  publication: string;
  interval: SimulationFilters | null;
  productions: SimulationProduction[];
  results: SimulationPoint[];
  slots: SimulationSlot[];
  transitions: SimulationChange[];
};
export type ComparisonGroup = {
  key: string;
  title: string;
  model: string | null;
  start: number;
  plotStart: number;
  end: number;
  expected: number;
  excluded: number;
  excludedSlots: number;
  pending: number;
  unavailable: number;
  transitions: SimulationChange[];
  rows: SimulationPoint[];
  production?: SimulationProduction;
};

export async function collectComparison(
  tasks: SimulationFilters[],
  productions: SimulationProduction[],
  weights: Record<string, number>,
  initialPin: string | null,
  signal: AbortSignal,
  onProgress: (progress: {
    through: string;
    compared: number;
    finished: number;
    total: number;
  }) => void,
): Promise<ComparisonRun> {
  const results: SimulationPoint[] = [],
    slots: SimulationSlot[] = [];
  const transitions = new Map<string, SimulationChange>();
  let publication = initialPin;
  let finished = 0;
  let total = 0;
  for (const task of tasks)
    total += (clock(task.end) - clock(task.start)) / hourMs;
  for (const filters of tasks) {
    let cursor: string | null = null;
    let offset = 0,
      batch = { hours: 4, size: 16 };
    do {
      signal.throwIfAborted();
      let page;
      for (;;) {
        try {
          page = await api.simulateScoreRange(
            filters,
            weights,
            publication,
            offset,
            cursor,
            signal,
            batch,
          );
          break;
        } catch (error) {
          if (
            !(error instanceof ApiRequestError) ||
            (error.status !== 413 && error.code !== "SCORE_QUERY_TIMEOUT")
          )
            throw error;
          if (batch.hours > 1)
            batch = {
              ...batch,
              hours: Math.max(1, Math.floor(batch.hours / 2)),
            };
          else if (batch.size > 1)
            batch = { ...batch, size: Math.max(1, Math.floor(batch.size / 2)) };
          else throw error;
        }
      }
      signal.throwIfAborted();
      const next = page.next_start?.slice(0, 16);
      const previous = (cursor ?? filters.start).slice(0, 16);
      const smaller = {
        hours: page.batch_hours ?? batch.hours,
        size: page.batch_size ?? batch.size,
      };
      const reduced =
        smaller.hours <= batch.hours &&
        smaller.size <= batch.size &&
        (smaller.hours < batch.hours || smaller.size < batch.size);
      if (
        (publication && page.publication !== publication) ||
        (next &&
          (next < previous ||
            (next === previous &&
              ((page.next_offset ?? 0) < offset ||
                (page.next_offset === offset && !reduced)))))
      ) {
        throw new Error(
          "Gold no pudo continuar la comparación con la misma publicación.",
        );
      }
      publication = page.publication;
      cursor = page.next_start;
      offset = page.next_offset ?? 0;
      batch = smaller;
      results.push(...page.results);
      slots.push(...(page.slots ?? []));
      for (const change of page.changes ?? [])
        transitions.set(
          `${change.line}:${change.machine}:${change.at}:${change.zone}`,
          change,
        );
      onProgress({
        through: page.through,
        compared: results.length,
        finished:
          finished + (clock(page.through) - clock(filters.start)) / hourMs,
        total,
      });
    } while (cursor);
    finished += (clock(filters.end) - clock(filters.start)) / hourMs;
  }
  return {
    publication: publication ?? "",
    interval: productions.length ? null : tasks[0],
    productions,
    results,
    slots,
    transitions: [...transitions.values()],
  };
}

export function comparisonGroups(run: ComparisonRun): ComparisonGroup[] {
  const interval = run.interval;
  const keys = interval
    ? positions
        .filter(
          ([line, machine]) =>
            (!interval.line || line === interval.line) &&
            (interval.machine === null || interval.machine === machine),
        )
        .map(([, , name]) => name)
    : run.productions.map((production) => production.production);
  const index = new Map<string, SimulationPoint[]>();
  const slots = new Map<string, SimulationSlot[]>();
  for (const row of run.results) {
    const key = interval ? physical(row.line, row.machine) : row.production;
    const rows = index.get(key);
    if (rows) rows.push(row);
    else index.set(key, [row]);
  }
  for (const slot of run.slots) {
    const key = interval ? physical(slot.line, slot.machine) : slot.production;
    const rows = slots.get(key);
    if (rows) rows.push(slot);
    else slots.set(key, [slot]);
  }
  const metadata = new Map(run.productions.map((row) => [row.production, row]));
  return keys.map((key) => {
    const production = metadata.get(key);
    const transitions = interval
      ? run.transitions
          .filter((change) => physical(change.line, change.machine) === key)
          .sort((a, b) => a.at.localeCompare(b.at))
      : [];
    const latest = transitions[transitions.length - 1];
    const cutoff = latest ? clock(latest.at) : -Infinity;
    const retain = (row: SimulationPoint | SimulationSlot) =>
      clock(row.hour) > cutoff &&
      (!latest?.after_production ||
        !row.production ||
        row.production === latest.after_production);
    const all = index.get(key) ?? [];
    const rows = all
      .filter(retain)
      .sort((a, b) => a.hour.localeCompare(b.hour));
    const known = slots.get(key) ?? [];
    const coverage = known.filter(retain);
    const plotStart = clock(interval?.start ?? production!.start);
    const end = clock(interval?.end ?? production!.end);
    const expected = Math.max(
      0,
      (end - Math.floor(Math.max(plotStart, cutoff) / hourMs) * hourMs) /
        hourMs,
    );
    return {
      key,
      title: production
        ? `${production.production} · ${physical(production.line, production.machine)}`
        : key,
      model: production?.model ?? latest?.after_model ?? rows[0]?.model ?? null,
      start: production ? clock(production.started) : plotStart,
      plotStart,
      end,
      expected,
      excluded: all.length - rows.length,
      excludedSlots: known.length - coverage.length,
      pending: coverage.filter(
        (slot) => slot.state === "pending" || slot.state === "partial",
      ).length,
      unavailable: coverage.filter((slot) => slot.state === "unavailable")
        .length,
      transitions,
      rows,
      production,
    };
  });
}
