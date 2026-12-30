"""Self-contained, immutable evidence for independent Gold producers and readers."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import groupby, islice
from pathlib import Path
from uuid import uuid4

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .common import (
    IntegrityError,
    atomic_json,
    canonical,
    digest,
    immutable_json,
    read_json,
    within,
)
from .fragment_index import FragmentIndex, MissingFragment
from .producer import assignment_tables

SCHEMA = "quality-independent-input-v1"
MAX_MANIFEST_BYTES = 16_000_000


OPERATIONS = {"LISTA_DEFECTOS", "LISTA_RECH", "CONT_ZC", "LISTA_AR"}


def evidence_files(ref):
    """Backward compatible with the original, single-Parquet manifest entries."""
    return ref.get("parts", [ref])


class EvidenceBytesMismatch(IntegrityError):
    """The fragment is present but its bytes do not match the confirmed digest."""

    def __init__(self, uri, ref=None):
        super().__init__("Gold evidence bytes differ")
        self.uri = uri
        self.ref = ref


class EvidenceFragmentMissing(IntegrityError):
    """A named Parquet or index page is absent. The descriptor is still the proof."""

    def __init__(self, ref):
        super().__init__("Gold evidence fragment is missing")
        self.uri = ref.get("uri") if isinstance(ref, dict) else None
        self.ref = ref


def checked_file(root, ref):
    path = within(root, ref["uri"])
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != ref["hash"]:
            raise EvidenceBytesMismatch(ref["uri"], ref)
    return path


def _parquet_bytes(table):
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink)
    return sink.getvalue().to_pybytes()


def restore_fragment(root, part, table):
    """Repair only a content-addressed object reproducible byte-for-byte."""
    from ingesta_delta_lake.association_cas import sync

    if table.num_rows != part["rows"] or part["uri"] != f"data/{part['hash']}.parquet":
        return False
    data = _parquet_bytes(table)
    if hashlib.sha256(data).hexdigest() != part["hash"]:
        return False
    # Inputs and published evidence can be hardlinks. Never edit an inode in place.
    # Replace the published alias first so an interruption leaves the input retryable.
    # A missing path is written only in a store that already exists: one fragment,
    # not a rebuilt index.
    for store in (root.parent / "published" / "evidence", root):
        if not store.is_dir():
            continue
        path = within(store, part["uri"])
        if path != store.resolve() / part["uri"]:
            raise IntegrityError("Unexpected fragment path")
        if path.exists():
            try:
                checked_file(store, part)
                continue
            except EvidenceBytesMismatch:
                pass
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            sync(path.parent)
            checked_file(store, part)
        finally:
            temporary.unlink(missing_ok=True)
    try:
        return checked_file(root, part).is_file()
    except (FileNotFoundError, EvidenceBytesMismatch):
        return False


def _write_table(root, table):
    from ingesta_delta_lake.association_cas import publish

    data = _parquet_bytes(table)
    identity = hashlib.sha256(data).hexdigest()
    ref = {"uri": f"data/{identity}.parquet", "hash": identity, "rows": table.num_rows}
    path = within(root, ref["uri"])
    if path.exists():
        checked_file(root, ref)
    else:
        publish(path, data)
    return ref


def _fragments(name, table, window_seconds):
    if not window_seconds or not table.num_rows:
        return None
    groups = defaultdict(list)
    if name in OPERATIONS:
        epoch = datetime(1970, 1, 1)
        field = "FECHA_ON" if name == "LISTA_AR" else "FECHA"
        for i, (origin, stamp) in enumerate(zip(table["origen_fenix"], table[field], strict=True)):
            offset = (stamp.as_py() - epoch) // timedelta(seconds=window_seconds)
            groups[origin.as_py(), offset].append(i)
    elif name == "__lineage":
        for i, (family, key, proof) in enumerate(
            zip(
                table["family"],
                table["key"],
                table["proof"],
                strict=True,
            )
        ):
            parsed = json.loads(proof.as_py())
            if family.as_py() in OPERATIONS:
                part = parsed["source_table"], parsed["source_version"]
            else:
                part = "catalog", 0
            groups[family.as_py(), *part].append((key.as_py(), proof.as_py(), i))
        return [(key, table.take([i for _, _, i in sorted(groups[key])])) for key in sorted(groups)]
    else:
        return None
    return [(key, table.take(groups[key])) for key in sorted(groups)]


def _fragment_bounds(name, table):
    field = "FECHA_ON" if name == "LISTA_AR" else "FECHA"
    bounds = pc.min_max(table[field]).as_py()
    if name == "LISTA_AR":
        ends = table["FECHA_OFF"]
        return [
            bounds["min"].isoformat(),
            None if ends.null_count else pc.max(ends).as_py().isoformat(),
        ]
    return [bounds["min"].isoformat(), bounds["max"].isoformat()]


def _overlaps_fragment(name, item, window):
    bounds = item.get("time_bounds")
    if bounds is None:
        return True  # Older evidence has no signed time bounds.
    first, last = [datetime.fromisoformat(value) if value is not None else None for value in bounds]
    left, right = window
    if name == "LISTA_AR":
        return first < right and (last is None or last > left)
    return first <= right and last > left


PARTS_PER_PAGE = 128
PAGE_LIMIT = 256_000


def _pack_parts(root, ref, seconds):
    parts = ref.get("parts", [])
    if len(parts) <= PARTS_PER_PAGE:
        return ref

    def bucket(part):
        *prefix, slot = part["partition"]
        return (*prefix, (slot * seconds) // 86_400)

    pages = []
    for _, compatible in groupby(parts, key=bucket):
        while chunk := list(islice(compatible, PARTS_PER_PAGE)):
            payload = {"parts": chunk}
            identity = digest(payload)
            uri = f"index/{identity}.json"
            path = within(root, uri)
            path.parent.mkdir(exist_ok=True)
            if not path.exists():
                immutable_json(path, payload, max_bytes=PAGE_LIMIT)
            pages.append({"uri": uri, "hash": identity})
    return {**{k: v for k, v in ref.items() if k != "parts"}, "parts_pages": pages}


def _index_ref(index, ref):
    parts = ref.get("parts", [])
    if ref["name"] == "__lineage":
        families = dict(ref.get("family_roots", {}))
        grouped = defaultdict(dict)
        for part in parts:
            partition = tuple(part["partition"])
            grouped[partition[0]][partition] = part
        for family, edits in grouped.items():
            families[family] = index.updated(families.get(family), edits)
        return {
            "name": "__lineage",
            "family_roots": families,
            "rows": sum(node["rows"] for node in families.values() if node),
        }
    root = index.updated(None, {tuple(part["partition"]): part for part in parts})
    return {"name": ref["name"], "parts_root": root, "rows": ref["rows"]}


def _unpack_parts(root, ref):
    if "parts_pages" not in ref:
        return ref
    parts = []
    for page in ref["parts_pages"]:
        block = read_json(within(root, page["uri"]), max_bytes=PAGE_LIMIT)
        if digest(block) != page["hash"] or not 1 <= len(block["parts"]) <= PARTS_PER_PAGE:
            raise IntegrityError("Gold evidence descriptor page differs")
        parts.extend(block["parts"])
    if sum(p["rows"] for p in parts) != ref["rows"]:
        raise IntegrityError("Gold evidence descriptor count differs")
    return {**{k: v for k, v in ref.items() if k != "parts_pages"}, "parts": parts}


def save(
    root,
    document,
    tables,
    *,
    window_seconds=None,
    reuse=None,
    fact_refs=(),
    lineage_refs=(),
    before_pointer=None,
):
    """Persist all bytes before making this input eligible for a Gold publication."""
    root.mkdir(parents=True, exist_ok=True)
    document, tables = dict(document), dict(tables)
    carried_lineage = []
    lineage_roots = {}
    for ref in lineage_refs:
        if "family_index" in ref:
            lineage_roots[ref["family_index"]] = ref["root"]
        else:
            carried_lineage.append(ref)
    if "lineages" in document:
        lineages = dict(document.pop("lineages"))
        if document.get("fragment_lineage"):
            from .fragment_delta import bootstrap_lineage

            for name in sorted(OPERATIONS & lineages.keys()):
                carried_lineage.extend(
                    bootstrap_lineage(root, name, tables[name], lineages.pop(name), window_seconds)
                )
        proofs = [
            {"family": family, "key": key, "proof": json.dumps(proof, sort_keys=True)}
            for family, keys in lineages.items()
            for key, records in keys.items()
            for proof in records
        ]
        tables["__lineage"] = pa.Table.from_pylist(
            proofs,
            schema=pa.schema(
                [("family", pa.string()), ("key", pa.string()), ("proof", pa.string())]
            ),
        )
    refs = list(fact_refs)
    for name, table in sorted(tables.items()):
        fragments = _fragments(name, table, window_seconds)
        if name == "__lineage" and (carried_lineage or lineage_roots):
            descriptors = carried_lineage + [
                {**_write_table(root, part), "partition": list(key)}
                for key, part in fragments or ()
            ]
            ref = {
                **({"family_roots": lineage_roots} if lineage_roots else {}),
                "parts": sorted(descriptors, key=lambda part: part["partition"]),
                "rows": sum(item["rows"] for item in descriptors),
            }
        elif not fragments:
            ref = reuse.matching_file(name, table) if reuse else None
            if ref is None:
                ref = _write_table(root, table)
        else:
            previous = reuse.fragments(name) if reuse else {}
            descriptors = []
            for key, part in fragments:
                old = previous.get(tuple(key))
                if old and old[1].equals(part):
                    item = dict(old[0])
                else:
                    item = {**_write_table(root, part), "partition": list(key)}
                if name in OPERATIONS and "time_bounds" not in item:
                    item["time_bounds"] = _fragment_bounds(name, part)
                descriptors.append(item)
            ref = {"parts": descriptors, "rows": table.num_rows}
        refs.append({"name": name, **ref})
    if window_seconds:
        index = FragmentIndex(root)
        refs = [
            _index_ref(index, ref)
            if (
                ref["name"] in OPERATIONS | {"__lineage"}
                and ("family_roots" in ref or len(ref.get("parts", [])) > PARTS_PER_PAGE)
                and document.get("fragment_lineage")
            )
            else _pack_parts(root, ref, window_seconds)
            for ref in refs
        ]
    payload = {**document, "schema_id": SCHEMA, "tables": sorted(refs, key=lambda r: r["name"])}
    payload_bytes = canonical(payload)
    if len(payload_bytes) > MAX_MANIFEST_BYTES:
        raise IntegrityError("Gold input manifest exceeds its metadata budget")
    identity = hashlib.sha256(payload_bytes).hexdigest()
    path = root / f"{identity}.json"
    immutable_json(path, payload, max_bytes=MAX_MANIFEST_BYTES)
    if before_pointer is not None:
        before_pointer(identity)
    evidence = Evidence.open(root, identity)
    previous_id = None
    pointer_path = root / "current.json"
    if pointer_path.exists():
        previous_id = read_json(pointer_path).get("publication_id")
    if previous_id != identity:
        pointer = {"publication_id": identity}
        if previous_id:
            pointer["previous_publication_id"] = previous_id
        atomic_json(pointer_path, pointer)
    return evidence


def _remember(root, ref, files: set[Path], check) -> None:
    check()
    if not isinstance(ref, dict) or "uri" not in ref:
        return
    path = within(root, ref["uri"])
    if path in files:
        return
    if not path.is_file():
        raise IntegrityError("Gold input pin is incomplete")
    files.add(path)
    if path.suffix != ".json":
        return
    node = read_json(path, max_bytes=max(PAGE_LIMIT, MAX_MANIFEST_BYTES))
    if digest(node) != ref.get("hash"):
        raise IntegrityError("Gold input pin is corrupt")
    for part in node.get("parts", []):
        _remember(root, part, files, check)
    for child in node.get("children", {}).values():
        _remember(root, child, files, check)


def _publication_id(value) -> str:
    if (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    ):
        return value
    raise IntegrityError("Gold input pin is incomplete")


def referenced_files(root, identity: str, *, files=None, check=lambda: None) -> set[Path]:
    """Files one input publication needs, including packed pages and the fragment index."""
    files = set() if files is None else files
    manifest = root / f"{identity}.json"
    if not manifest.is_file():
        raise IntegrityError("Gold input pin is missing")
    files.add(manifest.resolve())
    document = read_json(manifest, max_bytes=MAX_MANIFEST_BYTES)
    if digest(document) != identity or "tables" not in document:
        raise IntegrityError("Gold input pin is corrupt")
    for ref in document["tables"]:
        if not isinstance(ref, dict):
            raise IntegrityError("Gold input pin is incomplete")
        _remember(root, ref, files, check)
        for part in ref.get("parts", []):
            _remember(root, part, files, check)
        for page in ref.get("parts_pages", []):
            _remember(root, page, files, check)
        if ref.get("parts_root"):
            _remember(root, ref["parts_root"], files, check)
        for node in ref.get("family_roots", {}).values():
            _remember(root, node, files, check)
    return files


def object_key(path):
    # A full Path per immutable page consumed hundreds of MiB on the live store.
    # Include the directory: two objects can legitimately have the same digest.
    return (path.parent.name, path.suffix, bytes.fromhex(_publication_id(path.stem)))


def walk_references(root, identity, paths, complete):
    """Provide checkpoints during an immutable graph walk.

    A path is reusable only after all of its children have been checked. The
    caller can interrupt the generator between objects or abandon an old root.
    """
    manifest = within(root, f"{_publication_id(identity)}.json")
    if not manifest.is_file():
        raise IntegrityError("Gold input pin is missing")
    document = read_json(manifest, max_bytes=MAX_MANIFEST_BYTES)
    if digest(document) != identity or "tables" not in document:
        raise IntegrityError("Gold input pin is corrupt")
    paths.add(object_key(manifest))

    def visit(ref):
        if not isinstance(ref, dict) or "uri" not in ref:
            return
        path = root / ref["uri"]
        key = object_key(path)
        if ref.get("hash", path.stem) != path.stem:
            raise IntegrityError("Gold input pin confirms a different immutable object")
        if path.parent not in (root / "data", root / "index", root / "index" / "tree"):
            raise IntegrityError("Invalid immutable object path")
        if key in complete:
            return
        if within(root, ref["uri"]) != path or not path.is_file():
            raise IntegrityError("Gold input pin is incomplete")
        paths.add(key)
        yield
        if path.suffix == ".json":
            node = read_json(path, max_bytes=max(PAGE_LIMIT, MAX_MANIFEST_BYTES))
            if digest(node) != ref.get("hash"):
                raise IntegrityError("Gold input pin is corrupt")
            for child in (*node.get("parts", ()), *node.get("children", {}).values()):
                yield from visit(child)
        complete.add(key)

    yield
    for ref in document["tables"]:
        if not isinstance(ref, dict):
            raise IntegrityError("Gold input pin is incomplete")
        yield from visit(ref)
        for child in (*ref.get("parts", ()), *ref.get("parts_pages", ())):
            yield from visit(child)
        if ref.get("parts_root"):
            yield from visit(ref["parts_root"])
        for child in ref.get("family_roots", {}).values():
            yield from visit(child)


def reader_pins(root) -> set[str]:
    """Publication ids held by a concurrent reader. An unreadable pin blocks deletion."""
    folder = root / "readers"
    if not folder.is_dir():
        return set()
    pins = set()
    for path in sorted(folder.glob("*.json")):
        try:
            value = read_json(path)
        except (OSError, ValueError, IntegrityError) as exc:
            raise IntegrityError("Gold input reader pin is unreadable") from exc
        pins.add(_publication_id(value.get("publication_id") if isinstance(value, dict) else None))
    return pins


@contextmanager
def pin_reader(root, publication_id: str):
    """Keep this generation while the caller still reads it."""
    folder = root / "readers"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid4().hex}.json"
    atomic_json(path, {"publication_id": publication_id})
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def release_unreferenced(
    root, keep: set[str] | None = None, *, apply: bool = False, limit: int | None = None
) -> tuple[int, int, int]:
    """Drop input generations that no retained pin uses.

    Returns files, logical bytes and physical bytes. A hard link counts as logical
    only: the other name still holds the bytes. `apply` false deletes nothing.
    `limit` stops after that many files so one pass cannot stall the ten-minute
    cycle; the next pass continues because those files are already gone.
    A missing, corrupt or unknown pin aborts before any unlink.
    """
    try:
        pointer = read_json(root / "current.json")
        required = {_publication_id(pointer.get("publication_id"))}
        previous = pointer.get("previous_publication_id")
        if previous is not None:
            required.add(_publication_id(previous))
        if keep:
            required.update(_publication_id(identity) for identity in keep)
        required.update(reader_pins(root))
        referenced: set[Path] = set()
        for identity in sorted(required):
            referenced.update(referenced_files(root, identity))
    except IntegrityError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise IntegrityError("Gold input pin is incomplete") from exc
    removed = logical = physical = 0
    candidates = (
        (root, "*.json"),
        (root / "data", "*.parquet"),
        (root / "index", "*.json"),
        (root / "index" / "tree", "*.json"),
    )
    for folder, pattern in candidates:
        if not folder.is_dir():
            continue
        for path in folder.glob(pattern):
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


def automatic_release(root, keep: set[str] | None = None) -> tuple[int, int, int]:
    """Live cycle hook. Off until FENIX_RELEASE=apply; dry-run never unlinks."""
    mode = os.environ.get("FENIX_RELEASE", "off")
    if mode == "off":
        return (0, 0, 0)
    if mode not in {"dry-run", "apply"}:
        raise IntegrityError("FENIX_RELEASE must be off, dry-run or apply")
    return release_unreferenced(root, keep, apply=mode == "apply", limit=200)


class Evidence:
    def __init__(self, root, identity, document):
        self.root, self.publication_id = root, identity
        self.wire_document = document
        self.document = {
            **document,
            "tables": [_unpack_parts(root, ref) for ref in document["tables"]],
        }
        document = self.document
        self.manifest = {
            **document,
            "publication_id": identity,
            "created_at": document.get("confirmed_at"),
            "source_mode": "continuous",
            "tables": [{**r, "delta_version": 0} for r in document["tables"]],
        }
        self.index = FragmentIndex(root)
        self._tables = {}
        self._fragments = {}
        self.repair_fragment = None
        self.read_stats = defaultdict(Counter)

    @staticmethod
    def read_manifest(root, identity=None):
        identity = identity or read_json(root / "current.json")["publication_id"]
        if (
            not isinstance(identity, str)
            or len(identity) != 64
            or any(c not in "0123456789abcdef" for c in identity)
        ):
            raise IntegrityError("Invalid Gold evidence identifier")
        document = read_json(root / f"{identity}.json", max_bytes=MAX_MANIFEST_BYTES)
        if document.get("schema_id") != SCHEMA or digest(document) != identity:
            raise IntegrityError("Gold evidence hash differs")
        return identity, document

    @classmethod
    def open(cls, root, identity=None, *, families=None):
        identity, document = cls.read_manifest(root, identity)
        if families is not None:
            document = {
                **document,
                "tables": [r for r in document["tables"] if r["name"] in families],
            }
        return cls(root, identity, document)

    def parts(self, ref, *, families=None, accept=None):
        try:
            yield from self._parts(ref, families=families, accept=accept)
        except MissingFragment as error:
            raise EvidenceFragmentMissing(error.ref) from error

    def _parts(self, ref, *, families=None, accept=None):
        if "parts_root" in ref:
            yield from self.index.parts(ref["parts_root"], accept)
        elif "family_roots" in ref:
            for family, root in sorted(ref["family_roots"].items()):
                if families is None or family in families:
                    yield from self.index.parts(root, accept)
        else:
            for part in evidence_files(ref):
                if (
                    families is not None
                    and "partition" in part
                    and part["partition"][0] not in families
                ):
                    continue
                if not accept or accept(part):
                    yield part

    def table(self, name, *, max_rows):
        if name not in self._tables:
            ref = next((r for r in self.document["tables"] if r["name"] == name), None)
            if ref is None or ref["rows"] > max_rows:
                raise IntegrityError("Gold evidence exceeds its explicit row budget")
            parts = []
            for item in self.parts(ref):
                parts.append(self._read_part(name, item))
            if not parts:
                from ingesta_delta_lake.contracts import CONTRACTS

                from .fragment_delta import LINEAGE_SCHEMA

                schema = LINEAGE_SCHEMA if name == "__lineage" else CONTRACTS[name].schema
                table = pa.Table.from_pylist([], schema=schema)
            else:
                table = pa.concat_tables(parts) if len(parts) > 1 else parts[0]
            if table.num_rows != ref["rows"]:
                raise IntegrityError("Gold evidence count differs")
            self._tables[name] = table
        if self._tables[name].num_rows > max_rows:
            raise IntegrityError("Gold evidence exceeds its explicit row budget")
        return self._tables[name]

    def _read_part(self, name, item):
        partition = tuple(item.get("partition", ()))
        parts = self._fragments.setdefault(name, {}) if partition else {}
        previous = parts.get(partition)
        if previous and previous[0] == item:
            self.read_stats[name]["fragments_reused"] += 1
            return previous[1]
        try:
            path = checked_file(self.root, item)
        except EvidenceBytesMismatch:
            if not self.repair_fragment or not self.repair_fragment(name, item):
                raise
            path = checked_file(self.root, item)
        except FileNotFoundError:
            if not self.repair_fragment or not self.repair_fragment(name, item):
                raise EvidenceFragmentMissing(item) from None
            path = checked_file(self.root, item)
        table = pq.ParquetFile(path).read(use_threads=False)
        if table.num_rows != item["rows"]:
            raise IntegrityError("Gold evidence fragment count differs")
        self.read_stats[name].update(
            fragments_opened=1, rows_decoded=table.num_rows, parquet_file_bytes=path.stat().st_size
        )
        if partition:
            parts[partition] = (item, table)
        return table

    def fragments(self, name):
        return self._fragments.get(name, {})

    def matching_file(self, name, table):
        previous = self._tables.get(name)
        if previous is not None and previous.equals(table):
            ref = next(r for r in self.document["tables"] if r["name"] == name)
            if "uri" in ref:
                return {key: ref[key] for key in ("uri", "hash", "rows")}
        return None

    def proofs(self, *, max_rows, families=None):
        result = {}
        ref = next((r for r in self.document["tables"] if r["name"] == "__lineage"), None)
        if ref and ("parts" in ref or "family_roots" in ref) and families is not None:

            def scoped():
                scanned = 0
                for part in self.parts(ref, families=families):
                    scanned += part["rows"]
                    if scanned > max_rows:
                        raise IntegrityError("Gold lineage exceeds its explicit row budget")
                    yield self._read_part("__lineage", part)

            batches = scoped()
        else:
            batches = iter((self.table("__lineage", max_rows=max_rows),))
        for batch in batches:
            for row in batch.to_pylist():
                if families is None or row["family"] in families:
                    result.setdefault(row["family"], {}).setdefault(row["key"], []).append(
                        json.loads(row["proof"])
                    )
        return result

    def batches(self, name, *, max_rows=None, expression=None, window=None, **_kwargs):
        max_rows = max_rows if max_rows is not None else self.document.get("row_budget")
        if type(max_rows) is not int or max_rows < 1:
            raise IntegrityError("Gold evidence needs an explicit row budget")
        ref = next((r for r in self.document["tables"] if r["name"] == name), None)
        if (
            window
            and name in OPERATIONS
            and ref
            and name not in self._tables
            and ("parts" in ref or "parts_root" in ref)
        ):
            scanned = 0

            def accept(part):
                if any(
                    _overlaps_fragment(name, part, scope)
                    for scope in (window if isinstance(window, list) else [window])
                ):
                    return True
                self.read_stats[name]["fragments_pruned"] += 1
                return False

            for part in self.parts(ref, accept=accept):
                scanned += part["rows"]
                if scanned > max_rows:
                    raise IntegrityError("Gold evidence exceeds its explicit row budget")
                table = self._read_part(name, part)
                rule = (
                    expression if expression is not None else operational_expression(name, window)
                )
                yield from table.filter(rule).to_batches()
            return
        table = self.table(name, max_rows=max_rows)
        if expression is not None:
            import pyarrow.dataset as ds

            table = ds.dataset(table).to_table(filter=expression)
        yield from table.to_batches()

    def rows(self, name, **kwargs):
        return [r for b in self.batches(name, **kwargs) for r in b.to_pylist()]

    def derived(self, sources, *, identity):
        """An in-memory source vector used only by a bounded, read-only query."""
        document = {**self.document, "tables": [{"name": n} for n in sources]}
        result = Evidence(self.root, identity, document)
        result._tables = sources
        return result


def registry(projections):
    """Only published decisions, ordered by their explicit revision, never arrival."""
    from ingesta_delta_lake.associations import validate_registry

    result = {}
    for publication in projections:
        current = publication["registry"]
        if digest(current) != publication["registry_hash"]:
            raise IntegrityError("Published attribution registry hash differs")
        for key, row in current.items():
            previous = result.get(key)
            if previous is None or previous["revision"] < row["revision"]:
                result[key] = row
            elif previous["revision"] == row["revision"] and previous != row:
                raise IntegrityError("Conflicting accepted attribution revisions")
    if validate_registry(result):
        raise IntegrityError("Published attribution registries conflict")
    return result


def operational_expression(family, window):
    import pyarrow.dataset as ds

    if window is None:
        return None
    if isinstance(window, list):
        combined = ds.scalar(False)
        for scope in window:
            combined |= operational_expression(family, scope)
        return combined
    left, right = window
    if family == "LISTA_AR":
        return (ds.field("FECHA_ON") < right) & (
            ds.field("FECHA_OFF").is_null() | (ds.field("FECHA_OFF") > left)
        )
    return (ds.field("FECHA") > left) & (ds.field("FECHA") <= right)


def attribution(document, tables, *, window=None):
    from ingesta_delta_lake import associations as native
    from ingesta_delta_lake.pipeline_rows import portable

    sources = {}
    for name in native.SOURCE_KEYS:
        if name in tables:
            table = tables[name]
            if window and name in ("LISTA_DEFECTOS", "LISTA_RECH", "CONT_ZC", "LISTA_AR"):
                table = table.filter(operational_expression(name, window))
            sources[name] = portable(table.to_pylist())
    bundle = {**document["bundle"], "sources": sources}
    decisions = document["registry"]
    scopes = {native.review_scope(c["payload"]) for c in document.get("association_cases", [])} - {
        None
    }
    # Gold consumes approved assignments, never the exploratory AR/MIA proposal index.
    ledger = native.assign(bundle, decisions, {}, scopes)
    result = assignment_tables(
        document["plant"],
        ledger,
        decisions,
        bundle["sources"]["LISTA_AR"],
        bundle["sources"]["SIP_DEFECTO_AR"],
    )
    projected = list(native.project(decisions, document["plant"], document["lines"]).values())
    for row in projected:
        for field in ("vigente_desde", "vigente_hasta"):
            if row[field] is not None:
                row[field] = datetime.fromisoformat(row[field])
    result["ASIGNACION_PRODUCCION_RAMAL"] = pa.Table.from_pylist(
        projected,
        schema=native.SCHEMA,
    )
    return {
        name: value.read_all() if isinstance(value, pa.RecordBatchReader) else value
        for name, value in result.items()
    }


def combine(left, right, *, max_rows):
    """Reconcile raw accepted evidence, then reuse the single attribution implementation."""
    from ingesta_delta_lake.common import IntegrityError as NativeIntegrityError
    from ingesta_delta_lake.contracts import CONTRACTS
    from ingesta_delta_lake.pipeline_rows import (
        business_key,
        conflicting_keys,
        reconcile,
        review_hash,
    )

    if left.document["plant"] != right.document["plant"] or (
        left.document["environment"] != right.document["environment"]
    ):
        raise IntegrityError("Gold stores belong to different environments")
    tables, conflicts, scanned = {}, [], 0
    proofs = {id(e): e.proofs(max_rows=max_rows) for e in (left, right)}
    proof_map = {}
    rejected = defaultdict(set)
    for evidence in (left, right):
        for family, hashes in evidence.document["rejections"].items():
            rejected[family].update(hashes)
    names = {r["name"] for evidence in (left, right) for r in evidence.document["tables"]}
    for name in sorted(names):
        if name in {
            "__lineage",
            "ASIGNACION_PRODUCCION_RAMAL",
            "observation_assignments",
            "zc_presences",
        }:
            continue
        groups, schema = defaultdict(list), None
        for evidence in (left, right):
            if name not in {r["name"] for r in evidence.document["tables"]}:
                continue
            table = evidence.table(name, max_rows=max_rows)
            schema = table.schema
            scanned += table.num_rows
            if scanned > max_rows:
                raise IntegrityError("Combined Gold evidence exceeds its explicit row budget")
            for row in table.to_pylist():
                if name in CONTRACTS:
                    if review_hash(name, row) in rejected[name]:
                        continue
                    key = business_key(name, row)
                    for proof in proofs[id(evidence)].get(name, {}).get(key, []):
                        groups[key].append({**proof, "row": row})
                else:
                    # Auxiliary records use their existing business closure rules below.
                    groups[canonical(row)].append(row)
        if name in CONTRACTS:
            accepted = []
            for key, values in groups.items():
                try:
                    row = reconcile(name, values)
                    if row is not None:
                        accepted.append(row)
                        proof_map.setdefault(name, {})[key] = [
                            {k: v for k, v in item.items() if k != "row"}
                            for item in values
                            if item["row"] == row
                        ]
                except NativeIntegrityError as exc:
                    conflicts.append({"family": name, "key": key, "reason": str(exc)})
            invalid = conflicting_keys(name, {business_key(name, row): row for row in accepted})
            conflicts.extend(
                {"family": name, "key": key, "reason": "CROSS_LANE_CONTRACT_CONFLICT"}
                for key in sorted(invalid)
            )
            tables[name] = pa.Table.from_pylist(accepted, schema=schema)
        else:
            tables[name] = pa.Table.from_pylist([v[0] for v in groups.values()], schema=schema)
    if conflicts:
        raise IntegrityError(
            "Combined Gold sources require explicit review: " + canonical(conflicts).decode("utf-8")
        )
    from .producer import auxiliary

    # Consolidate the same accepted auxiliary keys with the producer's closure rules.
    initial = {name: table.to_pylist() for name, table in tables.items() if name not in CONTRACTS}
    # Validate before seeding: two differing rows for one key cannot be resolved by dict overwrite.
    for name, keys in {
        "production_parameters": ("origen_fenix", "id"),
        "gobs_dictionary": ("id_gotas",),
        "machine_gobs": ("id_maquina_fenix", "vigente_desde"),
        "hot_rejection_evidence": ("origen_fenix", "id"),
    }.items():
        seen = {}
        for row in initial.get(name, []):
            key = tuple(row[k] for k in keys)
            prior = seen.get(key)
            if prior is not None and prior != row:
                closure = "fecha_off" if name == "production_parameters" else "vigente_hasta"
                if {k: v for k, v in prior.items() if k != closure} != {
                    k: v for k, v in row.items() if k != closure
                } or (prior.get(closure) is not None and row.get(closure) is not None):
                    raise IntegrityError("Contradictory accepted auxiliary keys")
                if row.get(closure) is None:
                    continue
            seen[key] = row
        initial[name] = list(seen.values())
    tables.update(auxiliary(left.root, (), captures=(), initial=initial))
    doc = dict(left.document)
    doc["registry"] = registry(
        [
            {"registry": e.document["registry"], "registry_hash": digest(e.document["registry"])}
            for e in (left, right)
        ]
    )
    if left.document["lines"] != right.document["lines"]:
        raise IntegrityError("Published Gold line mappings differ")
    doc["association_cases"] = [
        *left.document["association_cases"],
        *right.document["association_cases"],
    ]
    composition = dict(right.document["bundle"]["catalog_composition"])
    for key, value in left.document["bundle"]["catalog_composition"].items():
        if key in composition and composition[key] != value:
            composition[key] = {**value, "coverage": "REVIEW"}
        else:
            composition[key] = value
    cases = {
        family: [
            *left.document["bundle"]["cases"].get(family, []),
            *right.document["bundle"]["cases"].get(family, []),
        ]
        for family in CONTRACTS
    }
    doc["bundle"] = {**doc["bundle"], "catalog_composition": composition, "cases": cases}
    doc["coverage"] = combined_coverage([*left.document["coverage"], *right.document["coverage"]])
    tables.update(attribution(doc, tables))
    result = left.derived(tables, identity=digest([left.publication_id, right.publication_id]))
    result.document = {**doc, "lineages": proof_map}
    result.manifest = {
        **doc,
        "publication_id": result.publication_id,
        "tables": [{"name": n, "delta_version": 0} for n in tables],
    }
    return result


def combined_coverage(rows):
    """Join accredited adjacent intervals; never bridge an unobserved gap."""
    groups = defaultdict(list)
    for row in rows:
        groups[(row["source"], row.get("origin"), row.get("id_produccion"))].append(row)
    output = []
    for values in groups.values():
        ready = [dict(r) for r in values if r["estado"] == "READY" and not r.get("reason_code")]
        output.extend(
            r
            for r in values
            if r["estado"] != "READY"
            and (r.get("reason_code") or r["estado"] != "WAITING_INPUT" or not ready)
        )
        output.extend(r for r in values if r["estado"] == "READY" and r.get("reason_code"))
        merged = []
        for row in sorted(ready, key=lambda r: r.get("covered_from") or ""):
            if merged and (
                merged[-1].get("covered_until") is None
                or row.get("covered_from") is None
                or row["covered_from"] <= merged[-1]["covered_until"]
            ):
                before = merged[-1]
                ends = [before.get("covered_until"), row.get("covered_until")]
                before["covered_until"] = max(ends) if all(ends) else None
                for key in ("live_until", "last_successful_discovery"):
                    available = [r[key] for r in (before, row) if r.get(key)]
                    if available:
                        before[key] = max(available)
            else:
                merged.append(row)
        output.extend(merged)
    return output
