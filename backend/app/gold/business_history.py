"""Verify and carry the historical business rows before releasing technical pins."""

from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

import portalocker
from deltalake import CommitProperties, DeltaTable, Transaction, write_deltalake

from app.domain.errors import ApplicationError

from .common import IntegrityError, atomic_json, canonical, digest, live_epoch, read_json, within
from .compact_results import _basis_tables, _groups, _hour_rows, _typed, replay
from .industrial import BASES, BASES_URI, LEGACY, PACKED, _pack, is_industrial, keep_base
from .live_retention import DETAILS, _load_fragment, _semantic
from .publications import MissingDeltaData, Snapshot, envelope, promote, reference, table_revisions
from .schemas import KEYS, SCHEMAS, check_row
from .score_policy import configuration
from .scoring import has_official_total

SCHEMA = "gold-business-history-v1"
OPERATION = "gold-business-history-append"
REVISION = "business_score_revision"
FLOOR_SLICE = timedelta(hours=4)
IGNORED = frozenset(("plant_key", "machine_key", "model_key", "defect_key", "date_key"))
TABLE_CACHE = 2
_HEADS: dict = {}
_PINS: dict = {}
_SLICES: dict = {}


class _Budget:
    """Keep setup reads outside the verification window and finish the score in flight."""

    def __init__(self, seconds):
        self.seconds = seconds
        self.started = monotonic()
        self.paused = False

    def __call__(self):
        if not self.paused and monotonic() - self.started >= self.seconds:
            raise TimeoutError("Historical verification budget exhausted")

    def restart(self):
        self.started = monotonic()


def _remember(cache, key, factory, *, limit):
    found = cache.get(key)
    if found is not None:
        return found
    while len(cache) >= limit:
        cache.pop(next(iter(cache)))
    cache[key] = factory()
    return cache[key]


def _open_head(root):
    publication = envelope(root)[0]["publication_id"]
    return _remember(
        _HEADS,
        (str(root), publication),
        lambda: Snapshot.open(
            root,
            require_gold_contract=True,
            scoped=True,
            table_cache_size=TABLE_CACHE,
        ),
        limit=1,
    )


def _open_pin(root, publication_id):
    return _remember(
        _PINS,
        (str(root), publication_id),
        lambda: Snapshot.open(
            root, publication_id=publication_id, scoped=True, table_cache_size=TABLE_CACHE
        ),
        limit=TABLE_CACHE,
    )


def _slice_rows(head, start, end):
    key = (
        str(head.root),
        head.ref("quality_scores")["uri"],
        head.ref("quality_scores")["delta_version"],
        head.ref("processing_state")["uri"],
        head.ref("processing_state")["delta_version"],
        start.isoformat(),
        end.isoformat(),
    )
    cached = _SLICES.get(key)
    if cached is not None:
        return cached
    scores = _hour_rows(head, "quality_scores", "inicio", start, end)
    scopes = {
        row["scope_id"]: row
        for row in _hour_rows(head, "publication_scope_status", "period_start", start, end)
    }
    _SLICES.clear()
    _SLICES[key] = (scores, scopes)
    return scores, scopes


def basis_publication(snapshot, score):
    """Use a legacy pin until its effective bases were accredited in the six tables."""
    return None if snapshot.manifest.get("business_history") else score.get("basis_publication_id")


def _lock(root):
    return portalocker.Lock(root / "live.priority.lock", timeout=0)


def _canonical_row(row):
    return {key: value for key, value in row.items() if key not in IGNORED}


def _rows_for(snapshot, name, rows):
    fields = KEYS[name]
    wanted = {tuple(row[field] for field in fields) for row in rows}
    return {
        tuple(row[field] for field in fields): row
        for group in _groups(snapshot, name, fields[0], {key[0] for key in wanted}).values()
        for row in group
        if tuple(row[field] for field in fields) in wanted
    }


