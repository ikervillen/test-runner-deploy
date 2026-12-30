import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { LiveView } from "./LiveView";
import { api, ApiRequestError, type LiveResult } from "@/services/api";

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("restores the last Live view after a reload and replaces it on withdrawal", async () => {
  vi.useFakeTimers();
  const row: LiveResult = {
    production: "p1",
    line: "AV21",
    machine: 4,
    start: "2026-11-24T14:00:00",
    cutoff: "2026-11-24T15:00:00",
    state: "complete",
    reason: null,
    result_id: "result",
    total_penalty: 12,
    normalized_score: 2,
    classification: "good",
    contributions: { MIA: 12 },
  };
  const hour = {
    start: row.start,
    end: row.cutoff!,
    state: "closed",
    results: [row],
  };
  const snapshot = {
    publication_id: "pinned",
    published_at: "2026-11-24T15:00:00Z",
    stale: false,
    mia_provisional: false,
    hours: [hour],
  };
  vi.spyOn(api, "getLiveArchive").mockRejectedValue(new Error("offline"));
  const fetchLive = vi
    .spyOn(api, "getLiveScores")
    .mockResolvedValueOnce(snapshot)
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue({
      ...snapshot,
      publication_id: "withdrawn",
      hours: [{ ...hour, results: [] }],
    });
  const first = render(<LiveView />);
  await act(async () => {});
  expect(
    screen.getByRole("button", { name: /Ver desglose de AV21/ }),
  ).toBeInTheDocument();
  first.unmount();
  await act(async () => {
    render(<LiveView />);
  });
  expect(screen.getByText(/Live · copia sin verificar/)).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: /Ver desglose de AV21/ }),
  ).toBeInTheDocument();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_000);
  });
  expect(fetchLive).toHaveBeenCalledTimes(3);
  expect(
    screen.queryByRole("button", { name: /Ver desglose de AV21/ }),
  ).not.toBeInTheDocument();
  expect(sessionStorage.getItem("fenix:last-view:v1:live")).toContain(
    "withdrawn",
  );
  expect(sessionStorage.getItem("fenix:last-view:v1:live")).not.toContain(
    '"result_id"',
  );
});

