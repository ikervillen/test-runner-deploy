import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  ApiRequestError,
  type HistoryBounds,
  type SimulationProduction,
} from "@/services/api";
import {
  OfficialDetail,
  Overview,
  type OpenClosure,
} from "./HistoryAnalysisViews";
import {
  HistoryShifts,
  ProductionHistory,
  ProductionRanking,
} from "./HistoryProductionViews";
import {
  collectHistory,
  historyHorizon,
  loadHistoryCatalog,
  matches,
  shortProduction,
  type HistoryHorizon,
  type Closure,
  type Filters,
  type Granularity,
  type HistoryReport,
} from "./historyAnalysis";
import {
  clock,
  hourMs,
  localHour,
  positions,
  spanish,
} from "./simulationComparison";
import { HistoryMultiSelect } from "./HistoryMultiSelect";
import { subscribeLive } from "./liveEvents";

const views = [
  ["overview", "Visión general"],
  ["productions", "Por producciones"],
  ["shifts", "Por turnos"],
] as const;
type View = (typeof views)[number][0];
const valueFromUrl = (): View => {
  const view = new URLSearchParams(location.search).get("history_view");
  return view === "productions" || view === "shifts" ? view : "overview";
};
const roundHour = (stamp: string, round: (value: number) => number) =>
  round(clock(stamp) / hourMs) * hourMs;
const hours = Array.from(
  { length: 24 },
  (_, hour) => `${String(hour).padStart(2, "0")}:00`,
);
const field =
  "mt-1 block w-full rounded border border-[#afc3b9] bg-white px-2 py-2";
const button =
  "rounded bg-[#176647] px-4 py-2 font-semibold text-white disabled:opacity-50";
const outline =
  "rounded border border-[#becfc5] px-3 py-1.5 text-sm disabled:opacity-50";
const denied = (error: unknown) =>
  error instanceof ApiRequestError && [401, 403].includes(error.status);
const message = (error: unknown) =>
  error instanceof Error
    ? error.message
    : "Gold no pudo completar la consulta.";