def _package(root, source, score, scope, *, components=None, verify_aggregate=False):
    identity = score["id_resultado"]
    _, tables, reference_rows = next(
        _basis_tables(
            root,
            source,
            [{**score, "basis_publication_id": None}],
            components_by_result=None if components is None else {identity: components},
        )
    )
    for name in DETAILS:
        if name == "quality_score_components" and components is not None:
            tables[name] = components
        else:
            tables[name] = _groups(
                source, name, "id_resultado", {identity}, detail_components=components
            ).get(identity, [])
    official = has_official_total(score["formula_version"]) and (
        verify_aggregate or score["tipo_ventana"] == "HOUR"
    )
    if official:
        if scope is None or scope["period_end"] != score["corte"]:
            raise IntegrityError(f"Missing original scope for {identity}")
        replay(
            {
                "score": score,
                "scope": scope,
                "tables": tables,
                "reference": reference_rows,
                "config": configuration(root, score["config_id"]),
                "publication": source.publication_id,
            },
            allow_aggregate=verify_aggregate,
        )
    elif score.get("config_id"):
        configuration(root, score["config_id"])
    return {**tables, **reference_rows}


def recover_components(root, original, current, score, scope):
    """Accept replacement parts only if the original bases reproduce every component."""
    if not has_official_total(score["formula_version"]):
        raise IntegrityError("Historical components lack an official calculation to reproduce")
    identity = score["id_resultado"]
    parts = _groups(current, "quality_score_components", "id_resultado", {identity}).get(
        identity, []
    )
    return _package(root, original, score, scope, components=parts, verify_aggregate=True)


def _stage_period(root, head, start, end, floor, check, after=None):
    scores, scopes = _slice_rows(head, start, end)
    restart = getattr(check, "restart", None)
    if restart is not None:
        restart()
    staged = defaultdict(dict)
    sources = {}
    checked = 0
    recovered = []
    last = after
    for score in sorted(scores, key=lambda row: (row["inicio"], row["id_resultado"])):
        key = [score["inicio"].isoformat(), score["id_resultado"]]
        if after and key <= after:
            continue
        if score["corte"] <= floor or score.get("vigente") is False:
            continue
        batch = defaultdict(dict)
        recovered_gap = None
        paused = getattr(check, "paused", None)
        if paused is not None:
            check.paused = True
        try:
            check()
            pin = score.get("basis_publication_id")
            source = head
            if pin and pin != head.publication_id:
                if pin not in sources:
                    sources[pin] = _open_pin(root, pin)
                source = sources[pin]
            scope = scopes.get(score["id_resultado"])
            try:
                package = _package(root, source, score, scope)
            except MissingDeltaData as missing:
                if source is head:
                    raise
                gap = {
                    **missing.details,
                    "publication": source.publication_id,
                    "result_id": score["id_resultado"],
                    "cutoff": score["corte"].isoformat(),
                }
                try:
                    if missing.details["table"] not in {
                        "quality_score_components",
                        "score_components",
                    }:
                        raise IntegrityError("Original historical bases are missing")
                    package = recover_components(root, source, head, score, scope)
                except (ApplicationError, IntegrityError) as original_error:
                    # This is the current accredited score, scope and producer. Its
                    # own complete parts and bases can close the dependency if replay
                    # independently matches every part and the original configuration.
                    if not has_official_total(score["formula_version"]):
                        return (
                            staged,
                            checked,
                            last,
                            recovered,
                            {**gap, "reason": str(original_error)},
                        )
                    try:
                        package = _package(root, head, score, scope, verify_aggregate=True)
                    except (ApplicationError, IntegrityError) as error:
                        gap["reason"] = str(error)
                        if isinstance(error, MissingDeltaData):
                            gap["retry_file"] = error.details["missing_file"]
                        return staged, checked, last, recovered, gap
                    source = head
                recovered_gap = gap
            if source is not head:
                _stage_package(head, score, package, batch, check)
        except TimeoutError:
            if checked:
                return staged, checked, last, recovered, None
            raise
        finally:
            if paused is not None:
                check.paused = False
        for name, additions in batch.items():
            for identity, row in additions.items():
                if staged[name].setdefault(identity, row) != row:
                    raise IntegrityError(
                        f"Conflicting historical basis for {score['id_resultado']}"
                    )
        checked += 1
        if recovered_gap is not None:
            recovered.append(recovered_gap)
        last = key
        try:
            check()
        except TimeoutError:
            return staged, checked, last, recovered, None
    return staged, checked, None, recovered, None