it("shows the open subtotal separately from official scores and pins detail", async () => {
  const row: LiveResult = {
    production: "p1",
    line: "AV31",
    machine: 7,
    start: "2026-11-24T14:00:00",
    cutoff: "2026-11-24T15:00:00",
    state: "complete",
    reason: null,
    result_id: "result",
    total_penalty: 86.08,
    normalized_score: 0,
    classification: "GOOD",
    contributions: {
      MIA: 0.75,
      Critico: 0,
      Grave: 50,
      Mayor: 30,
      Menor: 0,
      Leve: 5.33,
      DAR: 0,
      ZC: 0,
    },
  };
  vi.spyOn(api, "getLiveArchive").mockRejectedValue(new Error("unavailable"));
  vi.spyOn(api, "getLiveScores").mockResolvedValue({
    publication_id: "publication",
    published_at: "2026-11-24T14:01:00Z",
    stale: false,
    mia_provisional: true,
    active_productions: [
      {
        line: "AV31",
        machine: 7,
        state: "active",
        production: "p2",
        model: "1048-A",
        start: row.cutoff,
      },
      {
        line: "AV31",
        machine: 8,
        state: "active",
        production: "p3",
        model: "2019-B",
        start: row.cutoff,
      },
    ],
    hours: [
      { start: row.start, end: row.cutoff!, state: "closed", results: [row] },
      {
        start: row.cutoff!,
        end: "2026-11-24T16:00:00",
        state: "open",
        results: [
          { ...row, total_penalty: 999 },
          {
            ...row,
            start: row.cutoff!,
            cutoff: "2026-11-24T15:10:00",
            state: "partial",
            result_id: "open-result",
            total_penalty: null,
            normalized_score: null,
            classification: null,
            partial_subtotal: 7.25,
            contributions: { MIA: 7.25, ZC: 0 },
          },
        ],
      },
    ],
  });
  const detail = vi.spyOn(api, "getLiveDetail").mockResolvedValue({
    quality_score_components: [{ componente: "mia", contribucion: 0 }],
  });
  render(<LiveView />);
  const result = await screen.findByRole("button", {
    name: /AV31A.*15:00.*86,08.*Bueno/,
  });
  expect(
    screen.getByRole("heading", { name: /AV31A.*Modelo 1048-A/ }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("heading", { name: /AV31B.*Modelo 2019-B/ }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("heading", { name: /AV32A.*Sin producción activa/ }),
  ).toBeInTheDocument();
  expect(
    screen.getAllByRole("img", { name: /Evolución horaria/ }),
  ).toHaveLength(7);
  expect(screen.queryByText("Evolución por turnos")).not.toBeInTheDocument();
  expect(screen.queryByText(/Media horaria ponderada/)).not.toBeInTheDocument();
  const charts = screen.getAllByRole("img", {
    name: /Tendencia provisional|Evolución horaria/,
  });
  expect(charts).toHaveLength(14);
  expect(
    charts.every((chart) => chart.getAttribute("viewBox")?.endsWith(" 260")),
  ).toBe(true);
  expect(screen.getAllByText("Actual")).toHaveLength(7);
  expect(screen.getAllByText("Histórico acumulado no disponible")).toHaveLength(
    7,
  );
  expect(document.querySelectorAll("circle[data-result]")).toHaveLength(2);
  expect(
    document.querySelector('circle[data-result="open-result"]'),
  ).toHaveAttribute("data-state", "partial");
  expect(screen.getAllByText("En curso")).toHaveLength(6);
  expect(screen.queryByText(/999/)).not.toBeInTheDocument();
  const table = screen.getByRole("table", {
    name: "Desglose horario de AV31A",
  });
  const openRow = within(table).getByRole("row", { name: /En curso · 15:10/ });
  expect(within(openRow).getByText("Subtotal provisional")).toBeInTheDocument();
  expect(
    within(openRow).getByRole("cell", { name: /7,25 Subtotal/ }),
  ).toBeInTheDocument();
  expect(
    within(openRow).getByRole("button", { name: /Detalle MIA.*7,25/ }),
  ).toBeInTheDocument();
  expect(
    within(openRow).queryByRole("button", { name: /Ver desglose/ }),
  ).not.toBeInTheDocument();
  expect(
    within(table)
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent),
  ).toEqual([
    "Hora",
    "MIA",
    "Crít.",
    "Grav.",
    "May.",
    "Men.",
    "Lev.",
    "DAR",
    "ZC",
    "Total",
  ]);
  expect(
    within(table).getByRole("button", { name: /Detalle Crít.*0/ }),
  ).toBeInTheDocument();
  const grave = within(table).getByRole("button", { name: /Detalle Grav.*50/ });
  expect(detail).not.toHaveBeenCalled();
  fireEvent.click(grave);
  expect(await screen.findByText(/Score normalizado 0/)).toBeInTheDocument();
  expect(detail).toHaveBeenCalledWith(
    "publication",
    "result",
    expect.any(AbortSignal),
  );
  expect(result).toHaveAttribute("aria-pressed", "true");
  vi.restoreAllMocks();
});

it("shows the selected handover close without presenting partial components as a total", async () => {
  const old: LiveResult = {
    production: "fenix:old",
    line: "AV32",
    machine: 10,
    start: "2026-11-24T14:00:00",
    cutoff: "2026-11-24T14:20:00",
    state: "partial",
    reason: "MIA_REFERENCE_PENDING",
    result_id: "p1",
    total_penalty: null,
    normalized_score: null,
    classification: null,
    partial_subtotal: 4,
    model: "2939/577",
    component_states: { ZC: "NOT_APPLICABLE", MIA: "WAITING_DEPENDENCY" },
    contributions: { Grave: 4 },
  };
  const incoming: LiveResult = {
    ...old,
    production: "fenix:new",
    start: "2026-11-24T14:20:00",
    cutoff: "2026-11-24T15:00:00",
    state: "complete",
    reason: null,
    result_id: "p2",
    total_penalty: 2,
    component_states: {},
    contributions: { MIA: 2 },
  };
  vi.spyOn(api, "getLiveArchive").mockRejectedValue(new Error("unavailable"));
  vi.spyOn(api, "getLiveScores").mockResolvedValue({
    publication_id: "publication",
    published_at: "2026-11-24T15:00:00Z",
    stale: false,
    mia_provisional: true,
    hours: [
      {
        start: "2026-11-24T13:00:00",
        end: old.start,
        state: "before_t0",
        results: [],
      },
      {
        start: old.start,
        end: incoming.cutoff!,
        state: "closed",
        results: [old],
      },
      {
        start: incoming.cutoff!,
        end: "2026-11-24T16:00:00",
        state: "closed",
        results: [
          {
            ...incoming,
            state: "pending",
            result_id: null,
            total_penalty: null,
            contributions: {},
          },
        ],
      },
      {
        start: "2026-11-24T16:00:00",
        end: "2026-11-24T17:00:00",
        state: "open",
        results: [],
      },
    ],
  });
  render(<LiveView />);
  const table = await screen.findByRole("table", {
    name: "Desglose horario de AV32B",
  });
  expect(
    within(table).getAllByRole("rowheader", { name: /^15:00/ }),
  ).toHaveLength(1);
  expect(
    within(table).getByRole("rowheader", { name: /^15:00/ }),
  ).toHaveAttribute(
    "title",
    expect.stringContaining("2939/577 · fenix:old · 14:00–14:20"),
  );
  expect(within(table).getByText("N/A")).toBeInTheDocument();
  expect(
    within(table).getByRole("button", { name: /Detalle Grav./ }),
  ).toHaveTextContent("4");
  expect(
    within(table).queryByRole("button", { name: /Ver desglose/ }),
  ).not.toBeInTheDocument();
  for (const state of ["Anterior a T0", "Parcial", "Pendiente", "En curso"]) {
    expect(within(table).getByText(state)).toBeInTheDocument();
  }
  const other = screen.getByRole("table", {
    name: "Desglose horario de AV32A",
  });
  expect(within(other).getAllByText("Sin producción")).toHaveLength(2);
  vi.restoreAllMocks();
});

it("shows the archived shift and opens the original score on its Gold publication", async () => {
  vi.useFakeTimers();
  const result: LiveResult = {
    production: "fenix:series",
    line: "AV21",
    machine: 4,
    model: "model-A",
    start: "2026-11-24T10:20:00",
    cutoff: "2026-11-24T11:00:00",
    state: "complete",
    reason: null,
    result_id: "archived-result",
    detail_revision: "archived-revision",
    total_penalty: 5,
    normalized_score: 1,
    classification: "good",
    contributions: { MIA: 5 },
  };
  const page = {
    t0: result.start,
    eligible_until: "2026-11-24T14:00:00",
    publication: "archived-publication",
    next_before: null,
    shifts: [
      {
        start: "2026-11-24T06:00:00",
        end: "2026-11-24T14:00:00",
        name: "Manana",
        partial_t0: true,
        accruing: false,
        hours: [
          {
            start: "2026-11-24T10:00:00",
            end: result.cutoff!,
            state: "closed",
            results: [result],
          },
        ],
      },
    ],
  };
  const archive = vi.spyOn(api, "getLiveArchive").mockResolvedValue(page);
  const detail = vi
    .spyOn(api, "getArchiveDetail")
    .mockResolvedValue({ configuration: { version: "official" } });
  await act(async () => {
    render(<LiveView historyOnly />);
  });
  const graph = screen.getAllByRole("img", {
    name: "Tendencia provisional por turno",
  });
  expect(graph).toHaveLength(7);
  const shifts = screen.getAllByRole("button", { name: /24\/11 · Mañana/ });
  fireEvent.click(shifts[0]);
  expect(screen.getByText(/11:00 · model-A · Completo/)).toBeInTheDocument();
  const table = screen.getByRole("table", {
    name: "Scores horarios oficiales del turno",
  });
  await act(async () => {
    fireEvent.click(within(table).getByRole("button", { name: "5" }));
  });
  expect(
    screen.queryByText("Información técnica avanzada"),
  ).not.toBeInTheDocument();
  const panel = screen
    .getByText("Rendimiento ZC · Pendiente")
    .closest("details")!;
  panel.open = true;
  expect(detail).toHaveBeenCalledWith(
    "archived-publication",
    "archived-result",
  );
  archive.mockResolvedValue({ ...page, publication: "new-archive" });
  const poll = () =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(300_000);
    });
  await poll();
  expect(detail).toHaveBeenCalledTimes(1);
  expect(
    screen.getByText("Rendimiento ZC · Pendiente").closest("details"),
  ).toBe(panel);
  expect(panel.open).toBe(true);
  archive.mockResolvedValue({
    ...page,
    publication: "rolled-archive",
    shifts: [],
  });
  await poll();
  expect(screen.getByText(/turno seleccionado ya no está/)).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Cerrar detalle" }),
  ).toBeInTheDocument();
});

