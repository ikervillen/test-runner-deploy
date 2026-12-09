"""Original Fenix MIA defect definitions, identified by zone and code."""

import csv
import hashlib
import io
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

from .common import IntegrityError, blank_input, digest, parse_int64

FAMILY = "SIP_MP9_DEFECTO_MIA"
CONTRACT = "sip_mp9_defecto_mia_aiala_v1"
FIELDS = ("clave_defecto_mia", "id_defecto_fenix", "codigo_defecto", "codigo_zona", "descripcion")


@dataclass
class Parsed:
    pairs: dict[tuple[str, int, int, int, str], list[dict]] = field(default_factory=dict)
    issues: list[dict] = field(default_factory=list)
    rows_read: int = 0


def parse(snapshots, encoding):
    parsed = Parsed()
    for snapshot in snapshots:
        data = Path(snapshot.bronze_path).read_bytes()
        if len(data) != snapshot.size or hashlib.sha256(data).hexdigest() != snapshot.sha256:
            raise IntegrityError("El catálogo MIA no coincide con su captura Bronze")
        proof = snapshot.descriptor()
        if blank_input(data):
            continue
        try:
            reader = csv.reader(
                io.StringIO(data.decode(encoding), newline=""), delimiter=";", strict=True
            )
            seen = set()
            for raw in reader:
                if not any(raw):
                    continue
                parsed.rows_read += 1
                row = raw[:-1] if len(raw) == 9 and raw[-1] == "" else raw
                evidence = {**proof, "row": reader.line_num, "raw": raw}
                try:
                    if len(row) != 8:
                        raise ValueError("Se esperaban las ocho columnas del catálogo MIA")
                    identifier = parse_int64(row[0])
                    code = parse_int64(row[1])
                    zone = parse_int64(row[7])
                    label = row[2].strip()
                    if not label or min(identifier, code, zone) < 0:
                        raise ValueError("Identidad, zona, código o denominación MIA inválidos")
                except ValueError as exc:
                    parsed.issues.append(
                        {"reason": "INVALID_VALUE", "detail": str(exc), "evidence": evidence}
                    )
                    continue
                entry = (f"{zone}:{code}", identifier, code, zone, label)
                if entry not in seen:
                    parsed.pairs.setdefault(entry, []).append(evidence)
                    seen.add(entry)
        except (UnicodeError, csv.Error) as exc:
            parsed.issues.append({"reason": "INVALID_CSV", "detail": str(exc), "evidence": proof})
    return parsed


def decide(parsed, existing):
    by_key, by_id = defaultdict(set), defaultdict(set)
    candidates = ((row[0], row[1:]) for row in parsed.pairs)
    for key, value in chain(existing.items(), candidates):
        by_key[key].add(value)
        by_id[value[0]].add(key)
    inserts, issues = [], list(parsed.issues)
    for entry, evidence in sorted(parsed.pairs.items()):
        key, identifier, *_ = entry
        candidate = dict(zip(FIELDS, entry, strict=True))
        if len(by_key[key]) > 1 or len(by_id[identifier]) > 1:
            accepted = [
                dict(zip(FIELDS, (related, *existing[related]), strict=True))
                for related in sorted({key, *by_id[identifier]} & existing.keys())
            ]
            issues.append(
                {
                    "reason": "ASSOCIATION_CONFLICT",
                    **candidate,
                    "accepted": accepted,
                    "evidence": evidence,
                }
            )
        elif key not in existing:
            inserts.append({**candidate, "evidence": evidence})
    return inserts, issues


def content_hash(rows):
    return digest(sorted(rows.items()))


def statistics(parsed):
    return {"rows_read": parsed.rows_read, "unique_pairs": len(parsed.pairs)}
