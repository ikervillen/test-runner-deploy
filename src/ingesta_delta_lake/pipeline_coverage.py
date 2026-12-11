"""Silver owner coverage, pinned with the accepted Silver publication."""

import hashlib
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from .common import LIVE_SLOT_FAMILIES, blank_input, canonical, digest, slot_stamp
from .pipeline_lot_index import LotIndex, checked_json
from .pipeline_lots import accepted_input
from .pipeline_publications import immutable_json

FAMILIES = frozenset(LIVE_SLOT_FAMILIES)
SCAN_KEY = "silver_coverage_sequence_v1"
EMPTY_HASH = hashlib.sha256(b"").hexdigest()


def journal_rows(intake, storage, *, after=None, through=None, ids=(), result=None):
    """Project exact owner outcomes. A new unmatched capture remains pending."""
    clause = (
        "i.rowid>? AND i.rowid<=?"
        if after is not None
        else "i.input_id IN (SELECT value FROM json_each(?))"
    )
    args = (after, through) if after is not None else (canonical(ids),)
    states = intake.db.execute(
        "SELECT i.rowid,i.family,i.input_id,i.origin,i.producer_time,i.state,"
        "i.descriptor,r.result FROM inputs i LEFT JOIN receipts r ON r.receipt_id=i.result "
        f"WHERE {clause} ORDER BY i.rowid",
        args,
    )
    selected = set(ids)
    bronze = storage.bronze.resolve()
    projected = []
    for sequence, family, identity, origin, stamp, state, raw, receipt in states:
        normalized = slot_stamp(stamp)
        if family not in FAMILIES or normalized is None:
            continue
        # A migration batch can encounter an old accepted revision before
        # it reaches a later pending capture of the same delivery slot.
        upper = f"{normalized[:14]}{int(normalized[14:16]) + 9:02d}:59"
        if intake.db.execute(
            "SELECT 1 FROM inputs WHERE family=? AND origin=? "
            "AND producer_time BETWEEN ? AND ? AND rowid>? LIMIT 1",
            (family, origin, normalized, upper, sequence),
        ).fetchone():
            continue
        accepted = (identity in selected and accepted_input(result or {}, identity)) or (
            state == "HANDLED" and receipt and intake.accepted_result(json.loads(receipt))
        )
        status = "pending"
        if accepted:
            status = "data"
            descriptor = json.loads(raw)
            if descriptor["size"] == 0 and descriptor["sha256"] == EMPTY_HASH:
                status = "empty"
            elif descriptor["size"] <= 4096:
                try:
                    path = Path(descriptor["bronze_path"]).resolve(strict=True)
                    if path.is_relative_to(bronze):
                        with path.open("rb") as stream:
                            body = stream.read(4097)
                        if (
                            len(body) == descriptor["size"]
                            and hashlib.sha256(body).hexdigest() == descriptor["sha256"]
                            and blank_input(body)
                        ):
                            status = "empty"
                except OSError:
                    # The receipt still proves acceptance, but cannot prove an empty CSV.
                    pass
        projected.append((family, origin, normalized, [sequence, identity, status]))
    return projected


class Coverage:
    """One effective outcome per origin and period. Unseen keys have no receipt."""

    def __init__(self, root, ref):
        self.root = root / "coverage"
        self.index = LotIndex(self.root / "pages")
        self.ref = ref
        self.periods = {}

    @staticmethod
    def key(family, origin, hour):
        return digest([family, origin, hour])

    def period(self, key):
        if key not in self.periods:
            item = self.index.find(self.ref, key)
            self.periods[key] = checked_json(self.root / "hours", item[0]) if item else {}
        return self.periods[key]

    def lookup(self, family, origin, timestamp):
        stamp = timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp
        return self.period(self.key(family, origin, stamp[:13])).get(stamp[14:16])

    def updated(self, records):
        grouped = defaultdict(dict)
        for family, origin, stamp, value in records:
            key = self.key(family, origin, stamp[:13])
            period = stamp[14:16]
            old = grouped[key].get(period) or self.period(key).get(period)
            if (
                old is None
                or value[0] > old[0]
                or (family == "LISTA_AR" and old[2] != value[2])
                or (
                    value[:2] == old[:2]
                    and (old[2] == "pending" or (old[2] == "data" and value[2] == "empty"))
                )
            ):
                grouped[key][period] = value
        edits = {}
        for key, changes in grouped.items():
            old = self.period(key)
            revised = {**old, **changes}
            if revised == old:
                continue
            identity = digest(revised)
            directory = self.root / "hours"
            directory.mkdir(parents=True, exist_ok=True)
            immutable_json(directory / (identity + ".json"), revised)
            edits[key] = [identity, False]
        return self.index.update(self.ref, edits)
