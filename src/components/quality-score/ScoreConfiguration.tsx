import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiRequestError, type ScorePolicyView } from "@/services/api";

import { subscribeLive } from "./liveEvents";
import { SimulationPanel } from "./ScoreSimulationPanel";

const titles: Record<string, string> = {
  "weights.mia_defect": "MIA por defecto",
  "weights.categories.Critico": "AQL crítico",
  "weights.categories.Grave": "AQL grave",
  "weights.categories.Mayor": "AQL mayor",
  "weights.categories.Menor": "AQL menor",
  "weights.categories.Leve": "AQL leve",
  "weights.dar": "DAR",
  "weights.zc": "ZC",
  "score.interpretation.good_max": "Límite bueno",
  "score.interpretation.observed_max": "Límite observado",
  "score.interpretation.bad_max": "Límite malo",
};
const inputStyle =
  "mt-1 block w-full rounded border border-[#cbd8d1] bg-white px-2 py-1";
const buttonStyle =
  "rounded bg-[#176647] px-3 py-2 text-sm font-semibold text-white disabled:opacity-50";
const secondary =
  "rounded border border-[#cbd8d1] px-3 py-2 text-sm font-semibold disabled:opacity-50";
const stamp = (value: string) => value.slice(0, 16).replace("T", " ");
const number = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 8 });
const isDenied = (error: unknown) =>
  error instanceof ApiRequestError && [401, 403].includes(error.status);
const errorMessage = (error: unknown) =>
  error instanceof Error ? error.message : "La operación no está disponible.";
const leaf = (score: Record<string, unknown>, path: string): string => {
  let value: unknown = score;
  for (const key of path.split(".")) {
    value =
      value && typeof value === "object"
        ? (value as Record<string, unknown>)[key]
        : undefined;
  }
  return typeof value === "number" ? String(value) : "";
};

