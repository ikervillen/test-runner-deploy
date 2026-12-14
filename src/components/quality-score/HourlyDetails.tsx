import { useEffect, useRef, useState } from "react";
import { api, ApiRequestError, type LiveResult } from "@/services/api";

import { detailKey, type LiveDetails } from "./liveDetails";

type Row = Record<string, unknown>;
type Payload = Record<string, unknown>;
type Column = [string, (row: Row) => string];
const number = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 4 });
const integer = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 0 });
const value = (row: Row, key: string, unit = "") =>
  typeof row[key] === "number" ? number.format(row[key]) + unit : "—";
const count = (row: Row, key: string) =>
  typeof row[key] === "number" ? integer.format(row[key]) : "—";
const defectCode = (row: Row, fallback: string) =>
  String(row.defect_code ?? row[fallback] ?? "—");
const defectName = (row: Row, fallback: string) => {
  const code = defectCode(row, fallback);
  if (code === "—") return "—";
  if (typeof row.defect_label !== "string" || !row.defect_label_confirmed)
    return "Nombre no acreditado";
  const label = row.defect_label.trim();
  if (!/^\d+$/.test(code)) return label;
  return (
    label
      .replace(new RegExp(`^0*${code}\\s*[-–·:|]\\s*`), "")
      .replace(new RegExp(`\\s*[-–·:|]\\s*código\\s+${code}$`, "i"), "")
      .trim() || "Nombre no acreditado"
  );
};

const aql = ["Critico", "Grave", "Mayor", "Menor", "Leve"];
const groups: {
  key: string;
  label: string;
  components: string[];
  columns: Column[];
}[] = [
  {
    key: "mia_score_details",
    label: "MIA",
    components: ["MIA"],
    columns: [
      ["Defecto", (r) => defectName(r, "codigo_defecto")],
      ["Código", (r) => defectCode(r, "codigo_defecto")],
      ["Rechazos", (r) => count(r, "rechazos")],
      ["Actual (%)", (r) => value(r, "current_percent")],
      ["Histórico (%)", (r) => value(r, "historical_mean_percent")],
      ["Contribución (puntos)", (r) => value(r, "contribucion")],
    ],
  },
  {
    key: "aql_score_details",
    label: "AQL",
    components: aql,
    columns: [
      ["Categoría", (r) => String(r.categoria ?? "—")],
      ["Defecto principal", (r) => defectName(r, "top_defect_code")],
      ["Código", (r) => defectCode(r, "top_defect_code")],
      ["Afectados (min·cavidad)", (r) => value(r, "affected_cavity_minutes")],
      ["Capacidad (min·cavidad)", (r) => value(r, "total_cavity_minutes")],
      ["Afectado (%)", (r) => value(r, "exposure_percent")],
      ["Límite AQL (%)", (r) => value(r, "aql_percent")],
      ["Penalización (puntos)", (r) => value(r, "contribucion")],
    ],
  },
  {
    key: "dar_score_details",
    label: "DAR",
    components: ["DAR"],
    columns: [
      ["Grupo de defectos", (r) => String(r.grupo_id ?? "—")],
      ["Afectados (min·cavidad)", (r) => value(r, "affected_minutes")],
      ["Afectado (%)", (r) => value(r, "exposure_percent")],
      ["Penalización del grupo (puntos)", (r) => value(r, "score")],
    ],
  },
  {
    key: "zc_score_details",
    label: "Rendimiento ZC",
    components: ["ZC"],
    columns: [
      ["Producción teórica (botellas)", (r) => count(r, "theoretical_count")],
      ["Producción real (botellas)", (r) => count(r, "actual_count")],
      ["Rendimiento (%)", (r) => value(r, "actual_percent")],
      ["Penalización (puntos)", (r) => value(r, "contribucion")],
    ],
  },
];

function state(row: LiveResult, components: string[]) {
  const states = components.map(
    (code) =>
      row.component_states?.[code] ??
      (row.contributions[code] !== undefined ? "READY" : "WAITING_DEPENDENCY"),
  );
  if (states.every((s) => s === "NOT_APPLICABLE")) return "No aplicable";
  if (states.every((s) => s === "READY")) {
    return components.every((c) => row.contributions[c] === 0)
      ? "Evaluado · 0 puntos"
      : "Evaluado · sin desglose publicado";
  }
  return "Pendiente";
}

