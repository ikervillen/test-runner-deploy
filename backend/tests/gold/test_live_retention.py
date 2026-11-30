"""Compact Gold Live archive: resumable copy, equivalence, and measured candidates."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest
from deltalake import CommitProperties, DeltaTable, write_deltalake

from app.gold.common import IntegrityError, atomic_json
from app.gold.live_retention import (
    LEASE,
    T0,
    accredit,
    adopt_reader,
    audit_revision,
    capture_operation,
    inventory,
    migrate,
    read_official,
)
from app.gold.publications import Snapshot, promote, reference
from app.gold.schemas import SCHEMAS

AFTER = datetime(2026, 11, 24, 11, 0)
BEFORE = datetime(2026, 11, 24, 9, 0)


def _row(name, **values):
    row = {}
    for field in SCHEMAS[name]:
        if field.name in values:
            row[field.name] = values[field.name]
        elif field.nullable:
            row[field.name] = None
        else:
            raise AssertionError(field.name)
    return row


def _write(root, name, rows, operation):
    path = root / "tables" / name
    mode = "overwrite" if (path / "_delta_log").exists() else "error"
    write_deltalake(
        path,
        pa.Table.from_pylist(rows, schema=SCHEMAS[name]),
        mode=mode,
        commit_properties=CommitProperties(custom_metadata={"gold_operation_id": operation}),
    )
    version = DeltaTable(str(path)).version()
    return reference(root, name, f"tables/{name}", version, operation)


def _score(identity, hour, penalty, calculated):
    return _row(
        "quality_scores",
        id_resultado=identity,
        id_produccion="production-1",
        tipo_ventana="HOUR",
        inicio=hour,
        fin=hour + timedelta(hours=1),
        corte=hour + timedelta(hours=1),
        seleccion_id="all",
        config_id="a" * 64,
        formula_version="shared-score-math-v1",
        total_penalty=penalty,
        normalized_score=penalty,
        evaluated_weight=1.0,
        estado_interpretacion="good",
        fecha_calculo=calculated,
    )


def _component(identity, contribution):
    return _row(
        "quality_score_components",
        id_resultado=identity,
        componente="MIA",
        score=contribution,
        peso=1.0,
        contribucion=contribution,
        basis_reference="basis-1",
    )


def _publish(root, operation, scores, components, generation, previous=None, alerts=None):
    refs = [
        _write(root, "quality_scores", scores, operation),
        _write(root, "quality_score_components", components, operation),
    ]
    if alerts is not None:
        refs.append(_write(root, "ar_intervals", alerts, operation))
    elif (root / "tables" / "ar_intervals" / "_delta_log").exists():
        current = DeltaTable(str(root / "tables" / "ar_intervals"))
        refs.append(
            reference(root, "ar_intervals", "tables/ar_intervals", current.version(), operation)
        )
    promote(
        root,
        refs,
        environment="test",
        plant="AV",
        input_id=None,
        operation_id=operation,
        generation=generation,
        previous=previous,
        coverage=[],
    )


def _alert(closed):
    return _row(
        "ar_intervals",
        id_tramo="stop-1",
        id_observacion="observation-1",
        origen_fenix="AV21",
        linea="L1",
        referencia_origen="evidence/open-alert.json",
        id_produccion="production-1",
        codigo_ar_original=1,
        espacio_defecto="MIA",
        codigo_defecto="D1",
        fecha_on=AFTER,
        fecha_off=AFTER + timedelta(minutes=5) if closed else None,
        maquina_is=1,
        status_original=1,
        tipo_original=1,
        modelo_original="M",
        molde=1,
        zona="ZF",
        regla_atribucion="test",
    )


def test_migration_is_resumable_and_matches_without_recalculation(tmp_path):
    root = tmp_path / "gold"
    later = AFTER + timedelta(hours=1)
    early = _score("early", BEFORE, 1.0, BEFORE)
    first = _score("hour-1", AFTER, 2.0, AFTER)
    second = _score("hour-2", later, 3.0, later)
    components = [
        _component("early", 1.0),
        _component("hour-1", 2.0),
        _component("hour-2", 3.0),
    ]
    _publish(root, "pub-1", [early, first, second], components, 1)
    assert datetime(2026, 11, 24, 10, 20) == T0
    assert migrate(root, budget=1)["status"] == "PARTIAL"
    same = _score("hour-1", AFTER, 2.0, AFTER + timedelta(minutes=5))
    revised = _score("hour-1", AFTER, 9.0, AFTER + timedelta(hours=2))
    _publish(root, "pub-2", [early, same, second], components, 2, "pub-1")
    _publish(
        root,
        "pub-3",
        [early, revised, second],
        [_component("early", 1.0), _component("hour-1", 9.0), _component("hour-2", 3.0)],
        3,
        "pub-2",
    )
    assert migrate(root, budget=1)["status"] == "PARTIAL"
    assert migrate(root, budget=10)["status"] == "COMPLETE"
    assert migrate(root, budget=10)["exported"] == 0
    with pytest.raises(IntegrityError, match="not complete"):
        accredit(tmp_path / "empty")
    proof = accredit(root)
    assert proof == {
        "schema_id": "gold-live-archive-accreditation-v1",
        "publication_id": "pub-3",
        "closures": 2,
        "equal": True,
        "retention_days": None,
    }
    official = {
        row["score"]["id_resultado"]: row["score"]["total_penalty"] for row in read_official(root)
    }
    assert official == {"hour-1": 9.0, "hour-2": 3.0}
    stored = sorted(path.stem for path in (root / "live-archive" / "days").rglob("*.parquet"))
    official_revisions = {row["revision"] for row in read_official(root)}
    retired = [revision for revision in stored if revision not in official_revisions]
    assert len(stored) == 3
    assert len(retired) == 1
    assert audit_revision(root, retired[0])["semantic"]["score"]["total_penalty"] == 2.0
    with pytest.raises(IntegrityError, match="accreditation"):
        adopt_reader(tmp_path / "missing")
    adopt_reader(root)
    assert {
        row["score"]["id_resultado"] for row in read_official(root, production_id="production-1")
    } == {
        "hour-1",
        "hour-2",
    }
    assert capture_operation(root, result_ids=("hour-1", "early"))["status"] == "CAPTURED"


def proof_revision(root):
    return read_official(root)[0]["revision"]


def test_inventory_measures_unreachable_files_and_blocks_recovery(tmp_path):
    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    component = _component("hour-1", 1.0)
    _publish(root, "pub-1", [score], [component], 1, alerts=[_alert(True)])
    _publish(root, "pub-2", [score], [component], 2, "pub-1", alerts=[_alert(True)])
    _publish(root, "pub-3", [score], [component], 3, "pub-2", alerts=[_alert(True)])
    ack = root / "evidence" / "index" / "ack"
    ack.mkdir(parents=True)
    (ack / "old.json").write_text("{}")
    measured = inventory(root)
    assert measured["status"] == "MEASURED"
    assert measured["retention_days"] is None
    assert measured["releasable_bytes"] > 0
    assert {item["kind"] for item in measured["releasable"]} >= {"delta-data", "index-ack"}
    leased = inventory_with_lease(root, "pub-1")
    protected = _publication_files(root, "pub-1")
    assert protected
    assert protected.isdisjoint({item["path"] for item in leased["releasable"]})
    open_root = tmp_path / "open"
    _publish(open_root, "pub-1", [score], [component], 1, alerts=[_alert(False)])
    (open_root / "evidence" / "index" / "ack").mkdir(parents=True)
    (open_root / "evidence" / "index" / "ack" / "old.json").write_text("{}")
    opened = inventory(open_root)
    assert "index-ack" not in {item["kind"] for item in opened["releasable"]}
    pending = root / "operations"
    pending.mkdir()
    atomic_json(pending / "pending.json", {"state": "PREPARED"})
    blocked = inventory(root)
    assert blocked == {
        "status": "BLOCKED",
        "reason": "INCOMPLETE_JOURNAL",
        "releasable": [],
        "releasable_bytes": 0,
        "retention_days": None,
    }
    (pending / "pending.json").unlink()
    log = next((root / "tables").rglob("00000000000000000000.json"))
    log.unlink()
    assert inventory(root)["reason"] == "LOG_GAP"


def _publication_files(root, publication_id):
    snap = Snapshot.open(root, publication_id=publication_id)
    found = set()
    for ref in snap.manifest["tables"]:
        table = DeltaTable(str(root / ref["uri"]), version=ref["delta_version"])
        for uri in table.file_uris():
            found.add(Path(uri).resolve().relative_to(root.resolve()).as_posix())
    return found


def inventory_with_lease(root, publication_id):
    readers = root / "readers"
    readers.mkdir()
    atomic_json(
        readers / "reader.json",
        {
            "schema_id": LEASE,
            "publication_id": publication_id,
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
    )
    try:
        return inventory(root)
    finally:
        for path in readers.glob("*.json"):
            path.unlink()
