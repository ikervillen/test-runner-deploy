"""Resolve each result's original dimensions, amounts and configuration before display."""

from .presentation import score_payload


def project(query, score, production, tables, *, config=None, catalogs=None):
    from .business_history import basis_publication

    source = query.fork(basis_publication(query.snapshot, score))
    if config is None or catalogs is None:
        stored = source.config(score["config_id"])
        if config is None:
            config = stored["score"]
        if catalogs is None:
            catalogs = stored.get("catalogs") or {}
    labels = {
        (r["espacio_codigo"], r["codigo"]): r["descripcion"] for r in source.rows("defect_catalog")
    }
    model = production["codigo_modelo_botella"]
    mapping = next(
        (r for r in source.rows("model_segment_catalog") if r["codigo_modelo_botella"] == model),
        None,
    )
    if mapping is None:
        mapping = next(
            (r for r in catalogs.get("model_segments", []) if r["codigo_modelo_botella"] == model),
            {},
        )
    profiles = [
        r
        for r in source.rows("dar_profile_members")
        if r["profile_id"] == mapping.get("profile_id")
    ]
    if not profiles:
        profiles = [
            {"grupo_id": group["id"], "codigo": code}
            for profile in catalogs.get("profiles", [])
            if profile["id"] == mapping.get("profile_id")
            for group in profile["groups"]
            for code in group["normalized_codes"]
        ]
    amounts = tables
    if source is not query:
        amounts = {
            **tables,
            **{
                name: source.rows(name, [production["id_produccion"]])
                for name in ("ar_window_bases", "ar_window_exposures")
            },
        }
    return score_payload(score, amounts, config, labels, profiles)
