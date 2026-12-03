import { useEffect, useRef, useState } from "react";
import {
  api,
  type SimulationCatalog,
  type SimulationProduction,
} from "@/services/api";
import {
  physical,
  positionFilter,
  positions,
  spanish,
} from "./simulationComparison";

const fields = [
  ["model", "Modelo de botella"],
  ["segment", "Segmento"],
  ["line", "Línea"],
  ["production", "Identificador"],
] as const;
type Field = (typeof fields)[number][0];

export function SimulationProductionSelector({
  busy,
  inputStyle,
  buttonStyle,
  compare,
  preselected,
}: {
  busy: boolean;
  preselected?: string | null;
  inputStyle: string;
  buttonStyle: string;
  compare: (rows: SimulationProduction[], pin: string) => void;
}) {
  const [query, setQuery] = useState({
    field: (preselected ? "production" : "model") as Field,
    text: preselected ?? "",
    position: "",
    state: "",
  });
  const [catalog, setCatalog] = useState<SimulationCatalog | null>(null);
  const [selection, setSelection] = useState<Map<string, SimulationProduction>>(
    new Map(),
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const pin = useRef<string | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  useEffect(() => {
    if (!preselected) return;
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    const params = new URLSearchParams({
      field: "production",
      text: preselected,
    });
    void api
      .getSimulationProductions(params, controller.signal)
      .then((page) => {
        if (controller.signal.aborted) return;
        const exact = page.rows.filter((row) => row.production === preselected);
        pin.current = page.publication;
        setCatalog(page);
        setSelection(new Map(exact.map((row) => [row.production, row])));
        if (!exact.length)
          setError(
            "La producción seleccionada ya no está disponible en el catálogo Gold.",
          );
      })
      .catch((caught: unknown) => {
        if (!controller.signal.aborted)
          setError(
            caught instanceof Error
              ? caught.message
              : "El catálogo Gold no está disponible.",
          );
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [preselected]);

  function edit(update: Partial<typeof query>) {
    setQuery((current) => ({ ...current, ...update }));
    setCatalog(null);
    setError("");
  }

  async function search(criteria = query, append = false) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setError("");
    const text = criteria.text.trim();
    const typedPosition =
      criteria.field === "line"
        ? positionFilter(text.toUpperCase())
        : { line: null, machine: null };
    const { line, machine } = criteria.position
      ? positionFilter(criteria.position)
      : typedPosition;
    const params = new URLSearchParams({
      field: criteria.field,
      text: !criteria.position && typedPosition.line ? "" : text,
    });
    if (line) params.set("line", line);
    if (machine !== null) params.set("machine", String(machine));
    if (criteria.state) params.set("state", criteria.state);
    const publication = append
      ? catalog?.publication
      : selection.size
        ? pin.current
        : null;
    if (publication) params.set("publication", publication);
    if (append && catalog?.next_offset != null)
      params.set("offset", String(catalog.next_offset));
    try {
      const page = await api.getSimulationProductions(
        params,
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (publication && page.publication !== publication)
        throw new Error("Gold no pudo conservar la publicación seleccionada.");
      pin.current = page.publication;
      setCatalog(
        append && catalog
          ? { ...page, rows: [...catalog.rows, ...page.rows] }
          : page,
      );
    } catch (caught) {
      if (!controller.signal.aborted)
        setError(
          caught instanceof Error
            ? caught.message
            : "El catálogo Gold no está disponible.",
        );
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  function related(field: Field, text: string) {
    const criteria = { field, text, position: "", state: "" };
    setQuery(criteria);
    setCatalog(null);
    void search(criteria);
  }

  const disabled = busy || loading;
  return (
    <section className="space-y-4">
      <form
        className="grid items-end gap-3 sm:grid-cols-2"
        onSubmit={(event) => {
          event.preventDefault();
          void search();
        }}
      >
        <label>
          Buscar por
          <select
            className={inputStyle}
            value={query.field}
            disabled={disabled}
            onChange={(event) => edit({ field: event.target.value as Field })}
          >
            {fields.map(([key, name]) => (
              <option key={key} value={key}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label>
          {fields.find(([key]) => key === query.field)?.[1]}
          <input
            className={inputStyle}
            value={query.text}
            disabled={disabled}
            maxLength={256}
            onChange={(event) => edit({ text: event.target.value })}
          />
        </label>
        <label>
          Línea
          <select
            className={inputStyle}
            value={query.position}
            disabled={disabled}
            onChange={(event) => edit({ position: event.target.value })}
          >
            <option value="">Todas</option>
            {positions.map(([, , position]) => (
              <option key={position}>{position}</option>
            ))}
          </select>
        </label>
        <label>
          Estado de producción
          <select
            className={inputStyle}
            value={query.state}
            disabled={disabled}
            onChange={(event) => edit({ state: event.target.value })}
          >
            <option value="">Todas</option>
            <option value="active">En marcha</option>
            <option value="closed">Finalizada</option>
            <option value="unknown">Estado pendiente</option>
          </select>
        </label>
        <div>
          <button type="submit" className={buttonStyle} disabled={disabled}>
            Buscar producciones
          </button>
        </div>
      </form>
      {error && (
        <p role="alert" className="text-sm text-red-800">
          {error}
        </p>
      )}
      {loading && <p role="status">Consultando catálogo Gold…</p>}
      {catalog && (
        <div className="space-y-2 overflow-auto text-sm">
          <table className="w-full text-left tabular-nums">
            <caption className="mb-2 text-left font-semibold">
              Producciones en Gold
            </caption>
            <thead>
              <tr>
                {[
                  "Seleccionar",
                  "Producción",
                  "Modelo",
                  "Segmento",
                  "Línea",
                  "Inicio / fin",
                  "Duración",
                  "Estado",
                  "Ventana consultable",
                ].map((title) => (
                  <th key={title}>{title}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {catalog.rows.map((row) => (
                <tr key={row.production} className="border-t align-top">
                  <td>
                    <input
                      type="checkbox"
                      aria-label={`Seleccionar ${row.production}`}
                      checked={selection.has(row.production)}
                      disabled={disabled}
                      onChange={() =>
                        setSelection((previous) => {
                          const next = new Map(previous);
                          if (next.has(row.production))
                            next.delete(row.production);
                          else next.set(row.production, row);
                          return next;
                        })
                      }
                    />
                  </td>
                  <th scope="row">{row.production}</th>
                  <td>
                    {row.model ? (
                      <button
                        type="button"
                        className="underline"
                        disabled={disabled}
                        title="Buscar fabricaciones del mismo modelo"
                        onClick={() => related("model", row.model!)}
                      >
                        {row.model}
                      </button>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td>
                    {row.segment ? (
                      <button
                        type="button"
                        className="underline"
                        disabled={disabled}
                        title="Buscar fabricaciones del mismo segmento"
                        onClick={() => related("segment", row.segment!)}
                      >
                        {row.segment}
                      </button>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td>{physical(row.line, row.machine)}</td>
                  <td>
                    {spanish(row.started)}
                    <br />
                    {row.ended ? spanish(row.ended) : "—"}
                  </td>
                  <td>
                    {row.duration_hours.toLocaleString("es-ES", {
                      maximumFractionDigits: 1,
                    })}{" "}
                    h
                  </td>
                  <td>
                    {row.state === "active"
                      ? "En marcha"
                      : row.state === "closed"
                        ? "Finalizada"
                        : "Pendiente"}
                  </td>
                  <td>
                    {spanish(row.start)}–{spanish(row.end)}
                    {row.partial_t0 && (
                      <strong className="block">Parcial por T0</strong>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!catalog.rows.length && <p>Sin producciones para esos filtros.</p>}
          <div className="flex flex-wrap gap-2">
            {catalog.next_offset !== null && (
              <button
                className="rounded border px-2 py-1"
                type="button"
                disabled={disabled}
                onClick={() => void search(query, true)}
              >
                Ver más
              </button>
            )}
            <button
              className="rounded border px-2 py-1"
              type="button"
              disabled={disabled || !catalog.rows.length}
              onClick={() =>
                setSelection(
                  (previous) =>
                    new Map([
                      ...previous,
                      ...catalog.rows.map(
                        (row) => [row.production, row] as const,
                      ),
                    ]),
                )
              }
            >
              Seleccionar mostradas
            </button>
          </div>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <strong>{selection.size} producciones seleccionadas</strong>
        <button
          type="button"
          className="rounded border px-2 py-1"
          disabled={disabled || !selection.size}
          onClick={() => setSelection(new Map())}
        >
          Limpiar selección
        </button>
      </div>
      {selection.size > 0 && (
        <p className="text-sm">
          {[...selection.values()]
            .map(
              (row) => `${row.production} · ${physical(row.line, row.machine)}`,
            )
            .join(", ")}
        </p>
      )}
      <button
        className={buttonStyle}
        type="button"
        disabled={disabled || !selection.size}
        onClick={() => {
          if (pin.current) compare([...selection.values()], pin.current);
        }}
      >
        Calcular comparativa
      </button>
    </section>
  );
}
