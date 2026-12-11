"""Delta compaction and VACUUM as Gold operations, so the publisher stays the only author.

Every commit in a Gold table must belong to a publication, or the next publication
refuses to write. Maintenance commits carry their own operation id and the content
hash of the version they rewrite; a maintenance publication then pins the new versions,
whose rows are identical. VACUUM deletes a file only when no protected publication
pins it: the current and previous publications, a pending operation, a reader, a
score basis, the archive cursor chain, or a CDF cursor that names a publication here.
Dependencies are checked before any file is removed.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import portalocker
from deltalake import CommitProperties, DeltaTable

from .common import IntegrityError, atomic_json, digest, read_json, utc_now, within
from .publications import RETENTION, Snapshot, envelope, promote, reference

SCHEMA = "gold-maintenance-v1"
MAX_KEEP_DAYS = 3650


def maintain(
    root: Path,
    *,
    keep_days: int,
    now: datetime | None = None,
    failpoint: Callable[[str], None] | None = None,
    compact: bool = True,
    pinned_only: bool = False,
) -> dict[str, Any]:
    if type(keep_days) is not int or not 1 <= keep_days <= MAX_KEEP_DAYS:
        raise IntegrityError(f"Publication retention must be 1-{MAX_KEEP_DAYS} days")
    root = Path(root).resolve(strict=True)
    with (
        portalocker.Lock(root / "pipeline.lock", timeout=0),
        portalocker.Lock(root / "writer.lock", timeout=0),
    ):
        result = _maintain(
            root,
            keep_days,
            now or datetime.now(UTC),
            failpoint or (lambda _: None),
            compact=compact,
            pinned_only=pinned_only,
        )
        atomic_json(root / "maintenance-status.json", {**result, "last_success_at": utc_now()})
    return result


def release_space(
    root: Path, *, now: datetime | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Drop obsolete Parquet on the current Gold volume without rewriting scores.

    Live is included. The current publication, its previous base, a pending
    operation, every reader pin, score bases, the archive cursor and the CDF
    cursor keep their files. Business rows in the current snapshot stay.
    FENIX_RELEASE is not required and is not enabled. ``dry_run`` reports the
    physical bytes that would be freed and deletes nothing.
    """
    published, inputs = _layout(Path(root))
    _, manifest = envelope(published)
    current = {ref["name"]: ref for ref in manifest["tables"]}
    _require_evidence(published, _carried_dependencies(manifest, current))
    _pinned_publications(published, manifest)
    keep = _input_keep(published, inputs)
    from .evidence import release_unreferenced

    preview = release_unreferenced(inputs, keep, apply=False) if inputs is not None else (0, 0, 0)
    if dry_run:
        recoverable, files = _vacuum_preview(published, manifest)
        return {
            "status": "DRY_RUN",
            "recoverable_bytes": recoverable + preview[2],
            "physical_bytes_released": 0,
            "files_vacuumed": files,
            "inputs_released": {
                "files": preview[0],
                "logical_bytes": preview[1],
                "physical_bytes": preview[2],
            },
        }
    result = maintain(published, keep_days=1, now=now, compact=False, pinned_only=True)
    physical = sum(table.get("physical_bytes", 0) for table in result.get("tables", {}).values())
    if inputs is not None:
        removed, logical, input_physical = release_unreferenced(inputs, keep, apply=True)
        result["inputs_released"] = {
            "files": removed,
            "logical_bytes": logical,
            "physical_bytes": input_physical,
        }
        physical += input_physical
    result["physical_bytes_released"] = physical
    result["recoverable_bytes"] = physical
    return result