def _stage_package(head, score, package, staged, check):
    identity = score["id_resultado"]
    for name, rows in package.items():
        if not rows:
            continue
        same_keys = _rows_for(head, name, rows)
        for row in rows:
            check()
            key = tuple(row[field] for field in KEYS[name])
            if name == "productions" and key in same_keys:
                accepted = same_keys[key]
                fields = ("linea", "id_maquina_fenix", "codigo_modelo_botella")
                if any(row[field] != accepted[field] for field in fields):
                    raise IntegrityError(f"Production attribution changed for {identity}")
                continue
            if key in same_keys and _canonical_row(row) != _canonical_row(same_keys[key]):
                raise IntegrityError(f"Different accredited {name} row for {identity}")
            if key in same_keys or not keep_base(name, row):
                continue
            target = LEGACY[name]
            packed = _pack(target, name, row, starts={identity: score["inicio"]})
            previous = staged[target].setdefault(packed["base_id"], packed)
            if previous != packed:
                raise IntegrityError(f"Conflicting historical basis for {identity}")


def _revision_row(record):
    identity = record["revision"]
    if digest(record["semantic"]) != identity:
        raise IntegrityError("Historical revision checksum differs")
    row = dict.fromkeys(PACKED["processing_state"].names)
    row.update(
        base_kind=REVISION,
        base_id=identity,
        scope_id=record["id_resultado"],
        evidence_reference=canonical(record).decode(),
    )
    return row


def previous_revisions(root, head, old_scores, rows, cutoff):
    """Keep only former effective hourly results with an industrial change."""
    incoming = {row["id_resultado"]: row for row in rows["quality_scores"]}
    withdrawn = set(getattr(rows, "withdrawn_scores", ()))
    when = datetime.fromisoformat(cutoff)
    closed = {
        key: row
        for key, row in old_scores.items()
        if row["tipo_ventana"] == "HOUR"
        and row["fin"] <= when
        and row.get("vigente") is not False
        and has_official_total(row["formula_version"])
        and (key in incoming or key in withdrawn)
    }
    if not closed:
        return []
    parts = _groups(head, "quality_score_components", "id_resultado", set(closed))
    incoming_parts = defaultdict(list)
    part_fields = SCHEMAS["quality_score_components"].names
    for row in rows.get("score_components", ()):
        if row["id_resultado"] in closed:
            incoming_parts[row["id_resultado"]].append({field: row[field] for field in part_fields})
    revisions = []
    fields = ("corte", "config_id", "reference_id", "total_penalty", "formula_version", "estado")
    for key, score in closed.items():
        latest = incoming.get(key)
        if (
            latest
            and all(score.get(field) == latest.get(field) for field in fields)
            and (sorted(parts.get(key, ()), key=digest) == sorted(incoming_parts[key], key=digest))
        ):
            continue
        scope_rows = _groups(head, "publication_scope_status", "scope_id", {key})
        if len(scope_rows.get(key, [])) != 1:
            raise IntegrityError(f"Cannot preserve former official scope: {key}")
        scope = scope_rows[key][0]
        package = _package(root, head, score, scope)
        original = {key: value for key, value in score.items() if key != "basis_publication_id"}
        semantic = {
            "score": {key: value for key, value in original.items() if key != "fecha_calculo"},
            "scope": scope,
            "tables": {
                name: sorted((_canonical_row(row) for row in values), key=digest)
                for name, values in package.items()
                if values
            },
        }
        revisions.append(
            _revision_row(
                {
                    "id_resultado": key,
                    "revision": digest(semantic),
                    "score": original,
                    "semantic": semantic,
                    "action": "WITHDRAWN" if latest is None else "REVISED",
                }
            )
        )
    return revisions


