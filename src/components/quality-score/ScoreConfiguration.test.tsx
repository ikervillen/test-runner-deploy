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
  expect(await screen.findByText("hash-Gold-verificado")).toBeInTheDocument();
  expect(screen.getByLabelText("MIA por defecto")).toHaveValue(7.25);
  expect(screen.getAllByRole("spinbutton")).toHaveLength(1);
  expect(screen.getByText(/"fixed": 0.05/)).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Confirmar activación desde el corte" }),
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
  fireEvent.change(screen.getByLabelText("Corte futuro en hora de planta"), {
    target: { value: "2026-12-02T12:00" },
  });
  fireEvent.change(screen.getByLabelText("Motivo de auditoría"), {
    target: { value: "Ajuste autorizado" },
  });
  fireEvent.click(
    screen.getByRole("button", { name: "Confirmar activación desde el corte" }),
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