def _maintain(root, keep_days, now, failpoint, *, compact, pinned_only):
    pointer, manifest = envelope(root)
    current = {ref["name"]: ref for ref in manifest["tables"]}
    _require_evidence(root, _carried_dependencies(manifest, current))
    path, journal = _journal(root, manifest["publication_id"], keep_days, now, compact, pinned_only)
    operation = journal["operation_id"]
    if manifest["publication_id"] == operation:
        return _acknowledge(root, path, journal, "MAINTAINED", {})
    if manifest["publication_id"] != journal["base_publication_id"]:
        raise IntegrityError("Pending maintenance belongs to another publication")
    Snapshot.open(root, require_gold_contract=True)
    horizon = now - timedelta(days=journal["keep_days"])
    only = _pinned_publications(root, manifest) if journal.get("pinned_only") else None
    retained = _retained_versions(root, horizon, manifest["publication_id"], only)
    prepared = []
    for ref in manifest["tables"]:
        prepared.append(
            _prepare_table(
                root,
                ref,
                operation,
                compact=bool(journal.get("compact", True)),
            )
        )
        failpoint(f"table:{ref['name']}")
    refs = {item["ref"]["name"]: item["ref"] for item in prepared}
    _carried_dependencies(manifest, refs)
    tables = {}
    for item in prepared:
        name = item["ref"]["name"]
        refs[name], tables[name] = _vacuum_table(root, item, operation, retained.get(name, set()))
    dependencies = _carried_dependencies(manifest, refs)
    if all(refs[row["name"]] == row for row in manifest["tables"]):
        return _acknowledge(root, path, journal, "UNCHANGED", tables)
    promote(
        root,
        list(refs.values()),
        environment=manifest["environment"],
        plant=manifest["plant"],
        input_id=manifest["input_publication_id"],
        operation_id=operation,
        generation=pointer["generation"] + 1,
        previous=pointer["publication_id"],
        coverage=manifest["coverage"],
        dependencies=dependencies,
        contract=manifest["contract"],
    )
    Snapshot.open(root, require_gold_contract=True)
    return _acknowledge(root, path, journal, "MAINTAINED", tables)


def _journal(root, base, keep_days, now, compact, pinned_only):
    pending = [
        (path, state)
        for path in sorted((root / "operations").glob("*.json"))
        if (state := read_json(path))["state"] != "ACKNOWLEDGED"
    ]
    if len(pending) == 1 and pending[0][1].get("schema_id") == SCHEMA:
        return pending[0]
    if pending:
        raise IntegrityError("Recover the pending publication before maintenance")
    operation = digest([SCHEMA, base, keep_days, now.isoformat(), compact, pinned_only])
    state = {
        "schema_id": SCHEMA,
        "operation_id": operation,
        "base_publication_id": base,
        "keep_days": keep_days,
        "compact": compact,
        "pinned_only": pinned_only,
        "state": "PREPARED",
    }
    path = root / "operations" / f"{operation}.json"
    atomic_json(path, state)
    return path, state


def _acknowledge(root, path, journal, status, tables):
    journal["state"] = "ACKNOWLEDGED"
    atomic_json(path, journal)
    return {
        "status": status,
        "publication_id": envelope(root)[1]["publication_id"],
        "tables": tables,
    }


def _retained_versions(root: Path, horizon: datetime, current: str, only) -> dict[str, set[int]]:
    keep: dict[str, set[int]] = {}
    for path in (root / "publications").glob("*.json"):
        if only is not None and path.stem not in only:
            continue
        _, manifest = envelope(root, path.stem)
        if (
            only is None
            and path.stem != current
            and datetime.fromisoformat(manifest["created_at"]) < horizon
        ):
            continue
        for ref in manifest["tables"]:
            keep.setdefault(ref["name"], set()).add(ref["delta_version"])
    return keep


def _pinned_publications(root: Path, manifest: dict) -> set[str]:
    pinned = {manifest["publication_id"]}
    previous = manifest.get("previous_publication_id")
    if isinstance(previous, str):
        pinned.add(previous)
    for path in sorted((root / "operations").glob("*.json")):
        state = read_json(path)
        if state.get("state") == "ACKNOWLEDGED":
            continue
        base = state.get("base_publication_id")
        if not isinstance(base, str):
            raise IntegrityError("Pending operation does not name its base publication")
        pinned.add(base)
    folder = root / "readers"
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            try:
                value = read_json(path)
            except (OSError, ValueError, IntegrityError) as exc:
                raise IntegrityError("Gold reader pin is unreadable") from exc
            identity = value.get("publication_id") if isinstance(value, dict) else None
            if not isinstance(identity, str):
                raise IntegrityError("Gold reader pin is unreadable")
            if not (root / "publications" / f"{identity}.json").is_file():
                raise IntegrityError("Gold reader pin names a missing publication")
            pinned.add(identity)
    pinned.update(_basis_publications(root, manifest))
    pinned.update(_archive_publications(root, manifest))
    pinned.update(_cdf_publications(root, manifest))
    return pinned


