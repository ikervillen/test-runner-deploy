from datetime import UTC, datetime, timedelta

import pytest
from deltalake import DeltaTable, write_deltalake

from app.gold.cli import main
from app.gold.common import IntegrityError
from app.gold.failures import EXIT_DATA
from app.gold.maintenance import maintain
from app.gold.operations import render
from app.gold.pipeline import run
from app.gold.publications import Publisher, Snapshot

from .test_pipeline import CUTOFF, bundle
from .test_pipeline import calculation as calculation


@pytest.fixture
def store(calculation, tmp_path):
    snap, config = calculation
    root = tmp_path / "gold"

    def publish(step):
        return run(
            snap.root,
            root,
            bundle=bundle(),
            config=config,
            cutoff=CUTOFF + timedelta(minutes=10 * step),
            environment="test",
            plant="AV",
        )

    published = [publish(0)["publication_id"]]
    # Scoped replacements insert one new file each, like incremental publication does.
    from app.gold.industrial import _pack

    publisher = Publisher(root, environment="test", plant="AV")
    template = Snapshot.open(root).rows("publication_scope_status")[0]
    for step in range(3):
        origin = f"EXTRA{step}"
        row = _pack(
            "processing_state",
            "publication_scope_status",
            {**template, "scope_id": origin, "origin": origin},
        )
        result = publisher.publish(
            snap,
            {"processing_state": [row]},
            config_id="scoped",
            cutoff=origin,
            coverage=[],
            replacement_scopes={"processing_state": {"origin": [origin]}},
        )
        published.append(result["publication_id"])
    return root, publish, published


def contents(root, publication_id=None):
    snap = Snapshot.open(root, publication_id=publication_id, require_gold_contract=True)
    return {r["name"]: sorted(map(repr, snap.rows(r["name"]))) for r in snap.manifest["tables"]}


def test_compaction_keeps_rows_and_the_next_publication_writes(store):
    root, publish, published = store
    before = contents(root)
    base = Snapshot.open(root).manifest
    result = maintain(root, keep_days=30)
    assert result["status"] == "MAINTAINED"
    scopes = result["tables"]["processing_state"]
    assert scopes["files_after"] < scopes["files_before"]
    assert scopes["files_after"] >= 1
    assert contents(root) == before
    current = Snapshot.open(root).manifest
    assert current["previous_publication_id"] == published[-1]
    assert current["input_publication_id"] == base["input_publication_id"]
    assert publish(3)["status"] == "PUBLISHED"
    assert "calidad_gold_maintenance_success_timestamp_seconds 0" not in render(root)


def test_vacuum_only_drops_publications_older_than_the_window(store):
    root, _, published = store
    first = contents(root, published[0])
    assert sum(t["files_vacuumed"] for t in maintain(root, keep_days=30)["tables"].values()) == 0
    assert contents(root, published[0]) == first
    current = contents(root)
    later = datetime.now(UTC) + timedelta(days=2)
    result = maintain(root, keep_days=1, now=later)
    assert sum(t["files_vacuumed"] for t in result["tables"].values()) > 0
    assert contents(root) == current
    with pytest.raises(IntegrityError, match="missing"):
        Snapshot.open(root, publication_id=published[0])


def test_interrupted_maintenance_blocks_publishing_until_resumed(store):
    root, publish, _ = store

    def crash(point):
        if point.startswith("table:"):
            raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError):
        maintain(root, keep_days=30, failpoint=crash)
    with pytest.raises(IntegrityError, match="Recover the pending"):
        publish(3)
    assert maintain(root, keep_days=30)["status"] == "MAINTAINED"
    assert publish(3)["status"] == "PUBLISHED"


def test_commit_outside_a_publication_is_not_adopted(store):
    root, _, _ = store
    path = root / "tables" / "quality_scores"
    write_deltalake(path, DeltaTable(path).to_pyarrow_table(), mode="overwrite")
    with pytest.raises(IntegrityError, match="outside any publication"):
        maintain(root, keep_days=30)


@pytest.mark.parametrize("days", ["0", "3651"])
def test_retention_window_must_be_explicit_and_bounded(tmp_path, capsys, days):
    assert main(["maintain", "--root", str(tmp_path), "--keep-days", days]) == EXIT_DATA
    assert "retention" in capsys.readouterr().err