def _stage_archive(root, head, state, staged, check):
    """Copy materialized business revisions without replaying Delta snapshots."""
    import pyarrow.dataset as ds

    from .live_archive import valid_id

    floor = state.get("archive_after", "")
    days = root / "live-archive" / "days"
    for path in sorted(days.glob("*/index.json")):
        day = path.parent.name
        if day < floor:
            continue
        check()
        index = read_json(path)
        rows = index["revisions"]
        if day == floor:
            rows = [row for row in rows if row["revision"] > state.get("revision_after", "")]
        selected = sorted(rows, key=lambda row: row["revision"])[:16]
        if not selected:
            continue
        ids = [row["revision"] for row in selected]
        results = {row["id_resultado"] for row in selected}
        latest = _groups(head, "quality_scores", "id_resultado", results)
        scopes = _groups(head, "publication_scope_status", "scope_id", results)
        present = {
            row["base_id"]
            for row in head.rows(
                "processing_state",
                columns=["base_id"],
                expression=ds.field("base_id").cast("string").isin(ids),
                file_pruning_predicate=[("base_id", "in", ids)],
            )
        }
        for row in selected:
            check()
            if row["revision"] not in present:
                record = _load_fragment(root, row)
                if (
                    digest(record["semantic"]) != row["revision"]
                    or record["revision"] != row["revision"]
                    or _semantic(record["score"]) != record["semantic"]["score"]
                ):
                    raise IntegrityError("Historical archive revision differs from its index")
                score = _typed("quality_scores", [record["score"]])[0]
                if score.get("config_id"):
                    try:
                        configuration(root, score["config_id"])
                    except FileNotFoundError:
                        config_hash = record.get("semantic", {}).get("config_hash")
                        if not valid_id(config_hash):
                            raise
                        saved = read_json(root / "live-archive" / "shared" / f"{config_hash}.json")
                        if (
                            digest(saved) != config_hash
                            or digest([saved["score"], saved["catalogs"]]) != score["config_id"]
                        ):
                            raise IntegrityError(
                                "Historical archive configuration differs"
                            ) from None
                        atomic_json(root / "configs" / f"{score['config_id']}.json", saved)
                        configuration(root, score["config_id"])
                identity = score["id_resultado"]
                if not valid_id(identity) or not valid_id(row["revision"]):
                    raise IntegrityError("Invalid archive revision identity")
                withdrawals = [
                    read_json(path)
                    for path in (root / "live-archive" / "withdrawals").glob(
                        f"{identity}-{row['revision']}*.json"
                    )
                ]
                current = next(iter(latest.get(identity, [])), None)
                if (
                    row["official"]
                    and current
                    and not withdrawals
                    and all(
                        current.get(field) == score.get(field)
                        for field in (
                            "corte",
                            "config_id",
                            "reference_id",
                            "total_penalty",
                            "normalized_score",
                            "evaluated_weight",
                            "formula_version",
                        )
                    )
                ):
                    continue
                if row["official"] and current is None and not scopes.get(identity):
                    pin = score.get("basis_publication_id") or record.get("source_publication")
                    if not pin:
                        raise IntegrityError(
                            f"Archive-only score has no original bases: {identity}"
                        )
                    source = Snapshot.open(
                        root, publication_id=pin, scoped=True, table_cache_size=2
                    )
                    matched = _groups(source, "publication_scope_status", "scope_id", {identity})
                    if len(matched.get(identity, [])) != 1:
                        raise IntegrityError(
                            f"Archive-only score has no accredited scope: {identity}"
                        )
                    scope = matched[identity][0]
                    try:
                        package = _package(root, source, score, scope)
                    except MissingDeltaData as missing:
                        if missing.details["table"] not in {
                            "quality_score_components",
                            "score_components",
                        }:
                            raise
                        parts = record["semantic"]["details"]["quality_score_components"]
                        package = _package(root, source, score, scope, components=parts)
                    _stage_package(
                        head,
                        score,
                        {**package, "publication_scope_status": [scope]},
                        staged,
                        check,
                    )
                    staged["quality_scores"][identity] = check_row(
                        "quality_scores", {**score, "basis_publication_id": None}
                    )
                else:
                    staged["processing_state"][row["revision"]] = _revision_row(
                        {**record, "official_at_import": False, "withdrawals": withdrawals}
                    )
        state.update(archive_after=day, revision_after=ids[-1])
        return False
    return True


def _append(root, head, staged, *, certificate=None):
    rows = {name: list(values.values()) for name, values in staged.items() if values}
    if not rows and certificate is None:
        return
    identity = digest([OPERATION, head.publication_id, rows, certificate])
    path = root / "operations" / f"business-{identity}.json"
    state = {
        "kind": OPERATION,
        "operation_id": identity,
        "base_publication_id": head.publication_id,
        "state": "PREPARED",
        "rows": rows,
        "certificate": certificate,
    }
    atomic_json(path, state)
    resume(root, path, state)


