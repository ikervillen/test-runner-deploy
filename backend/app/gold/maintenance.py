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
import os
import stat
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import portalocker
from deltalake import CommitProperties, DeltaTable

from .common import IntegrityError, atomic_json, digest, read_json, utc_now, within
from .publications import RETENTION, Snapshot, envelope, promote, reference

SCHEMA = "gold-maintenance-v1"
MAX_KEEP_DAYS = 3650
LIVE_GRACE = timedelta(hours=24)


CURSOR = "gold-maintenance-cursor-v1"


def _phase_kind(phase):
    # Existing cursors and offline callers use a four-turn numeric cycle.
    return phase if phase == "auxiliary" else phase % 4


def _maintenance_result(status, phase, sweep):
    return {
        "status": status,
        "phase": _phase_kind(phase),
        **sweep.progress(),
        "files": sweep.files,
        "physical_bytes_released": sweep.physical,
        "recoverable_bytes": sweep.recoverable,
        "recoverable_gib": round(sweep.recoverable / 1024**3, 3),
        "retained_replaced_bytes": sweep.retained,
        "isolated_dependencies": sweep.isolated,
    }


def maintain_live(
    root: Path,
    *,
    seconds: float,
    phase: int | Literal["auxiliary"],
    now=None,
    offline=False,
    acknowledged=None,
    history_pending=False,
    plan=None,
) -> dict:
    """Release unreachable storage after scoring, with no Delta data rewrite or new pin."""
    from .industrial import is_industrial

    published, inputs = _layout(root)
    now = now or datetime.now(UTC)
    recent = (now - LIVE_GRACE).timestamp()
    sweep = _LiveSweep(monotonic() + seconds, recent)
    cursor_path = published / "maintenance-cursor.json"
    cursor = {"schema_id": CURSOR}
    try:
        with (
            portalocker.Lock(published / "live.priority.lock", timeout=0),
            portalocker.Lock(published / "pipeline.lock", timeout=0),
            portalocker.Lock(published / "writer.lock", timeout=0),
        ):
            if cursor_path.is_file():
                saved = read_json(cursor_path)
                if saved.get("schema_id") == CURSOR:
                    cursor = saved
            try:
                result = _maintain_live(
                    published,
                    inputs,
                    sweep,
                    phase,
                    now,
                    offline,
                    acknowledged,
                    cursor,
                    is_industrial,
                    history_pending,
                    {} if plan is None else plan,
                )
            except TimeoutError:
                atomic_json(cursor_path, cursor)
                return _maintenance_result("PARTIAL", phase, sweep)
            except Exception:
                # Never resume a partially marked graph after an integrity or I/O error.
                if plan is not None:
                    plan.clear()
                raise
            atomic_json(cursor_path, cursor)
            return result
    except portalocker.exceptions.LockException:
        return _maintenance_result("LIVE_BUSY", phase, sweep)