def test_live_release_keeps_the_current_scores_and_shortens_retention(store):
    from deltalake import DeltaTable

    from app.gold.common import atomic_json
    from app.gold.maintenance import release_space

    root, _, _published = store
    checkpoint = root.parent / "checkpoint"
    checkpoint.mkdir()
    atomic_json(checkpoint / "identity.json", {"lane": "live", "identity": "test"})
    current = contents(root)
    files = {path for path in root.rglob("*") if path.is_file()}
    dry = release_space(root, dry_run=True)
    assert dry["status"] == "DRY_RUN"
    assert dry["physical_bytes_released"] == 0
    assert dry["recoverable_bytes"] >= 0
    assert {path for path in root.rglob("*") if path.is_file()} == files
    assert contents(root) == current
    result = release_space(root)
    assert result["status"] == "MAINTAINED"
    assert result["physical_bytes_released"] >= 0
    assert contents(root) == current
    tables = Snapshot.open(root).manifest["tables"]
    uri = next(row["uri"] for row in tables if row["name"] == "quality_scores")
    configuration = DeltaTable(str(root / uri)).metadata().configuration
    assert configuration["delta.deletedFileRetentionDuration"] == "interval 7 days"
    assert configuration["delta.logRetentionDuration"] == "interval 7 days"


def test_bounded_evidence_sweep_keeps_tree_and_reports_hardlinks(tmp_path):
    import os
    from time import monotonic, time

    from app.gold.evidence import SCHEMA
    from app.gold.fragment_index import FragmentIndex
    from app.gold.maintenance import _LiveSweep, _sweep_evidence

    root = tmp_path / "input"
    data = root / "data"
    data.mkdir(parents=True)
    live = data / ("a" * 64 + ".parquet")
    dead = data / ("b" * 64 + ".parquet")
    live.write_bytes(b"live")
    dead.write_bytes(b"obsolete")
    old = time() - 172800
    os.utime(dead, (old, old))
    sibling = tmp_path / "linked.parquet"
    sibling.hardlink_to(dead)
    tree = FragmentIndex(root).updated(
        None,
        {(10,): {"uri": f"data/{live.name}", "hash": live.stem, "rows": 1, "partition": [10]}},
    )
    doc = {"schema_id": SCHEMA, "tables": [{"name": "CONT_ZC", "parts_root": tree}]}
    from app.gold.common import atomic_json, digest

    identity = digest(doc)
    atomic_json(root / f"{identity}.json", doc)
    atomic_json(root / "current.json", {"publication_id": identity})
    sweep = _LiveSweep(monotonic() + 10, time() - 86400)
    _sweep_evidence(root, set(), sweep, pointer=True)
    assert not dead.exists()
    assert sibling.read_bytes() == b"obsolete"
    assert live.is_file()
    assert (root / tree["uri"]).is_file()
    assert sweep.files == 1
    assert sweep.physical == 0


def _manifest(root, publication, previous, tables, dependencies, input_id="b" * 64):
    from app.gold.common import atomic_json, digest
    from app.gold.publications import MANIFEST_SCHEMA, POINTER_SCHEMA

    manifest = {
        "schema_id": MANIFEST_SCHEMA,
        "publication_id": publication,
        "environment": "test",
        "plant": "AV",
        "created_at": "2026-12-01T00:00:00+00:00",
        "previous_publication_id": previous,
        "input_publication_id": input_id,
        "tables": tables,
        "coverage": [],
        "dependencies": dependencies,
        "source_mode": "confirmed",
    }
    hashed = digest(manifest)
    (root / "publications").mkdir(parents=True, exist_ok=True)
    atomic_json(
        root / "publications" / f"{publication}.json",
        {**manifest, "manifest_hash": hashed},
    )
    atomic_json(
        root / "current.json",
        {
            "schema_id": POINTER_SCHEMA,
            "generation": 1 if previous is None else 2,
            "publication_id": publication,
            "manifest_uri": f"publications/{publication}.json",
            "manifest_hash": hashed,
        },
    )
    return manifest


def test_independent_input_dependencies_keep_their_identity():
    from app.gold.maintenance import _carried_dependencies

    evidence = "c" * 64
    manifest = {
        "dependencies": [
            {"table": "quality_scores", "input_versions": {"productions": 1}},
            {
                "kind": "independent-input",
                "input_versions": {},
                "evidence_id": evidence,
                "lane": "live",
            },
        ]
    }
    refs = {
        "quality_scores": {"delta_version": 4},
        "productions": {"delta_version": 3},
    }
    carried = _carried_dependencies(manifest, refs)
    assert carried[0] == {"table": "quality_scores", "input_versions": {"productions": 3}}
    assert carried[1] == manifest["dependencies"][1]


