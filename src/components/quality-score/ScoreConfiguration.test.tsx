import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "@/services/api";
import App from "@/App";
import { ScoreConfiguration } from "./ScoreConfiguration";

const policy = {
  head: null,
  effective: {
    config_id: "hash-Gold-verificado",
    publication_id: "publicacion-Gold",
    cutoff: "2026-12-02T10:20:00",
  },
  score: { weights: { mia_defect: 7.25 }, aql: { fixed: 0.05 } },
  editable: ["weights.mia_defect"],
  events: [],
  can_activate: false,
  next_hour: "2026-12-02T12:00",
  history_until: "2026-12-01T22:00",
  history_from: "2026-11-24T10:00",
};
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

it("keeps the active tab in the URL through remount and browser history", async () => {
  const live = vi
    .spyOn(api, "getLiveScores")
    .mockRejectedValue(new Error("offline"));
  const archive = vi
    .spyOn(api, "getLiveArchive")
    .mockRejectedValue(new Error("offline"));
  const bounds = vi
    .spyOn(api, "getHistoryBounds")
    .mockRejectedValue(new Error("offline"));
  const analysis = vi.spyOn(api, "getHistoryAnalysis");
  const config = vi.spyOn(api, "getScorePolicy").mockResolvedValue(policy);
  window.history.replaceState(null, "", "/?tab=configuration&plant=aiala");
  const first = render(<App />);
  const tab = (name: string) => screen.getByRole("button", { name });
  expect(tab("Configuración")).toHaveClass(
    "font-bold",
    "border-[#176647]",
    "text-[#176647]",
  );
  await screen.findByTitle("hash-Gold-verificado");
  fireEvent.click(tab("Configuración"));
  expect(config).toHaveBeenCalledTimes(1);
  expect(live).not.toHaveBeenCalled();
  expect(archive).not.toHaveBeenCalled();
  fireEvent.click(tab("Histórico"));
  expect(window.location.search).toBe("?tab=history&plant=aiala");
  await waitFor(() => expect(bounds).toHaveBeenCalledTimes(1));
  expect(archive).not.toHaveBeenCalled();
  expect(analysis).not.toHaveBeenCalled();
  first.unmount();
  render(<App />);
  expect(tab("Histórico")).toHaveAttribute("aria-pressed", "true");
  window.history.back();
  await waitFor(() =>
    expect(tab("Configuración")).toHaveAttribute("aria-pressed", "true"),
  );
  window.history.forward();
  await waitFor(() =>
    expect(tab("Histórico")).toHaveAttribute("aria-pressed", "true"),
  );
});
it("adds the third tab and shows only accredited values with activation disabled for a viewer", async () => {
  vi.spyOn(api, "getLiveScores").mockRejectedValue(new Error("offline"));
  vi.spyOn(api, "getLiveArchive").mockRejectedValue(new Error("offline"));
  vi.spyOn(api, "getScorePolicy").mockResolvedValue(policy);
  render(<App />);
  const nav = within(
    screen.getByRole("navigation", { name: "Consulta de calidad" }),
  );
  expect(nav.getAllByRole("button")).toHaveLength(3);
  fireEvent.click(nav.getByRole("button", { name: "Configuración" }));
  expect(await screen.findByTitle("hash-Gold-verificado")).toBeInTheDocument();
  expect(screen.getByLabelText("MIA por defecto")).toHaveValue(7.25);
  expect(screen.getAllByRole("spinbutton")).toHaveLength(1);
  expect(screen.queryByText(/Configuración completa/)).not.toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Revisar activación" }),
  ).toBeDisabled();
});

