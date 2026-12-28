"""Lane-owned lot journal and immutable handoff; no shared mutable control database."""

import itertools
import json
import os
import stat
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from .common import LIVE_SLOT_FAMILIES, IntegrityError, digest
from .pipeline_lot_index import LOT_SCHEMA, LotIndex, checked_json, valid_hash
from .pipeline_publications import immutable_json
from .runtime import atomic_json


def _lot_document(root, publication_id=None):
    if publication_id is None:
        pointer = root / "current.json"
        if not pointer.exists():
            return None, None
        publication_id = json.loads(pointer.read_text(encoding="utf-8"))["publication_id"]
    value = checked_json(root, publication_id)
    if value.get("schema_id") not in {"fenix-lots-v1", LOT_SCHEMA}:
        raise IntegrityError("Invalid lot publication schema")
    return publication_id, value


def read_manifest(
    storage, name, *, publication_id=None, metadata_only=False, transferred_only=False
):
    root = storage.exchange / name
    _, value = _lot_document(root, publication_id)
    if value is None:
        return None
    if name != "lots":
        if value["schema_id"] != "fenix-lots-v1":
            raise IntegrityError("Invalid lot review publication schema")
        return value
    if metadata_only:
        return {key: value[key] for key in ("owner", "frontier", "schema_id")}
    indexed = value["schema_id"] == LOT_SCHEMA
    refs = (
        LotIndex(root / "pages").records(value["lots_root"], transferred_only=transferred_only)
        if indexed
        else ((ref["lot_id"], ref["hash"], None) for ref in value["lots"])
    )
    records = []
    for lot_id, identity, transferred in refs:
        record = checked_json(root / "records", identity)
        is_transfer = record["state"] == "TRANSFERRED_FOR_REVIEW"
        if record["lot_id"] != lot_id or (indexed and transferred != is_transfer):
            raise IntegrityError("Lot record differs from its publication")
        if not transferred_only or is_transfer:
            records.append(record)
    return {**value, "lots": records}


def accepted_input(result, identity):
    return (
        not result.get("remaining_versions", 0)
        and not result.get("publication_error")
        and (
            (result.get("status") in {"APPLIED", "NO_CHANGE"} and result.get("complete", True))
            or (
                result.get("status") == "PARTIAL"
                and identity in result.get("confirmed_input_ids", ())
            )
        )
    )


def publish(storage, name, value):
    root = storage.exchange / name
    root.mkdir(parents=True, exist_ok=True)
    if name == "lots":
        records = []
        (root / "records").mkdir(exist_ok=True)
        for lot in value["lots"]:
            identity = digest(lot)
            immutable_json(root / "records" / (identity + ".json"), lot)
            records.append({"lot_id": lot["lot_id"], "hash": identity})
        value = {**value, "lots": records}
    value = {"schema_id": "fenix-lots-v1", **value}
    identity = digest(value)
    immutable_json(root / (identity + ".json"), value)
    _commit_pointer(root, identity)
    return identity


def _lot_files(root, publication_id, files, seen):
    if publication_id in seen:
        return
    seen.add(publication_id)
    manifest = root / f"{publication_id}.json"
    if not manifest.is_file():
        raise IntegrityError("Lot rollback pin is missing")
    files.add(manifest.resolve())
    value = checked_json(root, publication_id)
    legacy = value.get("legacy_publication")
    if isinstance(legacy, str):
        _lot_files(root, legacy, files, seen)
    lots_root = value.get("lots_root")
    if value.get("schema_id") == LOT_SCHEMA and lots_root is not None:
        _index_files(root, lots_root, files)
        return
    for ref in value.get("lots") or []:
        if isinstance(ref, dict) and valid_hash(ref.get("hash")):
            record = root / "records" / f"{ref['hash']}.json"
            if not record.is_file():
                raise IntegrityError("Lot record pin is missing")
            files.add(record.resolve())


def _index_files(root, ref, files):
    if ref is None:
        return
    identity = ref[0]
    page = root / "pages" / f"{identity}.json"
    resolved = page.resolve()
    if resolved in files:
        return
    if not page.is_file():
        raise IntegrityError("Lot index pin is missing")
    files.add(resolved)
    node = checked_json(root / "pages", identity)
    if "records" in node:
        for record_hash, _transferred in node["records"].values():
            record = root / "records" / f"{record_hash}.json"
            if not record.is_file():
                raise IntegrityError("Lot record pin is missing")
            files.add(record.resolve())
        return
    for child in node["children"].values():
        _index_files(root, child, files)