def resume(root, path, state):
    """Recover a sparse append using its durable payload and per-table Delta transaction."""
    import pyarrow as pa

    from .industrial import _sync_live_receipt
    from .maintenance import _carried_dependencies
    from .publications import _writer

    operation = state["operation_id"]
    pointer, manifest = envelope(root)
    if pointer["publication_id"] != operation:
        if pointer["publication_id"] != state["base_publication_id"]:
            raise IntegrityError("Historical append has a different published base")
        refs = {ref["name"]: ref for ref in manifest["tables"]}
        for name, payload in state["rows"].items():
            ref = refs[name]
            location = within(root, ref["uri"])
            table = DeltaTable(str(location))
            if table.history(1)[0].get("gold_operation_id") != operation:
                if table.version() != ref["delta_version"]:
                    raise IntegrityError("A historical Delta table advanced outside its operation")
                write_deltalake(
                    table,
                    pa.Table.from_pylist(_typed(name, payload), schema=SCHEMAS[name]),
                    mode="append",
                    writer_properties=_writer(name),
                    commit_properties=CommitProperties(
                        custom_metadata={"gold_operation_id": operation},
                        app_transactions=[Transaction(f"gold:{operation}:{name}", 1)],
                        max_commit_retries=0,
                    ),
                )
            updated = DeltaTable(str(location))
            refs[name] = reference(root, name, ref["uri"], updated.version(), operation)
        with portalocker.Lock(root / "writer.lock", timeout=10):
            if envelope(root)[0] != pointer:
                raise IntegrityError("Publication changed during historical append")
            promote(
                root,
                list(refs.values()),
                environment=manifest["environment"],
                plant=manifest["plant"],
                input_id=manifest["input_publication_id"],
                operation_id=operation,
                generation=pointer["generation"] + 1,
                previous=manifest["publication_id"],
                coverage=manifest["coverage"],
                dependencies=_carried_dependencies(manifest, refs),
                contract=manifest["contract"],
                business_history=state["certificate"],
            )
    _sync_live_receipt(root, state["base_publication_id"], operation)
    state.update(state="ACKNOWLEDGED")
    state.pop("rows", None)
    atomic_json(path, state)


def _bound_limits(root, head, floor, check, state, progress):
    """Remember each finished score file. A later cycle does not read it again."""
    import pyarrow.parquet as pq

    from .maintenance import _local_file

    if "bound_files" not in state:
        table_root = within(root, head.ref("quality_scores")["uri"])
        files = []
        for uri in head.table("quality_scores").file_uris():
            path = _local_file(uri)
            if not path.is_absolute():
                path = table_root / path
            files.append(path.resolve().relative_to(root).as_posix())
        state.update(bound_files=sorted(files), bound_index=0, lower=None, upper=None)
        atomic_json(progress, state)
    files = state["bound_files"]
    index = int(state.get("bound_index") or 0)
    lower = datetime.fromisoformat(state["lower"]) if state.get("lower") else floor
    upper = datetime.fromisoformat(state["upper"]) if state.get("upper") else floor
    while index < len(files):
        check()
        with pq.ParquetFile(root / files[index]) as parquet:
            column = parquet.schema.names.index("inicio")
            for group in range(parquet.num_row_groups):
                check()
                stats = parquet.metadata.row_group(group).column(column).statistics
                if stats is not None and stats.has_min_max:
                    lower, upper = min(lower, stats.min), max(upper, stats.max)
                    continue
                for batch in parquet.iter_batches(
                    batch_size=4096, row_groups=[group], columns=["inicio"]
                ):
                    check()
                    starts = [value for value in batch.column("inicio").to_pylist() if value]
                    if starts:
                        upper = max([upper, *starts])
                        lower = min([lower, *starts])
        index += 1
        state.update(bound_index=index, lower=lower.isoformat(), upper=upper.isoformat())
        atomic_json(progress, state)
    hour = lower.replace(minute=0, second=0, microsecond=0)
    state["next_hour"] = hour.isoformat()
    state["end"] = (
        upper.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    ).isoformat()
    state.pop("bound_files", None)
    state.pop("bound_index", None)
    atomic_json(progress, state)
    return state


def _verifying(progress: Path) -> dict:
    saved = read_json(progress)
    return {
        "status": "VERIFYING",
        "floor": saved.get("floor"),
        "bound_index": saved.get("bound_index", 0),
        "verified": saved.get("verified", 0),
        "next_hour": saved.get("next_hour"),
    }


def advance(root: Path, *, seconds=20, floor=None, protected_clear=False):
    """Certify documented rows in bounded periods; keep the old pins on every failure."""
    from .industrial import require_free

    floor = floor or live_epoch()
    if floor is None:
        raise IntegrityError("Set the existing Live T0 for historical verification")
    check = _Budget(seconds)
    root = root.resolve(strict=True)
    progress = root / "history-cutover.json"
    try:
        with _lock(root), portalocker.Lock(root / "pipeline.lock", timeout=0):
            try:
                return _advance(root, floor, check, progress, protected_clear, require_free)
            except TimeoutError:
                if progress.is_file():
                    return _verifying(progress)
                raise
    except portalocker.exceptions.LockException:
        return {"status": "LIVE_BUSY"}


