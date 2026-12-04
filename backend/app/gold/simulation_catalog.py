"""Published production and model dimensions for the historical simulator."""

from datetime import UTC, datetime, timedelta

import pyarrow.dataset as ds

from app.infrastructure.query_work import query_checkpoint

from .common import live_epoch
from .live_view import _rows, query_live
from .score_policy import conflict
from .score_simulation import closed_hour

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
    until = min(
        closed_hour(settings, datetime.now(UTC)),
        closed_hour(settings, datetime.fromisoformat(q.snapshot.manifest["created_at"])),
    )
    refs = tuple(
        (ref["table_id"], ref["delta_version"], ref["operation_id"])
        for name in ("productions", "model_segment_catalog")
        for ref in (q.snapshot.ref(name),)
    )
    productions = cache.get_or_compute((refs, floor, until), lambda: _dimensions(q, floor, until))[
        0
    ]
    term = text.casefold()
    anchor = None
    if field == "production" and term:
        anchors = [row for row in productions if term in row["production"].casefold()]
        exact = [
            row
            for row in anchors
            if term
            in (row["production"].casefold(), row["production"].rsplit(":", 1)[-1].casefold())
        ]
        identified = exact or anchors
        anchor = identified[0] if len(identified) == 1 else None
    found = []
    for row in productions:
        query_checkpoint()
        if (line and row["line"] != line) or (machine is not None and row["machine"] != machine):
            continue
        if state and row["state"] != state:
            continue
        related = anchor and any(
            anchor[key] and row[key] == anchor[key] for key in ("model", "segment")
        )
        match = row["production"] if field == "production" else row[field]
        if term in (match or "").casefold() or related:
            found.append(row)
    if anchor and anchor in found:
        found.remove(anchor)
        found.insert(0, anchor)
    return {
        "publication": pin,
        "rows": found[offset : offset + PAGE],
        "next_offset": offset + PAGE if offset + PAGE < len(found) else None,
    }


def _dimensions(q, floor, until):
    stamp = ds.field
    eligibility = stamp("fecha_fin_zf").is_null() | (stamp("fecha_fin_zf") > floor)
    productions = _rows(q, "productions", eligibility, None, pushdown=True)
    by_model = {}
    for row in _rows(q, "model_segment_catalog", None, None):
        segment = row["segmento_calidad"]
        if row["estado_correspondencia"] == "CONFIRMED" and segment:
            by_model.setdefault(row["codigo_modelo_botella"], set()).add(segment)
    segments = {model: next(iter(values)) for model, values in by_model.items() if len(values) == 1}
    lower = floor.replace(minute=0, second=0, microsecond=0)
    rows = []
    for row in productions:
        query_checkpoint()
        began = row.get("fecha_inicio_operativo_zc") or row["fecha_inicio_zc"]
        ended = row["fecha_fin_zf"]
        if not began or began >= until or row["estado_dato"] != "VALID":
            continue
        begin_hour = began.replace(minute=0, second=0, microsecond=0)
        end_hour = ended.replace(minute=0, second=0, microsecond=0) if ended else until
        if ended and end_hour != ended:
            end_hour += timedelta(hours=1)
        start, end = max(lower, begin_hour), min(until, end_hour)
        if end <= start:
            continue
        model = row["codigo_modelo_botella"]
        status = (
            "closed" if ended else "active" if row["estado_produccion"] == "OPEN" else "unknown"
        )
        rows.append(
            {
                "production": row["id_produccion"],
                "model": model,
                "segment": segments.get(model),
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
    return rows
