import json
import sqlite3
from dataclasses import replace

import pytest

from ingesta_delta_lake import associations as a
from ingesta_delta_lake import catalog
from ingesta_delta_lake.association_service import inspect
from ingesta_delta_lake.association_storage import (
    AssociationControl,
    AssociationStore,
    load_bundle,
    read_artifact,
)
from ingesta_delta_lake.common import DependencyPending, IngestaError, IntegrityError, digest
from ingesta_delta_lake.service import run


@pytest.fixture
def config(config):
    return replace(
        config,
        family="ASIGNACION_PRODUCCION_RAMAL",
        timestamp_policy="local_naive_test_v1",
        line_by_origin=(("AV21", "AV21"),),
    )


def pid(root):
    return catalog.production_id("AIALA", "AV21", root)


def decision(
    identity="old",
    kind="ZF_ASSOCIATION",
    production=None,
    start="2026-10-14T06:00:00",
    end="2026-10-14T07:23:00",
    **extra,
):
    d = {
        "id": identity,
        "kind": kind,
        "origin": "AV21",
        "start": start,
        "end": end,
        "revision": 1,
        "actor": "test reviewer",
        "reason": "verified synthetic effective interval",
        "evidence": [{"external": "TEST-EVIDENCE", "note": "Synthetic approved observation"}],
    }
    if kind.startswith("ZF"):
        d["branch"] = 1
    else:
        d["machine"] = 23
    if not kind.endswith("PREPARATION"):
        d["production"] = production or pid(10)
    return {**d, **extra}


@pytest.fixture
def foundation(config):
    p = config.input_root / "AV21"
    files = {
        "SIP_MODELO": "1;1000/001;1;\n2;2000/002;1;\n3;3000/003;1;\n",
        "SIP_DEFECTO": "501;129;129: Pliegue;Pliegue;0;\n",
        "SIP_DEFECTO_STATUS": "21;1;Tiempo Real;1;TR;2;1;\n",
        "SIP_DEFECTO_AR": "71;3;Aviso ZF;2;\n",
        "MP9_CAMBIO_MODELO": "10;1;01/10/2026 6:00:00;14/10/2026 7:23:00;7;1;1;;1;1;\n"
        "11;1;01/10/2026 6:00:00;14/10/2026 7:23:00;7;1;2;10;1;1;\n"
        "20;2;14/10/2026 7:23:00;;7;1;1;;1;1;\n21;2;14/10/2026 7:23:00;;7;1;2;20;1;1;\n"
        "30;3;01/10/2026 6:00:00;;8;1;1;;1;1;\n31;3;01/10/2026 6:00:00;;8;1;2;30;1;1;\n",
        "LISTA_AR": "129;14/10/2026 6:00:00;21;2F;1;3;1000/001;14/10/2026 7:23:00;O;PS;34;1;\n"
        "129;14/10/2026 8:00:00;21;3F;1;3;2000/002;14/10/2026 9:00:00;O;PS;35;2;\n",
        "LISTA_RECH": "14/10/2026 7:30:00;34;1;13;96;2;0;2F;;\n"
        "14/10/2026 8:10:00;35;1;13;90;1;0;3F;;\n",
        "LISTA_DEFECTOS": "14/10/2026 7:30:00;34;1;13;15;96;2;2;0;0;0;0;0;0;0;0;0;2F;\n"
        "14/10/2026 8:10:00;35;1;13;15;90;1;1;0;0;0;0;0;0;0;0;0;3F;\n",
        "CONT_ZC": "23;14/10/2026 7:10:00;200;0;200;0;0;100;0;200;0;200;0;80.00;0.00;0;1;\n"
        "23;14/10/2026 8:10:00;100;0;100;0;0;80;0;100;0;100;0;80.00;0.00;0;1;\n",
    }
    for family, text in files.items():
        (p / f"{family}.csv").write_text(text, encoding="utf-8")
    for family in (*list(files)[:5], "CATALOGO_PRODUCCIONES", *list(files)[5:]):
        result = run(replace(config, family=family))
        assert result.get("complete", True) and result["status"] == "APPLIED"
    return p


def write_decisions(config, items):
    config.control_root.mkdir(parents=True, exist_ok=True)
    path = config.control_root / "decisions.json"
    path.write_text(json.dumps({"version": 1, "decisions": items}), encoding="utf-8")
    return replace(config, association_decisions=path)


def query(config, sql):
    with sqlite3.connect(config.control_path) as db:
        return db.execute(sql).fetchall()


def test_confirmed_snapshot_remains_readable_after_new_source_commit(config, foundation):
    from ingesta_delta_lake.association_storage import source_snapshot

    before, _, descriptor, _ = source_snapshot(config, "LISTA_RECH")
    path = foundation / "LISTA_RECH.csv"
    with path.open("a", encoding="utf-8") as stream:
        stream.write("14/10/2026 8:20:00;35;1;13;91;1;0;3F;;\n")
    run(replace(config, family="LISTA_RECH"))
    fixed, _, actual, _ = source_snapshot(config, "LISTA_RECH", expected=descriptor)
    assert fixed == before and actual == descriptor
    assert len(source_snapshot(config, "LISTA_RECH")[0]) == len(before) + 1
    from ingesta_delta_lake.pipeline_control import check_source_version

    source_cfg = replace(config, family="LISTA_RECH")
    stale_settings = {
        "control_id": descriptor["control_id"],
        "last_version": str(descriptor["version"]),
    }
    version = descriptor["version"] + 1
    with pytest.raises(DependencyPending, match="avanzó"):
        check_source_version(source_cfg, stale_settings, version, "unconfirmed")
    with pytest.raises(IntegrityError, match="unconfirmed") as failure:
        check_source_version(source_cfg, stale_settings, version + 1, "unconfirmed")
    assert not isinstance(failure.value, DependencyPending)
    with pytest.raises(IntegrityError, match="control"):
        source_snapshot(config, "LISTA_RECH", expected={**descriptor, "control_id": "another"})


