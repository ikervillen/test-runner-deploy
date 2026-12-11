param(
    [string]$Contexto = 'desktop-linux',
    [string]$Gold = 'fenix-aiala-independent-gold-live-1',
    [string]$Desde = '2026-12-10T16:00:00',
    [string]$Hasta = '2026-12-11T05:00:00',
    [string]$CierreAR = '2026-12-11T04:00:00',
    [string]$Salida = 'Fenix-AV23-AR-2026-12-11.json'
)

$ErrorActionPreference = 'Stop'
$raw = docker --context $Contexto inspect $Gold
if ($LASTEXITCODE -ne 0) { throw 'No se pudo identificar Gold Live.' }
$container = @(($raw -join [Environment]::NewLine) | ConvertFrom-Json)[0]
$python = @'
import json
import signal
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pyarrow.dataset as ds
from app.gold.evidence import Evidence
from app.gold.publications import Snapshot
from ingesta_delta_lake.common import slot_stamp
from ingesta_delta_lake.pipeline_publications import SilverSnapshot

signal.alarm(90)
start, end, ar_cut = map(datetime.fromisoformat, sys.argv[1:4])
if not timedelta(0) < end-start <= timedelta(days=1):
    raise SystemExit("El intervalo debe ser positivo y de hasta 24 h")
gold = Path("/pipelines/live/gold")
exchange = Path("/pipelines/live/exchange")
silver = SimpleNamespace(exchange=exchange, silver=Path("/pipelines/live/silver"))
root = gold / "published"
snapshot = Snapshot.open(root, scoped=True, require_gold_contract=True)
f = ds.field

def read(name, expression, bounds, columns=None):
    try:
        return snapshot.rows(name, expression=expression, pushdown=False, columns=columns,
                             file_pruning_predicate=bounds, max_rows=3500)
    except Exception as exc:
        errors[name] = f"{type(exc).__name__}: {exc}"
        return []

def same(name, value):
    return f(name).cast("string") == value

def by_ids(table, key, values, columns=None):
    if not values:
        return []
    return read(table, f(key).cast("string").isin(values), [(key, "in", values)], columns)

errors = {}
at_ar = ar_cut - timedelta(hours=1)
scopes = read("publication_scope_status",
    same("source", "quality_scores") & (f("period_start") >= start) & (f("period_start") < end)
    & (same("origin", "AV23") | (f("period_start") == at_ar)),
    [("source", "=", "quality_scores"), ("period_start", ">=", start), ("period_start", "<", end)])
ids = sorted({r["id_produccion"] for r in scopes if r["origin"] == "AV23"})
results = by_ids("quality_scores", "id_resultado", [r["scope_id"] for r in scopes],
                 ["id_resultado", "inicio", "corte", "formula_version", "reference_id", "total_penalty"])
mia = by_ids("mia_score_details", "id_resultado",
             [r["scope_id"] for r in scopes if r["origin"] == "AV23"])
refs = by_ids("mia_reference_values", "reference_id",
              sorted({r["reference_id"] for r in results if r["reference_id"]}))
productions = by_ids("productions", "id_produccion", ids)
capacity = by_ids("production_capacity", "id_produccion", ids)
ar_ids = sorted({r["id_produccion"] for r in scopes if r["period_start"] == at_ar})
events = read("ar_intervals",
              f("id_produccion").cast("string").isin(ar_ids) & (f("fecha_on") < ar_cut)
              & (f("fecha_off").is_null() | (f("fecha_off") > at_ar)),
              [("id_produccion", "in", ar_ids), ("fecha_on", "<", ar_cut)]) if ar_ids else []
bases = read("inspection_bases",
             f("id_produccion").cast("string").isin(ids)
             & (f("periodo_inicio") >= start) & (f("periodo_inicio") < end),
             [("id_produccion", "in", ids), ("periodo_inicio", ">=", start),
              ("periodo_inicio", "<", end)]) if ids else []

