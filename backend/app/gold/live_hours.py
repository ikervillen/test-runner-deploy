"""A bounded retry plan over the visible Gold publication."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from functools import cache
from types import SimpleNamespace

import pyarrow.dataset as ds
from structlog import get_logger

from .attribution import ACCEPTED, source_id
from .common import IntegrityError, digest
from .evidence import Evidence, EvidenceBytesMismatch, EvidenceFragmentMissing
from .lanes import _clip, canonical_hour, hour_holding
from .metrics import Window
from .silver_coverage import COVERAGE_RULE

RETRY_REASONS = {"SOURCE_COVERAGE_PENDING", "MIA_SOURCE_COVERAGE_PENDING"}
AR_REVIEW_REASONS = {
    "AR_CAVITY_UNRESOLVED",
    "AR_MOULD_IDENTITY_PENDING",
    "AR_MOULD_ATTRIBUTION_PENDING",
    "AR_CATEGORY_UNRESOLVED",
    "AR_CATALOG_UNRESOLVED",
    "AR_ZONE_UNRESOLVED",
    "MODEL_SEGMENT_DAR_PROFILE_PENDING",
    "CAPACITY_COVERAGE_GAP",
}
AR_COVERAGE_PENDING = "AR_SOURCE_COVERAGE_PENDING"
COMPONENT_COVERAGE_REASONS = {
    AR_COVERAGE_PENDING: {"LISTA_AR"},
    "ZC_SOURCE_COVERAGE_PENDING": {"CONT_ZC"},
}
MIA_DEPENDENCIES = {
    "LISTA_RECH_BASE_MISSING",
    "MIA_REFERENCE_PENDING",
    "MIA_TRANSITION_SAMPLE_UNRESOLVED",
}
ZC_DEPENDENCIES = {"ZC_THEORETICAL_BASE_MISSING", "ZC_TRANSITION_SAMPLE_UNRESOLVED"}
RECOVERY_BATCH = 24
RECOVERY_MIN = 7


def reason_names(reason_code) -> set[str]:
    """Drop defect suffixes so `MIA_REFERENCE_PENDING:9` is the same dependency."""
    return {part.split(":", 1)[0] for part in (reason_code or "").split(";") if part}


def priority_band(state, *, first_hour, current_hour, previous_cut, cutoff, slot_seconds, changed):
    """Resume the last outage independently of the cursor that walks back to T0."""
    state = dict(state or {})
    if previous_cut is not None and cutoff - previous_cut > timedelta(seconds=slot_seconds):
        outage_start = max(first_hour, hour_holding(previous_cut)[0])
        if outage_start < current_hour:
            state = {"start": outage_start.isoformat(), "end": current_hour.isoformat()}
    # The hour leaving the dashboard becomes the head of the previous shifts.
    # The independent T0 cursor is never moved by this rolling band.
    if not state or datetime.fromisoformat(state["end"]) < current_hour:
        state = {
            "start": max(first_hour, current_hour - timedelta(hours=48)).isoformat(),
            "end": current_hour.isoformat(),
        }
    start = datetime.fromisoformat(state["start"])
    upper = datetime.fromisoformat(state.get("before", state["end"]))
    if upper <= start and state.get("blocked") and changed:
        upper = datetime.fromisoformat(state["end"])
        state.pop("after", None)
        state.pop("blocked", None)
    if upper <= start:
        return state, None
    return state, (max(start, upper - timedelta(hours=4)), upper)


def mp9_interval(composition, hour):
    """Compare only MP9 ownership intersecting this cut, not later closures."""
    from .context import stamp

    relevant = []
    for row in (composition.get("root"), *composition.get("zf", ())):
        if not row or not row.get("FECHA_ON"):
            continue
        left = max(hour.start, stamp(row["FECHA_ON"]))
        right = min(hour.cutoff, stamp(row.get("FECHA_OFF")) or hour.cutoff)
        if left < right:
            relevant.append((row["ID"], row["ID_MODELO"], row.get("ID_MAQUINA"), left, right))
    return sorted(relevant)


def _position(production):
    return (
        production.get("origen_fenix") or production.get("linea"),
        production.get("id_maquina_fenix"),
    )


def _composition_bounds(previous_composition, composition, changed):
    from .context import stamp

    stamps = []
    open_ended = False
    for identity in changed:
        for source in (previous_composition.get(identity, {}), composition.get(identity, {})):
            for row in (source.get("root"), *source.get("zf", ())):
                if not row or not row.get("FECHA_ON"):
                    continue
                stamps.append(stamp(row["FECHA_ON"]))
                if row.get("FECHA_OFF"):
                    stamps.append(stamp(row["FECHA_OFF"]))
                else:
                    open_ended = True
    if not stamps:
        return None
    start = hour_holding(min(stamps))[0]
    end = None if open_ended else hour_holding(max(stamps))[0] + timedelta(hours=1)
    return start, end


def mp9_ownership_changes(
    visible,
    productions,
    previous_composition,
    composition,
    budget,
    *,
    after=None,
    until=None,
):
    """Reassign only hours touched by a catalog/MP9 change, paging if needed."""
    changed = {
        identity
        for identity in set(previous_composition) | set(composition)
        if previous_composition.get(identity) != composition.get(identity)
    }
    if not previous_composition or not changed:
        return [], [], None
    field = ds.field
    bounds = _composition_bounds(previous_composition, composition, changed)
    start = datetime.fromisoformat(after) if after else (bounds[0] if bounds else None)
    stop = bounds[1] if bounds and bounds[1] is not None else until
    if start is not None:
        slice_end = start + timedelta(hours=4)
        if stop is not None:
            slice_end = min(slice_end, stop)
    else:
        slice_end = stop
    filters = [field("tipo_ventana").cast("string") == "HOUR"]
    pruning = [("tipo_ventana", "=", "HOUR")]
    if start is not None:
        filters.append(field("inicio") >= start)
        pruning.append(("inicio", ">=", start))
    if slice_end is not None:
        filters.append(field("inicio") < slice_end)
        pruning.append(("inicio", "<", slice_end))
    expression = filters[0]
    for item in filters[1:]:
        expression = expression & item
    scores = visible.rows(
        "quality_scores",
        columns=["id_resultado", "id_produccion", "inicio", "fin", "corte", "vigente"],
        expression=expression,
        file_pruning_predicate=pruning,
        max_rows=budget,
    )
    identities = sorted({score["id_produccion"] for score in scores})
    published = {}
    if identities:
        published = {
            row["id_produccion"]: row
            for row in visible.rows(
                "productions",
                expression=field("id_produccion").cast("string").isin(identities),
                file_pruning_predicate=[("id_produccion", "in", identities)],
                max_rows=budget,
            )
        }
    owners_at = {}
    withdrawn, retries = [], []
    for score in sorted(scores, key=lambda row: (row["inicio"], row["id_produccion"])):
        if score.get("vigente") is False:
            continue
        start, end = score["inicio"], score["fin"]
        published_id = score["id_produccion"]
        key = (start, end)
        if key not in owners_at:
            owners_at[key] = canonical_hour(productions, start, end)[0]
        owners = owners_at[key]
        located = published.get(published_id)
        current = owners.get(published_id)
        if current is None and located is not None:
            current = next(
                (owner for owner in owners.values() if _position(owner) == _position(located)),
                None,
            )
        if current is None or current["id_produccion"] != published_id:
            withdrawn.append(score["id_resultado"])
        owner = current
        if owner is None:
            continue
        chunk = _clip(owner, start, end, end)
        if chunk is None:
            continue
        window = Window(owner["id_produccion"], "HOUR", start, end, chunk.cutoff)
        identity = owner["id_produccion"]
        interval_changed = mp9_interval(
            previous_composition.get(identity, {}), window
        ) != mp9_interval(composition.get(identity, {}), window)
        if published_id != identity or interval_changed:
            retries.append([identity, start.isoformat(), end.isoformat(), chunk.cutoff.isoformat()])
    next_after = None
    if slice_end is not None and (stop is None or slice_end < stop):
        next_after = slice_end.isoformat()
    return withdrawn, retries, next_after


def recover_closures(
    previous,
    coverage,
    bounds,
    budget,
    *,
    prepare,
    dependency_changed,
    observed_changes=None,
    has_observations=None,
    after=None,
    telemetry=None,
    positions=None,
    newest_first=False,
    force=False,
    completed=(),
    origins=(),
    productions=None,
):
    """Find absent and incomplete canonical closures in one bounded time slice."""
    from .pipeline import _component_coverage
    from .scoring import has_official_total, published_terms_complete

    left, right = bounds
    discarded: Counter[str] = Counter()
    silver: Counter[str] = Counter()
    if telemetry is not None:
        telemetry.update(examined=0, eligible=0, discarded=discarded, silver=silver)
    if left >= right:
        return []
    field = ds.field
    if productions is None:
        operational = field("fecha_inicio_operativo_zc")
        started = (operational < right) | (
            operational.is_null() & (field("fecha_inicio_zc") < right)
        )
        productions = previous.rows(
            "productions",
            expression=started & (field("fecha_fin_zf").is_null() | (field("fecha_fin_zf") > left)),
            file_pruning_predicate=[
                [("fecha_inicio_operativo_zc", "<", right)],
                [("fecha_inicio_zc", "<", right)],
            ],
            max_rows=budget,
        )
    if not productions:
        if telemetry is not None:
            discarded["NO_PRODUCTION_IN_SLICE"] = (right - left) // timedelta(hours=1)
        return []
    floor = [("period_start", ">=", left), ("period_start", "<", right)]
    scopes = (
        {}
        if force
        else {
            r["scope_id"]: r
            for r in previous.rows(
                "publication_scope_status",
                expression=(field("source").cast("string") == "quality_scores")
                & (field("period_start") >= left)
                & (field("period_start") < right),
                file_pruning_predicate=[*floor, ("source", "=", "quality_scores")],
                max_rows=budget,
            )
        }
    )
    results = {
        r["id_resultado"]: r
        for r in previous.rows(
            "quality_scores",
            columns=[
                "id_resultado",
                "corte",
                "formula_version",
                "estado_interpretacion",
                "estado",
                "motivo",
                "vigente",
            ],
            expression=(field("tipo_ventana").cast("string") == "HOUR")
            & (field("inicio") >= left)
            & (field("inicio") < right),
            file_pruning_predicate=[
                ("inicio", ">=", left),
                ("inicio", "<", right),
                ("tipo_ventana", "=", "HOUR"),
            ],
            max_rows=budget,
        )
    }
    ready = SimpleNamespace(manifest={"coverage": coverage})
    candidates = []
    offsets = range((right - left) // timedelta(hours=1))
    for offset in reversed(offsets) if newest_first else offsets:
        start = left + timedelta(hours=offset)
        end = start + timedelta(hours=1)
        owners, ambiguous = canonical_hour(productions, start, end)
        if telemetry is not None:
            if ambiguous:
                discarded["AMBIGUOUS_PRODUCTION"] += len(ambiguous)
            elif not owners:
                discarded["NO_CANONICAL_OWNER"] += 1
        for identity, production in sorted(owners.items()):
            if force and (
                identity in completed or (origins and production["origen_fenix"] not in origins)
            ):
                continue
            if positions is not None:
                positions[identity] = (
                    production.get("origen_fenix") or production.get("linea") or identity,
                    production.get("id_maquina_fenix"),
                )
            if after is not None:
                stamp = start.isoformat()
                if stamp == after[0]:
                    if identity <= after[1]:
                        continue
                elif (stamp > after[0]) == newest_first:
                    continue
            if telemetry is not None:
                telemetry["examined"] += 1
            chunk = _clip(production, start, end, end)
            if chunk is None:
                if force:
                    discarded["INVALID_CUT"] += 1
                continue
            window = Window(identity, "HOUR", start, end, chunk.cutoff)
            scope = scopes.get(window.identity)
            result = results.get(window.identity)
            if result and result.get("vigente") is False:
                continue
            if force:
                try:
                    prepare(start, chunk.cutoff, origin=production["origen_fenix"])
                except (EvidenceBytesMismatch, EvidenceFragmentMissing, FileNotFoundError):
                    discarded["MISSING_HISTORY"] += 1
                    continue
                candidates.append(
                    [identity, start.isoformat(), end.isoformat(), chunk.cutoff.isoformat()]
                )
                continue
            reasons = reason_names((scope or {}).get("reason_code") or (result or {}).get("motivo"))
            revised = (
                observed_changes(scope, production, window) if scope and observed_changes else set()
            )
            complete = (
                result is not None
                and result["corte"] == chunk.cutoff
                and has_official_total(result["formula_version"])
                and result.get("estado_interpretacion") != "partial"
                and result.get("estado") in (None, "READY")
                and (
                    scope is None
                    or (scope["estado"] == "READY" and scope["period_end"] == chunk.cutoff)
                )
            )
            if complete and not revised:
                if telemetry is not None:
                    discarded["ALREADY_CLOSED"] += 1
                continue
            if (
                result is not None
                and result["corte"] == chunk.cutoff
                and published_terms_complete(result["formula_version"], reasons)
            ):
                # Nothing is missing, so open coverage must not keep the hour partial.
                # Recalculation makes it official, which ends its eligibility.
                prepare(start, chunk.cutoff, origin=production["origen_fenix"])
                candidates.append(
                    [identity, start.isoformat(), end.isoformat(), chunk.cutoff.isoformat()]
                )
                continue
            targets = revised or {"MIA", "AR", "ZC"}
            if (
                scope is not None
                and scope["period_end"] == chunk.cutoff
                and reasons
                and not complete
            ):
                targets = set()
                if reasons & (MIA_DEPENDENCIES | {"MIA_SOURCE_COVERAGE_PENDING"}):
                    targets.add("MIA")
                if reasons & (
                    AR_REVIEW_REASONS | {AR_COVERAGE_PENDING, "ASSIGNED_CAPACITY_PENDING"}
                ):
                    targets.add("AR")
                if reasons & (ZC_DEPENDENCIES | {"ZC_SOURCE_COVERAGE_PENDING"}):
                    targets.add("ZC")
                if "SOURCE_COVERAGE_PENDING" in reasons or window.identity not in results:
                    targets.update(("MIA", "AR", "ZC"))
                if not targets:
                    actionable = {
                        name for name in reasons if name and not name.endswith("_NOT_APPLICABLE")
                    }
                    if any(
                        name == "LISTA_RECH_BASE_MISSING" or name.startswith("MIA")
                        for name in actionable
                    ):
                        targets.add("MIA")
                    if any(
                        name.startswith(("AR", "CAPACITY", "ASSIGNED", "MODEL_SEGMENT"))
                        for name in actionable
                    ):
                        targets.add("AR")
                    if any(name.startswith("ZC") for name in actionable):
                        targets.add("ZC")
                    if actionable and not targets:
                        targets.update(("MIA", "AR", "ZC"))
                    if not targets:
                        if telemetry is not None:
                            discarded["NO_RETRYABLE_DEPENDENCY"] += 1
                        continue
                # A historical coverage flag is a request to check today's
                # evidence, never proof that a dependency is still missing.
                if "SOURCE_COVERAGE_PENDING" not in reasons and result is not None:
                    targets = revised | {
                        c
                        for c in targets
                        if f"{c}_SOURCE_COVERAGE_PENDING" in reasons or dependency_changed(scope, c)
                    }
            if not targets:
                if telemetry is not None:
                    discarded["DEPENDENCY_UNCHANGED"] += 1
                continue
            prepare(start, chunk.cutoff, origin=production["origen_fenix"])
            uncovered = {} if telemetry is not None else None
            blocked = _component_coverage(ready, production, window, [], uncovered=uncovered)
            if telemetry is not None:
                silver.update(
                    f"{family}:{reason}"
                    for component in targets
                    for family, reason in uncovered.get(component, {}).items()
                )
            observable = (
                has_observations(production["origen_fenix"], window)
                if has_observations
                and (result is None or scope is None or scope["period_end"] != chunk.cutoff)
                else set()
            )
            resolved = {
                name
                for name in targets
                if name not in blocked or blocked[name].endswith("_NOT_APPLICABLE")
            }
            if not (resolved or revised or targets & observable):
                if telemetry is not None:
                    discarded.update({blocked[c] for c in targets})
                continue
            candidates.append(
                [identity, start.isoformat(), end.isoformat(), chunk.cutoff.isoformat()]
            )
    if telemetry is not None:
        telemetry["eligible"] = len(candidates)
    return candidates


def resolved_ar_reviews(previous, snapshot, store, pending, budget, seen):
    """Resolve legacy source reviews only when the exact event now reaches Gold facts."""
    from .pipeline import _coverage_ready

    pending_ids = {row.get("source_id") for row in pending if row["source"] == "LISTA_AR"}
    accepted = {}
    for event in store.iter_rows("ar_intervals"):
        identity = event["id_observacion"]
        if identity in pending_ids:
            continue
        begin = event["fecha_on"]
        end = begin + timedelta(microseconds=1)
        production = {
            "id_produccion": event["id_produccion"],
            "origen_fenix": event["origen_fenix"],
        }
        window = Window(event["id_produccion"], "HOUR", begin, end, end)
        if _coverage_ready(snapshot, production, window, [], {"LISTA_AR"}):
            accepted[identity] = event["origen_fenix"]
    if not accepted:
        return []
    field = ds.field
    rows = previous.rows(
        "publication_scope_status",
        expression=(field("source").cast("string") == "LISTA_AR")
        & (field("estado").cast("string") == "WAITING_DEPENDENCY")
        & (field("reason_code").cast("string") == "SOURCE_REVIEW")
        & field("evidence_reference").cast("string").isin(list(accepted)),
        file_pruning_predicate=[
            ("source", "=", "LISTA_AR"),
            ("reason_code", "=", "SOURCE_REVIEW"),
            ("evidence_reference", "in", list(accepted)),
        ],
        max_rows=budget,
    )
    return [
        {
            **row,
            "estado": "READY",
            "reason_code": None,
            "last_successful_discovery": seen,
        }
        for row in rows
        if row["origin"] == accepted[row["evidence_reference"]]
    ]


def retry_closures(
    previous,
    coverage,
    cutoff,
    budget,
    *,
    closed=None,
    ar_changed=None,
    waiting=None,
    invalidate=None,
    prepare=None,
    older=None,
    ar_only=False,
    ar_observed=None,
    same_cut=False,
):
    from .pipeline import LIVE_FAMILIES, MIA_FAMILIES, _component_coverage

    start, _ = hour_holding(cutoff)
    lowest = start - timedelta(hours=7)
    field = ds.field
    upper = start + timedelta(microseconds=1)
    if older:
        lowest, upper = older
    rows = previous.rows(
        "publication_scope_status",
        expression=(
            (field("source").cast("string") == "quality_scores")
            & (field("period_start") >= lowest)
            & (field("period_start") < upper)
        ),
        file_pruning_predicate=[
            ("period_start", ">=", lowest),
            ("period_start", "<", upper),
            ("source", "=", "quality_scores"),
        ],
        max_rows=budget,
    )
    ids = sorted({r["id_produccion"] for r in rows if r["id_produccion"]})
    if not ids:
        return []
    by_id = {
        p["id_produccion"]: p
        for p in previous.rows(
            "productions",
            expression=field("id_produccion").cast("string").isin(ids),
            file_pruning_predicate=[("id_produccion", "in", ids)],
            max_rows=budget,
        )
    }
    contextual = [p for p in by_id.values() if p.get("fecha_inicio_zf") is not None]
    if contextual:
        origins = sorted({p["origen_fenix"] for p in contextual})
        peers = previous.rows(
            "productions",
            expression=(
                field("origen_fenix").cast("string").isin(origins)
                & (field("fecha_inicio_zf") < upper + timedelta(hours=1))
                & (field("fecha_fin_zf").is_null() | (field("fecha_fin_zf") > lowest))
            ),
            file_pruning_predicate=[("origen_fenix", "in", origins)],
            max_rows=budget,
        )
    else:
        peers = []

    @cache
    def owners(start, end):
        return canonical_hour(peers, start, end)[0]

    probe = SimpleNamespace(manifest={"coverage": coverage})
    result = []
    for row in sorted(rows, key=lambda r: (r["period_start"], r["scope_id"])):
        identity, left = row["id_produccion"], row["period_start"]
        if identity not in by_id:
            continue
        production = by_id[identity]
        right = left + timedelta(hours=1)
        if production.get("fecha_inicio_zf") is not None and identity not in owners(left, right):
            continue
        chunk = _clip(production, left, right, right)
        if chunk is None or chunk.cutoff > cutoff:
            continue
        window = Window(identity, "HOUR", left, right, chunk.cutoff)
        if row["scope_id"] != window.identity:
            continue
        reasons = set((row.get("reason_code") or "").split(";"))
        coverage_reasons = reasons & (RETRY_REASONS | COMPONENT_COVERAGE_REASONS.keys())
        if older and not (
            coverage_reasons
            or (
                ar_changed
                and (
                    row["estado"] == "READY"
                    or reasons & (AR_REVIEW_REASONS | {"PENDING_PRODUCTION"})
                )
            )
        ):
            continue
        revised = ar_changed(row, window) if ar_changed else False
        if not revised:
            # Recovery-only pages need not score the final Live boundary
            # again. A new pin can still contain a real MIA/ZC correction.
            if row["period_end"] == chunk.cutoff and not coverage_reasons:
                if (
                    closed is not None
                    and row["estado"] == "READY"
                    and (not ar_only or (same_cut and left == start))
                ):
                    closed.append(window.identity)
                continue
            if ar_only:
                continue
        if prepare is not None:
            prepare(window.start, window.cutoff, origin=production["origen_fenix"])
        required = LIVE_FAMILIES
        if coverage_reasons and "SOURCE_COVERAGE_PENDING" not in coverage_reasons:
            required = set().union(
                *(COMPONENT_COVERAGE_REASONS.get(r, MIA_FAMILIES) for r in coverage_reasons)
            )
        elif revised and not coverage_reasons:
            required = {"LISTA_AR"}
        # A retry runs the same independent evaluator as Live. A pending
        # family must not veto an eligible component of the same closure.
        blocked = _component_coverage(probe, production, window, [])
        eligible = any(
            required & families and component not in blocked
            for component, families in (
                ("MIA", MIA_FAMILIES),
                ("AR", {"LISTA_AR"}),
                ("ZC", {"CONT_ZC"}),
            )
        )
        if (
            revised and ar_observed is not None and ("AR" not in blocked or ar_observed(window))
        ) or ((older or ar_changed or len(result) < 12) and eligible):
            result.append([identity, left.isoformat(), right.isoformat(), chunk.cutoff.isoformat()])
        elif revised:
            if waiting is not None:
                waiting.append(window.identity)
            if closed is not None and row["estado"] == "READY":
                closed.append(window.identity)
            if (
                invalidate is not None
                and row["estado"] == "READY"
                and not row.get("reason_code")
                and "AR" in blocked
            ):
                invalidate.append(
                    [
                        window.identity,
                        identity,
                        production["origen_fenix"],
                        left.isoformat(),
                        window.cutoff.isoformat(),
                    ]
                )
        if len(result) == 12 and closed is None and not ar_changed and not older:
            break
    return result


def ar_pin(document, silver_refs):
    """The dependencies that can change the accepted interpretation of an AR row."""
    refs = {
        key: silver_refs.get(key)
        for key in (
            "LISTA_AR",
            "SIP_DEFECTO",
            "SIP_DEFECTO_STATUS",
            "SIP_DEFECTO_AR",
            "MP9_CAMBIO_MODELO",
            "CATALOGO_PRODUCCIONES",
            "SIP_MODELO",
        )
    }
    return digest(
        [
            refs,
            document["registry"],
            document["association_cases"],
            document["bundle"]["catalog_composition"],
            {
                family: document["bundle"]["cases"].get(family, [])
                for family in ("LISTA_AR", "SIP_DEFECTO", "SIP_DEFECTO_STATUS", "SIP_DEFECTO_AR")
            },
            document.get("ar_attribution_rule"),
            document.get("ar_semantic_pin") or document.get("ar_reference_controls"),
        ]
    )


def _ar_by_production(rows, decisions):
    assigned = {
        d["source_id"]: d
        for d in decisions
        if d["source_family"] == "LISTA_AR"
        and d["status"] in ACCEPTED
        and len(d["productions"]) == 1
        and d["zone"] in {"ZF", "ZC"}
    }
    result = defaultdict(list)
    for row in rows:
        key = source_id("LISTA_AR", row)
        if key in assigned:
            decision = assigned[key]
            result[decision["productions"][0]].append((key, row, decision))
    return result


def _ar_window(rows, categories, window, rule=None, *, composition=None):
    root = (composition or {}).get(window.production_id, {}).get("root", {})
    zc_end = datetime.fromisoformat(root["FECHA_OFF"]) if root.get("FECHA_OFF") else None
    relevant = []
    for key, row, decision in rows:
        left = max(window.start, row["FECHA_ON"])
        right = min(window.cutoff, row["FECHA_OFF"] or window.cutoff)
        if zc_end is not None and decision["zone"] == "ZC":
            right = min(right, zc_end)
        if left < right:
            relevant.append(
                (
                    key,
                    left,
                    right,
                    categories.get(str(row["COD_AR"])),
                    decision.get("zone"),
                    decision.get("assignment_id"),
                    rule if row["CAVIDAD"] == "99Z" else None,
                )
            )
    return sorted(relevant)


def _contains_attribution_window(document, window):
    active = document.get("attribution_window")
    if not active:
        return True  # Legacy full evidence did not carry an explicit window.
    ranges = [active, *((left, cut) for _, left, _, cut in document.get("retry_closures", ()))]
    return any(
        datetime.fromisoformat(left) <= window.start
        and window.cutoff <= datetime.fromisoformat(right)
        for left, right in ranges
    )


def ar_revisions(root, visible, document, current, cutoff, budget, *, bounds=None, warnings=None):
    """Compare a score with its own immutable inputs, including moves and deletions."""
    low = hour_holding(cutoff)[0] - timedelta(hours=7)
    plan_bounds = bounds or (low, cutoff)
    legacy_categories = document.get("legacy_ar_categories")
    if legacy_categories is None:
        legacy_categories = {
            r["codigo"]: r["categoria"]
            for r in visible.rows(
                "defect_catalog",
                expression=ds.field("espacio_codigo").cast("string") == "fenix_ar",
                max_rows=budget,
            )
        }
        document["legacy_ar_categories"] = legacy_categories
    work = 0
    baseline = document.get("ar_window_cache", {})
    remembered = {} if bounds is None else None
    if remembered is not None:
        document["ar_window_cache"] = remembered
    revisions = document.setdefault("ar_scope_changes", {})
    damaged = set()

    @cache
    def inputs(identity):
        path = root / "inputs"
        if not (path / f"{identity}.json").is_file():
            path = root / "published" / "evidence"
        return Evidence.open(path, identity, families={"LISTA_AR", "observation_assignments"})

    @cache
    def old_assignments(identity):
        nonlocal work
        evidence = inputs(identity)
        try:
            rows = evidence.rows("LISTA_AR", window=plan_bounds, max_rows=budget - work)
            decisions = evidence.rows(
                "observation_assignments",
                expression=ds.field("source_family").cast("string") == "LISTA_AR",
                max_rows=budget - work,
            )
        finally:
            work += sum(counts["rows_decoded"] for counts in evidence.read_stats.values())
        if work >= budget:
            raise IntegrityError("Hourly AR revision exceeds its explicit row budget")
        reviewed = {r["source_id"] for r in decisions if r["status"] == "SOURCE_REVIEW"}
        return _ar_by_production(rows, decisions), [
            row for row in rows if source_id("LISTA_AR", row) in reviewed
        ]

    @cache
    def current_assignments():
        result = current(plan_bounds)
        return _ar_by_production(*result) if result is not None else None

    def changed(scope, window):
        identity = scope.get("evidence_reference")
        if not identity or identity in damaged:
            return False
        key = digest(
            [
                "ar-window-v5",
                document.get("ar_attribution_rule"),
                window.identity,
                window.cutoff,
                identity,
            ]
        )
        before = baseline.get(key)
        requires_review = False
        if before is None:
            try:
                prior = inputs(identity)
            except (FileNotFoundError, IntegrityError):
                return False
            pinned_config = prior.document.get("score_config_id")
            if (bounds and not pinned_config) or (
                pinned_config and pinned_config != document.get("score_config_id")
            ):
                return False
            legacy_coverage = prior.document.get("coverage_rule") != COVERAGE_RULE
            prior_origin = scope.get("origin")
            prior_blocked = any(
                row["source"] == "LISTA_AR"
                and row.get("origin") in {None, prior_origin}
                and (row.get("estado") != "READY" or row.get("reason_code") == "MANUAL_REVIEW")
                for row in prior.document.get("coverage", ())
            )
            pinned = prior.document.get("ar_categories", legacy_categories)
            old_rule = prior.document.get("ar_unit_rule")
            if (
                prior.document.get("ar_pin") == document["ar_pin"]
                and pinned == document["ar_categories"]
                and old_rule == document.get("ar_unit_rule")
                and prior.document.get("ar_attribution_rule") == document.get("ar_attribution_rule")
                and not legacy_coverage
                and _contains_attribution_window(prior.document, window)
            ):
                return False
            try:
                assigned, reviewed = old_assignments(identity)
            except (EvidenceBytesMismatch, EvidenceFragmentMissing) as error:
                # A damaged historical baseline cannot certify a revision or a withdrawal.
                # Other inputs and current evidence still use strict digest verification.
                damaged.add(identity)
                if warnings is not None:
                    reason = "AR_HISTORICAL_EVIDENCE_BYTES_DIFFER"
                    warnings[reason] = warnings.get(reason, 0) + 1
                get_logger().warning(
                    "gold_historical_ar_evidence_corrupt",
                    evidence_id=identity,
                    fragment=error.uri,
                    missing=isinstance(error, EvidenceFragmentMissing),
                    start=plan_bounds[0].isoformat(),
                    end=plan_bounds[1].isoformat(),
                )
                return False
            prior_events = _ar_window(
                assigned[window.production_id],
                pinned,
                window,
                old_rule,
                composition=prior.document.get("bundle", {}).get("catalog_composition"),
            )
            before = digest(prior_events)
            # Prior workers could publish a zero although the pinned AR intake was blocked.
            requires_review = (
                bool(pinned_config)
                and (
                    (legacy_coverage and prior_blocked)
                    or (
                        prior.document.get("ar_attribution_rule")
                        != document.get("ar_attribution_rule")
                        and any(
                            event["origen_fenix"] == prior_origin
                            and event["FECHA_ON"] < window.cutoff
                            and (event["FECHA_OFF"] is None or event["FECHA_OFF"] > window.start)
                            for event in reviewed
                        )
                    )
                )
                and scope["estado"] == "READY"
                and not scope.get("reason_code")
                and not prior_events
            )
        if remembered is not None and not requires_review:
            remembered[key] = before
        assignments = current_assignments()
        if assignments is None:
            return False  # No comparison, never interpret missing evidence as a withdrawal.
        after = _ar_window(
            assignments[window.production_id],
            document["ar_categories"],
            window,
            document.get("ar_unit_rule"),
            composition=document.get("bundle", {}).get("catalog_composition"),
        )
        fingerprint = digest(after)
        if before == fingerprint and not requires_review:
            return False
        revisions[window.identity] = {
            "previous_evidence": identity,
            "production": window.production_id,
            "cutoff": window.cutoff.isoformat(),
            "before": before,
            "after": fingerprint,
        }
        return True

    return changed
