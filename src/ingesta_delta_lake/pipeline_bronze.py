"""Bounded readers of a lane's immutable captured-Bronze feed."""

import gzip
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from .common import IntegrityError, digest
from .exchange_storage import bronze_block, bronze_document
from .pipeline_policy import LANES
from .runtime import atomic_json
from .sources import Snapshot, _read_limited, capture_identity

PARAM_FAMILY = "MP9_PARAM_MODELO"
FAMILY_INDEX_SCHEMA = "fenix-bronze-family-v1"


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
        for sequence in range(after + 1, min(self.sequence, after + limit) + 1):
            try:
                value = json.loads((self.root / "entries" / f"{sequence}.json").read_text())
            except FileNotFoundError:
                path, start = bronze_block(self.root, sequence)
                if start != packed_start:
                    with gzip.open(path, "rt", encoding="utf-8") as stream:
                        packed = json.load(stream)
                    packed_start = start
                index = sequence - start
                if index >= len(packed):
                    raise IntegrityError("Compacted Bronze Exchange block is incomplete") from None
                value = packed[index]
            yield self._published(sequence, value)

    def family_through(self, family):
        path = self.root / "by-family" / f"{family}.json"
        if not path.is_file():
            return None
        value = json.loads(path.read_text())
        self._family_index(family, value)
        return value["through"]

    def family_captures(self, family, *, after, through=None):
        if type(after) is not int or after < 0:
            raise IntegrityError("Bronze feed requires an explicit cursor and positive limit")
        path = self.root / "by-family" / f"{family}.json"
        if not path.is_file():
            return
        value = json.loads(path.read_text())
        self._family_index(family, value)
        limit = self.sequence if through is None else through
        if type(limit) is not int or limit < after:
            raise IntegrityError("Bronze feed requires an explicit cursor and positive limit")
        for item in value["captures"]:
            sequence = item.get("sequence")
            if type(sequence) is not int or not after < sequence <= min(limit, value["through"]):
                continue
            capture = self._published(sequence, item)
            if capture.family != family:
                raise IntegrityError("Bronze family index differs from its publication")
            yield capture

    def _family_index(self, family, value):
        if (
            value.get("schema_id") != FAMILY_INDEX_SCHEMA
            or value.get("identity") != self.identity
            or value.get("lane") != self.lane
            or value.get("family") != family
            or type(value.get("through")) is not int
            or value["through"] < 0
            or value["through"] > self.sequence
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


def sync_family_index(root, intake, family):
    """Publish the Bronze owner's family index for readers that cannot open intake."""
    pointer = root / "current.json"
    if not pointer.is_file():
        return 0
    published = json.loads(pointer.read_text())
    rows = intake.db.execute(
        "SELECT rowid, input_id, family, descriptor FROM inputs "
        "WHERE family=? AND rowid<=? ORDER BY rowid",
        (family, published["sequence"]),
    )
    document = {
        "schema_id": FAMILY_INDEX_SCHEMA,
        "identity": published["identity"],
        "lane": published["lane"],
        "family": family,
        "through": published["sequence"],
        "captures": [
            bronze_document(published["identity"], published["lane"], row) for row in rows
        ],
    }
    path = root / "by-family" / f"{family}.json"
    path.parent.mkdir(exist_ok=True)
    atomic_json(path, document)
    return len(document["captures"])