def _layout(root: Path) -> tuple[Path, Path | None]:
    root = root.resolve(strict=True)
    if (root / "published" / "current.json").is_file():
        published = root / "published"
        inputs = root / "inputs"
    else:
        published = root
        inputs = root.parent / "inputs"
    if not (published / "current.json").is_file():
        raise IntegrityError("Gold publication pointer is missing")
    return published, inputs if (inputs / "current.json").is_file() else None


def _input_keep(published: Path, inputs: Path | None = None) -> set[str]:
    """Inputs still required to publish, recover, or resume a CDF cursor."""
    keep: set[str] = set()
    try:
        _, manifest = envelope(published)
    except (OSError, ValueError, IntegrityError) as exc:
        raise IntegrityError("Published input pin is unreadable") from exc
    pinned = manifest.get("input_publication_id")
    if isinstance(pinned, str):
        keep.add(pinned)
    for dependency in manifest.get("dependencies", []):
        if dependency.get("kind") != "independent-input":
            continue
        evidence = dependency.get("evidence_id")
        if not isinstance(evidence, str):
            raise IntegrityError("Independent input dependency is incomplete")
        if inputs is not None and (inputs / f"{evidence}.json").is_file():
            keep.add(evidence)
    operations = published / "operations"
    if operations.is_dir():
        for path in sorted(operations.glob("*.json")):
            try:
                state = read_json(path)
            except (OSError, ValueError, IntegrityError) as exc:
                raise IntegrityError("Pending operation pin is unreadable") from exc
            if state.get("schema_id") == SCHEMA or state.get("state") == "ACKNOWLEDGED":
                continue
            base = state.get("input_publication_id")
            if not isinstance(base, str):
                raise IntegrityError("Pending operation does not name its input")
            keep.add(base)
    active = published.parent / "checkpoint" / "reconciliation" / "active.json"
    if active.is_file():
        try:
            record = read_json(active)
        except (OSError, ValueError, IntegrityError) as exc:
            raise IntegrityError("Active reconciliation is unreadable") from exc
        base = record.get("base")
        if not isinstance(base, str):
            raise IntegrityError("Active reconciliation does not name its base")
        keep.add(base)
        for key in ("target", "archive"):
            value = record.get(key)
            if not isinstance(value, str):
                continue
            if inputs is None or (inputs / f"{value}.json").is_file():
                keep.add(value)
    if inputs is not None:
        try:
            pointer = read_json(inputs / "current.json")
        except (OSError, ValueError, IntegrityError) as exc:
            raise IntegrityError("Input cursor is unreadable") from exc
        current = pointer.get("publication_id")
        if not isinstance(current, str):
            raise IntegrityError("Input cursor is unreadable")
        keep.add(current)
        previous = pointer.get("previous_publication_id")
        if isinstance(previous, str):
            keep.add(previous)
        from .evidence import reader_pins

        keep.update(reader_pins(inputs))
    return keep


def _prepare_table(root, ref, operation, *, compact):
    path = within(root, ref["uri"])
    table = DeltaTable(str(path))
    if (
        table.version() != ref["delta_version"]
        and table.history(1)[0].get("gold_operation_id") != operation
    ):
        raise IntegrityError(f"{ref['name']}: table has commits outside any publication")
    metadata = {"gold_operation_id": operation}
    content = _commit(path, ref["delta_version"]).get("gold_content_hash")
    if content is not None:
        metadata["gold_content_hash"] = content
    properties = CommitProperties(custom_metadata=metadata)
    before = len(table.file_uris())
    table.alter.set_table_properties(
        RETENTION, raise_if_not_exists=False, commit_properties=properties
    )
    table = DeltaTable(str(path))
    compacted = (
        table.optimize.compact(commit_properties=properties) if compact else {"numFilesRemoved": 0}
    )
    table = DeltaTable(str(path))
    prepared = (
        ref
        if table.version() == ref["delta_version"]
        else reference(root, ref["name"], ref["uri"], table.version(), operation)
    )
    return {
        "ref": prepared,
        "path": path,
        "properties": properties,
        "before": before,
        "compacted": compacted["numFilesRemoved"],
    }


