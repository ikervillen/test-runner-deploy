"""Published MIA statistics for closed productions and live calculation cuts."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from math import sqrt

from app.domain.score_math import _sample_sigma

from .common import IntegrityError, digest

LIVE_SAMPLE = "live-mia-cut-v1"
LIVE_EFFECTIVE = "live-mia-effective-v1"
HISTORICAL = "closed-mia-population-v1"


@dataclass(frozen=True)
class Moments:
    n: int = 0
    total: Fraction = Fraction()
    squares: Fraction = Fraction()

    @classmethod
    def sample(cls, rate, sign=1):
        value = Fraction(rate)
        return cls(sign, sign * value, sign * value * value)

    def __add__(self, other):
        return Moments(self.n + other.n, self.total + other.total, self.squares + other.squares)

    def values(self):
        if not self.n:
            raise IntegrityError("Cannot evaluate an empty MIA population")
        mean = self.total / self.n
        return float(mean), sqrt(
            float((self.squares - self.total * mean) / (self.n - 1))
        ) if self.n > 1 else 0.0


def _set(identity, level, group, rule, catalog, values):
    return {
        "reference_id": identity,
        "nivel": level,
        "valor": group,
        "seleccion_id": "all",
        "reference_rule_id": rule,
        "catalog_version": catalog,
        "estado": "READY" if values else "WAITING_INPUT",
    }


def _values(identity, series_by_defect, minimum):
    values = []
    for (space, code), series in sorted(series_by_defect.items()):
        ready = len(series) >= minimum
        mean = sum(series) / len(series) if series else None
        values.append(
            {
                "reference_id": identity,
                "espacio_defecto": space,
                "codigo_defecto": code,
                "muestras": len(series),
                "media_percent": mean if ready else None,
                "sigma_percent": _sample_sigma(series, mean)
                if ready and mean is not None
                else None,
                "estado": "READY" if ready else "WAITING_INPUT",
            }
        )
    return values


def _key(row):
    return row["espacio_defecto"], row["codigo_defecto"]


def reference_aliases(space, code):
    """The cold-zone catalog key and the observation code name the same defect."""
    text = str(code)
    keys = [(space, text)]
    if ":" in text:
        zone, plain = text.split(":", 1)
        if zone == "1" and plain:
            keys.append((space, plain))
    elif text:
        keys.append((space, f"1:{text}"))
    return keys


def ready_reference(stats, space, code):
    for key in reference_aliases(space, code):
        stat = stats.get(key)
        if stat is not None and stat.get("estado") == "READY":
            return stat
    return None


def _historical_match(historical, level, group, key):
    for space, code in reference_aliases(*key):
        selected = historical.get((level, group, space, code))
        if selected is not None:
            return selected
    return None


def _segment(model, segments):
    row = segments.get(model, {})
    if row.get("estado_correspondencia") == "CONFIRMED":
        return row.get("segmento_calidad")
    return None


def historical_statistics(productions, segments, rates, *, catalog, minimum):
    """Publish independent MODEL and SEGMENT populations of complete, distinct runs."""
    groups = defaultdict(dict)
    for p in productions:
        identity = p["id_produccion"]
        if (
            p["estado_produccion"] != "CLOSED"
            or p["estado_dato"] != "VALID"
            or identity not in rates
        ):
            continue
        model = p["codigo_modelo_botella"]
        if model:
            groups["MODEL", model][identity] = rates[identity]
        segment = _segment(model, segments)
        if segment:
            groups["SEGMENT", segment][identity] = rates[identity]
    result = {"sets": [], "values": [], "members": []}
    for (level, group), members in sorted(groups.items()):
        identity = digest([HISTORICAL, level, group, catalog, minimum, sorted(members.items())])
        series = defaultdict(list)
        for pid, rows in sorted(members.items()):
            result["members"].append(
                {
                    "reference_id": identity,
                    "id_produccion": pid,
                    "rates_version": digest(rows),
                }
            )
            by_defect = {_key(row): row["percent"] for row in rows if row["percent"] is not None}
            for key, rate in by_defect.items():
                series[key].append(rate)
        result["sets"].append(_set(identity, level, group, HISTORICAL, catalog, series))
        result["values"].extend(_values(identity, series, minimum))
    return result


def historical_index(sets, values, *, minimum):
    groups = {
        row["reference_id"]: (row["nivel"], row["valor"])
        for row in sets
        if row["reference_rule_id"] == HISTORICAL
    }
    return {
        (*groups[row["reference_id"]], *_key(row)): row
        for row in values
        if row["reference_id"] in groups and row["estado"] == "READY" and row["muestras"] >= minimum
    }


def _sample_id(model, cutoff):
    return f"{LIVE_SAMPLE}:{cutoff.isoformat(timespec='seconds')}:{digest(model)}"


def live_statistics(
    samples,
    cutoff,
    *,
    previous_sets,
    previous_values,
    historical,
    segments,
    catalog,
    reuse_cut_sample=False,
    prefix=None,
    requested=None,
    replace_models=(),
):
    """One sample per model and calculation cut. Replaying a cut replaces its measurements."""
    series = defaultdict(lambda: defaultdict(Moments))
    replaced = defaultdict(set)
    models = {_sample_id(model, cutoff): model for model in samples}
    eligible = {}
    original_rates = defaultdict(dict)
    for row in previous_sets:
        if row["reference_rule_id"] != LIVE_SAMPLE:
            continue
        identity = row["reference_id"]
        # The ISO timestamp is the fixed-width beginning of a sample ID.
        when = datetime.fromisoformat(identity[len(LIVE_SAMPLE) + 1 :][:19])
        if when <= cutoff:
            eligible[identity] = row["valor"]
            if when == cutoff:
                models[identity] = row["valor"]
    for row in sorted(previous_values, key=lambda r: r["reference_id"]):
        identity = row["reference_id"]
        if identity not in eligible:
            continue
        model = eligible[identity]
        if identity in models:
            key = _key(row)
            replaced[model].add(key)
            if row["estado"] == "READY":
                original_rates[model][key] = row["media_percent"]
        elif row["estado"] == "READY":
            series[model][_key(row)] += Moments.sample(row["media_percent"])
    stored = {"sets": [], "values": [], "members": []}
    effective = {}
    requested = requested or {}
    effective_models = {**models, **{_sample_id(model, cutoff): model for model in requested}}
    for identity, model in sorted(effective_models.items()):
        current = samples.get(model, {})
        if identity in models:
            stored["sets"].append(_set(identity, "MODEL", model, LIVE_SAMPLE, catalog, current))
        rates = {}
        for key in sorted(current.keys() | replaced[model]):
            rate = (
                original_rates[model].get(key, current.get(key))
                if (model not in samples and model in requested)
                or (reuse_cut_sample and model not in replace_models)
                else current.get(key)
            )
            stored["values"].extend(_values(identity, {key: [] if rate is None else [rate]}, 1))
            if rate is not None:
                rates[key] = rate
        segment = _segment(model, segments)
        values = []
        fallback = []
        keys = sorted(current.keys() | requested.get(model, set()))
        for key in keys:
            selected = _historical_match(historical, "MODEL", model, key)
            if selected is None and segment:
                selected = _historical_match(historical, "SEGMENT", segment, key)
            if selected is None:
                fallback.append(key)
            values.append(selected)
        if fallback:
            previous = prefix(model, set(fallback), cutoff) if prefix is not None else series[model]
            by_key = {}
            for key in fallback:
                moments = previous.get(key, Moments())
                if key in rates:
                    moments += Moments.sample(rates[key])
                mean, sigma = moments.values() if moments.n else (None, None)
                by_key[key] = {
                    "reference_id": identity,
                    "espacio_defecto": key[0],
                    "codigo_defecto": key[1],
                    "muestras": moments.n,
                    "media_percent": mean,
                    "sigma_percent": sigma,
                    "estado": "READY" if moments.n else "WAITING_INPUT",
                }
            values = [
                value if value is not None else by_key[key]
                for key, value in zip(keys, values, strict=True)
            ]
        effective_id = digest([LIVE_EFFECTIVE, identity, catalog, values])
        effective[model] = {
            "sets": [_set(effective_id, "MODEL", model, LIVE_EFFECTIVE, catalog, values)],
            "members": [],
            "values": [{**row, "reference_id": effective_id} for row in values],
        }
    return stored, effective