def test_new_mia_rule_acknowledged_once_on_identical_silver(config, foundation, monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(a, "MIA_ATTRIBUTION_RULE", "old")
        first = run(config)
    assert not inspect(config)["fresh"]
    next_run = run(config)
    assert next_run["recomputed_source_rows"] > 0
    assert next_run["batch_id"] != first["batch_id"]
    assert next_run["delta_version"] == first["delta_version"]
    assert next_run["artifacts"]["ledger"] == first["artifacts"]["ledger"]
    assert inspect(config)["fresh"]
    replay = run(config)
    assert replay["batch_id"] == next_run["batch_id"]
    assert replay["recomputed_source_rows"] == 0
    monkeypatch.setenv("FENIX_FORCE_ASSOCIATION_RECALC", "1")
    forced = run(config)
    assert forced["recomputed_source_rows"] > 0


def test_only_post_t0_mia_conflicts_can_leave_frozen_ledger(bundle, monkeypatch):
    from types import SimpleNamespace

    from ingesta_delta_lake import association_service

    prior = [
        dict(family=family, source_id=a.source_id(family, row), status="EVIDENCE_CONFLICT")
        for family in ("LISTA_DEFECTOS", "LISTA_RECH", "LISTA_AR", "CONT_ZC")
        for row in bundle["sources"][family]
    ]
    accepted = next(
        entry
        for entry in prior
        if entry["family"] == "LISTA_RECH"
        and entry["source_id"]
        == a.source_id(
            "LISTA_RECH", max(bundle["sources"]["LISTA_RECH"], key=lambda row: row["FECHA"])
        )
    )
    accepted["status"] = "ASSIGNED"
    control = SimpleNamespace(
        latest=lambda _: {"payload_json": json.dumps({"artifacts": {"ledger": {}}})}
    )
    monkeypatch.setattr(association_service, "read_artifact", lambda *_: prior)
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-10-14T08:00:00")
    frozen = association_service._frozen_observations(None, control, bundle, "2026-10-14T10:00:00")
    assert set(frozen) == {r["source_id"] for r in prior} - {
        a.source_id("LISTA_DEFECTOS", r)
        for r in bundle["sources"]["LISTA_DEFECTOS"]
        if r["FECHA"] > "2026-10-14T08:00:00"
    }


def test_catalog_publication_and_composition_are_pinned(config, foundation):
    from ingesta_delta_lake.association_storage import source_snapshot

    _, _, descriptor, composition = source_snapshot(config, "CATALOGO_PRODUCCIONES")
    fixed = load_bundle(
        config,
        manifest={
            family: source_snapshot(config, family, read=False)[2]
            for family in a.SOURCE_KEYS
            if family not in {"SIP_MAQUINA_MOLDEO", "SIP_LINEA_ZF"}
        },
    )
    assert fixed["manifest"]["CATALOGO_PRODUCCIONES"] == descriptor
    assert fixed["catalog_composition"] == composition["composition"]


def files(path):
    return {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "items,expected",
    [
        ([decision()], "PENDING_COVERAGE"),
        (
            [
                decision(),
                decision(
                    "prep",
                    kind="ZF_PREPARATION",
                    start="2026-10-14T07:23:00",
                    end="2026-10-14T08:00:00",
                ),
            ],
            "OLD_PLUS_PREPARATION",
        ),
        (
            [
                decision(
                    "prep",
                    kind="ZF_PREPARATION",
                    start="2026-10-14T07:20:00",
                    end="2026-10-14T07:23:00",
                ),
                decision(start="2026-10-14T07:23:00", end="2026-10-14T08:00:00"),
            ],
            "NEW_PLUS_PREPARATION",
        ),
        ([decision(end="2026-10-14T08:00:00")], "ASSIGNED"),
        (
            [
                decision(
                    "prep",
                    kind="ZF_PREPARATION",
                    start="2026-10-14T07:20:00",
                    end="2026-10-14T07:30:00",
                )
            ],
            "PREPARATION",
        ),
        (
            [
                decision(),
                decision("new", production=pid(20), start="2026-10-14T07:23:00", end=None),
            ],
            "MIXED_MODELS",
        ),
    ],
)
def test_full_period_rules_never_use_only_end_timestamp_or_prorate(items, expected):
    result = a.interval_decision(items, "2026-10-14T07:20:00", "2026-10-14T07:30:00")
    assert result[0] == expected
    if expected in {"MIXED_MODELS", "PREPARATION", "PENDING_COVERAGE"}:
        assert not result[1]


@pytest.mark.parametrize(
    "first_end,second_start,conflict",
    [
        (None, "2026-10-14T07:00:00", True),
        ("2026-10-14T07:23:00", "2026-10-14T07:23:00", False),
        ("2026-10-14T07:23:00", "2026-10-14T07:20:00", True),
    ],
)
def test_overlap_checks_open_and_touching_episodes(first_end, second_start, conflict):
    items = {
        "a": decision("a", end=first_end),
        "b": decision("b", production=pid(20), start=second_start, end=None),
    }
    assert bool(a.validate_registry(items)) == conflict


def test_proposals_do_not_invent_accepted_start_or_end(config, foundation):
    result = run(config)
    assert result["status"] == "PARTIAL" and result["accepted_associations"] == 0
    report = inspect(config)
    assert report["fresh"] and len(report["candidates"]) == 2
    assert {c["status"] for c in report["candidates"]} == {"NEEDS_REVIEW"}
    assert not config.table_path.exists()
    assert all(c["evidence"] for c in report["candidates"])
    for count in report["counts"].values():
        assert count["source_rows"] == count["assigned_rows"] + count["unassigned_rows"]


def test_published_episodes_assign_old_plus_preparation_and_new_without_altering_sources(
    config, foundation
):
    original = files(config.silver_root)
    cfg = write_decisions(
        config,
        [
            decision(),
            decision(
                "prep",
                kind="ZF_PREPARATION",
                start="2026-10-14T07:23:00",
                end="2026-10-14T08:00:00",
            ),
            decision("new", production=pid(20), start="2026-10-14T08:00:00", end=None),
        ],
    )
    result = run(cfg)
    assert result["accepted_associations"] == 2 and result["inserted_this_attempt"] == 2
    report = inspect(cfg)
    assert report["counts"]["LISTA_RECH"]["assigned_rows"] == 2
    assert report["counts"]["LISTA_RECH"]["by_status"] == {"OLD_PLUS_PREPARATION": 1, "ASSIGNED": 1}
    for path, data in original.items():
        assert (config.silver_root / path).read_bytes() == data
    own = files(cfg.table_path)
    attempts = query(cfg, "SELECT COUNT(*) FROM attempts")
    inspect(cfg)
    assert query(cfg, "SELECT COUNT(*) FROM attempts") == attempts and files(cfg.table_path) == own
    assert run(cfg)["inserted_this_attempt"] == 0 and files(cfg.table_path) == own


def test_bad_overlap_is_reviewed_not_published_and_omission_is_not_resolution(config, foundation):
    cfg = write_decisions(
        config,
        [
            decision(end=None),
            decision("new", production=pid(20), start="2026-10-14T07:23:00", end=None),
        ],
    )
    result = run(cfg)
    assert result["accepted_associations"] == 0 and result["open_reviews"] == 1
    cfg = write_decisions(cfg, [])
    assert run(cfg)["open_reviews"] == 1


def test_retroactive_revision_keeps_id_and_changes_ledger_with_before_after_audit(
    config, foundation
):
    cfg = write_decisions(config, [decision(end="2026-10-14T08:00:00")])
    run(cfg)
    report = inspect(cfg)
    identity = report["associations"][0]["id_asignacion"]
    with sqlite3.connect(cfg.control_path) as db:
        pub = json.loads(
            db.execute("SELECT payload_json FROM publications ORDER BY no DESC LIMIT 1").fetchone()[
                0
            ]
        )
    previous_bundle = read_artifact(cfg, pub["artifacts"]["bundle"])
    old = previous_bundle["registry"]["old"]
    updated = decision(
        end="2026-10-14T07:23:00",
        revision=2,
        previous_hash=digest(old),
        reason="Corrected effective end from reviewed test evidence",
    )
    cfg = write_decisions(cfg, [updated])
    result = run(cfg)
    assert result["updated_this_attempt"] == 1 and result["delta_version"] == 1
    new = inspect(cfg)
    assert new["associations"][0]["id_asignacion"] == identity
    assert new["counts"]["LISTA_RECH"]["assigned_rows"] == 0
    assert previous_bundle["registry"]["old"]["end"] == "2026-10-14T08:00:00"
    assert query(cfg, "SELECT COUNT(*) FROM association_intents WHERE before_json IS NOT NULL") == [
        (1,)
    ]
    assert result["counts"]["LISTA_RECH"]["unassigned_rows"] == 2


def test_correction_requires_previous_hash_and_does_not_resolve_by_reverting_file(
    config, foundation
):
    cfg = write_decisions(config, [decision(end="2026-10-14T08:00:00")])
    run(cfg)
    own = files(cfg.table_path)
    cfg = write_decisions(
        cfg, [decision(end="2026-10-14T07:23:00", revision=2, previous_hash="wrong")]
    )
    result = run(cfg)
    assert result["open_reviews"] == 1 and files(cfg.table_path) == own
    assert result["counts"]["LISTA_RECH"]["by_status"] == {"DECISION_REVIEW": 2}
    cfg = write_decisions(cfg, [decision(end="2026-10-14T08:00:00")])
    assert run(cfg)["open_reviews"] == 1


def test_zc_shared_targets_are_distinct_from_zf_and_joint_query_does_not_duplicate_wheel(
    config, foundation
):
    cfg = write_decisions(
        config,
        [
            decision(
                "z1", kind="ZC_PRESENCE", production=pid(20), start="2026-10-14T08:00:00", end=None
            ),
            decision(
                "z2", kind="ZC_PRESENCE", production=pid(30), start="2026-10-14T08:00:00", end=None
            ),
        ],
    )
    run(cfg)
    left = inspect(cfg, productions=[pid(20)])
    right = inspect(cfg, productions=[pid(30)])
    joint = inspect(cfg, productions=[pid(20), pid(30)])
    assert (
        left["selection"]["zc_yield"]["rate_percent"]
        == right["selection"]["zc_yield"]["rate_percent"]
        == "80.0000"
    )
    assert joint["selection"]["physical_zc_rows"] == 1
    assert joint["selection"]["zc_yield"]["eligible_wheel"] == 80
    assert joint["counts"]["LISTA_RECH"]["assigned_rows"] == 0


@pytest.mark.parametrize("phase", ["before", "after", "ack"])
def test_publication_recovery_does_not_duplicate_episodes_or_intents(
    config, foundation, monkeypatch, phase
):
    cfg = write_decisions(config, [decision()])
    original = AssociationStore.apply_changes

    def fail(self, *args):
        if phase == "after":
            original(self, *args)
        raise OSError("simulated")

    with monkeypatch.context() as patch:
        if phase == "ack":
            patch.setattr(
                AssociationControl, "confirm", lambda *_: (_ for _ in ()).throw(OSError("ack"))
            )
        else:
            patch.setattr(AssociationStore, "apply_changes", fail)
        with pytest.raises(IngestaError):
            run(cfg)
    result = run(cfg)
    assert (
        result["accepted_associations"] == 1
        and result["delta_version"] == 0
        and result["recovered_operations"]
    )
    assert query(cfg, "SELECT state,COUNT(*) FROM association_intents GROUP BY state") == [
        ("CONFIRMED", 1)
    ]


def test_snapshot_and_decision_changes_mark_read_stale_without_implicit_rebuild(config, foundation):
    cfg = write_decisions(config, [decision()])
    run(cfg)
    cfg = write_decisions(cfg, [])
    assert inspect(cfg)["status"] == "STALE"
    cfg = write_decisions(cfg, [decision()])
    (foundation / "LISTA_RECH.csv").write_text(
        (foundation / "LISTA_RECH.csv").read_text() + "14/10/2026 8:20:00;35;1;13;90;1;0;3F;;\n",
        encoding="utf-8",
    )
    run(replace(cfg, family="LISTA_RECH"))
    before = query(cfg, "SELECT COUNT(*) FROM attempts")
    assert (
        inspect(cfg)["status"] == "STALE" and query(cfg, "SELECT COUNT(*) FROM attempts") == before
    )


def test_immutable_artifact_tampering_is_rejected(config, foundation):
    run(config)
    publication = json.loads(
        query(config, "SELECT payload_json FROM publications ORDER BY no DESC LIMIT 1")[0][0]
    )
    from pathlib import Path

    Path(publication["artifacts"]["ledger"]["path"]).write_bytes(b"tampered")
    with pytest.raises(IntegrityError):
        inspect(config)


def test_unchanged_sources_reuse_publication_without_loading_or_reassigning(
    config, foundation, monkeypatch
):
    from ingesta_delta_lake import association_service

    first = run(config)
    before = query(config, "SELECT COUNT(*) FROM publications")

    def forbidden(*_, **__):
        raise AssertionError("Unchanged historical facts must not be materialized again")

    monkeypatch.setattr(association_service, "load_bundle", forbidden)
    monkeypatch.setattr(association_service, "read_artifact", forbidden)
    monkeypatch.setattr(a, "assign", forbidden)
    replay = run(config)
    assert replay["recomputed_source_rows"] == 0
    assert replay["counts"] == first["counts"] and replay["batch_id"] == first["batch_id"]
    assert replay["inserted_this_attempt"] == replay["updated_this_attempt"] == 0
    assert query(config, "SELECT COUNT(*) FROM publications") == before


def test_changed_source_invalidates_publication_cache(config, foundation):
    run(config)
    (foundation / "LISTA_RECH.csv").write_text(
        "14/10/2026 8:20:00;35;1;13;90;1;0;3F;;\n", encoding="utf-8"
    )
    run(replace(config, family="LISTA_RECH"))
    assert run(config)["counts"]["LISTA_RECH"]["source_rows"] == 3


def test_previous_publication_without_registry_is_adopted_once(config, foundation):
    run(config)
    with sqlite3.connect(config.control_path) as db:
        no, text = db.execute(
            "SELECT no,payload_json FROM publications ORDER BY no DESC LIMIT 1"
        ).fetchone()
        publication = json.loads(text)
        for key in (
            "registry",
            "registry_hash",
            "input_fingerprint",
            "review_hash",
            "assignment_hash",
        ):
            publication.pop(key)
        db.execute(
            "UPDATE publications SET payload_json=? WHERE no=?", (json.dumps(publication), no)
        )
    db.close()
    # Same logical payload may reuse an existing completed batch. It must remain valid.
    assert run(config)["counts"]["LISTA_RECH"]["source_rows"] == 2


def test_tampered_registry_prevents_fast_replay(config, foundation):
    run(config)
    with sqlite3.connect(config.control_path) as db:
        no, text = db.execute(
            "SELECT no,payload_json FROM publications ORDER BY no DESC LIMIT 1"
        ).fetchone()
        publication = json.loads(text)
        publication["registry_hash"] = "0" * 64
        db.execute(
            "UPDATE publications SET payload_json=? WHERE no=?", (json.dumps(publication), no)
        )
    db.close()
    with pytest.raises(IntegrityError, match="decisiones"):
        run(config)


@pytest.fixture
def bundle(config, foundation):
    return load_bundle(config)


@pytest.mark.parametrize(
    "change",
    [
        {"id": ["invalid"]},
        {"origin": ["invalid"]},
        {"kind": ["invalid"]},
        {"kind": "OTHER"},
        {"origin": "MISSING"},
        {"branch": True},
        {"branch": 2**63},
        {"revision": True},
        {"revision": 0},
        {"start": "2026-10-14T06:00:00Z"},
        {"end": "2026-10-14T05:00:00"},
        {"production": "MISSING"},
        {"evidence": []},
        {"evidence": [{"family": "LISTA_RECH", "source_id": "absent"}]},
        {"evidence": [{"family": [], "source_id": "absent"}]},
        {"unknown": "field"},
        {"machine": 23},
        {"kind": "ZF_PREPARATION", "end": None},
    ],
)
def test_invalid_decisions_are_reviewed_without_publishing_or_crashing(bundle, change):
    accepted, issues = a.propose_registry(
        [{**decision(), **change}], {}, bundle, "AIALA", {"AV21": "AV21"}
    )
    assert not accepted and issues[0]["reason"] == "DECISION_REVIEW"


def test_reviewed_source_cannot_be_used_as_evidence_or_ar_crossing(bundle):
    row = bundle["sources"]["LISTA_AR"][0]
    evidence = [{"family": "LISTA_AR", "source_id": a.source_id("LISTA_AR", row)}]
    assert a.normalize_decision(decision(evidence=evidence), bundle, "AIALA", {"AV21": "AV21"})
    bundle["cases"]["SIP_DEFECTO_AR"] = [{"payload": {"detail": "dictionary conflict"}}]
    assert not a.prepare_context(bundle)
    with pytest.raises(ValueError, match="revisión"):
        a.normalize_decision(decision(evidence=evidence), bundle, "AIALA", {"AV21": "AV21"})
    ledger = a.assign(bundle, {}, {})
    assert {r["status"] for r in ledger if r["family"] == "LISTA_AR"} == {"SOURCE_REVIEW"}


def test_same_model_concurrent_productions_remain_ambiguous(bundle):
    from copy import deepcopy

    p = deepcopy(
        next(p for p in bundle["sources"]["CATALOGO_PRODUCCIONES"] if p["id_produccion"] == pid(10))
    )
    p["id_produccion"] = "second-root-same-model"
    bundle["sources"]["CATALOGO_PRODUCCIONES"].append(p)
    bundle["catalog_composition"][p["id_produccion"]] = deepcopy(
        bundle["catalog_composition"][pid(10)]
    )
    index = a.prepare_context(bundle)
    candidates = a.candidates(bundle, index)
    assert any(c["status"] == "AMBIGUOUS_PRODUCTION" for c in candidates)
    ledger = a.assign(bundle, {}, index)
    ambiguous = [r for r in ledger if r["status"] == "AMBIGUOUS_PRODUCTION"]
    assert ambiguous and all(not r["productions"] for r in ambiguous)


def test_unknown_mold_cavity_can_assign_by_approved_branch_and_positive_preparation_is_conflict(
    bundle,
):
    row = bundle["sources"]["LISTA_RECH"][0]
    row.update(MOLDE=0, CAVIDAD=None)
    approved = decision(end="2026-10-14T08:00:00")
    assert not any(c["model_code"] == "1000/001" for c in a.candidates(bundle, {}))
    ledger = a.assign(bundle, {"old": approved}, {})
    selected = next(r for r in ledger if r["source_id"] == a.source_id("LISTA_RECH", row))
    assert selected["status"] == "ASSIGNED" and selected["productions"] == [pid(10)]
    prep = decision("prep", kind="ZF_PREPARATION", end="2026-10-14T08:00:00")
    prep.pop("production", None)
    ledger = a.assign(bundle, {"prep": prep}, {})
    assert (
        next(r for r in ledger if r["source_id"] == selected["source_id"])["status"]
        == "FLOW_DURING_PREPARATION"
    )
    row.update(INSPECC=0, RECH=0)
    ledger = a.assign(bundle, {"prep": prep}, {})
    assert (
        next(r for r in ledger if r["source_id"] == a.source_id("LISTA_RECH", row))["status"]
        == "PREPARATION"
    )


def test_closed_zero_length_ar_at_boundary_belongs_to_new_zone_not_old(bundle):
    row = dict(bundle["sources"]["LISTA_AR"][0])
    row.update(FECHA_ON="2026-10-14T07:23:00", FECHA_OFF="2026-10-14T07:23:00")
    assert a.ar_productions(bundle, row) == []
    row["MODELO"] = "2000/002"
    assert a.ar_productions(bundle, row) == [pid(20)]


def test_model_boundary_whitespace_does_not_block_ar_or_modify_dictionary(bundle):
    row = dict(bundle["sources"]["LISTA_AR"][0])
    model = next(r for r in bundle["sources"]["SIP_MODELO"] if r["id_modelo_fenix"] == 1)
    model["codigo_modelo_botella"] = "1000/001 "
    assert a.ar_productions(bundle, row) == [pid(10)]
    assert model["codigo_modelo_botella"] == "1000/001 "
    model["codigo_modelo_botella"] = "1000/01"
    assert a.ar_productions(bundle, row) == []


def test_pending_diagnostics_reconcile_by_family_origin_and_status():
    ledger = [
        {"family": "LISTA_RECH", "origin": "AV21", "status": "ASSIGNED", "productions": ["p"]},
        {"family": "LISTA_RECH", "origin": "AV21", "status": "PENDING_TOPOLOGY", "productions": []},
        {"family": "LISTA_RECH", "origin": "AV23", "status": "PREPARATION", "productions": []},
    ]
    stats = a.diagnostics(ledger)["LISTA_RECH"]
    assert stats["source_rows"] == 3 and stats["pending_rows"] == 1
    assert stats["assigned_rows"] == 1 and stats["unassigned_rows"] == 2
    assert stats["by_origin"] == {
        "AV21": {"ASSIGNED": 1, "PENDING_TOPOLOGY": 1},
        "AV23": {"PREPARATION": 1},
    }
    assert sum(sum(counts.values()) for counts in stats["by_origin"].values()) == 3


@pytest.mark.parametrize(
    "description,expected",
    [
        ("Rechazo Trampilla", "ZF"),
        ("Rechazo Trampilla ZC", "ZC"),
        ("Rechazo Trampilla ZF", "ZF"),
        ("Unknown changed meaning", None),
    ],
)
def test_confirmed_trapdoor_default_yields_to_explicit_source_zone(bundle, description, expected):
    bundle["sources"]["SIP_DEFECTO_AR"].append(
        {
            "id_tipo_ar_fenix": 6,
            "codigo_tipo_ar": 6,
            "descripcion": description,
            "codigo_agrupacion": 2,
        }
    )
    row = {**bundle["sources"]["LISTA_AR"][0], "TIPO": 6}
    assert a.zone_for_ar(bundle, row) == expected


def test_foreign_ar_model_cannot_veto_an_approved_branch(bundle):
    row = bundle["sources"]["LISTA_RECH"][0]
    ar = dict(bundle["sources"]["LISTA_AR"][1])
    ar.update(MOLDE=row["MOLDE"], CAVIDAD=row["CAVIDAD"], FECHA_ON="2026-10-14T07:20:00")
    bundle["sources"]["LISTA_AR"] = [ar]
    ledger = a.assign(
        bundle, {"old": decision(end="2026-10-14T08:00:00")}, a.prepare_context(bundle)
    )
    selected = next(r for r in ledger if r["source_id"] == a.source_id("LISTA_RECH", row))
    assert selected["status"] == "ASSIGNED" and selected["productions"] == [pid(10)]
    assert next(r for r in ledger if r["family"] == "LISTA_AR")["status"] == "PENDING_PRODUCTION"


def test_av23_mia_follows_physical_branch_even_with_unmatched_or_foreign_ar(bundle):
    from ingesta_delta_lake import topology as t

    origin = "AV23"
    sources = bundle["sources"]
    registered = sources["CATALOGO_PRODUCCIONES"]
    active = next(p for p in registered if p["id_produccion"] == pid(10))
    other = next(p for p in registered if p["id_produccion"] == pid(30))
    active.update(origen_fenix=origin, ID_MAQUINA=7)
    other.update(origen_fenix=origin, ID_MAQUINA=8)
    sources["CATALOGO_PRODUCCIONES"] = [active, other]
    for model in sources["SIP_MODELO"]:
        if model["id_modelo_fenix"] == active["id_modelo_fenix"]:
            model["codigo_modelo_botella"] = "2276/411"
        if model["id_modelo_fenix"] == other["id_modelo_fenix"]:
            model["codigo_modelo_botella"] = "other"
    for family in ("LISTA_RECH", "LISTA_DEFECTOS"):
        sources[family] = [
            dict(
                sources[family][0],
                origen_fenix=origin,
                LINEA=1,
                MOLDE=34,
                CAVIDAD="2F",
                FECHA="2026-10-14T07:10:00",
            )
        ]
    sources["CONT_ZC"] = []
    notice = dict(
        sources["LISTA_AR"][0],
        origen_fenix=origin,
        MODELO="2007/242",
        MOLDE=34,
        CAVIDAD="2F",
        FECHA_ON="2026-10-14T07:00:00",
        FECHA_OFF="2026-10-14T07:10:00",
    )
    sources["LISTA_AR"] = [notice]
    period = dict(vigente_desde="2026-10-01T00:00:00", vigente_hasta=None)
    sources[t.MACHINES] = [dict(period, id_maquina_fenix=i, codigo_linea_zc=23) for i in (7, 8)]
    branch = dict(
        period, origen_fenix=origin, id_linea_zf_fenix=1, codigo_ramal=1, id_maquina_fenix=7
    )
    sources[t.BRANCHES] = [branch]
    bundle["cases"].update({t.MACHINES: [], t.BRANCHES: []})
    bundle.update(topology_enabled=True, line_codes={origin: 23})
    registry = {"old": decision(origin=origin)}
    for model, compatible in [("2007/242", []), ("other", [pid(30)])]:
        notice["MODELO"] = model
        index = a.prepare_context(bundle)
        assert index[origin, 34, "2F"] == [(notice, compatible)]
        ledger = a.assign(bundle, registry, index)
        assert [(r["family"], r["status"], r["productions"]) for r in ledger[:2]] == [
            (family, "ASSIGNED", [pid(10)]) for family in ("LISTA_DEFECTOS", "LISTA_RECH")
        ]
        assert ledger[2]["productions"] == compatible
        assert ledger[2]["status"] == ("ASSIGNED" if compatible else "PENDING_PRODUCTION")
    branch["id_maquina_fenix"] = 8
    for row in a.assign(bundle, registry, index)[:2]:
        assert row["status"] == "EVIDENCE_CONFLICT" and not row["productions"]
    branch["vigente_desde"] = "2026-10-14T07:05:00"
    assert all(r["status"] == "PENDING_TOPOLOGY" for r in a.assign(bundle, registry, index)[:2])


@pytest.mark.parametrize(
    "description,zone",
    [("Rechazo molde NP", "ZF"), ("Rechazo molde NP ZC", "ZC"), ("Unknown", None)],
)
def test_approved_type_five_preserves_source_label(bundle, description, zone):
    original = {
        "id_tipo_ar_fenix": 5,
        "codigo_tipo_ar": 5,
        "descripcion": description,
        "codigo_agrupacion": 2,
    }
    bundle["sources"]["SIP_DEFECTO_AR"].append(original.copy())
    row = {**bundle["sources"]["LISTA_AR"][0], "TIPO": 5}
    assert a.zone_for_ar(bundle, row) == zone
    assert bundle["sources"]["SIP_DEFECTO_AR"][-1] == original


@pytest.mark.parametrize(
    "end,expected",
    [("07:23:01", True), ("07:23:02", True), ("07:28:00", True), ("07:33:01", False)],
)
def test_outgoing_ar_continuity_uses_transition_window_and_preserves_dates(bundle, end, expected):
    row = bundle["sources"]["LISTA_AR"][0]
    row["FECHA_OFF"] = "2026-10-14T" + end
    before = dict(row)
    entry = next(
        r for r in a.assign(bundle, {}, {}) if r["source_id"] == a.source_id("LISTA_AR", row)
    )
    assert entry["productions"] == ([pid(10)] if expected else [])
    assert ("temporal_exception" in entry) == expected
    if expected:
        assert entry["temporal_exception"]["overrun_seconds"] > 0
        assert entry["temporal_exception"]["production_end"] == "2026-10-14T07:23:00"
        assert entry["temporal_exception"]["source_ar_end"] == row["FECHA_OFF"]
    assert row == before


def test_ar_overrun_does_not_move_a_new_event_backwards(bundle):
    row = bundle["sources"]["LISTA_AR"][0]
    row.update(FECHA_ON="2026-10-14T07:23:00", FECHA_OFF="2026-10-14T07:23:02")
    assert a.ar_productions(bundle, row) == []


def test_outgoing_continuity_never_hides_same_model_on_other_tandem_half(bundle):
    other = next(
        p for p in bundle["sources"]["CATALOGO_PRODUCCIONES"] if p["id_produccion"] == pid(30)
    )
    other["id_modelo_fenix"] = 1
    row = bundle["sources"]["LISTA_AR"][0]
    row["FECHA_OFF"] = "2026-10-14T07:28:00"
    assert a.ar_productions(bundle, row) == sorted([pid(10), pid(30)])


def test_av21_zc_ar_late_close_belongs_to_the_production_at_opening():
    opening = "2026-12-16T07:11:09"
    change = "2026-12-18T06:07:00"
    closing = "2026-12-18T07:18:08"
    outgoing, incoming, tandem = map(pid, (1557, 1558, 1559))
    bundle = {
        "sources": {
            "SIP_MODELO": [{"id_modelo_fenix": 1, "codigo_modelo_botella": "2310/577"}],
            "SIP_DEFECTO_AR": [{"codigo_tipo_ar": 3, "descripcion": "Aviso ZC"}],
            "CATALOGO_PRODUCCIONES": [
                {"id_produccion": p, "id_modelo_fenix": 1, "origen_fenix": "AV21"}
                for p in (outgoing, incoming)
            ],
        },
        "catalog_composition": {
            outgoing: {
                "coverage": "VALID",
                "root": {
                    "FECHA_ON": "2026-12-16T06:00:00",
                    "FECHA_OFF": change,
                },
            },
            incoming: {"coverage": "VALID", "root": {"FECHA_ON": change, "FECHA_OFF": None}},
        },
    }
    event = {
        "COD_AR": 41,
        "CAVIDAD": "6F",
        "TIPO": 3,
        "MODELO": "2310/577",
        "origen_fenix": "AV21",
        "FECHA_ON": opening,
        "FECHA_OFF": closing,
    }
    assert a.ar_productions(bundle, event) == [outgoing]
    assert a.ar_productions(bundle, {**event, "FECHA_ON": change}) == [incoming]
    bundle["sources"]["CATALOGO_PRODUCCIONES"].append(
        {"id_produccion": tandem, "id_modelo_fenix": 1, "origen_fenix": "AV21"}
    )
    bundle["catalog_composition"][tandem] = {
        "coverage": "VALID",
        "root": {"FECHA_ON": opening, "FECHA_OFF": None},
    }
    assert a.ar_productions(bundle, event) == sorted([outgoing, tandem])
    assert (event["FECHA_ON"], event["FECHA_OFF"]) == (opening, closing)


def test_zc_transition_keeps_outgoing_and_unchanged_tandem_half():
    start, change, end = "2026-10-14T06:20:00", "2026-10-14T06:23:00", "2026-10-14T06:30:00"
    prods = {"old": {"ID_MAQUINA": 10}, "new": {"ID_MAQUINA": 10}, "other": {"ID_MAQUINA": 9}}
    items = [
        {"id": "old", "production": "old", "start": "2026-10-01T06:00:00", "end": change},
        {"id": "new", "production": "new", "start": change, "end": None},
        {"id": "other", "production": "other", "start": "2026-10-01T06:00:00", "end": None},
    ]
    assert a.zc_outgoing_decision(items, start, end, prods) == (
        "SHARED_MACHINE",
        ["old", "other"],
        ["new", "old", "other"],
    )
    # Overlapping productions on one half remain a real ambiguity.
    items[1]["start"] = start
    assert a.zc_outgoing_decision(items, start, end, prods) is None


def test_counter_transition_retains_one_physical_row(bundle):
    row = bundle["sources"]["CONT_ZC"][0]
    row["FECHA"] = "2026-10-14T07:30:00"
    bundle["sources"].update(LISTA_DEFECTOS=[], LISTA_RECH=[], LISTA_AR=[], CONT_ZC=[row])
    bundle["topology_enabled"] = True
    registry = {
        "old": decision(kind="ZC_PRESENCE"),
        "new": decision(
            "new", kind="ZC_PRESENCE", production=pid(20), start="2026-10-14T07:23:00", end=None
        ),
        "other": decision("other", kind="ZC_PRESENCE", production=pid(30), end=None),
    }
    before = dict(row)
    ledger = a.assign(bundle, registry, {})
    assert len(ledger) == 1
    assert ledger[0]["status"] == "SHARED_MACHINE"
    assert ledger[0]["productions"] == sorted([pid(10), pid(30)])
    assert ledger[0]["reason"].startswith("approved_zc_change_to_outgoing;")
    assert row == before


def test_recovery_uses_frozen_artifacts_when_live_csv_changes(config, foundation, monkeypatch):
    cfg = write_decisions(config, [decision()])
    with monkeypatch.context() as patch:
        patch.setattr(
            AssociationStore, "apply_changes", lambda *_: (_ for _ in ()).throw(OSError("before"))
        )
        with pytest.raises(IngestaError):
            run(cfg)
    (foundation / "LISTA_RECH.csv").write_text("not the prepared data", encoding="utf-8")
    result = run(cfg)
    assert result["recovered_operations"] and result["accepted_associations"] == 1
    assert result["counts"]["LISTA_RECH"]["source_rows"] == 2


def test_valid_revision_resolves_case_and_explanation_references_published_decision(
    config, foundation
):
    cfg = write_decisions(config, [decision(end="2026-10-14T08:00:00")])
    run(cfg)
    pub = json.loads(
        query(cfg, "SELECT payload_json FROM publications ORDER BY no DESC LIMIT 1")[0][0]
    )
    old = read_artifact(cfg, pub["artifacts"]["bundle"])["registry"]["old"]
    cfg = write_decisions(cfg, [decision(revision=2, previous_hash="wrong")])
    assert run(cfg)["open_reviews"] == 1
    cfg = write_decisions(cfg, [decision(revision=2, previous_hash=digest(old))])
    assert run(cfg)["open_reviews"] == 0
    assert query(cfg, "SELECT COUNT(*) FROM review_events") == [(1,)]
    pub = json.loads(
        query(cfg, "SELECT payload_json FROM publications ORDER BY no DESC LIMIT 1")[0][0]
    )
    ledger = read_artifact(cfg, pub["artifacts"]["ledger"])
    explanation = inspect(cfg, source_id=ledger[0]["source_id"])["explanation"]
    assert len(explanation) == 1 and explanation[0]["rule"] == a.RULE


def test_cli_build_inspect_and_direct_ingest_guard(config, foundation, monkeypatch, capsys):
    from ingesta_delta_lake import cli

    monkeypatch.setattr(cli, "load_config", lambda _: config)
    assert cli.main(["associations", "inspect", "--config", "test.toml"]) == 4
    assert json.loads(capsys.readouterr().out)["status"] == "NO_ASSOCIATIONS"
    assert cli.main(["ingest", "--config", "test.toml"]) == 3
    assert "associations build" in capsys.readouterr().err
    assert cli.main(["associations", "build", "--config", "test.toml"]) == 2
    assert json.loads(capsys.readouterr().out)["candidate_associations"] == 2
    assert (
        cli.main(["associations", "inspect", "--config", "test.toml", "--production", pid(10)]) == 2
    )
    assert json.loads(capsys.readouterr().out)["selection"]["productions"] == [pid(10)]


def test_quality_revision_race_is_pending_but_control_replacement_is_an_error(config, foundation):
    from ingesta_delta_lake.association_storage import source_snapshot

    _, _, pin, _ = source_snapshot(config, "LISTA_RECH")
    with pytest.raises(DependencyPending, match="revisión"):
        source_snapshot(config, "LISTA_RECH", expected={**pin, "quality_hash": "old"})
    with pytest.raises(IntegrityError, match="control") as failure:
        source_snapshot(config, "LISTA_RECH", expected={**pin, "control_id": "other"})
    assert not isinstance(failure.value, DependencyPending)
