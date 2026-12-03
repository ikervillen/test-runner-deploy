import { useCallback, useEffect, useRef, useState } from "react";
import {
  api,
  ApiRequestError,
  type HistoryBounds,
  type SimulationCatalog,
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
  physical,
  positionFilter,
  positions,
  spanish,
} from "./simulationComparison";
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

export function OfficialHistory() {
  const [view, setView] = useState(valueFromUrl);
  const [bounds, setBounds] = useState<HistoryBounds | null>(null);
  const [filters, setFilters] = useState<Filters>({
    start: "",
    end: "",
    position: "",
    model: "",
    segment: "",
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
  const [catalog, setCatalog] = useState<SimulationCatalog | null>(null);
  const [known, setKnown] = useState<Map<string, SimulationProduction>>(
    new Map(),
  );
  const [progress, setProgress] = useState("");
  const [busy, setBusy] = useState(false);
  const [finding, setFinding] = useState(false);
  const [error, setError] = useState("");
  const [stale, setStale] = useState(false);
  const request = useRef<AbortController | null>(null);
  const discovery = useRef<AbortController | null>(null);
  const revision = useRef(0);

  const purge = useCallback(() => {
    request.current?.abort();
    discovery.current?.abort();
    setBounds(null);
    setReport(null);
    setProduction(null);
    setCatalog(null);
    setDetail(null);
    setKnown(new Map());
    setFilters((current) => ({
      ...current,
      model: "",
      segment: "",
      productions: [],
    }));
    setError("La autorización de Gold ya no está disponible.");
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    const events = new EventTarget();
    let first = true;
    const updated = () => {
      if (first) {
        first = false;
        return;
      }
      revision.current++;
      setStale(true);
    };
    events.addEventListener("archive", updated);
    const stop = subscribeLive(events, () => {
      controller.abort();
      purge();
    });
    void api.getHistoryBounds(controller.signal).then(
      (result) => {
        if (controller.signal.aborted) return;
        setBounds(result);
        const range = historyHorizon(result, "7d");
        if (range) setFilters((current) => ({ ...current, ...range }));
      },
      (caught) => {
        if (!controller.signal.aborted) {
          if (denied(caught)) purge();
          else setError(message(caught));
        }
      },
    );
    const restore = () => {
      setView(valueFromUrl());
      setProduction(null);
      setDetail(null);
    };
    addEventListener("popstate", restore);
    return () => {
      controller.abort();
      request.current?.abort();
      discovery.current?.abort();
      stop();
      removeEventListener("popstate", restore);
    };
  }, [purge]);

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

  async function find(append = false) {
    discovery.current?.abort();
    const controller = new AbortController();
    discovery.current = controller;
    setError("");
    setFinding(true);
    try {
      const { line, machine } = positionFilter(filters.position);
      const params = new URLSearchParams({
        field: search.trim()
          ? "production"
          : filters.model
            ? "model"
            : filters.segment
              ? "segment"
              : "production",
        text: search.trim() || filters.model || filters.segment,
      });
      if (line) params.set("line", line);
      if (machine !== null) params.set("machine", String(machine));
      if (append && catalog?.next_offset != null) {
        params.set("publication", catalog.publication);
        params.set("offset", String(catalog.next_offset));
      }
      let next = await api.getSimulationProductions(params, controller.signal);
      if (!append && !next.rows.length && search.trim()) {
        params.set("field", "model");
        next = await api.getSimulationProductions(params, controller.signal);
      }
      if (controller.signal.aborted) return;
      setKnown(
        (previous) =>
          new Map([
            ...previous,
            ...next.rows.map((row) => [row.production, row] as const),
          ]),
      );
      setCatalog(
        append && catalog
          ? { ...next, rows: [...catalog.rows, ...next.rows] }
          : next,
      );
    } catch (caught) {
      if (!controller.signal.aborted) {
        if (denied(caught)) purge();
        else setError(message(caught));
      }
    } finally {
      if (!controller.signal.aborted) setFinding(false);
    }
  }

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
    if (!bounds || request.current) return;
    let target = filters;
    if (id && report) {
      const meta = report.productions.find((item) => item.production === id);
      target = {
        ...report.filters,
        productions: [id],
        position: "",
        model: "",
        segment: "",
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
        id && report ? report : undefined,
        id,
      );
      if (controller.signal.aborted) return;
      if (id) setProduction({ id, report: data });
      else {
        setReport(data);
        setProduction(null);
        setStale(before !== revision.current);
        setKnown(
          (previous) =>
            new Map([
              ...previous,
              ...data.productions.map((row) => [row.production, row] as const),
            ]),
        );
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
  const line = positionFilter(filters.position);
  const related = [...known.values()].filter(
    (row) =>
      (!line.line ||
        (row.line === line.line && row.machine === line.machine)) &&
      (!filters.productions.length ||
        filters.productions.includes(row.production)),
  );
  const models = [
    ...new Set(
      related
        .filter((row) => !filters.segment || row.segment === filters.segment)
        .flatMap((row) => (row.model ? [row.model] : [])),
    ),
  ].sort();
  const segments = [
    ...new Set(
      related
        .filter((row) => !filters.model || row.model === filters.model)
        .flatMap((row) => (row.segment ? [row.segment] : [])),
    ),
  ].sort();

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
            <label>
              Línea
              <select
                className={field}
                value={filters.position}
                onChange={(event) => patch({ position: event.target.value })}
              >
                <option value="">Todas</option>
                {positions.map(([, , position]) => (
                  <option key={position}>{position}</option>
                ))}
              </select>
            </label>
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
            <label>
              Segmento
              <input
                className={field}
                list="history-segments"
                value={filters.segment}
                placeholder="Todos"
                onChange={(event) => patch({ segment: event.target.value })}
              />
              <datalist id="history-segments">
                {segments.map((segment) => (
                  <option key={segment} value={segment} />
                ))}
              </datalist>
            </label>
            <label>
              Producciones
              <input
                className={field}
                value={search}
                placeholder="Identificador o modelo"
                onChange={(event) => {
                  setSearch(event.target.value);
                  setCatalog(null);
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
              onClick={() => void find()}
            >
              Buscar en catálogo
            </button>
          </div>
          {finding && (
            <p role="status" className="text-sm">
              Buscando producciones en Gold…
            </p>
          )}
          {catalog && (
            <div className="space-y-2 border-t pt-2 text-sm">
              {catalog.rows.length ? (
                <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                  {catalog.rows.map((row) => (
                    <label key={row.production} className="flex gap-2">
                      <input
                        type="checkbox"
                        checked={filters.productions.includes(row.production)}
                        disabled={busy}
                        onChange={() => select(row)}
                      />
                      <span>
                        {row.production} · {row.model ?? "Modelo pendiente"} ·{" "}
                        {physical(row.line, row.machine)} ·{" "}
                        {spanish(row.started)}
                      </span>
                    </label>
                  ))}
                </div>
              ) : (
                <p>Sin producciones para la búsqueda indicada.</p>
              )}
              {catalog.next_offset !== null && (
                <button
                  type="button"
                  className={outline}
                  disabled={busy || finding}
                  onClick={() => void find(true)}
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
                  {id} ×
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
          {report.filters.position || "Todas las líneas"}
          {report.filters.model && ` · ${report.filters.model}`}
          {report.filters.segment && ` · ${report.filters.segment}`}. Medias
          descriptivas de cierres oficiales.
        </p>
      )}
      {detail && report && (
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
