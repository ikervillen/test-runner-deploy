import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import {
  api,
  type HistoryBounds,
  type SimulationProduction,
} from "@/services/api";
import { HistoryQualityMap } from "./HistoryQualityMap";
import { Distribution, HistoryTrend } from "./HistoryAnalysisViews";
import { OfficialHistory } from "./OfficialHistory";
import { HistoryShifts, ProductionRanking } from "./HistoryProductionViews";
import {
  bubbleRadius,
  lineTurns,
  operationalClass,
  historyHorizon,
  productionTurnDistribution,
  weightedPlantShifts,
  priorityTurns,
  productionCriticality,
  summary,
  type Closure,
  type HistoryReport,
} from "./historyAnalysis";
import { clock, hourMs, localHour } from "./simulationComparison";

const bounds: HistoryBounds = {
  t0: "2026-11-24T10:20:00",
  until: "2026-12-10T00:00:00",
  shifts: [
    { name: "Mañana", hour: 6 },
    { name: "Tarde", hour: 14 },
    { name: "Noche", hour: 22 },
  ],
};
const first = "2026-11-25T06:00:00";
const production = "fenix-production-v1:AIALA:AV31:1649";
const next = "fenix-production-v1:AIALA:AV31:1651";
const stamp = (hours: number) => localHour(clock(first) + hours * hourMs);

function closure(
  offset: number,
  classification: string,
  {
    position = "AV31A",
    id = production,
    state = "complete",
    value = 5,
    cutoff,
  }: {
    position?: string;
    id?: string;
    state?: string;
    value?: number;
    cutoff?: string;
  } = {},
): Closure {
  const hour = stamp(offset),
    end = stamp(offset + 1);
  return {
    hour,
    end,
    position,
    segment: "Vino",
    row: {
      production: id,
      line: position.slice(0, 4),
      machine: position === "AV31A" ? 7 : 8,
      start: hour,
      cutoff: cutoff ?? end,
      state,
      reason: null,
      result_id:
        state === "pending" || state === "withdrawn" ? null : `${id}:${offset}`,
      total_penalty: value,
      normalized_score: null,
      classification,
      contributions: { MIA: value },
      model: id === production ? "2939/577" : "2042/477",
    },
  };
}

function report(
  rows: Closure[],
  overrides: Partial<HistoryReport> = {},
): HistoryReport {
  return {
    publication: "pinned",
    bounds,
    rows,
    productions: [],
    changes: [],
    filters: {
      start: first,
      end: stamp(8),
      position: "",
      productions: [],
      model: "",
      segment: "",
    },
    ...overrides,
  };
}

