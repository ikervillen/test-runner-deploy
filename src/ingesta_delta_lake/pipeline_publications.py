"""Producer-owned immutable Silver snapshots; readers never open active SQLite."""

import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import portalocker
import pyarrow as pa
from deltalake import DeltaTable

from .common import IntegrityError, canonical, digest, now, slot_stamp
from .exchange_storage import compacted_path, open_document
from .lista_ar import CODE_FIELDS
from .runtime import atomic_json

_WINDOWS = os.name == "nt"
_POINTER_ATTEMPTS = 5


def schema_hash(schema):
    return digest([(f.name, str(f.type), f.nullable) for f in schema])


def _read(path):
    with open_document(path) as stream:
        return json.load(stream)


def _read_pointer(path):
    for attempt in range(_POINTER_ATTEMPTS):
        try:
            return _read(path)
        except PermissionError as error:
            # NTFS may briefly deny the open while the producer replaces the pointer.
            if (
                not _WINDOWS
                or getattr(error, "winerror", None) not in (None, 5, 32, 33)
                or attempt == _POINTER_ATTEMPTS - 1
            ):
                raise
            time.sleep(0.01 * (attempt + 1))


def _inside(root, relative):
    if not isinstance(relative, str) or "\\" in relative or ":" in relative:
        raise IntegrityError("Invalid publication path")
    path = Path(relative)
    resolved = (root / path).resolve()
    if path.is_absolute() or ".." in path.parts or not resolved.is_relative_to(root.resolve()):
        raise IntegrityError("Publication path escapes its store")
    return resolved


def immutable_json(path, value):
    if path.exists() or compacted_path(path).is_file():
        if canonical(_read(path)) != canonical(value):
            raise IntegrityError("Immutable publication identity was reused")
        return
    atomic_json(path, value)


class SilverSnapshot:
    def __init__(self, storage, manifest):
        self.storage, self.manifest = storage, manifest
        payload = {k: v for k, v in manifest.items() if k != "publication_id"}
        if manifest.get("schema_id") != "fenix-silver-snapshot-v1" or digest(
            payload
        ) != manifest.get("publication_id"):
            raise IntegrityError("Invalid Silver publication hash or schema")

    @classmethod
    def open(cls, storage, *, publication_id=None):
        root = storage.exchange / "silver"
        if publication_id is None:
            pointer = _read_pointer(root / "current.json")
            publication_id = pointer["publication_id"]
        if (
            not isinstance(publication_id, str)
            or len(publication_id) != 64
            or any(c not in "0123456789abcdef" for c in publication_id)
        ):
            raise IntegrityError("Invalid Silver publication identity")
        manifest = _read(root / "publications" / (publication_id + ".json"))
        if manifest.get("publication_id") != publication_id:
            raise IntegrityError("Silver pointer differs from its immutable snapshot")
        return cls(storage, manifest)

    def control(self, family):
        ref = self.manifest.get("controls", {}).get(family)
        if ref is None:
            raise IntegrityError("Silver publication has no confirmed control projection")
        value = _read(_inside(self.storage.exchange / "silver", ref["uri"]))
        if (
            digest(value) != ref["hash"]
            or value.get("schema_id") != "fenix-control-snapshot-v1"
            or value.get("family") != family
        ):
            raise IntegrityError("Control projection differs from its immutable proof")
        table_ref = self.manifest["tables"].get(family)
        if table_ref and (
            value["control_id"] != table_ref["control_id"]
            or value["version"] != table_ref["version"]
        ):
            raise IntegrityError("Control projection differs from its confirmed table")
        return value

    def table(self, family):
        ref = self.manifest["tables"][family]
        table = DeltaTable(str(_inside(self.storage.silver, ref["uri"])), version=ref["version"])
        if (
            table.metadata().id != ref["table_id"]
            or schema_hash(pa.schema(table.schema().to_arrow())) != ref["schema_id"]
        ):
            raise IntegrityError("Published Silver table identity or schema changed")
        return table

    def batches(self, family, *, batch_size, expression=None):
        yield from (
            self.table(family)
            .to_pyarrow_dataset()
            .scanner(filter=expression, batch_size=batch_size, use_threads=False)
            .to_batches()
        )