def _maintain_live(
    published,
    inputs,
    sweep,
    phase,
    now,
    offline,
    acknowledged,
    cursor,
    is_industrial,
    history_pending,
    plan,
):
    pointer, current = envelope(published)
    if not is_industrial(current):
        return _maintenance_result("LEGACY", phase, sweep)
    # Accredited calculation_bases-v2 predecessors go first. The reserve and the
    # historical pin scan must not keep a dispensable copy on disk.
    phase_kind = _phase_kind(phase)
    if phase_kind in (0, 3):
        _release_replaced_bases(published, current, sweep, now)
    if offline and not current.get("business_history"):
        return _maintenance_result("BUSINESS_HISTORY_REQUIRED", phase, sweep)
    pending = _pending_operations(published, acknowledged)
    if offline and pending:
        return _maintenance_result("PENDING_OPERATION", phase, sweep)
    if phase_kind in (0, 1, 2, "auxiliary"):
        sweep.watch(published / "readers", published / "leases", published / "current.json")
    readers = list((published / "readers").glob("*.json")) + [
        path for path in (published / "leases").glob("*.json") if _live_lease(path, now)
    ]
    if offline and readers:
        # Explicit readers may fork from their pin during a request.
        return _maintenance_result("READER_PINNED", phase, sweep)
    floor = _technical_floor(published)
    if offline and floor != current["publication_id"]:
        atomic_json(
            published / "technical-retention.json",
            {
                "schema_id": "gold-offline-technical-floor-v1",
                "publication_id": current["publication_id"],
            },
        )
        floor = current["publication_id"]
    keep_previous = not offline and floor != current["publication_id"]
    previous = None
    if keep_previous and (parent := current.get("previous_publication_id")):
        _, previous = envelope(published, parent)
        if (
            current.get("business_history")
            and not previous.get("business_history")
            and datetime.fromisoformat(previous["created_at"]).timestamp() < sweep.recent
        ):
            keep_previous = False
    if phase_kind == "auxiliary":
        if not pending and not readers:
            _clean_auxiliary(published, sweep, plan)
        else:
            return _maintenance_result("DEPENDENCIES_PINNED", phase, sweep)
        return _maintenance_result("MAINTAINED", phase, sweep)
    if phase_kind == 0 and (pending or readers):
        state = "PENDING_OPERATION" if pending else "READER_PINNED"
        return _maintenance_result(state, phase, sweep)
    if phase_kind in (0, 1, 2):
        guarded, technical = _active_manifests(
            published, current, previous if keep_previous else None, pending, readers, sweep, floor
        )
        if phase_kind == 1 and inputs is not None:
            _clean_inputs(published, inputs, guarded, technical, sweep, acknowledged, plan)
            return _maintenance_result("MAINTAINED", phase, sweep)
        if phase_kind == 2:
            _clean_copied(published, guarded, technical, pending, sweep, plan)
            return _maintenance_result("MAINTAINED", phase, sweep)
        if phase_kind == 1:
            return _maintenance_result("MAINTAINED", phase, sweep)
        if "reconciliation" not in plan:
            _retire_technical_records(published, guarded, technical, sweep, acknowledged, plan)
        _retire_reconciliation_checkpoints(published, inputs, sweep, plan)
        sweep.watches.clear()

    if offline:
        # Only the existing offline Delta migration has an immediate cutover.
        # All technical collectors above retain at least LIVE_GRACE.
        sweep.recent = now.timestamp()

    # Archive proof protects its tables. It does not own Exchange inputs,
    # copied evidence, or acknowledged scheduler records.
    if history_pending and not current.get("business_history"):
        sweep.isolated.append({"scope": "historical_delta", "reason": "archive_pending"})
    if pending or readers:
        return _maintenance_result(
            "PENDING_OPERATION" if pending else "READER_PINNED", phase, sweep
        )

    pins = _pinned_publications(
        published,
        current,
        check=sweep.check,
        previous=keep_previous,
        acknowledged=acknowledged,
        cursor=cursor,
        archive_chain=False,
    )
    if keep_previous and previous:
        pins.update(_basis_publications(published, previous, check=sweep.check, cursor=cursor))
        try:
            pins.update(_cdf_publications(published, previous))
        except IntegrityError as error:
            sweep.isolated.append(
                {
                    "scope": "previous_cdf",
                    "publication": previous["publication_id"],
                    "reason": str(error),
                }
            )
    if not offline:
        pins.update(
            _recent_publications(published, current, sweep.recent, sweep.check, stop_at=floor)
        )
    by_uri = defaultdict(set)
    archive_needed = False
    for identity in pins:
        sweep.check()
        _, manifest = envelope(published, identity)
        archive_needed |= not bool(manifest.get("business_history"))
        for ref in manifest["tables"]:
            by_uri[ref["uri"]].add(ref["delta_version"])

    archive_floors = _archive_delta_floors(published, pointer, current, cursor, sweep.check)
    # Rotate even if a retained archive cursor prevents one of the phases.
    if phase_kind == 0:
        _retire_live_tables(published, by_uri.keys() | archive_floors.keys(), sweep)
        if not archive_needed:
            _retire_archive_payloads(published, sweep)
    elif phase_kind == 3:
        from .storage_audit import _historical_files

        refs = current["tables"]
        index = cursor.setdefault("vacuum_index", (phase // 4) % len(refs))
        ref = refs[index]
        table = within(published, ref["uri"])
        if DeltaTable(str(table)).version() != ref["delta_version"]:
            cursor["vacuum_index"] = (index + 1) % len(refs)
            return {**_maintenance_result("UNCONFIRMED_DELTA", phase, sweep), "table": ref["name"]}
        historical = _historical_files(
            table,
            sorted(by_uri[ref["uri"]]),
            check=sweep.check,
            start_at_pin=True,
            cursor=cursor,
            uri=ref["uri"],
            protected_from=archive_floors.get(ref["uri"]),
        )
        if historical is None:
            cursor["vacuum_index"] = (index + 1) % len(refs)
            return {**_maintenance_result("VACUUM_LOG_GAP", phase, sweep), "table": ref["name"]}
        key = ("delta", table)
        if key not in plan:
            plan[key] = _data_parquets(table)
        while True:
            sweep.check()
            path = next(plan[key], None)
            if path is None:
                del plan[key]
                break
            if path not in historical:
                sweep.unlink(path)
        cursor["vacuum_index"] = (index + 1) % len(refs)
    return _maintenance_result("MAINTAINED", phase, sweep)


def _live_lease(path, now):
    lease = read_json(path)
    expiry = datetime.fromisoformat(lease["expires_at"])
    return expiry.replace(tzinfo=expiry.tzinfo or UTC) > now


def _technical_floor(root):
    marker = root / "technical-retention.json"
    if marker.is_file():
        value = read_json(marker)
        if value.get("schema_id") != "gold-offline-technical-floor-v1":
            raise IntegrityError("Technical retention marker is unreadable")
        _, record = envelope(root, value["publication_id"])
        if not record.get("business_history"):
            raise IntegrityError("Technical retention marker has no business history proof")
        return value["publication_id"]
    return None


def _recent_publications(root, manifest, boundary, check, *, stop_at=None, documents=None):
    seen = set()
    while datetime.fromisoformat(manifest["created_at"]).timestamp() >= boundary:
        check()
        identity = manifest["publication_id"]
        if identity in seen:
            raise IntegrityError("Cycle in the retained publication chain")
        seen.add(identity)
        if documents is not None:
            documents[identity] = manifest
        previous = manifest.get("previous_publication_id")
        if previous is None or identity == stop_at:
            break
        _, manifest = envelope(root, previous)
    return seen


def _active_manifests(root, current, previous, pending, readers, sweep, floor):
    head = current["publication_id"]
    active = {head: current}
    for path in readers:
        identity = read_json(path)["publication_id"]
        if not isinstance(identity, str) or not identity:
            raise IntegrityError("Gold reader pin is incomplete")
        if identity not in active:
            active[identity] = envelope(root, identity)[1]
    for _, journal in pending:
        for field in ("base_publication_id", "source_publication_id"):
            identity = journal.get(field)
            if isinstance(identity, str) and identity not in active:
                active[identity] = envelope(root, identity)[1]
    recent = {}
    if previous and previous["publication_id"] not in active:
        recent[previous["publication_id"]] = previous
    _recent_publications(root, current, sweep.recent, sweep.check, stop_at=floor, documents=recent)
    for identity in active:
        recent.pop(identity, None)
    return active, recent


def _evidence_ids(manifests):
    return {
        dependency["evidence_id"]
        for manifest in manifests.values()
        for dependency in manifest.get("dependencies", [])
        if dependency.get("kind") == "independent-input"
    }


def _clean_copied(published, guarded, technical, pending, sweep, plan):
    copied = published / "evidence"
    if not copied.is_dir():
        return

    def available(manifests):
        return _evidence_ids(manifests) | {
            identity
            for doc in manifests.values()
            if (identity := doc.get("input_publication_id"))
            and (copied / f"{identity}.json").is_file()
        }

    required = available(guarded)
    required.update(
        identity
        for _, state in pending
        if (identity := state.get("input_publication_id"))
        and (copied / f"{identity}.json").is_file()
    )
    _sweep_evidence(
        copied,
        required,
        sweep,
        technical=available(technical) - required,
        plan=plan,
        label_store=published,
    )


def _clean_inputs(published, inputs, guarded, technical, sweep, acknowledged, plan):
    if _reconciliation_in_use(published, inputs):
        sweep.isolated.append({"scope": "inputs", "reason": "reconciliation_in_progress"})
        return

    def uncopied(manifests):
        return {
            identity
            for manifest in manifests.values()
            if (identity := manifest.get("input_publication_id"))
            and (inputs / f"{identity}.json").is_file()
            and not (published / "evidence" / f"{identity}.json").is_file()
        }

    required = _input_keep(published, inputs, acknowledged=acknowledged) | uncopied(guarded)
    _sweep_evidence(
        inputs, required, sweep, pointer=True, technical=uncopied(technical) - required, plan=plan
    )


def _reconciliation_in_use(published, inputs):
    active = published.parent / "checkpoint" / "reconciliation" / "active.json"
    return active.is_file() and (
        inputs is None
        or read_json(active)["base"] == read_json(inputs / "current.json")["publication_id"]
    )


def _retire_reconciliation_checkpoints(published, inputs, sweep, plan):
    checkpoint = published.parent / "checkpoint" / "reconciliation"
    if not checkpoint.is_dir() or _reconciliation_in_use(published, inputs):
        plan.pop("reconciliation", None)
        return
    folders = [(checkpoint, ".json"), (checkpoint / "plans", ".json")]
    for path in sweep.candidates(plan, "reconciliation", folders):
        name = path.stem.removeprefix("archive-")
        if len(name) == 64 and not set(name) - set("0123456789abcdef"):
            sweep.unlink(path)


def _retire_technical_records(root, guarded, technical, sweep, acknowledged, plan):
    protected = guarded.keys() | technical.keys()
    protected.update(
        ref.get("operation_id")
        for manifest in (*guarded.values(), *technical.values())
        for ref in manifest.get("tables", ())
    )
    folders = [(root / "runs", ".json"), (root / "operations", ".json")]
    for path in sweep.candidates(plan, "technical-records", folders):
        folder = path.parent.name
        status_field = "state" if folder == "operations" else "status"
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mtime >= sweep.recent:
            continue
        record = read_json(path)
        if record.get(status_field) != "ACKNOWLEDGED":
            continue
        if folder == "operations":
            if record.get("kind") or record.get("schema_id") or not record.get("table_hashes"):
                continue
            identity = record.get("operation_id")
            if identity != path.stem or not (root / "publications" / path.name).is_file():
                continue
        else:
            if record.get("lane") != "live" or not record.get("publication_id"):
                continue
            identity = record.get("publication_id")
        if identity not in protected:
            if folder == "operations" and envelope(root, identity)[1]["publication_id"] != identity:
                raise IntegrityError("Operation has no matching publication")
            sweep.unlink(path)
            if acknowledged is not None and not path.exists():
                acknowledged.discard(path)


def _pending_operations(root, acknowledged=None):
    pending = []
    for path in (root / "operations").glob("*.json"):
        if acknowledged is not None and path in acknowledged:
            continue
        state = read_json(path)
        if state.get("state") == "ACKNOWLEDGED":
            if acknowledged is not None:
                acknowledged.add(path)
        else:
            pending.append((path, state))
    return pending


class _LiveSweep:
    def __init__(self, expires, recent):
        self.expires = expires
        self.recent = recent
        self.files = 0
        self.physical = 0
        self.recoverable = 0
        self.retained = 0
        self.isolated = []
        self.queue = None
        self.watches = []

    def watch(self, *paths):
        from ingesta_delta_lake.technical_files import pin_stamp

        self.watches.append((paths, pin_stamp(*paths)))

    def verify_pins(self):
        if self.watches:
            from ingesta_delta_lake.technical_files import pin_stamp

            if any(pin_stamp(*paths) != stamp for paths, stamp in self.watches):
                raise IntegrityError("Technical reader or pointer changed, retry with fresh pins")

    def progress(self):
        return {
            **(
                self.queue.progress()
                if self.queue
                else {
                    "total_files": None,
                    "analyzed_files": 0,
                    "percent": None,
                    "eta_seconds": None,
                }
            ),
            "deleted_files": self.files,
            "released_gib": round(self.physical / 2**30, 6),
        }

    def set_queue(self, queue):
        self.queue = queue

    def candidates(self, plan, key, folders):
        from ingesta_delta_lake.technical_files import FileQueue

        state = plan.setdefault(key, {"folder": 0})
        while state["folder"] < len(folders):
            directory, suffix = folders[state["folder"]]
            if "queue" not in state:
                state["queue"] = FileQueue(directory, suffix)
            if directory.is_symlink() or directory.resolve() != directory:
                raise IntegrityError("Unsafe technical directory")
            self.set_queue(state["queue"])
            self.queue.prepare(self.check)
            while True:
                self.check()
                path = self.queue.take()
                if path is None:
                    break
                yield path
            del state["queue"]
            state["folder"] += 1
        del plan[key]

    @property
    def done(self):
        return self.files >= 8192 or monotonic() >= self.expires

    def check(self):
        if self.done:
            raise TimeoutError("Gold maintenance budget exhausted")

    def unlink(self, path, *, retired=False):
        self.check()
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or (not retired and info.st_mtime >= self.recent):
            return
        self.verify_pins()
        path.unlink()
        self.files += 1
        size = _span(info)
        self.physical += size
        self.recoverable += 0 if retired else size


def _span(info):
    if info.st_nlink != 1:
        return 0
    return info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size


def _covered(uri, blocked):
    return any(
        other == uri or other.startswith(f"{uri}/") or uri.startswith(f"{other}/")
        for other in blocked
    )


def _publication_uris(root, publication_id):
    if not isinstance(publication_id, str) or not publication_id:
        return set()
    path = root / "publications" / f"{publication_id}.json"
    if not path.is_file():
        return None
    manifest = read_json(path)
    return {
        ref["uri"]
        for ref in manifest.get("tables", [])
        if isinstance(ref, dict) and isinstance(ref.get("uri"), str)
    }


def _blocking_replaced_uris(root, current, now):
    """Uris still named by the live head, a pending operation, a reader, or a lease."""
    blocked = {ref["uri"] for ref in current.get("tables", []) if isinstance(ref.get("uri"), str)}
    uncertain = False
    operations = root / "operations"
    if operations.is_dir():
        for path in operations.glob("*.json"):
            try:
                state = read_json(path)
            except (OSError, ValueError, IntegrityError):
                uncertain = True
                continue
            if state.get("state") == "ACKNOWLEDGED":
                continue
            for key in ("base_publication_id", "source_publication_id"):
                identity = state.get(key)
                if not isinstance(identity, str):
                    continue
                named = _publication_uris(root, identity)
                if named is None:
                    uncertain = True
                else:
                    blocked.update(named)
            for group in ("receipts", "completed_tables"):
                for ref in (state.get(group) or {}).values():
                    if isinstance(ref, dict) and isinstance(ref.get("uri"), str):
                        blocked.add(ref["uri"])
    readers = root / "readers"
    if readers.is_dir():
        for path in readers.glob("*.json"):
            try:
                pin = read_json(path)
            except (OSError, ValueError, IntegrityError):
                uncertain = True
                continue
            identity = pin.get("publication_id") if isinstance(pin, dict) else None
            named = _publication_uris(root, identity)
            if named is None:
                uncertain = True
            else:
                blocked.update(named)
    leases = root / "leases"
    if leases.is_dir():
        for path in leases.glob("*.json"):
            try:
                lease = read_json(path)
                expiry = datetime.fromisoformat(lease["expires_at"])
                active = expiry.replace(tzinfo=expiry.tzinfo or UTC) > now
            except (OSError, ValueError, KeyError, TypeError, IntegrityError):
                uncertain = True
                continue
            if not active or not isinstance(lease, dict):
                continue
            named = _publication_uris(root, lease.get("publication_id"))
            if named is None:
                uncertain = True
            else:
                blocked.update(named)
    return blocked, uncertain


def _accredited_replaced_bases(root, current):
    """Old calculation bases paths whose v2 commit is still the accredited snapshot."""
    from .calculation_storage import MIGRATION, OLD_BASES_URIS
    from .industrial import BASES, BASES_URI

    head = next((ref for ref in current.get("tables", []) if ref.get("name") == BASES), None)
    if not isinstance(head, dict) or head.get("uri") != BASES_URI:
        return []
    operations = root / "operations"
    if not operations.is_dir():
        return []
    found = []
    for path in operations.glob("bases-*.json"):
        try:
            journal = read_json(path)
        except (OSError, ValueError, IntegrityError):
            continue
        receipt = journal.get("receipt")
        operation = journal.get("operation_id")
        version = receipt.get("delta_version") if isinstance(receipt, dict) else None
        if (
            journal.get("kind") != MIGRATION
            or journal.get("state") != "ACKNOWLEDGED"
            or not journal.get("verified")
            or not isinstance(receipt, dict)
            or receipt.get("uri") != BASES_URI
            or not isinstance(operation, str)
            or not isinstance(version, int)
        ):
            continue
        try:
            table = DeltaTable(str(within(root, BASES_URI)), version=version)
            commit = table.history(1)[0]
        except Exception:
            # A missing or unreadable commit is not accreditation. Leave the copy.
            continue
        if commit.get("gold_operation_id") != operation:
            continue
        for ref in journal.get("retired_refs") or []:
            if not isinstance(ref, dict):
                continue
            uri = ref.get("uri")
            if ref.get("name") == BASES and uri in OLD_BASES_URIS and uri not in found:
                found.append(uri)
    return found


def _directory_files(directory):
    if not directory.is_dir():
        return 0, []
    if directory.is_symlink() or directory.resolve() != directory:
        raise IntegrityError("Unsafe retired Delta directory")
    device = directory.stat().st_dev
    files = []
    total = 0
    for folder, dirs, names in os.walk(directory):
        base = Path(folder)
        if base.is_symlink() or base.resolve() != base or base.stat().st_dev != device:
            raise IntegrityError("Retired Delta directory crosses a mount or link")
        for name in dirs:
            child = base / name
            if child.is_symlink() or child.stat().st_dev != device:
                raise IntegrityError("Retired Delta directory crosses a mount or link")
        for name in names:
            path = base / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_dev != device:
                raise IntegrityError("Retired Delta directory crosses a mount or link")
            if not stat.S_ISREG(info.st_mode):
                continue
            total += _span(info)
            files.append(path)
    return total, files


def _remove_empty(directory):
    for folder, dirs, names in os.walk(directory, topdown=False):
        base = Path(folder)
        for name in list(dirs) + list(names):
            child = base / name
            if child.is_symlink() or not child.is_dir():
                continue
            if next(child.iterdir(), None) is None:
                child.rmdir()
    if (
        directory.is_dir()
        and not directory.is_symlink()
        and next(directory.iterdir(), None) is None
    ):
        directory.rmdir()


def _release_replaced_bases(root, current, sweep, now):
    from .calculation_storage import OLD_BASES_URIS

    if not any((root / uri).is_dir() for uri in OLD_BASES_URIS):
        return
    blocked, uncertain = _blocking_replaced_uris(root, current, now)
    for uri in _accredited_replaced_bases(root, current):
        directory = within(root, uri)
        if directory.is_symlink() or not directory.is_dir():
            continue
        total, files = _directory_files(directory)
        if uncertain or _covered(uri, blocked):
            sweep.retained += total
            continue
        sweep.recoverable += total
        for path in files:
            if sweep.done:
                break
            sweep.unlink(path, retired=True)
        if not sweep.done:
            _remove_empty(directory)


def _retire_live_tables(root, pinned, sweep):
    from itertools import chain

    from .calculation_storage import MIGRATION, OLD_BASES_URIS
    from .industrial import LEGACY_TABLES, is_industrial

    operations = root / "operations"
    for path in chain(operations.glob("migrate-*.json"), operations.glob("bases-*.json")):
        if path.stat().st_mtime >= sweep.recent:
            continue
        journal = read_json(path)
        if journal.get("state") != "ACKNOWLEDGED":
            continue
        _, migrated = envelope(root, journal["migrated_publication_id"])
        compacted = journal.get("kind") == MIGRATION
        refs = {ref["name"]: ref for ref in migrated["tables"]}
        if (
            not is_industrial(migrated)
            or (
                compacted
                and (
                    refs.get("calculation_bases") != journal["receipt"]
                    or migrated.get("previous_publication_id") != journal["base_publication_id"]
                    or not journal.get("verified")
                )
            )
            or (
                not compacted
                and (
                    journal.get("kind") != "industrial-migration"
                    or migrated.get("previous_publication_id")
                    != journal.get("source_publication_id")
                    or refs != journal["completed_tables"]
                )
            )
        ):
            raise IntegrityError("Retirement has no verified industrial publication")
        for ref in journal.get("retired_refs", []):
            name, uri = ref["name"], ref["uri"]
            allowed = (
                name == "calculation_bases" and uri in OLD_BASES_URIS
                if compacted
                else name in LEGACY_TABLES and uri == f"tables/{name}"
            )
            if not allowed:
                raise IntegrityError("Retired Delta path differs from the migration contract")
            directory = root / uri
            if directory.is_symlink() or within(root, uri) != directory:
                raise IntegrityError("Unsafe retired Delta directory")
            if any(other == uri or other.startswith(uri + "/") for other in pinned):
                continue
            if not directory.is_dir():
                continue
            device = directory.stat().st_dev
            for folder, dirs, names in os.walk(directory, topdown=False):
                if sweep.done:
                    return
                base = Path(folder)
                if base.resolve() != base or base.stat().st_dev != device:
                    raise IntegrityError("Retired Delta directory crosses a mount or link")
                for file in names:
                    sweep.unlink(base / file, retired=True)
                    if sweep.done:
                        return
                for child in dirs:
                    child = base / child
                    if not child.is_symlink() and next(child.iterdir(), None) is None:
                        child.rmdir()
            if next(directory.iterdir(), None) is None:
                directory.rmdir()
        if sweep.done:
            return


def _retire_archive_payloads(root, sweep):
    from .live_retention import _archive_lock

    archive = root / "live-archive"
    if not archive.is_dir():
        return
    with _archive_lock(root):
        for folder in ("days", "shared", "withdrawals"):
            directory = archive / folder
            if directory.is_symlink() or directory.resolve() != directory:
                raise IntegrityError("Unsafe historical archive directory")
            for path in directory.rglob("*"):
                if sweep.done:
                    return
                if path.suffix in {".parquet", ".json"} and path.resolve() == path:
                    sweep.unlink(path)


def _data_parquets(root):
    with os.scandir(root) as files:
        for item in files:
            if item.name.startswith(("_", ".")) or item.is_symlink():
                continue
            path = Path(item.path)
            if item.is_dir(follow_symlinks=False):
                yield from _data_parquets(path)
            elif path.suffix == ".parquet":
                yield path


def _sweep_evidence(
    root, keep, sweep, *, pointer=False, technical=(), plan=None, label_store=None, auxiliary=None
):
    from .evidence import _publication_id, object_key, reader_pins, walk_references

    if root.is_symlink() or root.resolve() != root:
        raise IntegrityError("Unsafe evidence directory")
    sweep.watch(root / "readers", root / "current.json")
    keep = {*keep, *reader_pins(root)}
    if pointer:
        value = read_json(root / "current.json")
        keep.add(_publication_id(value["publication_id"]))
        if value.get("previous_publication_id"):
            keep.add(_publication_id(value["previous_publication_id"]))
    key = ("evidence", root)
    if plan is None:
        plan = {}
    state = plan.setdefault(
        key,
        {
            "paths": set(),
            "complete": set(),
            "verified": set(),
            "walks": {},
            "recent": sweep.recent,
        },
    )

    # Never advance the age boundary midway through a scan. Newly pinned heads
    # are marked before resuming the old iterator, even if a publication moved.
    def mark(identity):
        if identity in state["verified"]:
            return
        walks = state["walks"]
        if identity not in walks:
            walks[identity] = walk_references(root, identity, state["paths"], state["complete"])
        try:
            for _ in walks[identity]:
                sweep.check()
        except TimeoutError:
            raise
        except Exception:
            # A generator which raised an integrity error is exhausted, NOT verified.
            plan.pop(key, None)
            raise
        del walks[identity]
        state["verified"].add(identity)

    for identity in sorted(keep):
        mark(identity)
    for identity in sorted(set(technical) - keep):
        if (root / f"{_publication_id(identity)}.json").is_file():
            mark(identity)
        elif len(sweep.isolated) < 16:
            sweep.isolated.append(
                {"scope": root.name, "publication": identity, "reason": "absent historical pin"}
            )
    # Finish interrupted young roots. Dropping their generator just because
    # they weren't the latest pointer would leave old children unprotected.
    for identity in list(state["walks"]):
        mark(identity)
    # Only the owning writer advances the head. Revisit young roots if we
    # missed intermediate commits, never restart an interrupted data sweep.
    heads = state.get("heads", set())
    if pointer and heads and value.get("previous_publication_id") not in heads and keep - heads:
        state["refresh"] = True
    if state.get("refresh"):
        for path in sweep.candidates(state, "new-heads", [(root, ".json")]):
            if len(path.stem) == 64 and path.lstat().st_mtime >= state["recent"]:
                mark(_publication_id(path.stem))
        state.pop("refresh")
    state["heads"] = keep
    paths = state["paths"]
    # Manifests have no incoming edges from one another. Finish marking all
    # retained manifests before visiting even the first shared page or part.
    folders = [(root / folder, suffix) for folder, suffix in EVIDENCE_FOLDERS]
    for path in sweep.candidates(state, "files", folders):
        folder = path.parent.relative_to(root).as_posix() if path.parent != root else ""
        identity = path.stem
        if len(identity) != 64 or any(c not in "0123456789abcdef" for c in identity):
            continue
        if object_key(path) in paths or (
            folder == "index/ack" and object_key(root / "index" / "tree" / path.name) in paths
        ):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise IntegrityError("Indirect evidence path")
        if info.st_mtime >= state["recent"]:
            # The pointer can advance between budget slices.
            if not folder:
                mark(identity)
            continue
        if auxiliary is not None and not folder:
            from .evidence import MAX_MANIFEST_BYTES

            doc = read_json(path, max_bytes=MAX_MANIFEST_BYTES)
            if (
                digest(doc) != identity
                or doc.get("feed_identity") != auxiliary["feed_identity"]
                or not isinstance(doc.get("cursor"), int)
                or doc["cursor"] > auxiliary["cursor"]
            ):
                mark(identity)
                continue
        if label_store is not None and not folder:
            from .defect_labels import preserve

            try:
                preserve(
                    label_store,
                    root,
                    identity,
                    state.setdefault("dictionaries", {}),
                    dry_run=getattr(sweep, "preview", False),
                )
            except (OSError, IntegrityError, ValueError):
                # Do not continue into the children of a retained manifest.
                plan.pop(key, None)
                raise
        try:
            sweep.unlink(path)
        except Exception:
            # Never sweep a retained manifest's children after a failed unlink.
            if not folder:
                plan.pop(key, None)
            raise
    del plan[key]


def _clean_auxiliary(published, sweep, plan):
    root = published.parent / "checkpoint" / "auxiliary"
    if (root / "current.json").is_file():
        from .evidence import Evidence

        current = Evidence.open(root).document
        if not current.get("feed_identity") or not isinstance(current.get("cursor"), int):
            raise IntegrityError("Unidentified auxiliary checkpoint")
        _sweep_evidence(root, set(), sweep, pointer=True, plan=plan, auxiliary=current)


EVIDENCE_FOLDERS = (
    ("", ".json"),
    ("index/ack", ".json"),
    ("index", ".json"),
    ("index/tree", ".json"),
    ("data", ".parquet"),
)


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


def _pinned_publications(
    root: Path,
    manifest: dict,
    *,
    check=lambda: None,
    previous=True,
    acknowledged=None,
    cursor=None,
    archive_chain=True,
) -> set[str]:
    pinned = {manifest["publication_id"]}
    parent = manifest.get("previous_publication_id")
    if previous and isinstance(parent, str):
        pinned.add(parent)
    for _, state in _pending_operations(root, acknowledged):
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
    pinned.update(_basis_publications(root, manifest, check=check, cursor=cursor))
    if archive_chain:
        pinned.update(_archive_publications(root, manifest, check=check))
    elif not manifest.get("business_history"):
        pinned.update(_archive_markers(root, root / "live-archive"))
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


def _input_keep(published: Path, inputs: Path | None = None, *, acknowledged=None) -> set[str]:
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
    if (published / "operations").is_dir():
        for _, state in _pending_operations(published, acknowledged):
            if state.get("schema_id") == SCHEMA:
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


def _basis_publications(root: Path, manifest: dict, *, check=lambda: None, cursor=None) -> set[str]:
    from .industrial import is_industrial

    if manifest.get("business_history") or is_industrial(manifest):
        return set()
    ref = next((item for item in manifest["tables"] if item["name"] == "quality_scores"), None)
    if ref is None:
        return set()
    table = DeltaTable(str(within(root, ref["uri"])), version=ref["delta_version"])
    if "basis_publication_id" not in table.schema().to_arrow().names:
        return set()
    import pyarrow.parquet as pq

    done: set[str] = set()
    found: set[str] = set()
    if cursor is not None and cursor.get("basis_uri") == ref["uri"]:
        done = set(cursor.get("basis_files") or [])
        found = set(cursor.get("basis_ids") or [])
    elif cursor is not None:
        cursor["basis_uri"] = ref["uri"]
        cursor["basis_files"] = []
        cursor["basis_ids"] = []
    paths = sorted(_local_file(uri).resolve() for uri in table.file_uris())
    for path in paths:
        key = path.as_posix()
        if key in done:
            continue
        if cursor is not None:
            cursor["basis_uri"] = ref["uri"]
            cursor["basis_files"] = sorted(done)
            cursor["basis_ids"] = sorted(found)
        check()
        parquet = pq.ParquetFile(path)
        for batch in parquet.iter_batches(batch_size=4096, columns=["basis_publication_id"]):
            if cursor is not None:
                cursor["basis_files"] = sorted(done)
                cursor["basis_ids"] = sorted(found)
            check()
            for value in batch.column("basis_publication_id").to_pylist():
                if isinstance(value, str) and value:
                    found.add(value)
        done.add(key)
    if cursor is not None:
        cursor["basis_uri"] = ref["uri"]
        cursor["basis_files"] = sorted(done)
        cursor["basis_ids"] = sorted(found)
    for identity in found:
        if not (root / "publications" / f"{identity}.json").is_file():
            raise IntegrityError("Score basis publication is missing")
    return found


def _archive_publications(root: Path, manifest: dict, *, check=lambda: None) -> set[str]:
    if manifest.get("business_history"):
        return set()
    archive = root / "live-archive"
    pinned = _archive_markers(root, archive)
    cursor_path = archive / "root.json"
    if not cursor_path.is_file():
        return pinned
    try:
        state = read_json(cursor_path)
    except (OSError, ValueError, IntegrityError) as exc:
        raise IntegrityError("Archive cursor is unreadable") from exc
    cursor = state.get("cursor") or {}
    identity = cursor.get("publication_id")
    ordinal = cursor.get("generation", 0) - 1 if not identity and cursor.get("complete") else -1
    pointer, _ = envelope(root)
    generation = pointer["generation"] - 1
    current = manifest["publication_id"]
    seen: set[str] = set()
    while isinstance(current, str) and current not in seen:
        check()
        seen.add(current)
        if not (root / "publications" / f"{current}.json").is_file():
            raise IntegrityError("Archive cursor publication is missing")
        pinned.add(current)
        if current == identity or (identity is None and generation == ordinal):
            return pinned
        _, record = envelope(root, current)
        current = record.get("previous_publication_id")
        generation -= 1
    if identity is None and ordinal == generation == -1:
        return pinned
    raise IntegrityError("Archive cursor is outside the confirmed publication chain")


def _archive_delta_floors(root, pointer, manifest, cursor, check):
    """Keep the possible archive versions by table, without retaining its entire id list."""
    archive = root / "live-archive"
    marker = archive / "root.json"
    if manifest.get("business_history") or (
        not marker.is_file() and not (archive / "pending.json").is_file()
    ):
        cursor.pop("archive_delta", None)
        return {}
    saved = read_json(marker).get("cursor", {}) if marker.is_file() else {}
    target = saved.get("publication_id")
    generation = saved.get("generation", -1)
    if not target and saved.get("complete"):
        generation -= 1
    head = manifest["publication_id"]
    ordinal = pointer["generation"] - 1
    scan = cursor.get("archive_delta")
    if not scan or (
        (target, generation) != (scan["target"], scan["target_generation"])
        and (scan["next"] is None or generation < scan["target_generation"])
    ):
        scan = cursor["archive_delta"] = {
            "target": target,
            "target_generation": generation,
            "head": head,
            "stop": None,
            "next": head,
            "generation": ordinal,
            "floor": {},
        }
    while True:
        while identity := scan["next"]:
            check()
            if identity == scan["stop"]:
                scan["next"] = None
                break
            _, old = envelope(root, identity)
            for ref in old["tables"]:
                uri = ref["uri"]
                version = ref["delta_version"]
                scan["floor"][uri] = min(scan["floor"].get(uri, version), version)
            previous = old.get("previous_publication_id")
            before_target = identity == scan["target"] or (
                not scan["target"] and scan["generation"] == scan["target_generation"]
            )
            if before_target or (previous is None and not scan["target"] and not scan["stop"]):
                scan["next"] = None
                break
            if not previous or scan["generation"] <= 0:
                raise IntegrityError("Archive cursor is outside the confirmed publication chain")
            scan.update(next=previous, generation=scan["generation"] - 1)
        if scan["head"] == head:
            return scan["floor"]
        scan.update(stop=scan["head"], head=head, next=head, generation=ordinal)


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