def _reader_pins(root):
    folder = root / "readers"
    if not folder.is_dir():
        return set()
    pins = set()
    for path in sorted(folder.glob("*.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            identity = value["publication_id"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise IntegrityError("Lot reader pin is unreadable") from exc
        if not valid_hash(identity):
            raise IntegrityError("Lot reader pin is incomplete")
        pins.add(identity)
    return pins


@contextmanager
def pin_reader(root, publication_id):
    """Keep this lot generation while Gold is still reading it."""
    folder = root / "readers"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid4().hex}.json"
    atomic_json(path, {"publication_id": publication_id})
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def release_lot_files(root, *, apply=False, limit=None):
    """Drop lot files that current, previous and reader pins do not use.

    Returns files, logical bytes and physical bytes. A hard link is logical
    only. `limit` stops the pass so one publication cannot unlink the whole
    history. A missing or corrupt pin aborts before any unlink.
    """
    pointer_path = root / "current.json"
    if not pointer_path.is_file():
        return 0, 0, 0
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        required = {pointer["publication_id"]}
        previous = pointer.get("previous_publication_id")
        if isinstance(previous, str):
            required.add(previous)
        required.update(_reader_pins(root))
        if any(not valid_hash(identity) for identity in required):
            raise IntegrityError("Lot rollback pin is incomplete")
        referenced, seen = set(), set()
        for identity in sorted(required):
            _lot_files(root, identity, referenced, seen)
    except IntegrityError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise IntegrityError("Lot rollback pin is incomplete") from exc
    removed = logical = physical = 0
    for folder in (root, root / "records", root / "pages"):
        if not folder.is_dir():
            continue
        for path in folder.glob("*.json"):
            if limit is not None and removed >= limit:
                return removed, logical, physical
            if path.name == "current.json" or path.resolve() in referenced:
                continue
            info = path.stat()
            removed += 1
            logical += info.st_size
            if info.st_nlink == 1:
                physical += info.st_size
            if apply:
                path.unlink()
    return removed, logical, physical


def _reachable_lots(root, pins, seen=None):
    if seen is None:
        seen = set()
    todo = [(root, identity) for identity in pins]
    while todo:
        folder, identity = todo.pop()
        if (folder, identity) in seen:
            continue
        seen.add((folder, identity))
        if not valid_hash(identity):
            raise IntegrityError("Invalid Exchange lot dependency")
        path = folder / f"{identity}.json"
        if path.is_symlink() or not path.is_file():
            raise IntegrityError(f"Exchange lot dependency is missing: {identity}")
        if folder != root / "records":
            value = checked_json(folder, identity)
            if folder == root:
                # V2 reads only its index. Its legacy id records provenance.
                if value["schema_id"] == LOT_SCHEMA:
                    if value["lots_root"]:
                        todo.append((root / "pages", value["lots_root"][0]))
                elif value["schema_id"] == "fenix-lots-v1":
                    todo.extend((root / "records", row["hash"]) for row in value.get("lots", []))
                else:
                    raise IntegrityError("Invalid Exchange lot publication")
            elif "records" in value:
                todo.extend((root / "records", row[0]) for row in value["records"].values())
            else:
                todo.extend((root / "pages", row[0]) for row in value["children"].values())
        yield path


def maintain_lots(root, plan, *, before, limit, check, visit=None, report=None):
    """Run after publishing, resuming the graph and directory iteration next turn."""
    from .technical_files import FileQueue, pin_stamp

    pointer = root / "current.json"
    if not pointer.is_file():
        plan.clear()
        return 0
    readers = root / "readers"
    stamp = pin_stamp(readers, pointer)
    directories = (root, root / "records", root / "pages")
    if any(path.is_symlink() for path in directories):
        raise IntegrityError("Unsafe Exchange lot path")
    head = json.loads(pointer.read_text(encoding="utf-8"))
    pins = {head["publication_id"], *_reader_pins(root)}
    if head.get("previous_publication_id"):
        pins.add(head["previous_publication_id"])
    if not plan:
        plan.update(before=before, roots=set(), seen=set(), folder=0)
    # Accumulate pins for just this sweep. Advancing current.json must not
    # restart the shared page walk. Mark every retained root before sweeping.
    # A head and its predecessor cannot account for skipped publications.
    # Revisit manifests only in that case, keeping the shared object walk.
    prior = plan.get("head")
    if prior and prior not in (head["publication_id"], head.get("previous_publication_id")):
        plan["folder"] = 0
        plan.pop("queue", None)
    plan["head"] = head["publication_id"]
    new = pins - plan["roots"]
    if new:
        plan["roots"].update(new)
        plan["walk"] = itertools.chain(
            plan.get("walk", ()), _reachable_lots(root, new, plan["seen"])
        )
    released = 0
    try:
        removed = 0
        for _ in range(4 * limit):
            if not check() or removed >= limit:
                break
            if "walk" in plan:
                if next(plan["walk"], None) is not None:
                    continue
                plan.pop("walk")
            if "queue" not in plan:
                plan["queue"] = FileQueue(directories[plan["folder"]])
            queue = plan["queue"]
            if report is not None:
                report(queue)
            if not queue.prepare(check):
                break
            path = queue.take()
            if path is None:
                plan.pop("queue")
                plan["folder"] += 1
                if plan["folder"] == len(directories):
                    plan.clear()
                    break
                continue
            if (path.parent, path.stem) in plan["seen"] or not valid_hash(path.stem):
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise IntegrityError("Unsafe lot entry")
            # Mark every young manifest before entering records or pages. Only
            # root manifests can be retired independently during this first pass.
            if info.st_mtime >= plan["before"]:
                if path.parent == root:
                    plan["walk"] = _reachable_lots(root, [path.stem], plan["seen"])
                continue
            if pin_stamp(readers, pointer) != stamp:
                raise IntegrityError("Exchange readers changed during collection")
            removed += 1
            if visit is not None:
                visit(path)
                continue
            path.unlink()
            queue.deleted += 1
            if info.st_nlink == 1:
                released += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size
    except Exception:
        plan.clear()
        raise
    return released


def _commit_pointer(root, publication_id):
    path = root / "current.json"
    previous_id = None
    if path.is_file():
        previous_id = json.loads(path.read_text(encoding="utf-8")).get("publication_id")
    if previous_id != publication_id:
        pointer = {"publication_id": publication_id}
        if previous_id:
            pointer["previous_publication_id"] = previous_id
        atomic_json(path, pointer)
    mode = os.environ.get("FENIX_RELEASE", "off")
    if mode == "off":
        return
    if mode not in {"dry-run", "apply"}:
        raise IntegrityError("FENIX_RELEASE must be off, dry-run or apply")
    release_lot_files(root, apply=mode == "apply", limit=200)


class LotJournal:
    def __init__(self, intake):
        self.intake, self.db = intake, intake.db
        self.technical_now = datetime.now(UTC)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS lots(
                lot_id TEXT PRIMARY KEY, origin TEXT NOT NULL, start TEXT NOT NULL,
                end TEXT NOT NULL, first_attempt TEXT, first_publication TEXT,
                retry_at TEXT, retry_used INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'NEW');
            CREATE TABLE IF NOT EXISTS lot_inputs(
                input_id TEXT PRIMARY KEY, lot_id TEXT NOT NULL, confirmation TEXT);
            CREATE INDEX IF NOT EXISTS lot_members ON lot_inputs(lot_id);
            CREATE INDEX IF NOT EXISTS lot_source_windows ON lots(origin,start);
            CREATE INDEX IF NOT EXISTS active_lots ON lots(state);
            CREATE TABLE IF NOT EXISTS historical_reviews(
                lot_id TEXT PRIMARY KEY, origin TEXT NOT NULL, start TEXT NOT NULL,
                end TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL,
                next_at TEXT NOT NULL, result TEXT);
            CREATE TABLE IF NOT EXISTS review_inputs(
                input_id TEXT PRIMARY KEY, lot_id TEXT NOT NULL);
        """)

        if intake.lane == "live":
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS lot_publication_changes(lot_id TEXT PRIMARY KEY);
                CREATE TRIGGER IF NOT EXISTS lot_publish_insert AFTER INSERT ON lots BEGIN
                    INSERT OR IGNORE INTO lot_publication_changes VALUES (NEW.lot_id);
                END;
                CREATE TRIGGER IF NOT EXISTS lot_publish_update AFTER UPDATE ON lots
                WHEN OLD.state IS NOT NEW.state OR OLD.first_attempt IS NOT NEW.first_attempt
                    OR OLD.first_publication IS NOT NEW.first_publication
                    OR OLD.retry_at IS NOT NEW.retry_at OR OLD.retry_used IS NOT NEW.retry_used
                BEGIN
                    INSERT OR IGNORE INTO lot_publication_changes VALUES (NEW.lot_id);
                END;
                CREATE TRIGGER IF NOT EXISTS lot_member_publish_insert
                AFTER INSERT ON lot_inputs BEGIN
                    INSERT OR IGNORE INTO lot_publication_changes VALUES (NEW.lot_id);
                END;
                CREATE TRIGGER IF NOT EXISTS lot_member_publish_update
                AFTER UPDATE OF confirmation ON lot_inputs
                WHEN OLD.confirmation IS NOT NEW.confirmation BEGIN
                    INSERT OR IGNORE INTO lot_publication_changes VALUES (NEW.lot_id);
                END;
                CREATE TRIGGER IF NOT EXISTS lot_input_publish_state AFTER UPDATE OF state ON inputs
                WHEN OLD.state IS NOT NEW.state BEGIN
                    INSERT OR IGNORE INTO lot_publication_changes
                    SELECT lot_id FROM lot_inputs WHERE input_id=NEW.input_id;
                END;
                CREATE TRIGGER IF NOT EXISTS lot_input_publish_revision AFTER INSERT ON inputs BEGIN
                    INSERT OR IGNORE INTO lot_publication_changes
                    SELECT lot_id FROM lot_inputs WHERE input_id=(
                        SELECT input_id FROM inputs WHERE source_path=NEW.source_path
                        AND rowid<NEW.rowid ORDER BY rowid DESC LIMIT 1
                    );
                END;
                """)

    def frontier(self, pipelines, window):
        """Live owns the initial global boundary; history only accepts its publication."""
        if self.intake.lane == "live":
            previous = self.intake.setting("initial_frontier")
            if previous is None and window:
                previous = window.start.isoformat()
                self.intake.set("initial_frontier", previous)
            return datetime.fromisoformat(previous) if previous else None
        value = read_manifest(pipelines.live, "lots", metadata_only=True)
        if value is None:
            return None
        owner = self.intake.setting("lot_owner")
        if owner not in (None, value["owner"]):
            raise IntegrityError("Live lot ownership changed; migrate explicitly")
        previous = self.intake.setting("initial_frontier")
        if previous not in (None, value["frontier"]):
            raise IntegrityError("The initial global frontier cannot move")
        self.intake.set("lot_owner", value["owner"])
        if value["frontier"]:
            self.intake.set("initial_frontier", value["frontier"])
        return datetime.fromisoformat(value["frontier"]) if value["frontier"] else None

    def attach(self, identity, snapshot):
        from .sources import SILVER_EXPORTS

        family = self.db.execute(
            "SELECT family FROM inputs WHERE input_id=?", (identity,)
        ).fetchone()[0]
        if family not in SILVER_EXPORTS:
            return
        stamp = snapshot.producer_time
        frontier = self.intake.setting("initial_frontier")
        if not stamp or "T" not in stamp or not frontier or stamp < frontier:
            return
        policy_json = self.intake.setting("lot_policy")
        if policy_json is None:
            return
        from .pipeline_policy import PipelinePolicy

        policy = PipelinePolicy(**json.loads(policy_json))
        window = policy.source_window(datetime.fromisoformat(stamp))
        start, end = window.start.isoformat(), window.end.isoformat()
        if self.intake.lane == "history":
            review = self.db.execute(
                "SELECT lot_id FROM historical_reviews WHERE origin=? AND start=?",
                (snapshot.origin, start),
            ).fetchone()
            if review:
                self.db.execute(
                    "INSERT OR IGNORE INTO review_inputs VALUES(?,?)", (identity, review[0])
                )
                self.db.execute(
                    "UPDATE inputs SET state='SUPERSEDED' WHERE source_path=? "
                    "AND rowid<(SELECT rowid FROM inputs WHERE input_id=?) "
                    "AND state!='HANDLED' AND input_id IN (SELECT input_id FROM review_inputs)",
                    (snapshot.source_path, identity),
                )
            return
        lot_id = digest([snapshot.origin, start, end])
        self.db.execute(
            "INSERT OR IGNORE INTO lots(lot_id,origin,start,end) VALUES(?,?,?,?)",
            (lot_id, snapshot.origin, start, end),
        )
        self.db.execute("INSERT OR IGNORE INTO lot_inputs VALUES(?,?,NULL)", (identity, lot_id))

    def owned_candidates(self, candidates, policy, window, frontier):
        selected = []
        states = (
            {
                (origin, start): state
                for origin, start, state in self.db.execute(
                    "SELECT origin,start,state FROM lots WHERE start>=?", (frontier.isoformat(),)
                )
            }
            if frontier is not None and self.intake.lane == "live"
            else {}
        )
        for item in candidates:
            if not item.producer_time or "T" not in item.producer_time:
                selected.append(item)
                continue
            if frontier is None:
                continue
            if self.intake.lane == "history":
                if item.clock < frontier:
                    selected.append(item)
                continue
            if item.clock < frontier:
                continue
            start = policy.source_window(item.clock).start.isoformat()
            state = states.get((item.origin, start))
            if state in {None, "NEW", "PROCESSING", "RETRYING"}:
                selected.append(item)
            elif window and window.contains(item.clock):
                if state == "PUBLISHED":
                    selected.append(item)
                elif state in {"WAITING_HOUR_RETRY", "WAITING_HISTORY_REVIEW"}:
                    # A failed family must not hide newly arrived files of the same block.
                    # Existing captures stay deferred until their scheduled retry.
                    selected.append(replace(item, audit=False))
            elif item.family in {*LIVE_SLOT_FAMILIES, "LISTA_AR"} and state in {
                "PUBLISHED",
                "WAITING_HOUR_RETRY",
                "WAITING_HISTORY_REVIEW",
            }:
                # Admit late deliveries to Live-owned lots without reopening known payloads.
                selected.append(replace(item, audit=False))
        return selected

    def members(self, lot_id):
        return self.db.execute(
            "SELECT i.*,m.confirmation FROM inputs i JOIN lot_inputs m USING(input_id) "
            "WHERE m.lot_id=? AND NOT EXISTS(SELECT 1 FROM inputs n "
            "WHERE n.source_path=i.source_path AND n.rowid>i.rowid)",
            (lot_id,),
        ).fetchall()

    def claim(self, ids, policy, stamp):
        """Persist first attempt before starting the subprocess; never reset ageing."""
        for identity in ids:
            row = self.db.execute(
                "SELECT l.* FROM lots l JOIN lot_inputs m USING(lot_id) WHERE m.input_id=?",
                (identity,),
            ).fetchone()
            if not row or row["first_attempt"]:
                continue
            local = datetime.fromisoformat(row["start"])
            midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
            elapsed = (local - midnight).total_seconds()
            boundary = midnight + timedelta(
                seconds=(elapsed // policy.live_retry_period_seconds + 1)
                * policy.live_retry_period_seconds
            )
            due = boundary.replace(tzinfo=ZoneInfo(policy.timezone)).astimezone(UTC)
            with self.db:
                self.db.execute(
                    "UPDATE lots SET first_attempt=?,retry_at=?,state='PROCESSING' WHERE lot_id=?",
                    (stamp.isoformat(), due.isoformat(), row["lot_id"]),
                )

    def record(self, ids, result, manifest, stamp, policy):
        if result.get("remaining_versions", 0) and not result.get("publication_error"):
            return
        with self.db:
            for identity in ids:
                unit = self.db.execute(
                    "SELECT l.lot_id,i.family FROM lot_inputs l JOIN inputs i USING(input_id) "
                    "WHERE input_id=?",
                    (identity,),
                ).fetchone()
                reviewed = self.db.execute(
                    "SELECT lot_id FROM review_inputs WHERE input_id=?", (identity,)
                ).fetchone()
                if not unit and not reviewed:
                    continue
                if not accepted_input(result, identity):
                    self.db.execute(
                        "UPDATE inputs SET state='LOT_WAIT',result=? WHERE input_id=?",
                        (json.dumps(result), identity),
                    )
                if unit and manifest and unit["family"] in manifest["tables"]:
                    ref = manifest["tables"][unit["family"]]
                    self.db.execute(
                        "UPDATE lot_inputs SET confirmation=? WHERE input_id=?",
                        (
                            json.dumps({"table": ref["table_id"], "version": ref["version"]}),
                            identity,
                        ),
                    )
                    self.db.execute(
                        "UPDATE lots SET first_publication=coalesce(first_publication,?) "
                        "WHERE lot_id=?",
                        (stamp.isoformat(), unit["lot_id"]),
                    )
                if reviewed:
                    waiting = self.db.execute(
                        "SELECT 1 FROM inputs i JOIN review_inputs r USING(input_id) "
                        "WHERE r.lot_id=? AND i.state='CAPTURED' LIMIT 1",
                        (reviewed[0],),
                    ).fetchone()
                    due = (
                        stamp
                        if waiting
                        else stamp + timedelta(seconds=policy.history_review_retry_seconds)
                    )
                    self.db.execute(
                        "UPDATE historical_reviews SET next_at=?,result=? WHERE lot_id=?",
                        (
                            due.isoformat(),
                            json.dumps(result),
                            reviewed[0],
                        ),
                    )

    def advance(self, pipelines, stamp, *, active_ids=(), archive_enabled=True):
        self.technical_now = stamp
        policy = pipelines.policy
        if self.intake.lane == "history":
            return
        completed, reviewed = {}, set()
        if archive_enabled:
            completed, reviewed = self._archive_status(pipelines)
        active = set(active_ids)
        self._advance_live(policy, stamp, active, completed, reviewed, archive_enabled)

    def _archive_status(self, pipelines):
        completed, reviewed = {}, set()
        try:
            from .pipeline_view import ArchiveSnapshot

            completed = ArchiveSnapshot(pipelines.history).manifest["completed"]
        except (OSError, ValueError, IntegrityError, KeyError):
            pass  # A missing/corrupt history publication cannot hold up new live inputs.
        try:
            receipts = read_manifest(pipelines.history, "lot-reviews")
            if receipts:
                owner = self.intake.setting("history_lot_owner")
                if owner not in (None, receipts["owner"]):
                    raise IntegrityError("Historical lot owner changed")
                self.intake.set("history_lot_owner", receipts["owner"])
                reviewed = {
                    r["lot_id"] for r in receipts["reviews"] if r["state"] == "ARCHIVED_CONFIRMED"
                }
        except (OSError, ValueError, IntegrityError, KeyError):
            pass
        return completed, reviewed

    def _advance_live(self, policy, stamp, active, completed, reviewed, archive_enabled):
        if archive_enabled:
            rows = self.db.execute("SELECT * FROM lots WHERE state!='ARCHIVED_CONFIRMED'")
        else:
            # With no archival deadline, settled lots change only when their
            # members change or their single scheduled retry becomes due.
            rows = self.db.execute(
                "SELECT * FROM lots WHERE lot_id IN ("
                "SELECT lot_id FROM lot_publication_changes UNION SELECT lot_id FROM lots "
                "WHERE state='WAITING_HOUR_RETRY' AND retry_used=0 AND retry_at<=?)",
                (stamp.isoformat(),),
            )
        for row in rows.fetchall():
            units = self.members(row["lot_id"])
            if not units:
                continue
            if row["state"] == "ARCHIVED_CONFIRMED":
                continue
            states = {u["state"] for u in units}
            if row["first_attempt"] is None:
                continue
            origin = row["first_publication"] or row["first_attempt"]
            expired = (
                archive_enabled
                and (stamp - datetime.fromisoformat(origin)).total_seconds()
                >= policy.retention_seconds
            )
            busy = any(u["input_id"] in active for u in units)
            if busy and expired:
                continue
            failed = bool(states - {"HANDLED"})
            confirmed = [json.loads(u["confirmation"]) for u in units if u["confirmation"]]
            copied = all(completed.get(c["table"], -1) >= c["version"] for c in confirmed)
            with self.db:
                if expired and copied and (not failed or row["lot_id"] in reviewed):
                    state = "ARCHIVED_CONFIRMED"
                elif row["state"] == "TRANSFERRED_FOR_REVIEW":
                    continue
                elif failed and expired:
                    state = "TRANSFERRED_FOR_REVIEW"
                    self.db.executemany(
                        "UPDATE inputs SET state='TRANSFERRED' "
                        "WHERE input_id=? AND state!='HANDLED'",
                        [(u["input_id"],) for u in units],
                    )
                elif (
                    "LOT_WAIT" in states
                    and not row["retry_used"]
                    and stamp >= datetime.fromisoformat(row["retry_at"])
                ):
                    state = "RETRYING"
                    self.db.execute("UPDATE lots SET retry_used=1 WHERE lot_id=?", (row["lot_id"],))
                    self.db.executemany(
                        "UPDATE inputs SET state='CAPTURED' WHERE input_id=? AND state='LOT_WAIT'",
                        [(u["input_id"],) for u in units],
                    )
                elif busy:
                    continue
                elif "CAPTURED" in states:
                    state = "RETRYING" if row["retry_used"] else "PROCESSING"
                elif failed:
                    state = "WAITING_HISTORY_REVIEW" if row["retry_used"] else "WAITING_HOUR_RETRY"
                else:
                    state = "PUBLISHED"
                if state != row["state"]:
                    self.db.execute(
                        "UPDATE lots SET state=? WHERE lot_id=?", (state, row["lot_id"])
                    )

    def publish(self, storage):
        if self.intake.lane == "history":
            return publish(
                storage,
                "lot-reviews",
                {
                    "owner": json.loads(self.intake.setting("identity"))["identity"],
                    "reviews": [
                        dict(r)
                        for r in self.db.execute("SELECT * FROM historical_reviews ORDER BY lot_id")
                    ],
                },
            )
        root = storage.exchange / "lots"
        root.mkdir(parents=True, exist_ok=True)
        previous_id, previous = _lot_document(root)
        owner = json.loads(self.intake.setting("identity"))["identity"]
        frontier = self.intake.setting("initial_frontier")
        if previous is not None and (
            previous["owner"] != owner or previous["frontier"] not in (None, frontier)
        ):
            raise IntegrityError("Lot publication owner or frontier differs from the journal")
        indexed = previous is not None and previous["schema_id"] == LOT_SCHEMA
        if indexed:
            rows = self.db.execute(
                "SELECT l.* FROM lot_publication_changes c CROSS JOIN lots l ON l.lot_id=c.lot_id"
            )
        else:
            # One-time upgrade from the authoritative journal. Old pins keep their v1 files.
            rows = self.db.execute("SELECT * FROM lots WHERE state!='ARCHIVED_CONFIRMED'")
        (root / "records").mkdir(exist_ok=True)
        edits = {}
        for row in rows:
            lot_id = row["lot_id"]
            if row["state"] == "ARCHIVED_CONFIRMED":
                edits[lot_id] = None
                continue
            record = {
                **dict(row),
                "inputs": [
                    {
                        k: unit[k]
                        for k in (
                            "input_id",
                            "family",
                            "source_path",
                            "descriptor",
                            "state",
                            "confirmation",
                        )
                    }
                    for unit in self.members(lot_id)
                ],
            }
            identity = digest(record)
            immutable_json(root / "records" / (identity + ".json"), record)
            edits[lot_id] = [identity, row["state"] == "TRANSFERRED_FOR_REVIEW"]
        value = {
            "schema_id": LOT_SCHEMA,
            "owner": owner,
            "frontier": frontier,
            "lots_root": LotIndex(root / "pages").update(
                previous["lots_root"] if indexed else None, edits
            ),
        }
        legacy = previous.get("legacy_publication") if indexed else previous_id
        if legacy is not None:
            value["legacy_publication"] = legacy
        publication_id = digest(value)
        if publication_id != previous_id:
            immutable_json(root / (publication_id + ".json"), value)
            _commit_pointer(root, publication_id)
        # The pointer is visible before clearing the durable queue. Replaying a
        # change after a crash writes the same content-addressed publication.
        with self.db:
            self.db.execute("DELETE FROM lot_publication_changes")
        return publication_id

    def refresh_reviews(self, pipelines, stamp):
        """History imports failed-lot requests, never live's checkpoint or locks."""
        value = read_manifest(pipelines.live, "lots", transferred_only=True)
        if value is None:
            return []
        allowed = []
        with self.db:
            for lot in value["lots"]:
                self.db.execute(
                    "INSERT OR IGNORE INTO historical_reviews VALUES(?,?,?,?,?,'PENDING',?,NULL)",
                    (
                        lot["lot_id"],
                        lot["origin"],
                        lot["start"],
                        lot["end"],
                        json.dumps(lot),
                        stamp.isoformat(),
                    ),
                )
            for row in self.db.execute(
                "SELECT * FROM historical_reviews WHERE state!='ARCHIVED_CONFIRMED' AND next_at<=?",
                (stamp.isoformat(),),
            ).fetchall():
                lot = json.loads(row["request"])
                allowed.append(lot)
                for unit in lot["inputs"]:
                    if unit["state"] == "HANDLED":
                        continue
                    if self.db.execute(
                        "SELECT 1 FROM inputs WHERE input_id=?", (unit["input_id"],)
                    ).fetchone():
                        self.db.execute(
                            "INSERT OR IGNORE INTO review_inputs VALUES(?,?)",
                            (unit["input_id"], row["lot_id"]),
                        )
                busy = self.db.execute(
                    "SELECT 1 FROM inputs i JOIN review_inputs r USING(input_id) "
                    "WHERE r.lot_id=? AND i.state='CAPTURED' LIMIT 1",
                    (row["lot_id"],),
                ).fetchone()
                if not busy:
                    self.db.execute(
                        "UPDATE inputs SET state='CAPTURED' "
                        "WHERE state IN ('LOT_WAIT','TRANSFERRED') "
                        "AND input_id IN (SELECT input_id FROM review_inputs WHERE lot_id=?)",
                        (row["lot_id"],),
                    )
                self.db.execute(
                    "UPDATE live_imports SET eligible=1 WHERE input_id IN "
                    "(SELECT input_id FROM review_inputs WHERE lot_id=?)",
                    (row["lot_id"],),
                )
        return allowed

    def finish_reviews(self, storage):
        from .pipeline_view import ArchiveSnapshot

        try:
            completed = ArchiveSnapshot(storage).manifest["completed"]
        except (OSError, ValueError, IntegrityError, KeyError):
            completed = {}
        with self.db:
            for row in self.db.execute(
                "SELECT * FROM historical_reviews WHERE state!='ARCHIVED_CONFIRMED'"
            ).fetchall():
                units = self.db.execute(
                    "SELECT i.* FROM inputs i JOIN review_inputs m USING(input_id) "
                    "WHERE m.lot_id=? AND NOT EXISTS(SELECT 1 FROM inputs n "
                    "WHERE n.source_path=i.source_path AND n.rowid>i.rowid)",
                    (row["lot_id"],),
                ).fetchall()
                expected = [
                    u for u in json.loads(row["request"])["inputs"] if u["state"] != "HANDLED"
                ]
                confirmations = [
                    json.loads(u["confirmation"])
                    for u in json.loads(row["request"])["inputs"]
                    if u["confirmation"]
                ]
                copies_verified = all(
                    completed.get(c["table"], -1) >= c["version"] for c in confirmations
                )
                paths = {u["source_path"] for u in units if u["state"] == "HANDLED"}
                if (
                    expected
                    and copies_verified
                    and all(u["state"] == "HANDLED" for u in units)
                    and all(u["source_path"] in paths for u in expected)
                ):
                    self.db.execute(
                        "UPDATE historical_reviews SET state='ARCHIVED_CONFIRMED' WHERE lot_id=?",
                        (row["lot_id"],),
                    )
        self.publish(storage)

    def pending_window(self, ids, policy):
        if not ids:
            return None
        row = self.db.execute(
            "SELECT producer_time FROM inputs WHERE input_id=?", (ids[0],)
        ).fetchone()
        return (
            policy.source_window(datetime.fromisoformat(row[0]))
            if row and row[0] and "T" in row[0]
            else None
        )

    def managed(self, ids):
        return any(
            self.db.execute(
                "SELECT 1 FROM lot_inputs WHERE input_id=? "
                "UNION SELECT 1 FROM review_inputs WHERE input_id=?",
                (identity, identity),
            ).fetchone()
            for identity in ids
        )

    def review_ids(self, ids):
        if not ids:
            return ids
        row = self.db.execute(
            "SELECT lot_id FROM review_inputs WHERE input_id=?", (ids[0],)
        ).fetchone()
        if not row:
            return ids
        members = {
            r[0] for r in self.db.execute("SELECT input_id FROM review_inputs WHERE lot_id=?", row)
        }
        return tuple(identity for identity in ids if identity in members)