export function HourlyDetails({
  row,
  publication,
  kind,
  component,
  unavailable,
  liveDetails,
}: {
  row: LiveResult;
  publication: string;
  kind: "live" | "archive";
  component?: string;
  unavailable?: string;
  liveDetails?: LiveDetails;
}) {
  const key =
    row.result_id && !unavailable ? detailKey(row, publication) : null;
  const [shown, setShown] = useState<{
    key: string;
    row: LiveResult;
    data: Payload;
  }>();
  const [failedKey, setFailedKey] = useState<string>();
  const [rejectedKey, setRejectedKey] = useState<string>();
  const [corrected, setCorrected] = useState(false);
  const requests = useRef(new Map<string, Promise<Payload>>());
  const panel = useRef<HTMLDivElement>(null);
  const id = row.result_id;
  useEffect(() => {
    if (!id || !key || shown?.key === key) return;
    let active = true;
    let pending: Promise<Payload> | undefined = liveDetails?.open(
      publication,
      row,
    );
    if (!pending) {
      pending = requests.current.get(key);
      if (!pending) {
        const tracked = api.getArchiveDetail(publication, id);
        requests.current.set(key, tracked);
        const remove = () => {
          if (requests.current.get(key) === tracked)
            requests.current.delete(key);
        };
        void tracked.then(remove, remove);
        pending = tracked;
      }
    }
    void pending.then(
      (data) => {
        if (!active) return;
        setCorrected(Boolean(shown));
        setShown({ key, row, data });
        setFailedKey(undefined);
        setRejectedKey(undefined);
      },
      (error: unknown) => {
        if (!active) return;
        if (
          error instanceof ApiRequestError &&
          [401, 403, 404, 410].includes(error.status)
        )
          setRejectedKey(key);
        setFailedKey(key);
      },
    );
    return () => {
      active = false;
    };
    // New objects from polling can represent the same immutable detail.
    // The revision is the identity of the request, while publication permits a retry.
  }, [id, key, liveDetails, publication, shown]);

  useEffect(() => {
    if (!component) return;
    const element = panel.current?.querySelector<HTMLDetailsElement>(
      `[data-indicator="${component}"]`,
    );
    if (element) element.open = true;
  }, [component, Boolean(shown)]);

  if (unavailable) return <p role="status">{unavailable}</p>;
  if (key && rejectedKey === key)
    return (
      <p role="status">
        Gold ya no autoriza la consulta de este detalle o lo ha retirado.
      </p>
    );
  if (!shown)
    return failedKey === key ? (
      <p role="alert">Detalle no disponible para esta publicación.</p>
    ) : (
      <p role="status">Cargando detalle…</p>
    );
  const data =
    kind === "archive"
      ? (shown.data.details as Payload | undefined)
      : shown.data;
  const updating = shown.key !== key;
  const withdrawn =
    updating &&
    (row.reason ?? "").split(";").includes("AR_SOURCE_COVERAGE_PENDING") &&
    !(shown.row.reason ?? "").split(";").includes("AR_SOURCE_COVERAGE_PENDING");
  return (
    <div
      ref={panel}
      className="space-y-2"
      aria-busy={updating && failedKey !== key}
    >
      {updating && (
        <p role="status">
          {withdrawn
            ? "Gold ha retirado la evaluación anterior de AR. El detalle acreditado se actualizará cuando esté disponible."
            : failedKey === key
              ? "No se pudo actualizar el detalle. Se conserva la versión anterior."
              : "Actualizando el detalle. Se conserva la versión anterior."}
        </p>
      )}
      {corrected && !updating && (
        <p role="status">Detalle corregido por Gold.</p>
      )}
      <div hidden={withdrawn} className="space-y-2">
        <p className="text-sm font-semibold">
          {shown.row.model && `${shown.row.model} · `}
          {shown.row.start.slice(11, 16)}
          {shown.row.cutoff && `–${shown.row.cutoff.slice(11, 16)}`}
        </p>
        <p className="text-sm">
          Score normalizado{" "}
          {shown.row.normalized_score == null
            ? "—"
            : number.format(shown.row.normalized_score)}
          {shown.row.state === "pending" && shown.row.reason
            ? ` · Pendiente: ${shown.row.reason}`
            : ""}
        </p>
        {groups.map((group) => {
          const raw = data?.[group.key];
          const rows = Array.isArray(raw) ? (raw as Row[]) : [];
          const sorted =
            group.key === "mia_score_details"
              ? [...rows].sort(
                  (a, b) =>
                    Number(b.contribucion ?? 0) - Number(a.contribucion ?? 0),
                )
              : rows;
          return (
            <details
              key={group.key}
              data-indicator={group.key}
              className="border-t pt-2"
            >
              <summary className="cursor-pointer font-medium">
                {group.label}
                {!rows.length && ` · ${state(shown.row, group.components)}`}
              </summary>
              {!!rows.length && (
                <div className="overflow-x-auto">
                  <table className="mt-1 w-full text-sm tabular-nums">
                    <caption className="sr-only">Detalle {group.label}</caption>
                    <thead>
                      <tr>
                        {group.columns.map(([name]) => (
                          <th key={name} scope="col" className="p-1 text-left">
                            {name}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {sorted.map((entry, i) => (
                        <tr key={i} className="border-t">
                          {group.columns.map(([name, format]) => (
                            <td key={name} className="p-1">
                              {format(entry)}
                            </td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </details>
          );
        })}
      </div>
    </div>
  );
}
