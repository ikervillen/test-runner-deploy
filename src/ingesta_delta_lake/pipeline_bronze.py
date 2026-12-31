"""Bounded readers of a lane's immutable captured-Bronze feed."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from .common import IntegrityError, digest
from .exchange_storage import bronze_block, load_bronze_pack
from .pipeline_policy import LANES
from .runtime import atomic_json
from .sources import Snapshot, _read_limited, capture_identity

PARAM_FAMILY = "MP9_PARAM_MODELO"
FAMILY_INDEX_SCHEMA = "fenix-bronze-family-v1"
FAMILY_THROUGH_SCHEMA = "fenix-bronze-family-through-v1"


@dataclass(frozen=True)
class PublishedCapture:
    sequence: int
    input_id: str
    family: str
    snapshot: Snapshot


class BronzeFeed:
    def __init__(self, storage):
        self.storage = storage
        self.root = storage.exchange / "bronze"
        value = json.loads((self.root / "current.json").read_text())
        if value.get("schema_id") != "fenix-bronze-capture-v1" or value.get("lane") not in LANES:
            raise IntegrityError("Invalid Bronze capture feed")
        if type(value.get("sequence")) is not int or value["sequence"] < 1:
            raise IntegrityError("Invalid Bronze publication sequence")
        self.identity, self.lane, self.sequence = (
            value["identity"],
            value["lane"],
            value["sequence"],
        )
        self.last_capture_id = value["capture_id"]

    def captures(self, *, after, limit):
        if type(after) is not int or after < 0 or type(limit) is not int or limit < 1:
            raise IntegrityError("Bronze feed requires an explicit cursor and positive limit")
        packed_start, packed = None, []
        legacy = (self.root / "entries").is_dir()

        def remember(sequence):
            nonlocal packed_start, packed
            if legacy:
                entry = self.root / "entries" / f"{sequence}.json"
                try:
                    if entry.is_file():
                        return json.loads(entry.read_text())
                except FileNotFoundError:
                    pass
            _, start = bronze_block(self.root, sequence)
            if start != packed_start:
                packed_start, packed = load_bronze_pack(self.root, sequence)
            index = sequence - packed_start
            if index >= len(packed):
                raise IntegrityError("Compacted Bronze Exchange block is incomplete")
            return packed[index]

        for sequence in range(after + 1, min(self.sequence, after + limit) + 1):
            yield self._published(sequence, remember(sequence))

    def family_through(self, family):
        publication = self._family_publication(family)
        if publication is None:
            return None
        return min(publication["through"], self.sequence)

    def family_captures(self, family, *, after, through=None):
        if type(after) is not int or after < 0:
            raise IntegrityError("Bronze feed requires an explicit cursor and positive limit")
        publication = self._family_publication(family)
        if publication is None:
            raise IntegrityError("Bronze family index is unavailable")
        limit = self.sequence if through is None else through
        if type(limit) is not int or limit < after:
            raise IntegrityError("Bronze feed requires an explicit cursor and positive limit")
        ceiling = min(limit, self.sequence, publication["through"])
        for item in publication["captures"]:
            sequence = item.get("sequence")
            if type(sequence) is not int or not after < sequence <= ceiling:
                continue
            capture = self._published(sequence, item)
            if capture.family != family:
                raise IntegrityError("Bronze family index differs from its publication")
            yield capture
        current = self._family_publication(family)
        if current is None or current["stamp"] != publication["stamp"]:
            raise IntegrityError("Bronze family index changed during the read")

    def _family_publication(self, family):
        path = self.root / "by-family" / f"{family}.json"
        if not path.is_file():
            return None
        value = json.loads(path.read_text())
        self._family_index(family, value)
        stamp = _family_stamp(value["captures"])
        pointer = _family_through_pointer(
            self.root, family, self.identity, self.lane, self.sequence, opened=True
        )
        if pointer is None:
            return {"through": value["through"], "captures": value["captures"], "stamp": stamp}
        if pointer.get("count") != len(value["captures"]) or pointer.get("stamp") != stamp:
            return None
        return {
            "through": max(value["through"], pointer["through"]),
            "captures": value["captures"],
            "stamp": stamp,
        }

    def _family_index(self, family, value):
        if (
            value.get("schema_id") != FAMILY_INDEX_SCHEMA
            or value.get("identity") != self.identity
            or value.get("lane") != self.lane
            or value.get("family") != family
            or type(value.get("through")) is not int
            or value["through"] < 0
            or not isinstance(value.get("captures"), list)
        ):
            raise IntegrityError("Invalid Bronze family index")

    def _published(self, sequence, value):
        payload = {k: v for k, v in value.items() if k != "capture_id"}
        if digest(payload) != value.get("capture_id") or (
            value.get("schema_id") != "fenix-bronze-capture-v1"
            or value.get("identity") != self.identity
            or value.get("lane") != self.lane
            or value.get("sequence") != sequence
            or (sequence == self.sequence and value["capture_id"] != self.last_capture_id)
        ):
            raise IntegrityError("Bronze capture envelope differs from its publication")
        snapshot = Snapshot(**value["snapshot"])
        if capture_identity(value["family"], snapshot) != value["input_id"]:
            raise IntegrityError("Bronze capture identity differs")
        self.path(snapshot)
        return PublishedCapture(sequence, value["input_id"], value["family"], snapshot)

    def path(self, snapshot):
        path = Path(snapshot.bronze_path)
        if (
            not path.is_absolute()
            or path.is_symlink()
            or not path.resolve().is_relative_to(self.storage.bronze)
        ):
            raise IntegrityError("Published capture escapes its Bronze store")
        return path

    def read(self, capture, *, max_file_bytes):
        data = _read_limited(self.path(capture.snapshot), max_file_bytes)
        if (
            len(data) != capture.snapshot.size
            or hashlib.sha256(data).hexdigest() != capture.snapshot.sha256
        ):
            raise IntegrityError("Published Bronze bytes differ from their stable capture")
        return data


def _family_stamp(captures):
    return digest([item.get("sequence") for item in captures])


def _family_through_pointer(root, family, identity, lane, sequence, *, opened=False):
    path = root / "by-family" / f"{family}.through.json"
    if not path.is_file():
        return None
    value = json.loads(path.read_text())
    if (
        value.get("schema_id") != FAMILY_THROUGH_SCHEMA
        or value.get("identity") != identity
        or value.get("lane") != lane
        or value.get("family") != family
        or type(value.get("through")) is not int
        or value["through"] < 0
        or (not opened and value["through"] > sequence)
    ):
        raise IntegrityError("Invalid Bronze family index")
    return value


def _write_family_through(root, published, family, captures):
    atomic_json(
        root / "by-family" / f"{family}.through.json",
        {
            "schema_id": FAMILY_THROUGH_SCHEMA,
            "identity": published["identity"],
            "lane": published["lane"],
            "family": family,
            "through": published["sequence"],
            "count": len(captures),
            "stamp": _family_stamp(captures),
        },
    )


def sync_family_index(root, intake, family):
    """Append new family captures; advance the accredited cursor without rewriting otherwise."""
    from .exchange_storage import bronze_document

    pointer = root / "current.json"
    if not pointer.is_file():
        return 0
    published = json.loads(pointer.read_text())
    path = root / "by-family" / f"{family}.json"
    previous = json.loads(path.read_text()) if path.is_file() else None
    captures = []
    valid = (
        previous
        and previous.get("identity") == published["identity"]
        and previous.get("lane") == published["lane"]
        and previous.get("family") == family
        and type(previous.get("through")) is int
        and previous["through"] <= published["sequence"]
        and isinstance(previous.get("captures"), list)
    )
    if valid:
        captures = list(previous["captures"])
    pointed = _family_through_pointer(
        root, family, published["identity"], published["lane"], published["sequence"]
    )
    stamped = (
        pointed
        and type(pointed.get("count")) is int
        and pointed.get("stamp") == _family_stamp(captures)
        and pointed["count"] == len(captures)
    )
    if not valid or not stamped:
        captures = [
            bronze_document(published["identity"], published["lane"], row)
            for row in intake.db.execute(
                "SELECT rowid, input_id, family, descriptor FROM inputs "
                "WHERE family=? AND rowid<=? ORDER BY rowid",
                (family, published["sequence"]),
            )
        ]
        path.parent.mkdir(exist_ok=True)
        atomic_json(
            path,
            {
                "schema_id": FAMILY_INDEX_SCHEMA,
                "identity": published["identity"],
                "lane": published["lane"],
                "family": family,
                "through": published["sequence"],
                "captures": captures,
            },
        )
        _write_family_through(root, published, family, captures)
        return len(captures)
    accredited = pointed["through"]
    if accredited == published["sequence"]:
        return 0
    rows = intake.db.execute(
        "SELECT rowid, input_id, family, descriptor FROM inputs "
        "WHERE family=? AND rowid>? AND rowid<=? ORDER BY rowid",
        (family, accredited, published["sequence"]),
    )
    added = [bronze_document(published["identity"], published["lane"], row) for row in rows]
    path.parent.mkdir(exist_ok=True)
    if added:
        captures.extend(added)
        atomic_json(
            path,
            {
                "schema_id": FAMILY_INDEX_SCHEMA,
                "identity": published["identity"],
                "lane": published["lane"],
                "family": family,
                "through": published["sequence"],
                "captures": captures,
            },
        )
    _write_family_through(root, published, family, captures)
    return len(added)
