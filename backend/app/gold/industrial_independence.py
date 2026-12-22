"""Accredit six-table calculation without historical publication pins."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from deltalake import DeltaTable
from deltalake.exceptions import DeltaError

from .common import IntegrityError
from .compact_results import _basis_tables, _groups, replay
from .industrial import FOLDED, KEYS, _pack, keep_base
from .live_retention import DETAILS
from .publications import MissingDeltaData, Snapshot
from .score_policy import configuration
from .score_simulation import FIELDS
from .scoring import has_official_total

BATCH = 128
FAMILY = {
    "mia_window_exposures": "MIA",
    "mia_window_bases": "MIA",
    "zc_window_bases": "ZC",
    "ar_window_exposures": "AR",
    "ar_window_bases": "AR",
}
DETAIL_TABLES = frozenset(DETAILS)
LOOKUP = {
    "mia_window_exposures": "inspected_basis_id",
    "mia_window_bases": "inspected_basis_id",
    "ar_window_exposures": "capacity_basis_id",
    "ar_window_bases": "capacity_basis_id",
    "zc_window_bases": "id_base_zc",
    "mia_reference_sets": "reference_id",
    "mia_reference_members": "reference_id",
    "mia_reference_values": "reference_id",
    "publication_scope_status": "scope_id",
    "productions": "id_produccion",
    "quality_score_components": "id_resultado",
    "mia_score_details": "id_resultado",
    "aql_score_details": "id_resultado",
    "dar_score_details": "id_resultado",
    "zc_score_details": "id_resultado",
}


def _legacy_rows(root: Path, name: str):
    path = root / "tables" / name
    if not path.is_dir():
        yield from ()
        return
    try:
        dataset = DeltaTable(str(path)).to_pyarrow_dataset()
    except (OSError, DeltaError, ValueError, FileNotFoundError):
        yield from ()
        return
    try:
        for batch in dataset.scanner(batch_size=4096, use_threads=False).to_batches():
            yield from batch.to_pylist()
    except (OSError, FileNotFoundError):
        yield from ()


def _physical_rows(head, name: str):
    try:
        for batch in head.batches(name, batch_size=4096, max_rows=2**31, _physical=True):
            yield from batch.to_pylist()
    except MissingDeltaData:
        yield from ()


def _unfolded_rows(snapshot, name: str):
    try:
        for batch in snapshot.batches(name, batch_size=4096, max_rows=2**31):
            yield from batch.to_pylist()
    except (MissingDeltaData, OSError, FileNotFoundError):
        yield from ()


def _present_ids(head) -> dict[str, set]:
    present: dict[str, set] = {target: set() for target in FOLDED}
    for target in FOLDED:
        for row in _physical_rows(head, target):
            present[target].add(row.get("base_id"))
    return present


def _needed(head) -> tuple[dict[str, set], dict]:
    needed: dict[str, set] = {
        "quality_score_components": set(),
        "publication_scope_status": set(),
        "productions": set(),
        "mia_reference_sets": set(),
        "mia_reference_members": set(),
        "mia_reference_values": set(),
    }
    for name in DETAIL_TABLES:
        needed[name] = set()
    starts: dict = {}
    for row in _physical_rows(head, "quality_scores"):
        identity = row["id_resultado"]
        starts[identity] = row["inicio"]
        needed["quality_score_components"].add(identity)
        needed["publication_scope_status"].add(identity)
        needed["productions"].add(row["id_produccion"])
        for name in DETAIL_TABLES:
            needed[name].add(identity)
        if row.get("reference_id"):
            needed["mia_reference_sets"].add(row["reference_id"])
            needed["mia_reference_members"].add(row["reference_id"])
            needed["mia_reference_values"].add(row["reference_id"])
    families = defaultdict(set)
    for row in _unfolded_rows(head, "quality_score_components"):
        family = row["componente"] if row["componente"] in {"MIA", "ZC"} else "AR"
        families[family].add(row["basis_reference"])
    for name, family in FAMILY.items():
        needed[name] = families[family]
    return needed, starts


def fill_missing(root: Path, head) -> tuple[dict, int]:
    """Copy only business rows that the six tables still lack and legacy storage still holds."""
    present = _present_ids(head)
    needed, starts = _needed(head)
    staged: dict = defaultdict(dict)
    recovered = 0
    for target, sources in FOLDED.items():
        known = present[target]
        for source in sources:
            wanted = needed.get(source)
            if not wanted:
                continue
            key = LOOKUP.get(source, KEYS[source][0])
            for row in _legacy_rows(root, source):
                if row.get(key) not in wanted or not keep_base(source, row):
                    continue
                packed = _pack(target, source, row, starts=starts)
                if packed["base_id"] in known:
                    continue
                previous = staged[target].setdefault(packed["base_id"], packed)
                if previous != packed:
                    raise IntegrityError(f"Conflicting recovered {source} row")
                known.add(packed["base_id"])
                recovered += 1
    recovered += _fill_from_pins(root, head, needed, present, starts, staged)
    return staged, recovered


def _fill_from_pins(root, head, needed, present, starts, staged) -> int:
    """Copy still-missing business rows from a score pin once; queries never reopen it."""
    recovered = 0
    pins = {
        row.get("basis_publication_id")
        for row in _physical_rows(head, "quality_scores")
        if row.get("basis_publication_id")
        and row.get("basis_publication_id") != head.publication_id
    }
    for pin in sorted(pins):
        try:
            source = Snapshot.open(root, publication_id=pin, scoped=True, table_cache_size=2)
        except (OSError, IntegrityError, MissingDeltaData, ValueError):
            continue
        for target, sources in FOLDED.items():
            known = present[target]
            for name in sources:
                wanted = needed.get(name)
                if not wanted:
                    continue
                key = LOOKUP.get(name, KEYS[name][0])
                for row in _unfolded_rows(source, name):
                    if row.get(key) not in wanted or not keep_base(name, row):
                        continue
                    packed = _pack(target, name, row, starts=starts)
                    if packed["base_id"] in known:
                        continue
                    previous = staged[target].setdefault(packed["base_id"], packed)
                    if previous != packed:
                        raise IntegrityError(f"Conflicting recovered {name} row")
                    known.add(packed["base_id"])
                    recovered += 1
    return recovered


def verify(root: Path, head, floor) -> int:
    """Recalculate official scores from the six tables and compare them with stored results."""
    verified = 0
    configs: dict = {}
    batch = []
    for score in _physical_rows(head, "quality_scores"):
        if score.get("vigente") is False or score["corte"] <= floor:
            continue
        batch.append(score)
        if len(batch) == BATCH:
            verified += _verify_batch(root, head, batch, configs)
            batch = []
    if batch:
        verified += _verify_batch(root, head, batch, configs)
    return verified


def _verify_batch(root: Path, head, scores: list[dict], configs: dict) -> int:
    ids = {score["id_resultado"] for score in scores}
    scopes = {
        identity: rows[0]
        for identity, rows in _groups(head, "publication_scope_status", "scope_id", ids).items()
        if len(rows) == 1
    }
    packages = {
        identity: (tables, reference)
        for identity, tables, reference in _basis_tables(root, head, scores)
    }
    details = {name: _groups(head, name, "id_resultado", ids) for name in DETAILS}
    verified = 0
    for score in scores:
        identity = score["id_resultado"]
        if identity not in packages:
            raise IntegrityError(f"Six-table bases are unavailable for {identity}")
        tables, reference = packages[identity]
        for name in DETAILS:
            tables[name] = details[name].get(identity, [])
        if not has_official_total(score["formula_version"]):
            verified += 1
            continue
        scope = scopes.get(identity)
        if scope is None or scope["period_end"] != score["corte"]:
            raise IntegrityError(f"Missing original scope for {identity}")
        config_id = score["config_id"]
        if config_id not in configs:
            configs[config_id] = configuration(root, config_id)
        compared = replay(
            {
                "score": score,
                "scope": scope,
                "tables": tables,
                "reference": reference,
                "config": configs[config_id],
                "publication": head.publication_id,
            },
            allow_aggregate=score["tipo_ventana"] != "HOUR",
        )
        official = compared["official"]
        simulated = compared["simulated"]
        for field in FIELDS:
            if official[field] != simulated[field]:
                raise IntegrityError(
                    f"Recalculated {field} differs for {identity}: "
                    f"{simulated[field]} != {official[field]}"
                )
        stored = {
            row["componente"]: row["contribucion"]
            for row in tables.get("quality_score_components", ())
        }
        rebuilt = {
            row["componente"]: row["contribucion"] for row in compared["official_components"]
        }
        if stored != rebuilt:
            raise IntegrityError(f"Recalculated components differ for {identity}")
        verified += 1
    return verified