it("keeps the selected detail and disclosure while polling, ignores obsolete replies and marks a withdrawal", async () => {
  vi.useFakeTimers();
  const row: LiveResult = {
    production: "p1",
    line: "AV21",
    machine: 4,
    start: "2026-11-24T14:00:00",
    cutoff: "2026-11-24T15:00:00",
    state: "complete",
    reason: null,
    result_id: "result",
    detail_revision: "unchanged",
    total_penalty: 12,
    normalized_score: 2,
    classification: "good",
    contributions: { MIA: 12 },
  };
  const view = (publication: string, result: LiveResult | null) => ({
    publication_id: publication,
    published_at: "2026-11-24T15:01:00Z",
    stale: false,
    mia_provisional: true,
    hours: [
      {
        start: row.start,
        end: row.cutoff!,
        state: "closed",
        results: result ? [result] : [],
      },
    ],
  });
  vi.spyOn(api, "getLiveArchive").mockRejectedValue(new Error("unavailable"));
  vi.spyOn(api, "getLiveScores")
    .mockResolvedValueOnce(view("original", row))
    .mockResolvedValueOnce(view("same", { ...row }))
    .mockResolvedValueOnce(
      view("obsolete", { ...row, detail_revision: "second" }),
    )
    .mockResolvedValueOnce(view("latest", { ...row, detail_revision: "third" }))
    .mockResolvedValueOnce(view("withdrawn", null))
    .mockResolvedValue({ ...view("outside", null), hours: [] });
  const mia = (name: string) => ({
    mia_score_details: [
      { codigo_defecto: "999", rechazos: 0, contribucion: 0 },
      {
        defect_code: 15,
        defect_label: name,
        defect_label_confirmed: true,
        rechazos: 2,
        contribucion: 12,
      },
    ],
  });
  let obsolete!: (data: ReturnType<typeof mia>) => void;
  let latest!: (data: ReturnType<typeof mia>) => void;
  const call = vi
    .spyOn(api, "getLiveDetail")
    .mockResolvedValueOnce(mia("Nombre original"))
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          obsolete = resolve;
        }),
    )
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          latest = resolve;
        }),
    );
  await act(async () => {
    render(<LiveView />);
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /Detalle MIA.*12/ }));
  });
  const table = screen.getByRole("table", { name: "Detalle MIA" });
  const disclosure = table.closest("details")!;
  expect(disclosure.open).toBe(true);
  expect(within(table).getAllByRole("row")[1]).toHaveTextContent(
    "Nombre original",
  );
  expect(within(table).getByRole("cell", { name: "999" })).toBeInTheDocument();
  const scroll = table.parentElement!;
  scroll.scrollLeft = 70;
  const poll = () =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
  await poll();
  expect(call).toHaveBeenCalledTimes(1);
  await poll();
  expect(screen.getByText(/Actualizando el detalle/)).toBeInTheDocument();
  expect(within(table).getByText(/Nombre original/)).toBeInTheDocument();
  await poll();
  await act(async () => latest(mia("Nombre confirmado")));
  await act(async () => obsolete(mia("Nombre obsoleto")));
  expect(call).toHaveBeenCalledTimes(3);
  expect(screen.getByRole("table", { name: "Detalle MIA" })).toBe(table);
  expect(disclosure.open).toBe(true);
  expect(scroll.scrollLeft).toBe(70);
  expect(within(table).getByText(/Nombre confirmado/)).toBeInTheDocument();
  expect(screen.queryByText(/Nombre obsoleto/)).not.toBeInTheDocument();
  await poll();
  expect(screen.getByText(/ha sido retirado/)).toBeInTheDocument();
  expect(
    screen.queryByRole("table", { name: "Detalle MIA" }),
  ).not.toBeInTheDocument();
  await poll();
  expect(screen.getByText(/ha salido de la ventana Live/)).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Cerrar detalle" }),
  ).toBeInTheDocument();
});

