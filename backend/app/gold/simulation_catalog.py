"""Published production and model dimensions for the historical simulator."""

from datetime import UTC, datetime, timedelta

import pyarrow.dataset as ds

from .common import live_epoch
from .live_view import _rows, query_live
from .score_policy import conflict
from .score_simulation import closed_hour, simulation_floor

PAGE = 25


def production_catalog(
    settings, reads, cache, *, field, text, line, machine, state, publication, offset
):
    floor = live_epoch()
    if floor is None:
        raise conflict("Gold no acredita el inicio de Live.", status=503)
    q = query_live(settings, publication, reads=reads)
    pin = q.snapshot.publication_id
    if publication and publication != pin:
        raise conflict("La publicación del catálogo ya no está disponible.")
    stamp = ds.field

    def dimensions():
        productions = _rows(
            q,
            "productions",
            stamp("fecha_fin_zf").is_null() | (stamp("fecha_fin_zf") > floor),
            None,
            pushdown=True,
        )
        segments = {}
        for row in _rows(q, "model_segment_catalog", None, None):
            segment = row["segmento_calidad"]
            if row["estado_correspondencia"] == "CONFIRMED" and segment:
                segments.setdefault(row["codigo_modelo_botella"], set()).add(segment)
        return productions, {
            model: next(iter(values)) for model, values in segments.items() if len(values) == 1
        }

    refs = tuple(
        q.snapshot.ref(name)["operation_id"] for name in ("productions", "model_segment_catalog")
    )
    productions, segments = cache.get_or_compute((refs, floor), dimensions)[0]
    until = min(
        closed_hour(settings, datetime.now(UTC)),
        closed_hour(settings, datetime.fromisoformat(q.snapshot.manifest["created_at"])),
    )
    lower = simulation_floor()
    term = text.casefold()
    anchors = [
        row
        for row in productions
        if field == "production" and term and term in row["id_produccion"].casefold()
    ]
    exact = [row for row in anchors if row["id_produccion"].casefold() == term]
    matches = exact or anchors
    anchor = matches[0] if len(matches) == 1 else None
    anchor_model = anchor["codigo_modelo_botella"] if anchor else None
    anchor_segment = segments.get(anchor_model)
    rows = []
    for row in productions:
        began = row.get("fecha_inicio_operativo_zc") or row["fecha_inicio_zc"]
        ended = row["fecha_fin_zf"]
        if not began or began >= until or row["estado_dato"] != "VALID":
            continue
        model = row["codigo_modelo_botella"]
        segment = segments.get(model)
        identity = row["id_produccion"]
        status = (
            "closed" if ended else "active" if row["estado_produccion"] == "OPEN" else "unknown"
        )
        match = {
            "model": model,
            "segment": segment,
            "line": row["linea"],
            "production": identity,
        }[field]
        related = bool(
            (anchor_model and model == anchor_model)
            or (anchor_segment and segment == anchor_segment)
        )
        if (
            (term not in (match or "").casefold() and not related)
            or (line and row["linea"] != line)
            or (machine is not None and row["id_maquina_fenix"] != machine)
            or (state and status != state)
        ):
            continue
        begin_hour = began.replace(minute=0, second=0, microsecond=0)
        end_hour = ended.replace(minute=0, second=0, microsecond=0) if ended else until
        if ended and end_hour != ended:
            end_hour += timedelta(hours=1)
        start, end = max(lower, begin_hour), min(until, end_hour)
        if end <= start:
            continue
        rows.append(
            {
                "production": identity,
                "model": model,
                "segment": segment,
                "line": row["linea"],
                "machine": row["id_maquina_fenix"],
                "started": began.isoformat(),
                "ended": ended.isoformat() if ended else None,
                "state": status,
                "duration_hours": ((ended or until) - began).total_seconds() / 3600,
                "partial_t0": began < floor,
                "start": start.isoformat(),
                "end": end.isoformat(),
            }
        )
    rows.sort(key=lambda row: (row["started"], row["production"]), reverse=True)
    return {
        "publication": pin,
        "rows": rows[offset : offset + PAGE],
        "next_offset": offset + PAGE if offset + PAGE < len(rows) else None,
    }