def _carry_slot_receipts(recent, previous):
    """Keep acknowledged late receipts across a newer publication of the family."""
    covered = {(row[2], slot_stamp(row[3])) for row in recent}
    carried = [row for row in previous if row[4] and (row[2], slot_stamp(row[3])) not in covered]
    return [*carried[-128:], *recent]


def publish_family(
    config,
    storage,
    *,
    lane,
    identity,
    family,
    captured_ids=(),
    slot_receipts=None,
    coverage_rows=(),
):
    lock = storage.silver / f".writer-{config.plant}-{family}.lock"
    with portalocker.Lock(str(lock), mode="a", timeout=0):
        return _publish_family(
            config,
            storage,
            lane=lane,
            identity=identity,
            family=family,
            captured_ids=captured_ids,
            slot_receipts=slot_receipts,
            coverage_rows=coverage_rows,
        )


def _publish_family(
    config,
    storage,
    *,
    lane,
    identity,
    family,
    captured_ids=(),
    slot_receipts=None,
    coverage_rows=(),
):
    """Called by the owner only after this family's confirmed transformation."""
    cfg = replace(config, family=family)
    if not cfg.control_path.exists():
        return None
    with closing(sqlite3.connect(cfg.control_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if db.execute(
            "SELECT 1 FROM batches WHERE state IN ('PREPARED','WRITING','UNKNOWN') LIMIT 1"
        ).fetchone():
            raise IntegrityError("Cannot publish unconfirmed ingestion work")
        settings = dict(db.execute("SELECT key,value FROM settings"))
        table = (
            DeltaTable(str(cfg.table_path))
            if DeltaTable.is_deltatable(str(cfg.table_path))
            else None
        )
        version = table.version() if table is not None else None
        if settings.get("last_version", "None") != str(version):
            raise IntegrityError("Silver table does not match its owner's confirmation")
        control_id = settings["control_id"]
        operation, confirmed_at = None, None
        if table is not None:
            accepted = db.execute(
                "SELECT operation_id,confirmed_at FROM batches WHERE delta_version=? "
                "AND confirmed_at IS NOT NULL ORDER BY confirmed_at LIMIT 1",
                (version,),
            ).fetchone()
            if accepted is None:
                raise IntegrityError("Silver version lacks an owner's receipt")
            operation, confirmed_at = accepted
            commit = table.history(1)[0]
            if commit.get("ingesta_operation_id") != operation or (
                commit.get("ingesta_control_id") != control_id
                or commit.get("ingesta_contract") != cfg.contract.name
                or commit.get("ingesta_plant") != cfg.plant
            ):
                raise IntegrityError("Silver commit provenance differs from its owner's receipt")
        horizons = {
            name: json.loads(settings.get(name) or "{}")
            for name in ("observed_until", "live_until")
        }
        rejected = [
            r[0] for r in db.execute("SELECT row_hash FROM review_rejections ORDER BY row_hash")
        ]
        if cfg.read_max_rows is not None and len(rejected) > cfg.read_max_rows:
            raise IntegrityError("Review publication exceeds its explicit row budget")
        from .pipeline_control import confirmed_control

        cases, meta, extra = confirmed_control(
            cfg, db, settings, version, allow_empty=True, live_registry=lane == "live"
        )
        if (
            cfg.read_max_rows is not None
            and len(cases) + len(extra.get("composition", {})) > cfg.read_max_rows
        ):
            raise IntegrityError("Control publication exceeds its explicit row budget")
        control_payload = {
            "schema_id": "fenix-control-snapshot-v1",
            "family": family,
            "control_id": control_id,
            "version": version,
            "cases": cases,
            "meta": meta,
            "extra": extra,
            "archive_context": cfg.archive_context,
            "processing_window": cfg.processing_window,
        }
    root = storage.exchange / "silver"
    root.mkdir(parents=True, exist_ok=True)
    refs, controls, parent, coverage_root = {}, {}, None, None
    if (root / "current.json").exists():
        previous = SilverSnapshot.open(storage)
        if previous.manifest["identity"] != identity or previous.manifest["lane"] != lane:
            raise IntegrityError("Silver publication belongs to another lane")
        refs = dict(previous.manifest["tables"])
        controls = dict(previous.manifest.get("controls", {}))
        parent = previous.manifest["publication_id"]
        coverage_root = previous.manifest.get("coverage_root")
    proof = digest(control_payload)
    (root / "controls").mkdir(exist_ok=True)
    immutable_json(root / "controls" / (proof + ".json"), control_payload)
    controls[family] = {"hash": proof, "uri": "controls/" + proof + ".json"}
    if lane == "live" and family in CODE_FIELDS:
        # These AR dictionaries are accepted snapshots. The scheduler window
        # does not select their codes or reviews.
        controls[family]["ar_semantic_hash"] = digest(
            {key: value for key, value in control_payload.items() if key != "processing_window"}
        )
    if table is not None:
        previous_ref = refs.get(family, {})
        owner_confirmed_at = confirmed_at
        confirmed_at = (
            previous_ref.get("confirmed_at") if previous_ref.get("version") == version else now()
        )
        if not captured_ids and previous_ref.get("version") == version:
            captured_ids = previous_ref.get("captured_ids", ())
        refs[family] = {
            "uri": cfg.table_path.relative_to(storage.silver).as_posix(),
            "table_id": table.metadata().id,
            "version": version,
            "control_id": control_id,
            "operation_id": operation,
            "confirmed_at": confirmed_at,
            "owner_confirmed_at": owner_confirmed_at,
            "schema_id": schema_hash(pa.schema(table.schema().to_arrow())),
            "captured_ids": list(captured_ids),
            "rejected_hashes": rejected,
            **horizons,
        }
        if callable(slot_receipts):
            slot_receipts = slot_receipts() if coverage_root is None else None
        if slot_receipts is not None and coverage_root is None:
            refs[family]["slot_receipts"] = _carry_slot_receipts(
                slot_receipts, previous_ref.get("slot_receipts", ())
            )
        elif "slot_receipts" in previous_ref:
            refs[family]["slot_receipts"] = previous_ref["slot_receipts"]
    old_root = coverage_root
    if coverage_rows:
        from .pipeline_coverage import Coverage

        coverage_root = Coverage(root, old_root).updated(coverage_rows)
    if (
        parent
        and refs == previous.manifest["tables"]
        and controls == previous.manifest.get("controls", {})
        and coverage_root == old_root
    ):
        return previous.manifest
    payload = {
        "schema_id": "fenix-silver-snapshot-v1",
        "lane": lane,
        "identity": identity,
        "tables": refs,
        "controls": controls,
        "parent": parent,
    }
    if coverage_root is not None:
        payload["coverage_root"] = coverage_root
    return _promote_silver(root, payload)


def publish_coverage(storage, identity, records):
    """Reconcile the historical input journal without copying Silver facts."""
    root = storage.exchange / "silver"
    if not records or not (root / "current.json").is_file():
        return
    from .pipeline_coverage import Coverage

    previous = SilverSnapshot.open(storage).manifest
    if previous["identity"] != identity or previous["lane"] != "live":
        raise IntegrityError("Silver coverage belongs to another lane")
    old = previous.get("coverage_root")
    updated = Coverage(root, old).updated(records)
    if updated != old:
        payload = {key: value for key, value in previous.items() if key != "publication_id"}
        payload.update(coverage_root=updated, parent=previous["publication_id"])
        _promote_silver(root, payload)


def _promote_silver(root, payload):
    publication_id = digest(payload)
    manifest = {**payload, "publication_id": publication_id}
    publications = root / "publications"
    publications.mkdir(exist_ok=True)
    immutable_json(publications / (publication_id + ".json"), manifest)
    atomic_json(root / "current.json", {"publication_id": publication_id})
    return manifest


def confirmation_age(ref, technical_now):
    from datetime import datetime

    stamp = datetime.fromisoformat(ref["confirmed_at"])
    if stamp.tzinfo is None or technical_now.tzinfo is None:
        raise IntegrityError("Archive clocks require timezone-aware confirmation instants")
    return (technical_now - stamp).total_seconds()