it.each(["220 - Claro", "0220:Claro"])(
  "keeps independent details with AQL label %s",
  async (defectLabel) => {
    vi.useFakeTimers();
    const a: LiveResult = {
      production: "production-A",
      line: "AV31",
      machine: 7,
      start: "2026-11-24T08:00:00",
      cutoff: "2026-11-24T09:00:00",
      state: "complete",
      reason: null,
      result_id: "result-A",
      detail_revision: "rev-A",
      total_penalty: 30,
      normalized_score: 3,
      classification: "good",
      contributions: { Mayor: 30, MIA: 0 },
    };
    const b: LiveResult = {
      ...a,
      production: "production-B",
      machine: 8,
      result_id: "result-B",
      detail_revision: "rev-B",
      total_penalty: 18,
    };
    const live = {
      publication_id: "first",
      published_at: "2026-11-24T09:00:00Z",
      stale: false,
      mia_provisional: false,
      hours: [
        { start: a.start, end: a.cutoff!, state: "closed", results: [a, b] },
      ],
    };
    const archive = vi
      .spyOn(api, "getLiveArchive")
      .mockRejectedValue(new Error("offline"));
    vi.spyOn(api, "getLiveScores")
      .mockResolvedValueOnce(live)
      .mockResolvedValue({ ...live, publication_id: "refresh" });
    const detail = vi
      .spyOn(api, "getLiveDetail")
      .mockImplementation(async (_, id) => ({
        mia_score_details: [
          {
            defect_code: 11,
            defect_label: id === "result-A" ? "MIA A" : "MIA B",
            defect_label_confirmed: true,
          },
        ],
        aql_score_details: [
          {
            categoria: "Mayor",
            defect_code: 220,
            defect_label: defectLabel,
            defect_label_confirmed: true,
          },
        ],
      }));
    await act(async () => {
      render(<LiveView />);
    });
    expect(archive).toHaveBeenCalledWith(null, expect.any(AbortSignal), 21);
    const positionA = within(screen.getByRole("region", { name: "AV31A" }));
    const positionB = within(screen.getByRole("region", { name: "AV31B" }));
    await act(async () => {
      fireEvent.click(positionA.getByRole("button", { name: /Detalle May/ }));
      fireEvent.click(positionB.getByRole("button", { name: /Detalle MIA/ }));
    });
    const aql = within(positionA.getByRole("table", { name: "Detalle AQL" }));
    expect(aql.getByRole("cell", { name: "Claro" })).toBeInTheDocument();
    expect(aql.getByRole("cell", { name: "220" })).toBeInTheDocument();
    const mia = within(positionB.getByRole("table", { name: "Detalle MIA" }));
    expect(mia.getByRole("cell", { name: "MIA B" })).toBeInTheDocument();
    expect(mia.getByRole("cell", { name: "11" })).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(detail).toHaveBeenCalledTimes(2);
    fireEvent.click(positionA.getByRole("button", { name: "Cerrar detalle" }));
    expect(
      positionB.getByRole("button", { name: "Cerrar detalle" }),
    ).toBeInTheDocument();
  },
);