def _vacuum_table(root, prepared, operation, keep_versions):
    path = prepared["path"]
    properties = prepared["properties"]
    versions = sorted(keep_versions)
    planned = DeltaTable(str(path)).vacuum(
        retention_hours=0,
        dry_run=True,
        enforce_retention_duration=False,
        keep_versions=versions,
        commit_properties=properties,
    )
    vacuumed = DeltaTable(str(path)).vacuum(
        retention_hours=0,
        dry_run=False,
        enforce_retention_duration=False,
        keep_versions=versions,
        commit_properties=properties,
    )
    table = DeltaTable(str(path))
    ref = prepared["ref"]
    stats = {
        "files_before": prepared["before"],
        "files_after": len(table.file_uris()),
        "files_compacted": prepared["compacted"],
        "files_vacuumed": len(vacuumed),
        "physical_bytes": _physical_bytes(planned, path),
    }
    if table.version() == ref["delta_version"]:
        return ref, stats
    return reference(root, ref["name"], ref["uri"], table.version(), operation), stats


def _carried_dependencies(manifest, refs) -> list[dict]:
    """Refresh table versions and keep independent-input dependencies intact."""
    versions = {name: ref["delta_version"] for name, ref in refs.items()}
    carried = []
    for dependency in manifest.get("dependencies", []):
        if dependency.get("kind"):
            parents = dependency.get("input_versions", {})
            if not isinstance(parents, dict):
                raise IntegrityError("Gold dependency is incomplete")
            if dependency.get("kind") == "independent-input" and (
                not isinstance(dependency.get("evidence_id"), str) or not dependency.get("lane")
            ):
                raise IntegrityError("Independent input dependency is incomplete")
            if any(versions.get(key) != value for key, value in parents.items()):
                raise IntegrityError("Derived dependencies belong to incompatible source versions")
            carried.append(dict(dependency))
            continue
        table = dependency.get("table")
        parents = dependency.get("input_versions")
        if not isinstance(table, str) or not isinstance(parents, dict):
            raise IntegrityError("Table dependency is incomplete")
        try:
            refreshed = {parent: versions[parent] for parent in parents}
        except KeyError as exc:
            raise IntegrityError("Table dependency names a missing source") from exc
        carried.append({"table": table, "input_versions": refreshed})
    return carried


def _require_evidence(root: Path, dependencies: list[dict]) -> None:
    for dependency in dependencies:
        if dependency.get("kind") != "independent-input":
            continue
        path = root / "evidence" / f"{dependency['evidence_id']}.json"
        if not path.is_file():
            raise IntegrityError("Independent input evidence is missing")


def _basis_publications(root: Path, manifest: dict) -> set[str]:
    ref = next((item for item in manifest["tables"] if item["name"] == "quality_scores"), None)
    if ref is None:
        return set()
    table = DeltaTable(str(within(root, ref["uri"])), version=ref["delta_version"])
    if "basis_publication_id" not in table.schema().to_arrow().names:
        return set()
    found: set[str] = set()
    for batch in table.to_pyarrow_dataset().to_batches(columns=["basis_publication_id"]):
        for value in batch.column(0).to_pylist():
            if isinstance(value, str) and value:
                found.add(value)
    for identity in found:
        if not (root / "publications" / f"{identity}.json").is_file():
            raise IntegrityError("Score basis publication is missing")
    return found


