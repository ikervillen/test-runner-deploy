import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import {
  api,
  ApiRequestError,
  type SimulationPoint,
  type SimulationProduction,
} from "@/services/api";
import {
  collectComparison,
  comparisonGroups,
  type ComparisonRun,
} from "./simulationComparison";
import { SimulationComparisonResult } from "./SimulationComparisonResult";
import { SimulationProductionSelector } from "./SimulationProductionSelector";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
const first = "2026-12-01T06:00:00";
const last = "2026-12-01T11:00:00";
const production = (
  id: string,
  line: string,
  machine: number,
): SimulationProduction => ({
  production: id,
  line,
  machine,
  started: first,
  ended: null,
  model: "001/100",
  segment: "Vino",
  state: "active",
  duration_hours: 5,
  partial_t0: false,
  start: first,
  end: last,
});
function point(hour: string, owner: SimulationProduction): SimulationPoint {
  return {
    result_id: owner.production + hour,
    hour,
    cutoff: hour,
    line: owner.line,
    machine: owner.machine,
    model: owner.model,
    production: owner.production,
    official: {
      total_penalty: 12,
      normalized_score: 9,
      estado_interpretacion: "good",
    },
    simulated: {
      total_penalty: 6,
      normalized_score: 9,
      estado_interpretacion: "good",
    },
    components: { official: { MIA: 12 }, simulated: { MIA: 6 } },
  };
}

it("leaves the pre-change trace empty and neither bridges a pending hour nor counts it as a result", () => {
  const prior = production("anterior", "AV31", 7);
  const recent = production("nueva", "AV31", 7);
  const results = [
    point("2026-12-01T07:00:00", prior),
    point("2026-12-01T08:00:00", recent),
    point("2026-12-01T10:00:00", recent),
  ];
  const run: ComparisonRun = {
    publication: "pin",
    productions: [],
    results,
    slots: [
      ...results.map((row) => ({ ...row, state: "complete" })),
      {
        hour: "2026-12-01T09:00:00",
        line: "AV31",
        machine: 7,
        production: "nueva",
        state: "pending",
      },
    ],
    interval: {
      start: first,
      end: last,
      line: "AV31",
      machine: 7,
      production: null,
      model: null,
    },
    transitions: [
      {
        line: "AV31",
        machine: 7,
        zone: "ZF",
        kind: "model",
        at: "2026-12-01T07:30:00",
        before_production: "anterior",
        before_model: "500/100",
        after_production: "nueva",
        after_model: "001/100",
      },
    ],
  };
  const [group] = comparisonGroups(run);
  expect(group.rows.map((row) => row.production)).toEqual(["nueva", "nueva"]);
  expect(group.excludedSlots).toBe(1);
  expect(group.pending).toBe(1);
  render(<SimulationComparisonResult run={run} />);
  const chart = screen.getByRole("img");
  expect(chart.querySelectorAll("circle")).toHaveLength(4);
  expect(chart.querySelectorAll("[data-series] line")).toHaveLength(0);
  expect(
    within(chart).getAllByText("Cierre pendiente o sin datos"),
  ).toHaveLength(2);
  expect(screen.getByText(/Se excluyeron 1 cierres/)).toBeVisible();
  expect(screen.getByText("Cambio de modelo")).toBeVisible();
});

it("selects three productions and renders separate and joint charts with independent series", async () => {
  const rows = [
    production("A", "AV21", 4),
    production("B", "AV23", 6),
    production("C", "AV31", 7),
  ];
  vi.spyOn(api, "getSimulationProductions").mockResolvedValue({
    publication: "pin",
    rows,
    next_offset: null,
  });
  const compare = vi.fn();
  render(
    <SimulationProductionSelector
      busy={false}
      inputStyle=""
      buttonStyle=""
      compare={compare}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Buscar producciones" }));
  await screen.findByRole("checkbox", { name: "Seleccionar A" });
  fireEvent.click(
    screen.getByRole("button", { name: "Seleccionar mostradas" }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Calcular comparativa" }));
  expect(compare).toHaveBeenCalledWith(rows, "pin");
  cleanup();

  render(
    <SimulationComparisonResult
      run={{
        publication: "pin",
        interval: null,
        productions: rows,
        slots: [],
        transitions: [],
        results: rows.map((row) => point("2026-12-01T07:00:00", row)),
      }}
    />,
  );
  expect(screen.getAllByRole("img")).toHaveLength(3);
  fireEvent.click(screen.getByRole("button", { name: "Gráfico conjunto" }));
  expect(screen.getAllByRole("img")).toHaveLength(1);
  expect(screen.getByLabelText("Eje horizontal")).toHaveValue("elapsed");
  fireEvent.click(screen.getByRole("button", { name: "B · AV23 · Oficial" }));
  expect(
    screen.getByRole("img").querySelector('[data-series="B:official"]'),
  ).toBeNull();
  expect(
    screen.getByRole("img").querySelector('[data-series="B:simulated"]'),
  ).not.toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Gráficos separados" }));
  expect(screen.getAllByRole("img")).toHaveLength(3);
});

it("shrinks a rejected initial page and preserves one publication across both productions", async () => {
  const prior = production("one", "AV31", 7);
  const recent = production("two", "AV31", 8);
  const page = vi
    .spyOn(api, "simulateScoreRange")
    .mockRejectedValueOnce(new ApiRequestError("limit", 413))
    .mockRejectedValueOnce(
      new ApiRequestError("timeout", 504, null, "SCORE_QUERY_TIMEOUT"),
    )
    .mockImplementation(async (filter, _weights, pin) => ({
      publication: pin ?? "pin",
      results: [point(last, filter.production === "one" ? prior : recent)],
      complete: 1,
      incomplete: 0,
      unavailable: 0,
      through: last,
      next_start: null,
      next_offset: null,
    }));
  const cases = [prior, recent].map((row) => ({
    start: first,
    end: last,
    line: row.line,
    machine: row.machine,
    model: null,
    production: row.production,
    mode: "production" as const,
  }));
  const result = await collectComparison(
    cases,
    [prior, recent],
    {},
    "pin",
    new AbortController().signal,
    vi.fn(),
  );
  expect(page.mock.calls.map((call) => call[6]?.hours)).toEqual([4, 2, 1, 4]);
  expect(page.mock.calls.map((call) => call[2])).toEqual([
    "pin",
    "pin",
    "pin",
    "pin",
  ]);
  expect(result.results.map((item) => item.production)).toEqual(["one", "two"]);
});