const meta: SimulationProduction = {
  production,
  model: "2939/577",
  segment: "Vino",
  line: "AV31",
  machine: 7,
  started: first,
  ended: stamp(8),
  start: first,
  end: stamp(8),
  duration_hours: 8,
  partial_t0: false,
  state: "closed",
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

it("uses the highest accredited severity even if a partial closure has a higher class", () => {
  const pending = closure(3, "critical", { state: "partial", value: 150 });
  const good = closure(0, "good");
  const observed = closure(1, "observed");
  const bad = closure(2, "bad");
  expect(operationalClass(summary([pending]))).toBeNull();
  expect(operationalClass(summary([good, pending]))).toBe("good");
  expect(operationalClass(summary([good, observed, pending]))).toBe("observed");
  expect(operationalClass(summary([good, observed, bad, pending]))).toBe("bad");
  expect(operationalClass(summary([bad, closure(4, "critical")]))).toBe(
    "critical",
  );
  expect(operationalClass(summary([good, closure(5, "unknown")]))).toBeNull();
});

it("opens all eight night hours, keeps both owners of a handover and shows missing coverage separately", () => {
  const open = vi.fn();
  const outgoing = closure(-5, "critical", { cutoff: "2026-11-25T01:27:42" });
  const incoming = closure(-5, "observed", { id: next });
  const partial = closure(-4, "critical", { id: next, state: "partial" });
  const withdrawn = closure(-3, "critical", { id: next, state: "withdrawn" });
  const base = report([outgoing, incoming, partial, withdrawn], {
    productions: [{ ...meta, started: stamp(-8), ended: first }],
    changes: [
      {
        line: "AV31",
        machine: 7,
        zone: "ZF",
        kind: "production",
        at: "2026-11-25T01:27:42",
        before_production: production,
        after_production: next,
        before_model: "2939/577",
        after_model: "2042/477",
      },
    ],
  });
  const selected = {
    ...base,
    filters: { ...base.filters, start: stamp(-8), end: first },
  };
  render(<HistoryQualityMap report={selected} open={open} />);
  expect(
    screen.getByRole("button", {
      name: /^AV31B · Noche.*Sin fabricación acreditada/,
    }),
  ).toBeInTheDocument();
  fireEvent.click(
    screen.getByRole("button", {
      name: /^AV31A · Noche.*Crítico.*Turno parcial.*Relevo acreditado/,
    }),
  );
  const map = screen.getByRole("region", { name: "Mapa horario del turno" });
  expect(within(map).getAllByRole("listitem")).toHaveLength(8);
  expect(within(map).getAllByText("Falta de cobertura")).toHaveLength(5);
  expect(
    within(map).getByRole("button", { name: /Cierre retirado/ }),
  ).toBeDisabled();
  fireEvent.click(
    within(map).getByRole("button", { name: /01:00 · Crítico.*1649/ }),
  );
  fireEvent.click(
    within(map).getByRole("button", { name: /01:00 · Observado.*1651/ }),
  );
  expect(open.mock.calls).toEqual([[outgoing], [incoming]]);
});

it("uses official colours per hour and maximum severity for turn and day, leaving the gap open", () => {
  const rows = [
    closure(0, "good"),
    closure(2, "critical", { value: 80 }),
    closure(3, "bad", { state: "partial" }),
  ];
  const data = report(rows);
  const { container, rerender } = render(
    <HistoryTrend report={data} scale="hour" />,
  );
  expect(
    [...container.querySelectorAll("circle")].map((node) =>
      node.getAttribute("fill"),
    ),
  ).toEqual(["#157054", "#a82824"]);
  const path = container.querySelector("path[stroke='#176647']");
  expect(path?.getAttribute("d")?.match(/M/g)).toHaveLength(2);
  expect(container.textContent).toContain("Prod. 1649 · Modelo 2939/577");
  for (const scale of ["shift", "day"] as const) {
    rerender(<HistoryTrend report={data} scale={scale} />);
    expect(container.querySelector("circle")?.getAttribute("fill")).toBe(
      "#a82824",
    );
    expect(container.textContent).toContain("42,5 puntos");
    expect(container.textContent).toContain("máxima gravedad acreditada");
  }
});

it("counts each shift once per production and scales added bubble area proportionally", () => {
  const firstRows = [
    closure(0, "good"),
    closure(1, "observed"),
    closure(8, "bad"),
    closure(16, "critical"),
    closure(17, "critical"),
    closure(24, "good"),
    closure(32, "critical", { state: "pending" }),
  ];
  const nextRows = [closure(7, "good", { id: next })];
  expect(productionCriticality(firstRows, bounds)).toEqual({
    index: 6,
    counts: { good: 1, observed: 1, bad: 1, critical: 1 },
  });
  expect(productionCriticality(nextRows, bounds)).toEqual({
    index: 0,
    counts: { good: 1, observed: 0, bad: 0, critical: 0 },
  });
  const floor = bubbleRadius(0, 10) ** 2;
  expect(bubbleRadius(0, 0)).toBeGreaterThan(0);
  expect(bubbleRadius(2, 10) ** 2 - floor).toBeCloseTo(
    (bubbleRadius(4, 10) ** 2 - floor) / 2,
  );
  const data = report([...firstRows, ...nextRows], {
    productions: [meta],
    filters: { ...report([]).filters, end: stamp(40) },
  });
  const open = vi.fn();
  render(
    <ProductionRanking report={data} openProduction={open} open={vi.fn()} />,
  );
  const chart = screen.getByRole("group", {
    name: "Gráfico de burbujas de producciones",
  });
  expect(chart.textContent).toContain("Índice 6");
  expect(chart.textContent).toContain("Segmento Vino");
  expect(chart.textContent).not.toContain("fenix-production-v1");
  fireEvent.click(
    within(chart).getByRole("button", { name: /Abrir producción 1649/ }),
  );
  expect(open).toHaveBeenCalledWith(production);
});

it("limits priorities to three per line and five for one line, ordering before mean and skipping unaccredited grades", () => {
  const a = [
    closure(0, "bad", { value: 200 }),
    closure(8, "critical", { value: 1 }),
    closure(16, "bad", { value: 1 }),
    closure(17, "bad", { value: 1 }),
    closure(24, "bad", { value: 60 }),
    closure(25, "observed", { value: 1 }),
    closure(32, "bad", { value: 40 }),
    closure(40, "bad", { value: 2 }),
    closure(48, "observed"),
    closure(56, "critical", { state: "pending" }),
  ];
  const b = [0, 8, 16, 24].map((offset) =>
    closure(offset, "bad", { position: "AV31B", id: next }),
  );
  const turns = lineTurns([...a, ...b], bounds);
  const all = priorityTurns(turns, ["AV31A", "AV31B"]);
  expect(all.map((group) => group.turns.length)).toEqual([3, 3]);
  expect(all[0].turns.map((turn) => turn.shift.id)).toEqual([
    stamp(8),
    stamp(16),
    stamp(24),
  ]);
  const one = priorityTurns(turns, ["AV31A"])[0].turns;
  expect(one.map((turn) => turn.shift.id)).toEqual([
    stamp(8),
    stamp(16),
    stamp(24),
    stamp(0),
    stamp(32),
  ]);
  const shown = report([...a, ...b], {
    filters: { ...report([]).filters, end: stamp(64) },
  });
  render(<HistoryShifts report={shown} open={vi.fn()} />);
  const section = screen.getByRole("region", {
    name: "Turnos prioritarios de AV31A",
  });
  expect(within(section).getAllByRole("listitem")).toHaveLength(3);
  fireEvent.click(
    within(section).getAllByRole("button", { name: /Ver detalle/ })[0],
  );
  expect(
    screen.getByRole("region", { name: "Detalle del turno" }),
  ).toHaveTextContent("Crítico");
});

it.each([
  ["7d", 21],
  ["30d", 90],
] as const)(
  "aligns %s to completed industrial days and retains all %i turn slots",
  (choice, count) => {
    const range = historyHorizon(
      { ...bounds, t0: "2026-10-01T10:20:00", until: "2026-12-10T12:00:00" },
      choice,
    )!;
    expect(range.end).toBe("2026-12-10T06:00:00");
    expect(range.start.slice(11)).toBe("06:00:00");
    const data = report([], { filters: { ...report([]).filters, ...range } });
    expect(weightedPlantShifts(data)).toHaveLength(count);
    expect(
      weightedPlantShifts(data).every((period) => period.value === null),
    ).toBe(true);
    const { container } = render(
      <HistoryTrend plant report={data} scale="shift" />,
    );
    expect(
      screen.getByText(`Todas las líneas · ${count} turnos`),
    ).toBeInTheDocument();
    expect(container.querySelectorAll("circle")).toHaveLength(0);
    expect(container.querySelectorAll("circle + text")).toHaveLength(0);
  },
);

it("clips aligned industrial horizons at T0 and at the last available close", () => {
  expect(
    historyHorizon(
      { ...bounds, until: "2026-11-25T02:00:00", plant_today: "2026-11-25" },
      "yesterday",
    ),
  ).toEqual({
    start: "2026-11-24T10:00:00",
    end: "2026-11-25T02:00:00",
  });
  expect(
    historyHorizon({ ...bounds, until: "2026-11-25T02:00:00" }, "7d"),
  ).toEqual({
    start: "2026-11-24T10:00:00",
    end: "2026-11-25T02:00:00",
  });
  expect(
    historyHorizon({ ...bounds, until: "2026-11-25T22:00:00" }, "24h"),
  ).toEqual({
    start: "2026-11-24T22:00:00",
    end: "2026-11-25T22:00:00",
  });
});

it("weights certified handovers and positions exactly like Live without scoring a gap", () => {
  const prior = closure(0, "critical", {
    value: 120,
    cutoff: "2026-11-25T06:20:00",
  });
  const upcoming = closure(0, "good", { id: next, value: 30 });
  upcoming.row.start = "2026-11-25T06:20:00";
  const other = closure(0, "observed", {
    id: "different",
    position: "AV31B",
    value: 60,
  });
  const partial = closure(1, "critical", { state: "partial", value: 300 });
  const last = closure(16, "good", { value: 0 });
  const data = report([prior, upcoming, other, partial, last], {
    filters: { ...report([]).filters, end: stamp(24) },
  });
  expect(weightedPlantShifts(data).map((item) => item.value)).toEqual([
    60,
    null,
    0,
  ]);
  const { container } = render(
    <HistoryTrend plant report={data} scale="shift" />,
  );
  expect(
    [...container.querySelectorAll("circle")].map((node) =>
      node.getAttribute("fill"),
    ),
  ).toEqual(["#a82824", "#157054"]);
  expect(
    container
      .querySelector("path[stroke='#176647']")
      ?.getAttribute("d")
      ?.match(/M/g),
  ).toHaveLength(2);
  expect(container.textContent).toContain("Todas las líneas · Prod. 1649");
  expect(container.textContent).toContain("60 puntos · Crítico");
});

it("shares the production shift counts and index with ranking and shows partial and uncertified shifts", () => {
  const rows = [
    closure(0, "good"),
    closure(1, "critical"),
    closure(2, "critical"),
    closure(8, "bad", { state: "partial" }),
    closure(1, "good", { id: next }),
  ];
  const data = report(rows, {
    productions: [{ ...meta, ended: stamp(24), end: stamp(24) }],
    filters: { ...report([]).filters, end: stamp(24) },
  });
  const result = productionTurnDistribution(data);
  expect(result.map((item) => item.id)).toEqual([production, next]);
  expect(result[0]).toMatchObject({
    shifts: { counts: { critical: 1, good: 0 }, index: 3 },
    total: 3,
    partial: { critical: 1 },
    unaccredited: 2,
  });
  expect(result[0].shifts).toEqual(
    productionCriticality(
      rows.filter((item) => item.row.production === production),
      bounds,
    ),
  );
  render(
    <>
      <Distribution report={data} />
      <ProductionRanking
        report={data}
        openProduction={vi.fn()}
        open={vi.fn()}
      />
    </>,
  );
  expect(screen.getByTitle(/Crítico · 1 .*parciales/)).toBeInTheDocument();
  expect(screen.getByTitle(/Sin acreditar · 2/)).toBeInTheDocument();
  const ranking = screen.getByRole("table", {
    name: "Producciones de la selección",
  });
  expect(
    within(ranking).queryByRole("columnheader", { name: "Contribuyentes" }),
  ).not.toBeInTheDocument();
  fireEvent.click(
    within(ranking).getByRole("button", { name: "Turnos buenos" }),
  );
  expect(within(ranking).getAllByRole("row")[1]).toHaveTextContent("1651");
  expect(
    within(ranking).getByRole("columnheader", { name: "Turnos buenos" }),
  ).toHaveAttribute("aria-sort", "descending");
});

it("keeps the active horizon during a query and internal navigation and marks manually edited dates as custom", async () => {
  const full = {
    ...bounds,
    t0: "2026-10-01T10:20:00",
    until: "2026-12-10T12:00:00",
  };
  vi.spyOn(api, "getHistoryBounds").mockResolvedValue(full);
  vi.spyOn(api, "getSimulationProductions").mockResolvedValue({
    publication: "pinned",
    rows: [],
    next_offset: null,
  });
  const settled = vi.fn();
  const query = vi.spyOn(api, "getHistoryAnalysis").mockImplementation(
    () =>
      new Promise((resolve) => {
        settled.mockImplementation(() =>
          resolve({
            publication: "pinned",
            hours: [],
            changes: [],
            next_before: null,
          }),
        );
      }),
  );
  render(<OfficialHistory />);
  const week = await screen.findByRole("button", { name: "7 días" });
  const month = screen.getByRole("button", { name: "30 días" });
  expect(week).toHaveAttribute("aria-pressed", "true");
  fireEvent.click(month);
  expect(month).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByLabelText("Hora de fin")).toHaveValue("06:00");
  fireEvent.click(screen.getByRole("button", { name: "Consultar histórico" }));
  expect(month).toBeDisabled();
  expect(month).toHaveAttribute("aria-pressed", "true");
  await waitFor(() => expect(query).toHaveBeenCalledTimes(1));
  settled();
  await waitFor(() => expect(month).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Por turnos" }));
  expect(month).toHaveAttribute("aria-pressed", "true");
  fireEvent.change(screen.getByLabelText("Fecha de fin"), {
    target: { value: "2026-12-09" },
  });
  expect(screen.getByText("Intervalo personalizado")).toBeInTheDocument();
  expect(month).toHaveAttribute("aria-pressed", "false");
});
