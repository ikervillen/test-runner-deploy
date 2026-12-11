"""Content-addressed, bounded pages for the live lot journal."""

import json
from collections import defaultdict

from .common import IntegrityError, digest
from .pipeline_publications import immutable_json

HEX = frozenset("0123456789abcdef")
LOT_SCHEMA = "fenix-lots-v2"
PAGE_SIZE = 96


def valid_hash(value):
    return isinstance(value, str) and len(value) == 64 and set(value) <= HEX


def _valid_ref(ref):
    return isinstance(ref, list) and len(ref) == 2 and valid_hash(ref[0]) and type(ref[1]) is bool


def checked_json(directory, identity):
    if not valid_hash(identity):
        raise IntegrityError("Invalid lot publication or record hash")
    value = json.loads((directory / (identity + ".json")).read_text(encoding="utf-8"))
    if digest(value) != identity:
        raise IntegrityError("Lot publication, page or record changed")
    return value


class LotIndex:
    def __init__(self, directory):
        self.directory = directory

    def _open(self, ref):
        if not _valid_ref(ref):
            raise IntegrityError("Invalid lot index reference")
        page = checked_json(self.directory, ref[0])
        entries = page.get("records")
        children = page.get("children")
        if entries is not None and children is None:
            if not entries or len(entries) > PAGE_SIZE or any(not valid_hash(k) for k in entries):
                raise IntegrityError("Invalid lot index leaf")
            refs = entries.values()
        elif children is not None and entries is None:
            if not children or not set(children) <= HEX:
                raise IntegrityError("Invalid lot index branch")
            refs = children.values()
        else:
            raise IntegrityError("Invalid lot index page")
        if any(not _valid_ref(item) for item in refs) or any(item[1] for item in refs) != ref[1]:
            raise IntegrityError("Invalid lot index references")
        return page

    def _store(self, kind, entries):
        if not entries:
            return None
        page = {kind: entries}
        identity = digest(page)
        self.directory.mkdir(exist_ok=True)
        immutable_json(self.directory / (identity + ".json"), page)
        return [identity, any(item[1] for item in entries.values())]

    def _groups(self, edits, depth):
        groups = defaultdict(dict)
        for lot_id, entry in edits.items():
            groups[lot_id[depth]][lot_id] = entry
        return groups

    def find(self, root, key):
        depth = 0
        while root is not None:
            page = self._open(root)
            if "records" in page:
                return page["records"].get(key)
            root = page["children"].get(key[depth])
            depth += 1
        return None

    def _build(self, entries, depth):
        if len(entries) <= PAGE_SIZE:
            return self._store("records", entries)
        return self._store(
            "children",
            {
                char: self._build(group, depth + 1)
                for char, group in self._groups(entries, depth).items()
            },
        )

    def update(self, root, edits, depth=0):
        """Rewrite just the paths hit by this batch, retaining all other references."""
        if not edits:
            return root
        page = self._open(root) if root is not None else {"records": {}}
        if "records" in page:
            entries = page["records"]
            revised = {
                **{lot_id: ref for lot_id, ref in entries.items() if lot_id not in edits},
                **{lot_id: ref for lot_id, ref in edits.items() if ref is not None},
            }
            return self._build(revised, depth) if revised != entries else root
        children = page["children"]
        revised = dict(children)
        for char, group in self._groups(edits, depth).items():
            ref = self.update(children.get(char), group, depth + 1)
            if ref is None:
                revised.pop(char, None)
            else:
                revised[char] = ref
        return self._store("children", revised) if revised != children else root

    def records(self, root, *, transferred_only=False, prefix=""):
        if root is None:
            return
        page = self._open(root)
        if "records" in page:
            for lot_id, (identity, transferred) in page["records"].items():
                if not lot_id.startswith(prefix):
                    raise IntegrityError("Lot record indexed in the wrong branch")
                if not transferred_only or transferred:
                    yield lot_id, identity, transferred
        else:
            for char, ref in page["children"].items():
                if not transferred_only or ref[1]:
                    yield from self.records(
                        ref, transferred_only=transferred_only, prefix=prefix + char
                    )
