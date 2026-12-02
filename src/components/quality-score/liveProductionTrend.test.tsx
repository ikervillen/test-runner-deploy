import { act, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "@/services/api";
import type { LiveArchive, LiveResult, LiveScores } from "@/services/api";
import { LiveView } from "./LiveView";
import { productionPoints } from "./liveProductionTrend";

const t = (time: string) => `2026-12-02T${time}:00`;
const row = (
  id: string,
  model: string,
  from: string,
  to: string,
  value: number,
  machine = 7,
): LiveResult => ({
  result_id: `${id}-${from}-${machine}`,
  production: id,
  model,
  line: "AV31",
  machine,
  start: t(from),
  cutoff: t(to),
  total_penalty: value,
  normalized_score: value,
  classification: "good",
  reason: null,
  state: "complete",
  contributions: {},
});
const hour = (
  from: string,
  to: string,
  results: LiveResult[] = [],
  state = "closed",
) => ({ start: t(from), end: t(to), state, results });
const active = {
  line: "AV31",
  machine: 7,
  state: "active",
  production: "new",
  model: "X",
  start: t("07:30"),
} as const;
const archived: LiveArchive = {
  t0: t("00:00"),
  eligible_until: t("11:00"),
  publication: "pin",
  next_before: null,
  shifts: [
    {
      start: t("06:00"),
      end: t("14:00"),
      name: "Manana",
      partial_t0: false,
      accruing: true,
      hours: [
        hour("07:00", "08:00", [row("new", "X", "07:00", "08:00", 999)]),
        hour("08:00", "09:00", [
          row("old", "X", "08:00", "09:00", 100),
          row("new", "X", "08:00", "08:30", 10),
          row("new", "Y", "08:00", "09:00", 200),
          row("new", "X", "08:00", "09:00", 300, 8),
        ]),
        hour("09:00", "10:00", [row("new", "X", "09:00", "10:00", 999)]),
      ],
    },
  ],
};

afterEach(() => {
  vi.restoreAllMocks();
  sessionStorage.clear();
});

it("weights only the active production, position and model, with the Live hour taking precedence", () => {
  const hours = [
    hour("09:00", "10:00", [row("new", "X", "09:00", "10:00", 40)]),
  ];
  expect(
    productionPoints(archived, hours, active).map((point) => point.value),
  ).toEqual([30]);
  expect(
    productionPoints(archived, [hour("09:00", "10:00")], active)[0].value,
  ).toBe(10);
  expect(
    productionPoints(archived, hours, {
      ...active,
      production: "next",
      start: t("10:00"),
    })[0].value,
  ).toBeNull();
  expect(productionPoints(archived, hours)).toEqual([]);
});

it("keeps all eight Live hours, distinguishing gaps and certified handovers without joining separate series", async () => {
  const hours = [
    hour("07:00", "08:00", [row("old", "Y", "07:00", "08:00", 20)]),
    hour("08:00", "09:00", [row("old", "Y", "08:00", "09:00", 24)]),
    hour("09:00", "10:00", [row("new", "X", "09:00", "10:00", 8)]),
    hour("10:00", "11:00"),
    hour("11:00", "12:00", [row("new", "X", "11:00", "11:30", 6)]),
    hour("12:00", "13:00", [row("new", "X", "12:00", "13:00", 5)]),
    hour("13:00", "14:00", [row("new", "X", "13:00", "14:00", 4)]),
    hour("14:00", "15:00", [row("new", "X", "14:00", "15:00", 99)], "open"),
  ];
  const view: LiveScores = {
    publication_id: "live",
    published_at: t("14:04"),
    stale: false,
    mia_provisional: false,
    hours,
    active_productions: [active],
    production_changes: [
      {
        line: "AV31",
        machine: 7,
        at: t("09:00"),
        zone: "ZF",
        kind: "production",
      },
    ],
  };
  vi.spyOn(api, "getLiveScores").mockResolvedValue(view);
  vi.spyOn(api, "getLiveArchive").mockResolvedValue(archived);
  await act(async () => {
    render(<LiveView />);
  });
  const a = within(screen.getByRole("region", { name: "AV31A" }));
  const chart = a.getByRole("img", { name: /Evoluci.n horaria/ });
  expect(chart.querySelectorAll("rect")).toHaveLength(8);
  expect(chart.querySelectorAll("circle[data-result]")).toHaveLength(6);
  expect(chart.querySelectorAll('line[stroke-width="2.3"]')).toHaveLength(2);
  expect(chart.querySelector('rect[fill="#fff8dc"]')).toHaveTextContent(
    "Sin datos publicados",
  );
  expect(chart.querySelector('rect[fill="#ffec9f"]')).toHaveTextContent(
    "ZF (cambio producción 09:00)",
  );
  expect(
    a.getByRole("heading", { name: /cambio producci.n 09:00/ }),
  ).toHaveTextContent("09:00");
});

it("fetches a previous archive page only when the accredited production predates the first page", async () => {
  const day = "2026-12-01T22:00:00";
  const previous = {
    ...archived,
    shifts: [],
    next_before: "2026-12-01T14:00:00",
  };
  const page = { ...archived, t0: "2026-11-24T10:20:00", next_before: day };
  const load = vi
    .spyOn(api, "getLiveArchive")
    .mockResolvedValueOnce(page)
    .mockResolvedValue(previous);
  vi.spyOn(api, "getLiveScores").mockResolvedValue({
    publication_id: "live",
    published_at: t("14:00"),
    stale: false,
    mia_provisional: false,
    hours: [],
    active_productions: [{ ...active, start: "2026-12-01T19:00:00" }],
  });
  await act(async () => {
    render(<LiveView />);
  });
  expect(load).toHaveBeenCalledTimes(2);
  expect(load).toHaveBeenLastCalledWith(
    day,
    expect.any(AbortSignal),
    21,
    "pin",
  );
});