def _archive_publications(root: Path, manifest: dict) -> set[str]:
    archive = root / "live-archive"
    pinned = _archive_markers(root, archive)
    cursor_path = archive / "root.json"
    if not cursor_path.is_file():
        return pinned
    try:
        state = read_json(cursor_path)
    except (OSError, ValueError, IntegrityError) as exc:
        raise IntegrityError("Archive cursor is unreadable") from exc
    identity = (state.get("cursor") or {}).get("publication_id")
    if not isinstance(identity, str):
        return pinned
    current = manifest["publication_id"]
    seen: set[str] = set()
    while isinstance(current, str) and current not in seen:
        seen.add(current)
        if not (root / "publications" / f"{current}.json").is_file():
            raise IntegrityError("Archive cursor publication is missing")
        pinned.add(current)
        if current == identity:
            return pinned
        _, record = envelope(root, current)
        current = record.get("previous_publication_id")
    raise IntegrityError("Archive cursor is outside the confirmed publication chain")


def _archive_markers(root: Path, archive: Path) -> set[str]:
    pinned: set[str] = set()
    if not archive.is_dir():
        return pinned
    for name in ("accreditation.json", "reader.json"):
        path = archive / name
        if not path.is_file():
            continue
        try:
            value = read_json(path)
        except (OSError, ValueError, IntegrityError) as exc:
            raise IntegrityError("Archive dependency is unreadable") from exc
        identity = value.get("publication_id")
        if not isinstance(identity, str):
            continue
        if not (root / "publications" / f"{identity}.json").is_file():
            raise IntegrityError("Archive dependency names a missing publication")
        pinned.add(identity)
    return pinned


def _cdf_publications(root: Path, manifest: dict) -> set[str]:
    """Gold publications named by the evidence that stores the CDF cursor."""
    pinned: set[str] = set()
    for dependency in manifest.get("dependencies", []):
        if dependency.get("kind") != "independent-input":
            continue
        path = root / "evidence" / f"{dependency['evidence_id']}.json"
        if not path.is_file():
            raise IntegrityError("CDF cursor evidence is missing")
        try:
            document = read_json(path)
        except (OSError, ValueError, IntegrityError) as exc:
            raise IntegrityError("CDF cursor is unreadable") from exc
        cursor = document.get("silver_refs")
        if cursor is not None and not isinstance(cursor, dict):
            raise IntegrityError("CDF cursor is unreadable")
        vector = document.get("source_vector") or []
        if isinstance(vector, dict):
            vector = list(vector.values())
        if not isinstance(vector, list):
            raise IntegrityError("CDF cursor is unreadable")
        for item in vector:
            if isinstance(item, str) and (root / "publications" / f"{item}.json").is_file():
                pinned.add(item)
    return pinned


def _vacuum_preview(root: Path, manifest: dict) -> tuple[int, int]:
    only = _pinned_publications(root, manifest)
    retained = _retained_versions(
        root, datetime.now(UTC) - timedelta(days=1), manifest["publication_id"], only
    )
    files = physical = 0
    for ref in manifest["tables"]:
        planned = DeltaTable(str(within(root, ref["uri"]))).vacuum(
            retention_hours=0,
            dry_run=True,
            enforce_retention_duration=False,
            keep_versions=sorted(retained.get(ref["name"], set())),
        )
        files += len(planned)
        physical += _physical_bytes(planned, within(root, ref["uri"]))
    return physical, files


def _physical_bytes(paths, table: Path) -> int:
    total = 0
    for item in paths:
        file = _local_file(item)
        if not file.is_absolute():
            file = table / file
        if not file.is_file():
            continue
        info = file.stat()
        if info.st_nlink == 1:
            total += info.st_size
    return total


def _local_file(item) -> Path:
    text = str(item)
    if not text.startswith("file:"):
        return Path(text)
    parsed = unquote(urlparse(text).path)
    if parsed.startswith("/") and len(parsed) > 2 and parsed[2] == ":":
        parsed = parsed[1:]
    return Path(parsed)


def _commit(path, version):
    log = path / "_delta_log" / f"{version:020d}.json"
    with log.open(encoding="utf-8") as stream:
        for line in stream:
            if "commitInfo" in (entry := json.loads(line)):
                return entry["commitInfo"]
    return {}