it("requires a cut and audit reason for explicit activation with the read configuration pin", async () => {
  vi.spyOn(api, "getScorePolicy").mockResolvedValue({
    ...policy,
    can_activate: true,
  });
  const activate = vi.spyOn(api, "activateScorePolicy").mockResolvedValue({
    event: {
      id: "event",
      base: "hash-Gold-verificado",
      config_id: "candidato",
      effective_from: "2026-12-02T12:00",
    },
  });
  render(<ScoreConfiguration />);
  const weight = await screen.findByLabelText("MIA por defecto");
  fireEvent.change(weight, { target: { value: "2.5" } });
  expect(screen.getByText("Modificado")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Motivo de la modificación"), {
    target: { value: "Ajuste autorizado" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Revisar activación" }));
  const summary = await screen.findByRole("region", {
    name: "Resumen de activación",
  });
  expect(summary).toHaveTextContent("7,25 → 2,5");
  expect(activate).not.toHaveBeenCalled();
  fireEvent.click(
    within(summary).getByRole("button", { name: "Confirmar activación" }),
  );
  expect(await screen.findByText(/Cambio programado/)).toBeInTheDocument();
  expect(activate).toHaveBeenCalledWith({
    base: "hash-Gold-verificado",
    changes: { "weights.mia_defect": 2.5 },
    effective_from: "2026-12-02T12:00",
    head: null,
    reason: "Ajuste autorizado",
    restore: null,
  });
});

it("runs filtered historical simulations on demand and retains filters when restoring weights", async () => {
  vi.spyOn(api, "getScorePolicy").mockResolvedValue(policy);
  const run = vi.spyOn(api, "simulateScoreRange").mockResolvedValue({
    publication: "pin",
    complete: 1,
    incomplete: 1,
    unavailable: 0,
    through: "2026-12-01T22:00:00",
    next_start: null,
    next_offset: null,
    results: [
      {
        result_id: "result",
        hour: "2026-12-01T21:00:00",
        cutoff: "2026-12-01T21:00:00",
        line: "AV31",
        machine: 7,
        model: "2042/477",
        production: "production",
        official: {
          total_penalty: 30,
          normalized_score: 9,
          estado_interpretacion: "good",
        },
        simulated: {
          total_penalty: 60,
          normalized_score: 8,
          estado_interpretacion: "observed",
        },
      },
    ],
  });
  render(<ScoreConfiguration />);
  const weight = await screen.findByLabelText("MIA por defecto");
  fireEvent.change(weight, { target: { value: "8" } });
  fireEvent.change(screen.getByLabelText("Fecha de inicio"), {
    target: { value: "2026-12-01" },
  });
  fireEvent.change(screen.getByLabelText("Hora de inicio"), {
    target: { value: "18:00" },
  });
  fireEvent.change(screen.getByLabelText("Línea"), {
    target: { value: "AV31A" },
  });
  expect(run).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Simular intervalo" }));
  expect(
    await screen.findByRole("img", { name: /Penalización oficial y simulada/ }),
  ).toBeVisible();
  expect(screen.getByText("Distribución del semáforo")).toBeVisible();
  expect(run).toHaveBeenCalledWith(
    {
      start: "2026-12-01T18:00",
      end: "2026-12-01T22:00",
      line: "AV31",
      machine: 7,
      model: null,
      production: null,
      mode: "interval",
    },
    { "weights.mia_defect": 8 },
    null,
    0,
    null,
    expect.any(AbortSignal),
    { hours: 4, size: 16 },
  );
  fireEvent.click(
    screen.getByRole("button", { name: "Restablecer valores vigentes" }),
  );
  expect(weight).toHaveValue(7.25);
  expect(screen.getByLabelText("Línea")).toHaveValue("AV31A");
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
});

it("validates the endpoints and processes historical shortcuts through one publication", async () => {
  vi.spyOn(api, "getScorePolicy").mockResolvedValue(policy);
  const partial = {
    publication: "pin",
    complete: 0,
    incomplete: 1,
    unavailable: 0,
    results: [],
    through: "2026-11-30T02:00:00",
    next_start: "2026-11-30T02:00:00",
    next_offset: 0,
  };
  let finish: (
    value:
      | typeof partial
      | (Omit<typeof partial, "next_start" | "next_offset"> & {
          next_start: null;
          next_offset: null;
        }),
  ) => void = () => {};
  const waiting = new Promise<
    Awaited<ReturnType<typeof api.simulateScoreRange>>
  >((resolve) => {
    finish = resolve;
  });
  const run = vi
    .spyOn(api, "simulateScoreRange")
    .mockResolvedValueOnce({
      ...partial,
      incomplete: 0,
      through: "2026-11-29T22:00:00",
      next_start: "2026-11-29T22:00:00",
      batch_hours: 2,
    })
    .mockResolvedValueOnce(partial)
    .mockReturnValueOnce(waiting);
  render(<ScoreConfiguration />);
  const begin = await screen.findByLabelText("Fecha de inicio");
  fireEvent.change(begin, { target: { value: "2026-12-01" } });
  fireEvent.change(screen.getByLabelText("Hora de inicio"), {
    target: { value: "22:00" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Simular intervalo" }));
  expect(screen.getByRole("alert")).toHaveTextContent(
    "El inicio debe ser anterior al fin",
  );
  expect(run).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Último turno cerrado" }));
  expect(screen.getByLabelText("Hora de inicio")).toHaveValue("14:00");
  fireEvent.click(screen.getByRole("button", { name: "7 días" }));
  expect(begin).toHaveValue("2026-11-24");
  expect(screen.getByLabelText("Hora de inicio")).toHaveValue("22:00");
  fireEvent.click(screen.getByRole("button", { name: "2 días" }));
  expect(begin).toHaveValue("2026-11-29");
  fireEvent.click(screen.getByRole("button", { name: "Simular intervalo" }));
  await waitFor(() => expect(run).toHaveBeenCalledTimes(3));
  expect(run.mock.calls[1].slice(2, 5)).toEqual([
    "pin",
    0,
    "2026-11-29T22:00:00",
  ]);
  expect(run.mock.calls[1][6]).toEqual({ hours: 2, size: 16 });
  expect(run.mock.calls[2].slice(2, 5)).toEqual(["pin", 0, partial.next_start]);
  expect(screen.getByRole("progressbar")).toHaveAttribute("value", "4");
  finish({
    ...partial,
    through: policy.history_until,
    next_start: null,
    next_offset: null,
  });
  expect(await screen.findByText("Resumen de la comparativa")).toBeVisible();
});