export function ScoreConfiguration() {
  const [policy, setPolicy] = useState<ScorePolicyView | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [timing, setTiming] = useState("next");
  const [cutoff, setCutoff] = useState("");
  const [reason, setReason] = useState("");
  const [restore, setRestore] = useState("");
  const [review, setReview] = useState<
    Parameters<typeof api.activateScorePolicy>[0] | null
  >(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [policyError, setPolicyError] = useState("");
  const version = useRef<string>();
  const denied = useCallback(() => {
    version.current = undefined;
    setPolicy(null);
    setDraft({});
    setReview(null);
    setPolicyError("");
    setError("Autorización de Gold no disponible.");
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const events = new EventTarget();
    let pending = false;
    let changed = false;
    async function refresh() {
      if (pending) {
        changed = true;
        return;
      }
      pending = true;
      try {
        const updated = await api.getScorePolicy(controller.signal);
        if (controller.signal.aborted) return;
        const identity = updated.effective.config_id;
        if (version.current && version.current !== identity) {
          setDraft({});
          setRestore("");
          setReview(null);
        }
        version.current = identity;
        setPolicy(updated);
        setPolicyError("");
      } catch (caught) {
        if (!controller.signal.aborted) {
          if (isDenied(caught)) denied();
          else setPolicyError(errorMessage(caught));
        }
      } finally {
        pending = false;
        if (changed && !controller.signal.aborted) {
          changed = false;
          void refresh();
        }
      }
    }
    events.addEventListener("configuration", refresh);
    const unsubscribe = subscribeLive(events, denied);
    return () => {
      controller.abort();
      unsubscribe();
    };
  }, [denied]);

  const changes = () =>
    Object.fromEntries(
      Object.entries(draft).flatMap(([field, value]) => {
        const proposed = Number(value);
        if (value.trim() === "" || !Number.isFinite(proposed) || proposed < 0)
          throw new Error("Introduce un valor numérico no negativo.");
        return policy && proposed === Number(leaf(policy.score, field))
          ? []
          : [[field, proposed]];
      }),
    );

  async function perform(action: () => Promise<void>) {
    setError("");
    setNotice("");
    setBusy(true);
    try {
      await action();
    } catch (caught) {
      if (isDenied(caught)) denied();
      else setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  }

  const previous = [
    ...new Set(
      policy?.events.flatMap((event) => [event.config_id, event.base]) ?? [],
    ),
  ];
  const pending = policy?.events.some(
    (event) =>
      !policy.effective.cutoff ||
      event.effective_from > policy.effective.cutoff,
  );

  function preview() {
    if (!policy) return;
    void perform(async () => {
      const proposed = restore ? {} : changes();
      if (!restore && !Object.keys(proposed).length)
        throw new Error("Edita al menos un peso o umbral.");
      if (!reason.trim())
        throw new Error("Indica el motivo de la modificación.");
      const updated = await api.getScorePolicy();
      if (
        !updated.can_activate ||
        updated.head !== policy.head ||
        updated.effective.config_id !== policy.effective.config_id
      ) {
        setPolicy(updated);
        setReview(null);
        throw new Error(
          "La versión vigente o los permisos han cambiado. Revisa los cambios.",
        );
      }
      const when = timing === "next" ? updated.next_hour : cutoff;
      if (!when) throw new Error("Selecciona el corte de activación.");
      setReview({
        base: policy.effective.config_id,
        head: policy.head,
        effective_from: when,
        reason: reason.trim(),
        changes: proposed,
        restore: restore || null,
      });
    });
  }

  function schedule() {
    if (!review) return;
    void perform(async () => {
      const { event } = await api.activateScorePolicy(review);
      setNotice(`Cambio programado desde ${stamp(event.effective_from)}.`);
      setDraft({});
      setRestore("");
      setReview(null);
      setReason("");
      setPolicy(await api.getScorePolicy());
    });
  }

  return (
    <main className="space-y-5 px-6 py-6 text-[#182c25]">
      <h1 className="text-3xl font-semibold">Configuración de calidad</h1>
      {(error || policyError) && (
        <p role="alert" className="text-sm text-red-800">
          {error || policyError}
        </p>
      )}
      {notice && (
        <p role="status" className="text-sm">
          {notice}
        </p>
      )}
      {!policy && !error && !policyError && (
        <p role="status">Consultando la configuración vigente…</p>
      )}
      {policy && (
        <>
          {policy.publication_pending && (
            <p
              role="status"
              className="rounded border border-amber-300 bg-amber-50 p-2 text-sm"
            >
              Mostrando la última configuración acreditada. Gold aún no ha
              confirmado la configuración de su nueva publicación.
            </p>
          )}
          <p className="text-sm">
            Versión Gold{" "}
            <span title={policy.effective.config_id} className="font-mono">
              {policy.effective.config_id.slice(0, 12)}
            </span>
            {policy.effective.cutoff && (
              <> · Corte confirmado {stamp(policy.effective.cutoff)}</>
            )}
          </p>
          <section className="space-y-3 rounded border border-[#cbd8d1] p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-xl font-semibold">Pesos y semáforo</h2>
              <button
                type="button"
                className={secondary}
                disabled={busy || !Object.keys(draft).length}
                onClick={() => {
                  setDraft({});
                  setReview(null);
                }}
              >
                Restablecer valores vigentes
              </button>
            </div>
            <div className="overflow-auto">
              <table className="w-full text-left text-sm tabular-nums">
                <thead>
                  <tr className="border-b border-[#cbd8d1]">
                    <th>Concepto</th>
                    <th>
                      {policy.publication_pending
                        ? "Último acreditado"
                        : "Vigente"}
                    </th>
                    <th>Editado</th>
                  </tr>
                </thead>
                <tbody>
                  {policy.editable.map((key) => {
                    const value = leaf(policy.score, key);
                    const modified = key in draft;
                    return (
                      <tr
                        key={key}
                        className={
                          modified
                            ? "bg-[#fff8dd]"
                            : "border-b border-[#e6ece8]"
                        }
                      >
                        <th scope="row" className="py-2 font-medium">
                          <label htmlFor={key}>{titles[key] ?? key}</label>
                        </th>
                        <td>
                          {value === "" ? "—" : number.format(Number(value))}
                        </td>
                        <td>
                          <div className="flex flex-wrap items-center gap-2">
                            <input
                              id={key}
                              type="number"
                              min="0"
                              step="any"
                              className={`${inputStyle} my-1 max-w-32`}
                              disabled={busy || value === ""}
                              value={draft[key] ?? value}
                              onChange={(event) => {
                                const edited = event.target.value;
                                setDraft((current) => {
                                  const next = { ...current };
                                  if (
                                    edited !== "" &&
                                    Number(edited) === Number(value)
                                  )
                                    delete next[key];
                                  else next[key] = edited;
                                  return next;
                                });
                                setReview(null);
                              }}
                            />
                            {modified && (
                              <span className="text-xs font-semibold">
                                Modificado
                              </span>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>
          <SimulationPanel
            changes={changes}
            commonChanges={() => {
              const edited = changes();
              return Object.fromEntries(
                policy.editable.map((field) => {
                  const current = leaf(policy.score, field);
                  if (current === "")
                    throw new Error(
                      "Gold no acredita todos los pesos y umbrales vigentes.",
                    );
                  return [field, edited[field] ?? Number(current)];
                }),
              );
            }}
            editVersion={JSON.stringify([policy.effective.config_id, draft])}
            historyUntil={policy.history_until}
            historyFrom={policy.history_from}
            perform={perform}
            busy={busy}
            inputStyle={inputStyle}
            buttonStyle={buttonStyle}
          />
          <form
            className="space-y-3 rounded border border-[#cbd8d1] p-4"
            onSubmit={(event) => {
              event.preventDefault();
              preview();
            }}
          >
            <h2 className="text-xl font-semibold">
              Programar activación oficial
            </h2>
            {!policy.can_activate && (
              <p className="text-sm">
                La activación requiere un gestor autorizado y que Gold esté
                operativo.
              </p>
            )}
            {pending && (
              <p className="text-sm">
                Hay una modificación programada pendiente de confirmación por
                Gold.
              </p>
            )}
            <fieldset
              disabled={!policy.can_activate || busy || pending || !!review}
              className="grid gap-3 text-sm sm:grid-cols-2"
            >
              <label>
                Cuándo aplicar
                <select
                  className={inputStyle}
                  value={timing}
                  onChange={(event) => setTiming(event.target.value)}
                >
                  <option value="next">Próximo corte horario</option>
                  <option value="custom">Fecha y hora personalizadas</option>
                </select>
              </label>
              {timing === "custom" && (
                <label>
                  Fecha y hora de planta
                  <input
                    type="datetime-local"
                    value={cutoff}
                    onChange={(event) => setCutoff(event.target.value)}
                    className={inputStyle}
                    required
                  />
                </label>
              )}
              {previous.length > 0 && (
                <label>
                  Valores que se aplicarán
                  <select
                    value={restore}
                    onChange={(event) => setRestore(event.target.value)}
                    className={inputStyle}
                  >
                    <option value="">Pesos y umbrales editados</option>
                    {previous.map((id) => (
                      <option key={id} value={id}>
                        Restaurar versión {id.slice(0, 12)}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              <label>
                Motivo de la modificación
                <input
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                  required
                  maxLength={400}
                  className={inputStyle}
                />
              </label>
              <div>
                <button
                  type="submit"
                  className={buttonStyle}
                  disabled={
                    !policy.can_activate ||
                    (!restore && !Object.keys(draft).length)
                  }
                >
                  Revisar activación
                </button>
              </div>
            </fieldset>
            {review && (
              <section
                aria-label="Resumen de activación"
                className="space-y-2 rounded border border-[#cbd8d1] bg-[#f6faf8] p-3 text-sm"
              >
                <h3 className="font-semibold">Resumen de activación</h3>
                <p>
                  Corte en hora de planta{" "}
                  <strong>{stamp(review.effective_from)}</strong>
                </p>
                <p>
                  Motivo <strong>{review.reason}</strong>
                </p>
                {review.restore ? (
                  <p>
                    Restaurar los pesos y umbrales de la versión{" "}
                    <strong>{review.restore.slice(0, 12)}</strong>.
                  </p>
                ) : (
                  <ul className="list-disc pl-5">
                    {Object.entries(review.changes).map(([field, value]) => (
                      <li key={field}>
                        {titles[field] ?? field}{" "}
                        {number.format(Number(leaf(policy.score, field)))} →{" "}
                        <strong>{number.format(value)}</strong>
                      </li>
                    ))}
                  </ul>
                )}
                <div className="flex gap-2">
                  <button
                    type="button"
                    className={buttonStyle}
                    disabled={
                      busy ||
                      pending ||
                      !policy.can_activate ||
                      review.head !== policy.head ||
                      review.base !== policy.effective.config_id
                    }
                    onClick={schedule}
                  >
                    Confirmar activación
                  </button>
                  <button
                    type="button"
                    className={secondary}
                    disabled={busy}
                    onClick={() => setReview(null)}
                  >
                    Volver a editar
                  </button>
                </div>
              </section>
            )}
          </form>
          <section className="space-y-2 rounded border border-[#cbd8d1] p-4">
            <h2 className="text-xl font-semibold">
              Historial de modificaciones
            </h2>
            {!policy.events.length && (
              <p className="text-sm">
                Todavía no hay modificaciones registradas.
              </p>
            )}
            <ol className="divide-y divide-[#cbd8d1] text-sm">
              {policy.events.map((event) => (
                <li key={event.id} className="py-2">
                  <p>
                    <time dateTime={event.effective_from}>
                      {stamp(event.effective_from)}
                    </time>{" "}
                    ·{" "}
                    {event.restore
                      ? "Restauración"
                      : "Cambio de pesos o umbrales"}{" "}
                    ·{" "}
                    {event.id === policy.effective.activation
                      ? "Vigente"
                      : event.effective_from > (policy.effective.cutoff ?? "")
                        ? "Programado"
                        : "Aplicado"}
                  </p>
                  <p className="text-[#52645e]">
                    <span title={event.base}>{event.base.slice(0, 12)}</span> →{" "}
                    <span title={event.config_id}>
                      {event.config_id.slice(0, 12)}
                    </span>
                    {event.actor && <> · {event.actor}</>}
                    {event.reason && <> · {event.reason}</>}
                  </p>
                </li>
              ))}
            </ol>
          </section>
        </>
      )}
    </main>
  );
}
