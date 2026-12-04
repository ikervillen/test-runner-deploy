import { afterEach, expect, it, vi } from "vitest";
import {
  api,
  ApiRequestError,
  type HistoryBounds,
  type LiveResult,
} from "@/services/api";
import {
  bucket,
  collectHistory,
  matches,
  summary,
  type Closure,
  type Filters,
} from "./historyAnalysis";
import { clock, hourMs, localHour } from "./simulationComparison";

const bounds: HistoryBounds = {
  t0: "2026-11-24T10:20:00",
  until: "2026-12-30T00:00:00",
  shifts: [
    { name: "Mañana", hour: 6 },
    { name: "Tarde", hour: 14 },
    { name: "Noche", hour: 22 },
  ],
};
const row: LiveResult = {
  production: "gold-production",
  line: "AV31",
  machine: 7,
  start: "2026-11-25T02:00:00",
  cutoff: "2026-11-25T03:00:00",
  state: "complete",
  reason: null,
  result_id: "exact",
  total_penalty: 20,
  normalized_score: 80,
  classification: "bad",
  contributions: { MIA: 15, DAR: 5 },
  configuration_version: "original",
  model: "1234",
};
const closure: Closure = {
  hour: row.start,
  end: row.cutoff!,
  row,
  position: "AV31A",
  segment: null,
};
const filters: Filters = {
  start: "2026-11-24T10:00:00",
  end: bounds.until,
  positions: ["AV31A"],
  model: "",
  segments: [],
  productions: [],
};

afterEach(() => vi.restoreAllMocks());

it("uses complete scores, ignores partial subtotals and distinguishes physical positions", () => {
  const aggregate = summary([
    closure,
    {
      ...closure,
      row: {
        ...row,
        state: "partial",
        total_penalty: 120,
        partial_subtotal: 120,
      },
    },
  ]);
  expect(aggregate).toMatchObject({
    mean: 20,
    worst: 20,
    expected: 2,
    pending: 1,
    problematic: 1,
    duration: 1,
  });
  expect(aggregate.distribution.bad).toBe(1);
  expect(aggregate.contributions.find(({ key }) => key === "MIA")?.mean).toBe(
    15,
  );
  expect(matches(row, filters)).toBe(true);
  expect(matches({ ...row, machine: 8 }, filters)).toBe(false);
  expect(bucket(row.start, "shift", bounds)).toEqual({
    id: "2026-11-24T22:00:00",
    label: "Noche",
    size: 8,
  });
});

it.each([8, 24, 168, 720, 850])(
  "paginates %i hours with bounded retries and one publication",
  async (duration) => {
    vi.spyOn(api, "getSimulationProductions").mockResolvedValue({
      publication: "gold",
      rows: [],
      next_offset: null,
    });
    const end = localHour(clock(filters.start) + duration * hourMs);
    const successful: string[] = [];
    const query = vi
      .spyOn(api, "getHistoryAnalysis")
      .mockImplementation(async (params) => {
        expect(params.get("publication")).toBe("gold");
        const hours = Number(params.get("hours"));
        if (hours > 12) throw new ApiRequestError("files", 413);
        const before = params.get("before")!;
        const after = params.get("after")!;
        successful.push(before);
        const next = clock(before) - hours * hourMs;
        return {
          publication: "gold",
          hours: [],
          changes: [],
          next_before: next > clock(after) ? localHour(next) : null,
        };
      });
    const result = await collectHistory(
      bounds,
      { ...filters, end },
      new AbortController().signal,
      vi.fn(),
    );
    expect(result.publication).toBe("gold");
    expect(query).toHaveBeenCalledTimes(Math.ceil(duration / 12) + 1);
    expect(new Set(successful).size).toBe(successful.length);
  },
);