def evidence(identity, scopes):
    attempts = []
    for location in (root / "evidence", gold / "inputs"):
        try:
            ev = Evidence.open(location, identity, families={"production_parameters"})
            doc = ev.document
            break
        except Exception as exc:
            attempts.append(f"{type(exc).__name__}: {exc}")
    else:
        return {"error": attempts}
    origins = {row["origin"] for row in scopes}
    windows = [(row["period_start"], row["period_end"]) for row in scopes]
    relevant = {"LISTA_AR", "LISTA_DEFECTOS", "LISTA_RECH", "CONT_ZC"}
    coverage = [r for r in doc.get("coverage", [])
                if r["source"] in relevant and r.get("origin") in origins | {None}]
    pin_id = next(iter(doc.get("sources", [])), None)
    slot_receipts = {}
    try:
        pin = SilverSnapshot.open(silver, publication_id=pin_id).manifest if pin_id else {}
        for name in sorted(relevant):
            desc = pin.get("tables", {}).get(name, {})
            receipts = [
                r for r in desc.get("slot_receipts", [])
                if r[2] in origins and slot_stamp(r[3])
                and any(lo < datetime.fromisoformat(slot_stamp(r[3])) <= hi for lo, hi in windows)
            ]
            slot_receipts[name] = {"version": desc.get("version"), "recibos": receipts}
    except Exception as exc:
        slot_receipts["error"] = f"{type(exc).__name__}: {exc}"
    params = []
    if "AV23" in origins:
        roots = {r["id_zc_raiz"] for r in productions if r.get("id_zc_raiz") is not None}
        try:
            params = [r for r in ev.rows("production_parameters", max_rows=2500)
                      if r["origen_fenix"] == "AV23" and r["id_cambio_modelo"] in roots]
        except Exception as exc:
            params = {"error": f"{type(exc).__name__}: {exc}"}
    return {"silver_pin": pin_id, "regla": doc.get("coverage_rule"), "coverage": coverage,
            "parametros_mp9_av23": params,
            "ar_bloqueados": doc.get("ar_blocked_origins"), "controles_ar": doc.get("ar_reference_controls"),
            "recibos": slot_receipts}

groups = {}
for row in scopes:
    if row.get("evidence_reference"):
        groups.setdefault(row["evidence_reference"], []).append(row)
limited = sorted(groups, key=lambda key: (
    not any(row["period_start"] == at_ar for row in groups[key]),
    -max(row["period_end"].timestamp() for row in groups[key]),
))[:12]
status = exchange / "ar-intake.json"
print(json.dumps({
    "publicacion": snapshot.publication_id, "cierre_ar": ar_cut, "scopes": scopes,
    "scores": results, "av23_producciones": productions, "av23_capacidad": capacity,
    "av23_denominadores": bases, "av23_mia": mia, "referencias_mia": refs,
    "eventos_ar_de_la_hora": events,
    "evidencias": {key: evidence(key, groups[key]) for key in limited},
    "evidencias_omitidas": len(groups) - len(limited),
    "ar_intake_actual": json.loads(status.read_text(encoding="utf-8")) if status.is_file() else None,
    "errores": errors,
}, default=str, ensure_ascii=True))
'@

$argsRead = @('run', '--rm', '-i', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
    '--memory', '512m', '--cpus', '0.5', '--pids-limit', '64',
    '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m,mode=1777',
    '-e', 'TMPDIR=/tmp', '-e', 'PYTHONDONTWRITEBYTECODE=1',
    '-e', 'RAYON_NUM_THREADS=1', '-e', 'TOKIO_WORKER_THREADS=1',
    '-e', 'OPENBLAS_NUM_THREADS=1',
    '--volumes-from', ("${Gold}:ro"), '--entrypoint', 'python', $container.Image,
    '-', $Desde, $Hasta, $CierreAR)
$report = $python | docker --context $Contexto @argsRead
if ($LASTEXITCODE -ne 0) { throw 'La lectura acotada de Gold ha fallado.' }
$null = ($report -join [Environment]::NewLine) | ConvertFrom-Json -ErrorAction Stop
$report | Set-Content -LiteralPath $Salida -Encoding UTF8
Get-Item -LiteralPath $Salida | Select-Object -ExpandProperty FullName
