import {
  cleanup,
  fireEvent,
  render,
  screen,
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
};
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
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
  fireEvent.change(screen.getByLabelText("Desde"), {
    target: { value: "2026-12-01T18:00" },
  });
  fireEvent.change(screen.getByLabelText("Línea"), {
    target: { value: "AV31" },
  });
  fireEvent.change(screen.getByLabelText("Posición"), {
    target: { value: "7" },
  });
  fireEvent.change(screen.getByLabelText("Código de modelo"), {
    target: { value: "2042/477" },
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
      model: "2042/477",
      production: null,
    },
    { "weights.mia_defect": 8 },
    null,
    0,
  );
  fireEvent.click(
    screen.getByRole("button", { name: "Restablecer valores vigentes" }),
  );
  expect(weight).toHaveValue(7.25);
  expect(screen.getByLabelText("Posición")).toHaveValue("7");
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
});