def _advance(root, floor, check, progress, protected_clear, require_free):
    head = _open_head(root)
    if not is_industrial(head.manifest) or head.ref(BASES)["uri"] != BASES_URI:
        return {"status": "MIGRATION_REQUIRED"}
    if head.manifest.get("business_history"):
        return {"status": "INDEPENDENT"}
    if not protected_clear and any(
        read_json(path).get("state") != "ACKNOWLEDGED"
        for path in (root / "operations").glob("*.json")
    ):
        return {"status": "PENDING_OPERATION"}
    if progress.is_file():
        state = read_json(progress)
    else:
        # The file list is the fixed ceiling. Later scores do not extend this scan.
        state = {
            "schema_id": SCHEMA,
            "floor": floor.isoformat(),
            "verified": 0,
            "archive_target": head.publication_id,
            "archive_generation": envelope(root)[0]["generation"] - 1,
        }
        atomic_json(progress, state)
    if state["schema_id"] != SCHEMA or state["floor"] != floor.isoformat():
        raise IntegrityError("Historical verification was started with a different T0")
    if "next_hour" not in state:
        state = _bound_limits(root, head, floor, check, state, progress)
    require_free(root)
    start, end = map(datetime.fromisoformat, (state["next_hour"], state["end"]))
    if start < end:
        stop = min(end, start + FLOOR_SLICE)
        revisions = digest(
            table_revisions(head, "calculation_bases", "score_components", "mia_references")
        )
        blocked = state.get("blocked")
        if (
            blocked
            and state.get("blocked_revisions") == revisions
            and not within(root, blocked["missing_file"]).is_file()
            and not (blocked.get("retry_file") and within(root, blocked["retry_file"]).is_file())
        ):
            return {"status": "HISTORY_DATA_MISSING", **state}
        staged, count, after, recovered, blocked = _stage_period(
            root, head, start, stop, floor, check, after=state.get("after_score")
        )
        _append(root, head, staged)
        if after is None and not blocked:
            state["next_hour"] = stop.isoformat()
        state["after_score"] = after
        state["verified"] += count
        state["recovered"] = state.get("recovered", 0) + len(recovered)
        if recovered:
            state["last_recovered_gap"] = recovered[-1]
        if blocked:
            state.update(blocked=blocked, blocked_revisions=revisions)
        else:
            state.pop("blocked", None)
            state.pop("blocked_revisions", None)
        atomic_json(progress, state)
        return {"status": "HISTORY_DATA_MISSING" if blocked else "VERIFYING", **state}
    archive_root = root / "live-archive"
    if (archive_root / "root.json").is_file() or (archive_root / "pending.json").is_file():
        path = archive_root / "root.json"
        cursor = read_json(path).get("cursor", {}) if path.is_file() else {}
        if not cursor.get("complete") or (
            cursor.get("publication_id") != state["archive_target"]
            and cursor.get("generation", -1) < state["archive_generation"]
        ):
            return {"status": "ARCHIVE_CATCHUP", **state}
    staged = defaultdict(dict)
    check.restart()
    if not _stage_archive(root, head, state, staged, check):
        _append(root, head, staged)
        atomic_json(progress, state)
        return {"status": "IMPORTING_REVISIONS", **state}
    certificate = {
        "schema_id": SCHEMA,
        "floor": state["floor"],
        "verified": state["verified"],
        "recovered": state.get("recovered", 0),
    }
    _append(root, head, staged, certificate=certificate)
    return {"status": "INDEPENDENT", **certificate}


def revision(root: Path, identity: str) -> dict | None:
    import json

    import pyarrow.dataset as ds

    head = Snapshot.open(root, require_gold_contract=True, scoped=True)
    if not is_industrial(head.manifest):
        return None
    rows = head.rows(
        "processing_state",
        columns=["evidence_reference"],
        expression=(ds.field("base_id").cast("string") == identity)
        & (ds.field("base_kind").cast("string") == REVISION),
        file_pruning_predicate=[("base_id", "=", identity)],
        max_rows=1,
    )
    return json.loads(rows[0]["evidence_reference"]) if rows else None