it("marks actual ZC and ZF hours without scores and hides a change outside Live", async () => {
  const live = {
    publication_id: "handover",
    published_at: "2026-11-24T09:55:00Z",
    stale: false,
    mia_provisional: false,
    hours: [
      {
        start: "2026-11-24T08:00:00",
        end: "2026-11-24T09:00:00",
        state: "closed",
        results: [],
      },
      {
        start: "2026-11-24T09:00:00",
        end: "2026-11-24T10:00:00",
        state: "open",
        results: [],
      },
    ],
    production_changes: [
      {
        line: "AV32",
        machine: 9,
        zone: "ZC" as const,
        kind: "model" as const,
        at: "2026-11-24T08:08:42",
      },
      {
        line: "AV32",
        machine: 9,
        zone: "ZF" as const,
        kind: "model" as const,
        at: "2026-11-24T09:14:00",
      },
      {
        line: "AV32",
        machine: 10,
        zone: "ZF" as const,
        kind: "production" as const,
        at: "2026-11-24T07:50:00",
      },
    ],
  };
  vi.spyOn(api, "getLiveArchive").mockRejectedValue(new Error("offline"));
  vi.spyOn(api, "getLiveScores").mockResolvedValue(live);
  await act(async () => {
    render(<LiveView />);
  });
  const a = within(screen.getByRole("region", { name: "AV32A" }));
  const b = within(screen.getByRole("region", { name: "AV32B" }));
  expect(
    a.getByRole("heading", { name: /cambio modelo 09:14/ }),
  ).toBeInTheDocument();
  const rows = within(
    a.getByRole("table", { name: "Desglose horario de AV32A" }),
  ).getAllByRole("row");
  expect(rows[1]).toHaveClass("bg-[#fff4cb]");
  expect(rows[2]).toHaveClass("bg-[#fff4cb]");
  expect(rows[1]).toHaveAttribute(
    "title",
    "ZC (cambio modelo 08:08) · Sin datos publicados",
  );
  expect(rows[2]).toHaveAttribute("title", "ZF (cambio modelo 09:14)");
  expect(b.queryByText(/cambio producción/)).not.toBeInTheDocument();
});

