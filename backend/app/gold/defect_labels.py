"""Small, input-pinned dictionaries for the Gold read model."""

from collections import defaultdict

from .catalogs import MIA_COLD_ZONE, MIA_DEFECT_FAMILY
from .common import IntegrityError, digest, immutable_json, read_json, within

AR = "SIP_DEFECTO"
LIMIT = 16_384


def _identity(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def source_labels(ar, mia):
    candidates = defaultdict(set)
    for namespace, field, rows in (
        ("fenix_ar", "codigo_aviso_rechazo", ar),
        ("fenix_mia", "codigo_defecto", mia or ()),
    ):
        for row in rows:
            if namespace == "fenix_mia" and row["codigo_zona"] != MIA_COLD_ZONE:
                continue
            label = (row["descripcion"] or row.get("descripcion_corta") or "").strip()
            if label:
                candidates[namespace, str(row[field])].add((row["id_defecto_fenix"], label))
    return {
        "mia_source": mia is not None,
        "labels": [
            [namespace, code, *next(iter(names))]
            for (namespace, code), names in sorted(candidates.items())
            if len(names) == 1
        ],
    }


def _binding(root, identity):
    address = digest(["gold-defect-input", identity])
    return within(root, f"defect-labels/inputs/{address}.json")


def _catalog(root, key):
    return within(root, f"defect-labels/catalogs/{key}.json")


def publish(root, identity, names):
    if not isinstance(identity, str) or not identity:
        raise IntegrityError("Invalid input identity for the defect catalog")
    if len(names["labels"]) > LIMIT:
        raise IntegrityError("Defect catalog exceeds its row budget")
    key = digest(names)
    immutable_json(_catalog(root, key), names)
    immutable_json(_binding(root, identity), {"input": identity, "catalog": key})


def publish_input(root, snapshot):
    identity = snapshot.publication_id
    families = {ref["name"] for ref in snapshot.manifest["tables"]}
    if AR not in families or _binding(root, identity).is_file():
        return
    ar = snapshot.rows(AR, max_rows=LIMIT)
    mia = (
        snapshot.rows(MIA_DEFECT_FAMILY, max_rows=LIMIT) if MIA_DEFECT_FAMILY in families else None
    )
    publish(root, identity, source_labels(ar, mia))


def _evidence_labels(evidence_root, identity, cache=None):
    from .evidence import Evidence

    evidence = Evidence.open(evidence_root, identity, families={AR, MIA_DEFECT_FAMILY})
    refs = {ref["name"]: ref for ref in evidence.wire_document["tables"]}
    key = digest(refs)
    if cache is not None and key in cache:
        return cache[key]
    names = source_labels(
        evidence.rows(AR, max_rows=LIMIT) if AR in refs else [],
        evidence.rows(MIA_DEFECT_FAMILY, max_rows=LIMIT) if MIA_DEFECT_FAMILY in refs else None,
    )
    if cache is not None:
        if len(cache) >= 8:
            cache.pop(next(iter(cache)))
        cache[key] = names
    return names


def preserve(root, evidence_root, identity, cache, *, dry_run=False):
    """Keep the original labels independently of a retiring input manifest."""
    if _binding(root, identity).is_file():
        if load(root, identity) is None:
            raise IntegrityError("Missing bound catalog")
        return
    names = _evidence_labels(evidence_root, identity, cache)
    if not dry_run:
        publish(root, identity, names)


def load(root, identity):
    """Read the exact accepted input, including publications predating the projection."""
    if not isinstance(identity, str) or not identity:
        return None
    try:
        index = read_json(_binding(root, identity))
    except FileNotFoundError:
        if not _identity(identity):
            return None
        try:
            return _evidence_labels(root / "evidence", identity)
        except (FileNotFoundError, IntegrityError):
            # Previously retired inputs may have lost their only dictionary revision.
            return None
    key = index.get("catalog")
    if index.get("input") != identity or not _identity(key):
        raise IntegrityError("Invalid defect catalog reference")
    names = read_json(_catalog(root, key))
    if digest(names) != key:
        raise IntegrityError("Defect catalog content differs from its reference")
    return names


def known(root, identity, config_id):
    names = load(root, identity)
    if names is None:
        return {}
    labels = {(namespace, code): label for namespace, code, _, label in names["labels"]}
    if not names["mia_source"] and _identity(config_id):
        try:
            config = read_json(within(root, f"configs/{config_id}.json"))
        except FileNotFoundError:
            return labels
        if digest([config.get("score"), config.get("catalogs")]) != config_id:
            raise IntegrityError("Effective configuration hash mismatch")
        labels.update(
            (("fenix_mia", code), label)
            for code, label in config["catalogs"]["mia_labels"].items()
            if isinstance(label, str) and label.strip()
        )
    return labels


def projected_rows(root, identity):
    names = load(root, identity)
    if names is None:
        return []
    version = digest(names)
    return [
        {
            "catalog_version": version,
            "espacio_codigo": namespace,
            "codigo": code,
            "descripcion": label,
            "descripcion_corta": None,
            "id_fenix": identifier,
            "categoria": None,
            "referencia_evidencia": identity,
        }
        for namespace, code, identifier, label in names["labels"]
    ]


def detail_labels(details, known):
    for name, namespace, key in (
        ("mia_score_details", "fenix_mia", "codigo_defecto"),
        ("aql_score_details", "fenix_ar", "top_defect_code"),
    ):
        for row in details.get(name, []):
            code = row[key]
            if code is not None:
                label = known.get((namespace, str(code)))
                row.update(
                    defect_namespace=namespace,
                    defect_code=int(code),
                    defect_label=label or f"Defecto código {code}",
                    defect_label_confirmed=bool(label),
                )