export function OfficialHistory({ active = true }: { active?: boolean }) {
  const [view, setView] = useState(valueFromUrl);
  const [bounds, setBounds] = useState<HistoryBounds | null>(null);
  const [filters, setFilters] = useState<Filters>({
    start: "",
    end: "",
    positions: [],
    model: "",
    segments: [],
    productions: [],
  });
  const [report, setReport] = useState<HistoryReport | null>(null);
  const [production, setProduction] = useState<{
    id: string;
    report: HistoryReport;
  } | null>(null);
  const [detail, setDetail] = useState<{
    closure: Closure;
    component?: string;
  } | null>(null);
  const [scale, setScale] = useState<Granularity>("shift");
  const [horizon, setHorizon] = useState<HistoryHorizon | "custom">("7d");
  const [search, setSearch] = useState("");
  const [catalog, setCatalog] = useState<Awaited<
    ReturnType<typeof loadHistoryCatalog>
  > | null>(null);
  const [listing, setListing] = useState<{
    term: string;
    limit: number;
  } | null>(null);
  const [progress, setProgress] = useState("");
  const [busy, setBusy] = useState(false);
  const [finding, setFinding] = useState(false);
  const [error, setError] = useState("");
  const [stale, setStale] = useState(false);
  const request = useRef<AbortController | null>(null);
  const discovery = useRef<AbortController | null>(null);
  const revision = useRef(0);
  const archiveVersion = useRef<string>();
  const catalogRevision = useRef(-1);
  const boundsReady = useRef(false);

  const purge = useCallback(() => {
    request.current?.abort();
    discovery.current?.abort();
    setBounds(null);
    setReport(null);
    setProduction(null);
    setCatalog(null);
    setDetail(null);
    setListing(null);
    catalogRevision.current = -1;
    boundsReady.current = true;
    setFilters((current) => ({
      ...current,
      model: "",
      segments: [],
      productions: [],
    }));
    setError("La autorización de Gold ya no está disponible.");
  }, []);
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const events = new EventTarget();
    let seen = false;
    let refreshing = false;
    const refreshBounds = () => {
      if (refreshing) return;
      refreshing = true;
      void api
        .getHistoryBounds(controller.signal)
        .then(
          (result) => {
            if (controller.signal.aborted) return;
            const initial = !boundsReady.current;
            boundsReady.current = true;
            setBounds(result);
            if (initial) {
              const range = historyHorizon(result, "7d");
              if (range) setFilters((current) => ({ ...current, ...range }));
            }
          },
          (caught) => {
            if (controller.signal.aborted) return;
            if (denied(caught)) purge();
            else if (!boundsReady.current) setError(message(caught));
          },
        )
        .finally(() => {
          refreshing = false;
        });
    };
    const updated = (event: Event) => {
      const current = (event as CustomEvent<string | undefined>).detail;
      const changed = current
        ? !!archiveVersion.current && current !== archiveVersion.current
        : seen && !(event instanceof CustomEvent);
      if (current) archiveVersion.current = current;
      seen = true;
      if (changed) {
        revision.current++;
        setStale(true);
        refreshBounds();
      }
    };
    events.addEventListener("archive", updated);
    const stop = subscribeLive(events, () => {
      controller.abort();
      purge();
    });
    if (!boundsReady.current) refreshBounds();
    const restore = () => {
      if (new URLSearchParams(location.search).get("tab") !== "history") return;
      setView(valueFromUrl());
      setProduction(null);
      setDetail(null);
    };
    if (new URLSearchParams(location.search).get("tab") === "history")
      setView(valueFromUrl());
    addEventListener("popstate", restore);
    return () => {
      controller.abort();
      request.current?.abort();
      discovery.current?.abort();
      stop();
      removeEventListener("popstate", restore);
    };
  }, [active, purge]);

  function navigate(next: View) {
    if (next === view) return;
    const url = new URL(location.href);
    url.searchParams.set("history_view", next);
    history.pushState(null, "", url);
    setView(next);
    setProduction(null);
    setDetail(null);
  }
  function patch(changes: Partial<Filters>) {
    setFilters((current) => ({ ...current, ...changes }));
  }
  const low = bounds ? clock(bounds.t0.slice(0, 13) + ":00:00") : 0;
  const high = bounds ? clock(bounds.until) : 0;

  function quick(choice: HistoryHorizon) {
    if (!bounds) return;
    const range = historyHorizon(bounds, choice);
    if (!range) {
      setError("Ese horizonte queda fuera del histórico disponible.");
      return;
    }
    setError("");
    patch(range);
    setHorizon(choice);
  }

  async function find(show = false) {
    if (!active || busy || discovery.current) return;
    if (show) setListing({ term: search.trim().toLowerCase(), limit: 30 });
    if (catalog && catalogRevision.current === revision.current) return;
    const controller = new AbortController();
    const observed = revision.current;
    discovery.current = controller;
    setError("");
    setFinding(true);
    try {
      const result = await loadHistoryCatalog(controller.signal);
      if (!controller.signal.aborted) {
        catalogRevision.current = observed;
        setCatalog(result);
      }
    } catch (caught) {
      if (!controller.signal.aborted) {
        if (denied(caught)) purge();
        else setError(message(caught));
      }
    } finally {
      if (discovery.current === controller) {
        discovery.current = null;
        setFinding(false);
      }
    }
  }

  const known = useMemo(
    () =>
      new Map(
        (catalog?.productions ?? report?.productions ?? []).map((row) => [
          row.production,
          row,
        ]),
      ),
    [catalog, report],
  );

  function select(row: SimulationProduction) {
    const removing = filters.productions.includes(row.production);
    const ids = removing
      ? filters.productions.filter((id) => id !== row.production)
      : [...filters.productions, row.production];
    const starts = ids
      .map((id) => (id === row.production ? row : known.get(id)))
      .filter((item): item is SimulationProduction => !!item);
    const update: Partial<Filters> = { productions: ids };
    if (!removing && starts.length && bounds) {
      const start = Math.max(
        low,
        Math.min(...starts.map((item) => roundHour(item.start, Math.floor))),
      );
      const end = Math.min(
        high,
        Math.max(...starts.map((item) => roundHour(item.end, Math.ceil))),
      );
      if (end > start) {
        Object.assign(update, { start: localHour(start), end: localHour(end) });
        if (clock(filters.start) !== start || clock(filters.end) !== end)
          setHorizon("custom");
      }
    }
    patch(update);
  }

  async function queryHistory(id?: string) {
    if (!active || !bounds || request.current || (!id && discovery.current))
      return;
    let target = filters;
    if (id && report) {
      const meta = report.productions.find((item) => item.production === id);
      target = {
        ...report.filters,
        productions: [id],
        positions: [],
        model: "",
        segments: [],
      };
      if (meta)
        target = {
          ...target,
          start: localHour(Math.max(low, roundHour(meta.start, Math.floor))),
          end: localHour(Math.min(high, roundHour(meta.end, Math.ceil))),
        };
    }
    if (
      !target.start ||
      !target.end ||
      !Number.isFinite(clock(target.start)) ||
      !Number.isFinite(clock(target.end)) ||
      clock(target.start) % hourMs !== 0 ||
      clock(target.end) % hourMs !== 0 ||
      clock(target.start) < low ||
      clock(target.end) > high ||
      clock(target.start) >= clock(target.end)
    ) {
      setError(
        "Selecciona horas enteras desde T0 hasta el último cierre histórico disponible.",
      );
      return;
    }
    const controller = new AbortController();
    const before = revision.current;
    request.current = controller;
    setError("");
    setDetail(null);
    setBusy(true);
    setProgress(target.end);
    try {
      const data = await collectHistory(
        bounds,
        target,
        controller.signal,
        setProgress,
        id && report
          ? report
          : catalogRevision.current === before
            ? (catalog ?? undefined)
            : undefined,
        id,
      );
      if (controller.signal.aborted) return;
      if (id) setProduction({ id, report: data });
      else {
        setReport(data);
        setProduction(null);
        setStale(before !== revision.current);
        setCatalog({
          publication: data.publication,
          productions: data.productions,
        });
        catalogRevision.current = before;
      }
    } catch (caught) {
      if (!controller.signal.aborted) {
        if (denied(caught)) purge();
        else setError(message(caught));
      }
    } finally {
      request.current = null;
      setBusy(false);
      setProgress("");
    }
  }
  const open: OpenClosure = (closure, component) =>
    setDetail({ closure, component });
  const catalogRows = [...known.values()];
  const segments = [
    ...new Set(
      catalogRows.flatMap((row) => (row.segment ? [row.segment] : [])),
    ),
  ]
    .sort((a, b) => a.localeCompare(b, "es"))
    .map((value) => ({ value, label: value.replace(/_+/g, " ") }));
  const related = catalogRows.filter((row) =>
    matches(row, { ...filters, model: "", productions: [] }, row),
  );
  const models = [
    ...new Set(related.flatMap((row) => (row.model ? [row.model] : []))),
  ].sort();
  const candidates = listing
    ? related.filter(
        (row) =>
          matches(row, { ...filters, productions: [] }, row) &&
          (!listing.term ||
            row.production.toLowerCase().includes(listing.term) ||
            row.model?.toLowerCase().includes(listing.term)),
      )
    : [];
  function time(which: "start" | "end", day: string, hour: string) {
    setHorizon("custom");
    patch({ [which]: day ? `${day}T${hour || "00:00"}:00` : "" });
  }

  return (
    <main className="space-y-4 px-5 py-5 text-[#182c25]">
      <div>
        <h1 className="text-2xl font-semibold">Histórico de calidad</h1>
        {bounds ? (
          <p className="text-sm text-[#52645e]">
            Cierres oficiales de Gold · Desde {spanish(bounds.t0)} · Disponible
            hasta {spanish(bounds.until)}
          </p>
        ) : (
          !error && (
            <p role="status">Consultando la disponibilidad histórica…</p>
          )
        )}
      </div>
      {error && (
        <p
          role="alert"
          className="rounded border border-red-200 bg-red-50 p-2 text-sm text-red-800"
        >
          {error}
        </p>
      )}
      {bounds && (
        <form
          className="space-y-3 rounded border border-[#d6e1d9] bg-white p-4"
          onSubmit={(event) => {
            event.preventDefault();
            void queryHistory();
          }}
        >
          <fieldset
            disabled={busy || finding}
            className="grid gap-3 text-sm sm:grid-cols-2 lg:grid-cols-4"
          >
            {(["start", "end"] as const).map((which) => (
              <div key={which} className="grid grid-cols-2 gap-2 lg:col-span-2">
                <label>
                  {which === "start" ? "Fecha de inicio" : "Fecha de fin"}
                  <input
                    type="date"
                    lang="es-ES"
                    required
                    className={field}
                    value={filters[which].slice(0, 10)}
                    min={bounds.t0.slice(0, 10)}
                    max={bounds.until.slice(0, 10)}
                    onChange={(event) =>
                      time(
                        which,
                        event.target.value,
                        filters[which].slice(11, 16),
                      )
                    }
                  />
                </label>
                <label>
                  {which === "start" ? "Hora de inicio" : "Hora de fin"}
                  <select
                    className={field}
                    value={filters[which].slice(11, 16) || "00:00"}
                    onChange={(event) =>
                      time(
                        which,
                        filters[which].slice(0, 10),
                        event.target.value,
                      )
                    }
                  >
                    {hours.map((hour) => (
                      <option key={hour}>{hour}</option>
                    ))}
                  </select>
                </label>
              </div>
            ))}
            <HistoryMultiSelect
              name="Líneas"
              options={positions.map(([, , position]) => ({
                value: position,
                label: position,
              }))}
              selection={filters.positions}
              change={(positions) => patch({ positions })}
            />
            <label>
              Modelo de botella
              <input
                className={field}
                list="history-models"
                value={filters.model}
                placeholder="Todos"
                onChange={(event) => patch({ model: event.target.value })}
              />
              <datalist id="history-models">
                {models.map((model) => (
                  <option key={model} value={model} />
                ))}
              </datalist>
            </label>
            <HistoryMultiSelect
              name="Segmentos"
              options={segments}
              selection={filters.segments}
              loading={finding}
              change={(segments) => patch({ segments })}
              open={() => void find()}
            />
            <label>
              Producciones
              <input
                className={field}
                value={search}
                placeholder="Identificador o modelo"
                onChange={(event) => {
                  setSearch(event.target.value);
                  setListing(null);
                }}
              />
            </label>
          </fieldset>
          <div className="flex flex-wrap gap-2">
            {(
              [
                ["Ayer", "yesterday"],
                ["Últimas 24 h", "24h"],
                ["7 días", "7d"],
                ["30 días", "30d"],
                ["Todo el histórico", "all"],
              ] as const
            ).map(([label, days]) => (
              <button
                key={label}
                type="button"
                className={
                  outline +
                  " aria-pressed:border-[#176647] aria-pressed:bg-[#176647] aria-pressed:font-bold aria-pressed:text-white aria-pressed:disabled:opacity-100"
                }
                aria-pressed={horizon === days}
                disabled={busy}
                onClick={() => quick(days)}
              >
                {label}
              </button>
            ))}
            {horizon === "custom" && (
              <span className="self-center text-sm font-semibold">
                Intervalo personalizado
              </span>
            )}
            <button
              type="button"
              className={outline}
              disabled={busy || finding}
              onClick={() => void find(true)}
            >
              Buscar en catálogo
            </button>
          </div>
          {finding && (
            <p role="status" className="text-sm">
              Buscando producciones en Gold…
            </p>
          )}
          {listing && (
            <div className="space-y-2 border-t pt-2 text-sm">
              {candidates.length ? (
                <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                  {candidates.slice(0, listing.limit).map((row) => (
                    <label key={row.production} className="flex gap-2">
                      <input
                        type="checkbox"
                        checked={filters.productions.includes(row.production)}
                        disabled={busy}
                        onChange={() => select(row)}
                      />
                      <span>
                        {shortProduction(row.production)} ·{" "}
                        {row.model ?? "Modelo pendiente"}
                      </span>
                    </label>
                  ))}
                </div>
              ) : (
                <p>Sin producciones para la búsqueda indicada.</p>
              )}
              {candidates.length > listing.limit && (
                <button
                  type="button"
                  className={outline}
                  disabled={busy || finding}
                  onClick={() =>
                    setListing({ ...listing, limit: listing.limit + 30 })
                  }
                >
                  Ver más producciones
                </button>
              )}
            </div>
          )}
          {filters.productions.length > 0 && (
            <div className="flex flex-wrap gap-2 text-xs">
              {filters.productions.map((id) => (
                <button
                  key={id}
                  type="button"
                  className={outline}
                  disabled={busy}
                  onClick={() =>
                    patch({
                      productions: filters.productions.filter(
                        (value) => value !== id,
                      ),
                    })
                  }
                >
                  {shortProduction(id)} ·{" "}
                  {known.get(id)?.model ?? "Modelo pendiente"} ×
                </button>
              ))}
              <button
                type="button"
                className={outline}
                disabled={busy}
                onClick={() => patch({ productions: [] })}
              >
                Limpiar selección
              </button>
            </div>
          )}
          <button type="submit" className={button} disabled={busy || finding}>
            Consultar histórico
          </button>
          {busy && (
            <button
              type="button"
              className={"ml-2 " + outline}
              onClick={() => request.current?.abort()}
            >
              Cancelar consulta
            </button>
          )}
        </form>
      )}
      <nav className="grid grid-cols-3 gap-2" aria-label="Vistas del Histórico">
        {views.map(([key, title]) => (
          <button
            key={key}
            type="button"
            className={
              outline + " aria-pressed:bg-[#176647] aria-pressed:text-white"
            }
            aria-pressed={view === key}
            onClick={() => navigate(key)}
          >
            {title}
          </button>
        ))}
      </nav>
      {busy && (
        <p className="text-sm" role="status">
          Consultando por lotes
          {progress && ` · revisado hasta ${spanish(progress)}`}…
        </p>
      )}
      {report && stale && (
        <p className="rounded bg-[#fff4cb] p-2 text-sm">
          Gold ha publicado cambios. La vista conserva la consulta anterior.
          Vuelve a consultar para incorporar las revisiones.
        </p>
      )}
      {report && (
        <p className="text-sm text-[#52645e]">
          Consulta aplicada {spanish(report.filters.start)}–
          {spanish(report.filters.end)} ·{" "}
          {report.filters.positions.join(", ") || "Todas las líneas"}
          {report.filters.model && ` · ${report.filters.model}`}
          {!!report.filters.segments.length &&
            ` · ${report.filters.segments.join(", ")}`}
          . Medias descriptivas de cierres oficiales.
        </p>
      )}
      {active && detail && report && (
        <OfficialDetail
          selected={detail}
          publication={production?.report.publication ?? report.publication}
          close={() => setDetail(null)}
        />
      )}
      {report &&
        (view === "overview" ? (
          <Overview
            report={report}
            scale={scale}
            change={setScale}
            open={open}
          />
        ) : view === "shifts" ? (
          <HistoryShifts report={report} open={open} />
        ) : production ? (
          <ProductionHistory
            key={production.id}
            production={production.id}
            report={production.report}
            back={() => {
              setProduction(null);
              setDetail(null);
            }}
            open={open}
          />
        ) : (
          <ProductionRanking
            report={report}
            openProduction={(id) => void queryHistory(id)}
            open={open}
          />
        ))}
      {bounds && !report && !busy && (
        <p className="text-sm text-[#52645e]">
          Elige un intervalo o busca una producción para consultar sus cierres
          oficiales.
        </p>
      )}
    </main>
  );
}