def test_pins_cover_score_bases_archive_and_cdf_cursors(tmp_path):
    import pyarrow as pa

    from app.gold.common import atomic_json
    from app.gold.maintenance import _pinned_publications
    from app.gold.publications import envelope

    root = tmp_path / "published"
    root.mkdir()
    basis = "a" * 64
    current = "b" * 64
    cursor = "c" * 64
    _manifest(root, basis, None, [], [])
    _manifest(root, cursor, basis, [], [])
    table = root / "tables" / "quality_scores"
    write_deltalake(table, pa.table({"basis_publication_id": [basis]}))
    evidence = "d" * 64
    (root / "evidence").mkdir()
    atomic_json(
        root / "evidence" / f"{evidence}.json",
        {"silver_refs": {"LISTA_RECH": {"version": 4}}, "source_vector": [cursor]},
    )
    dependency = {
        "kind": "independent-input",
        "input_versions": {},
        "evidence_id": evidence,
        "lane": "live",
    }
    _manifest(
        root,
        current,
        basis,
        [{"name": "quality_scores", "uri": "tables/quality_scores", "delta_version": 0}],
        [dependency],
    )
    archive = root / "live-archive"
    archive.mkdir()
    atomic_json(archive / "root.json", {"cursor": {"publication_id": basis, "complete": False}})
    atomic_json(archive / "accreditation.json", {"publication_id": cursor, "equal": True})
    _, manifest = envelope(root)
    pinned = _pinned_publications(root, manifest)
    assert {basis, current, cursor} <= pinned


def test_input_keep_protects_the_active_reconciliation(tmp_path):
    from app.gold.common import atomic_json
    from app.gold.maintenance import _input_keep

    published = tmp_path / "published"
    published.mkdir()
    evidence = "c" * 64
    _manifest(
        published,
        "a" * 64,
        None,
        [],
        [
            {
                "kind": "independent-input",
                "input_versions": {},
                "evidence_id": evidence,
                "lane": "live",
            }
        ],
    )
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    current, previous, base = "d" * 64, "e" * 64, "f" * 64
    atomic_json(
        inputs / "current.json",
        {"publication_id": current, "previous_publication_id": previous},
    )
    for identity in (current, previous, base, evidence):
        atomic_json(inputs / f"{identity}.json", {"silver_refs": {"LISTA_RECH": {"version": 1}}})
    active = tmp_path / "checkpoint" / "reconciliation"
    active.mkdir(parents=True)
    atomic_json(active / "active.json", {"base": base, "target": "9" * 64})
    keep = _input_keep(published, inputs)
    assert {evidence, current, previous, base, "b" * 64} <= keep
    assert "9" * 64 not in keep


def test_unreadable_reconciliation_blocks_deletion(tmp_path):
    from app.gold.maintenance import release_space

    published = tmp_path / "published"
    published.mkdir()
    _manifest(published, "a" * 64, None, [], [])
    orphan = tmp_path / "inputs" / "data" / "orphan.parquet"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"x" * 128)
    active = tmp_path / "checkpoint" / "reconciliation" / "active.json"
    active.parent.mkdir(parents=True)
    active.write_text("{", encoding="utf-8")
    with pytest.raises(IntegrityError, match="reconciliation"):
        release_space(published)
    assert orphan.read_bytes() == b"x" * 128


def test_dry_run_reports_recoverable_bytes_without_deleting(tmp_path, capsys):
    import pyarrow as pa

    from app.gold.maintenance import release_space

    root = tmp_path / "published"
    root.mkdir()
    table = root / "tables" / "quality_scores"
    write_deltalake(table, pa.table({"basis_publication_id": ["a" * 64], "value": [1]}))
    write_deltalake(
        table,
        pa.table({"basis_publication_id": ["a" * 64], "value": [2]}),
        mode="overwrite",
    )
    publication = "b" * 64
    _manifest(
        root,
        "a" * 64,
        None,
        [],
        [],
    )
    _manifest(
        root,
        publication,
        "a" * 64,
        [{"name": "quality_scores", "uri": "tables/quality_scores", "delta_version": 1}],
        [{"table": "quality_scores", "input_versions": {}}],
    )
    before = sorted(path.name for path in table.glob("*.parquet"))
    assert len(before) == 2
    version = DeltaTable(str(table)).version()
    assert main(["release-space", "--root", str(root), "--dry-run"]) == 0
    reported = capsys.readouterr().out
    assert '"status": "DRY_RUN"' in reported
    assert '"physical_bytes_released": 0' in reported
    result = release_space(root, dry_run=True)
    assert result["recoverable_bytes"] > 0
    assert result["physical_bytes_released"] == 0
    assert DeltaTable(str(table)).version() == version
    assert sorted(path.name for path in table.glob("*.parquet")) == before