it("fetches a Live detail on demand and hides it on denied access", async () => {
  vi.useFakeTimers();
  const result: LiveResult = {
    production: "p1",
    line: "AV21",
    machine: 4,
    start: "2026-11-24T14:00:00",
    cutoff: "2026-11-24T15:00:00",
    state: "complete",
    reason: null,
    result_id: "result",
    detail_revision: "v1",
    total_penalty: 50,
    normalized_score: 10,
    classification: "bad",
    contributions: { MIA: 50 },
  };
  const view = {
    publication_id: "publication",
    published_at: "2026-11-24T15:01:00Z",
    stale: false,
    mia_provisional: false,
    hours: [
      {
        start: result.start,
        end: result.cutoff!,
        state: "closed",
        results: [result],
      },
    ],
  };
  vi.spyOn(api, "getLiveArchive").mockRejectedValue(new Error("offline"));
  vi.spyOn(api, "getLiveScores").mockResolvedValue(view);
  const detail = vi.spyOn(api, "getLiveDetail").mockResolvedValueOnce({
    mia_score_details: [
      { defect_code: 220, defect_label: "Claro", defect_label_confirmed: true },
    ],
  });

  await act(async () => {
    render(<LiveView />);
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(100);
  });
  expect(detail).not.toHaveBeenCalled();
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /Detalle MIA.*50/ }));
  });
  expect(screen.getByRole("table", { name: "Detalle MIA" })).toHaveTextContent(
    "Claro",
  );
  expect(detail).toHaveBeenCalledTimes(1);

  vi.mocked(api.getLiveScores).mockRejectedValue(
    new ApiRequestError("denied", 403),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_000);
  });
  expect(
    screen.queryByRole("table", { name: "Detalle MIA" }),
  ).not.toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Gold Live no disponible",
  );
});

it("renders confirmed scores before SSE and reconciles the first publication once", async () => {
  vi.useFakeTimers();
  class Stream extends EventTarget {
    static current: Stream;
    onmessage?: (message: MessageEvent) => void;
    close = vi.fn();
    constructor() {
      super();
      Stream.current = this;
    }
    send(id: string) {
      this.onmessage?.(
        new MessageEvent("message", {
          data: JSON.stringify({ live: id, publication_id: id }),
        }),
      );
    }
  }
  vi.stubGlobal("EventSource", Stream);
  vi.spyOn(api, "getLiveArchive").mockRejectedValue(new Error("offline"));
  const read = vi.spyOn(api, "getLiveScores").mockResolvedValue({
    publication_id: "current",
    published_at: "2026-11-24T15:00:00Z",
    stale: false,
    mia_provisional: false,
    hours: [
      {
        start: "2026-11-24T14:00:00",
        end: "2026-11-24T15:00:00",
        state: "closed",
        results: [],
      },
    ],
  });
  const start = Date.now();
  await act(async () => {
    render(<LiveView />);
  });
  expect(read).toHaveBeenCalledOnce();
  expect(Date.now() - start).toBe(0);
  await act(async () => Stream.current.send("current"));
  expect(read).toHaveBeenCalledOnce();
  await act(async () => Stream.current.send("new"));
  expect(read).toHaveBeenCalledTimes(2);
});
