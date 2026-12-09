from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from deltalake import DeltaTable

from app.gold import publications
from app.gold.common import read_json
from app.gold.publications import Publisher, Snapshot

TABLE = "mia_rejections"
CUT = datetime(2026, 12, 4, 8)


def rejection(identity, production, start=CUT, count=1, origin="AV21"):
    return {
        "id_observacion": identity,
        "id_produccion": production,
        "origen_fenix": origin,
        "linea": origin,
        "referencia_origen": f"LISTA_DEFECTOS:{identity}",
        "periodo_inicio": start,
        "periodo_fin": start + timedelta(minutes=10),
        "regla_atribucion": "confirmed",
        "id_asignacion": f"assignment-{production}",
        "ramal": 1,
        "codigo_maquina_inspeccion": 4,
        "molde": 1,
        "cavidad": "1A",
        "seccion": None,
        "color": None,
        "espacio_defecto": "fenix_mia",
        "codigo_defecto": "15",
        "inspeccionadas_fuente": 100,
        "rechazos": count,
        **{f"rech{i}": 0 for i in range(1, 11)},
    }


class Facts(dict):
    def __init__(self, path, rows):
        super().__init__({TABLE: []})
        self.store = SimpleNamespace(path=path, iter_rows=lambda _name: iter(rows))
        self.spilled = {TABLE}


@pytest.mark.parametrize("partitioned", [True, False])
def test_live_mia_replaces_temporal_scope_and_recovers_committed_work(
    tmp_path, monkeypatch, partitioned
):
    if not partitioned:
        monkeypatch.setattr(publications, "partition_columns", lambda _name: None)
    pytest.importorskip("ingesta_delta_lake")
    from app.gold.evidence import save

    snap = save(tmp_path / "input", {"lane": "live", "environment": "test", "plant": "AV"}, {})
    root = tmp_path / "gold"
    spot = tmp_path / "work.sqlite"

    def publish(rows, step, bounds=None, failpoint=None):
        return Publisher(root, environment="test", plant="AV", failpoint=failpoint).publish(
            snap, Facts(spot, rows), config_id="cfg", cutoff=step, coverage=[], fact_bounds=bounds
        )

    old_history = [
        rejection(f"old-{day}-{i}", f"old-production-{day}", CUT - timedelta(days=day))
        for day in range(1, 41)
        for i in range(250)
    ]
    current = [
        rejection("moved", "outgoing", CUT - timedelta(minutes=10)),
        rejection("withdrawn", "incoming"),
        rejection("nearby", "peer"),
        rejection("other-origin", "external", origin="AV22"),
    ]
    first = publish([*old_history, *current], "1")
    table_path = root / "tables" / TABLE
    before = DeltaTable(table_path)
    near = [
        rejection("moved", "incoming", CUT - timedelta(minutes=10), count=4),
        rejection("new", "incoming", count=2),
    ]
    scope = (("incoming", CUT, CUT + timedelta(minutes=10)),)

    def crash(stage):
        if stage == f"commit:{TABLE}":
            raise RuntimeError("after Delta and before receipt")

    with pytest.raises(RuntimeError, match="before receipt"):
        publish(near, "2", scope, crash)
    assert Snapshot.open(root).publication_id == first["publication_id"]
    committed = DeltaTable(table_path)
    assert committed.version() == before.version() + 1
    assert committed.history(1)[0]["operation"] == "WRITE"
    if partitioned:
        assert {path for path in before.file_uris() if "old-production-" in path} <= set(
            committed.file_uris()
        )

    def unexpected(*_args):
        pytest.fail("Recovery must only certify the already committed table")

    with monkeypatch.context() as patch:
        patch.setattr(publications, "replace_rejections", unexpected)
        recovered = publish(near, "2", scope)
    assert recovered["status"] == "PUBLISHED"
    assert DeltaTable(table_path).version() == committed.version()
    rows = {r["id_observacion"]: r for r in Snapshot.open(root).rows(TABLE)}
    assert len(rows) == len(old_history) + 4
    assert rows["moved"]["id_produccion"] == "incoming"
    assert rows["moved"]["rechazos"] == 4
    assert rows["nearby"]["id_produccion"] == "peer"
    assert rows["other-origin"]["origen_fenix"] == "AV22"
    assert "withdrawn" not in rows
    assert publish(near, "2", scope)["status"] == "UNCHANGED"

    # Different evidence scope/cut, identical facts: compare actual rows, not just the last hash.
    metrics = publish(near, "3", (*scope, ("peer", CUT - timedelta(hours=1), CUT)))[
        "write_telemetry"
    ]["tables"][TABLE]
    assert metrics["commits"] == metrics["logical_bytes_added"] == 0
    assert metrics["scope_rows"] <= 4
    if partitioned:
        assert metrics["candidate_files"] < len(before.file_uris())

    publish([], "4", scope)
    remaining = {r["id_observacion"] for r in Snapshot.open(root).rows(TABLE)}
    assert remaining == rows.keys() - {"new"}


@pytest.mark.parametrize("crash_stage", ["prepared", f"commit:{TABLE}"])
def test_new_live_writer_recovers_a_journal_left_by_the_merge_writer(
    tmp_path, monkeypatch, crash_stage
):
    pytest.importorskip("ingesta_delta_lake")
    from app.gold.evidence import Evidence, save

    snap = save(tmp_path / "input", {"lane": "live", "environment": "test", "plant": "AV"}, {})
    root = tmp_path / "gold"
    spot = tmp_path / "facts.sqlite"
    table_path = root / "tables" / TABLE
    bounds = (("production", CUT, CUT + timedelta(minutes=10)),)
    original = rejection("existing", "production", count=1)
    corrected = {**original, "rechazos": 4}

    def publish(evidence, rows, cutoff, *, scope=None, failpoint=None):
        return Publisher(root, environment="test", plant="AV", failpoint=failpoint).publish(
            evidence,
            Facts(spot, rows),
            config_id="cfg",
            cutoff=cutoff,
            coverage=[],
            fact_bounds=scope,
        )

    first = publish(snap, [original], "before")
    before = DeltaTable(table_path).version()

    def crash(stage):
        if stage == crash_stage:
            raise RuntimeError("interrupted legacy operation")

    with monkeypatch.context() as legacy:
        # Select the previous MERGE path in memory. The persisted input remains Live.
        legacy.setitem(snap.document, "lane", "legacy")
        with pytest.raises(RuntimeError, match="interrupted legacy operation"):
            publish(snap, [corrected], "retry", scope=bounds, failpoint=crash)

    assert Snapshot.open(root).publication_id == first["publication_id"]
    pending = [
        read_json(path)
        for path in (root / "operations").glob("*.json")
        if path.stem != first["publication_id"]
    ]
    assert len(pending) == 1
    assert pending[0]["state"] == "PREPARED"
    assert pending[0]["receipts"] == {}
    assert DeltaTable(table_path).version() == before + (crash_stage != "prepared")

    reopened = Evidence.open(snap.root, snap.publication_id)
    recovered = publish(reopened, [corrected], "retry", scope=bounds)
    assert recovered["publication_id"] == pending[0]["operation_id"]
    assert Snapshot.open(root).rows(TABLE)[0]["rechazos"] == 4
    assert DeltaTable(table_path).version() == before + 1
    assert DeltaTable(table_path).history(1)[0]["operation"] == (
        "WRITE" if crash_stage == "prepared" else "MERGE"
    )
    assert publish(reopened, [corrected], "retry", scope=bounds)["status"] == "UNCHANGED"
