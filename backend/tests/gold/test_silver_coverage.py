from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.gold.fragment_index import DEPTH, FragmentIndex
from app.gold.metrics import Window
from app.gold.pipeline import _live_mia_samples
from app.gold.silver_coverage import (
    BlankReceipts,
    SlotCoverage,
    confirmed_blanks,
    covers,
    missing_slots,
    revised_components,
    slot_number,
)

START = datetime(2026, 11, 25, 8)
STEP = timedelta(minutes=10)
FAMILY = "LISTA_DEFECTOS"


def test_incomplete_migration_preserves_exact_silver_slots_and_older_ar_silence(tmp_path):
    from app.gold.pipeline import _coverage_ready

    native = pytest.importorskip("ingesta_delta_lake.pipeline_coverage")
    end = START + STEP
    earlier = Window("p", "HOUR", START, end, end)
    production = {"id_produccion": "p", "origen_fenix": "origin"}
    source = {"source": FAMILY, "origin": "origin", "estado": "READY"}
    ar = {
        "source": "LISTA_AR",
        "origin": "origin",
        "estado": "READY",
        "ar_event_source": True,
        "ar_absence_pending": True,
        "ar_discovered_through": (end + STEP).isoformat(),
    }
    sources = [source, ar]
    evidence = SimpleNamespace(manifest={"coverage": sources})
    root = native.Coverage(tmp_path, None).updated(
        [("CONT_ZC", "other-origin", end.isoformat(), [1, "other-receipt", "data"])]
    )
    receipts = BlankReceipts(tmp_path / "legacy", 600, persist=False)
    inherited = {}

    def prepare(pin):
        projection = SlotCoverage(
            sources,
            seconds=600,
            indexed={},
            tables={},
            index=None,
            receipts=receipts,
            owner=native.Coverage(tmp_path, pin),
        )
        projection.prepare(START, end, inherited=inherited)

    prepare(root)
    assert not _coverage_ready(evidence, production, earlier, [], {FAMILY})
    assert _coverage_ready(evidence, production, earlier, [], {"LISTA_AR"})
    inherited[FAMILY, "origin"] = {slot_number(end, 600)}
    prepare(root)
    assert _coverage_ready(evidence, production, earlier, [], {FAMILY})
    inherited.clear()
    receipts.add_attestations(FAMILY, [(1, "empty-ack", "origin", end.isoformat(), 2)])
    prepare(root)
    assert _coverage_ready(evidence, production, earlier, [], {FAMILY})
    accredited = native.Coverage(tmp_path, root).updated(
        [(FAMILY, "origin", end.isoformat(), [1, "empty-ack", "empty"])]
    )
    prepare(accredited)
    assert _coverage_ready(evidence, production, earlier, [], {FAMILY})
    pending = native.Coverage(tmp_path, accredited).updated(
        [
            (FAMILY, "origin", end.isoformat(), [2, "later-revision", "pending"]),
        ]
    )
    prepare(pending)
    assert not _coverage_ready(evidence, production, earlier, [], {FAMILY})
    assert _coverage_ready(evidence, production, earlier, [], {"LISTA_AR"})
    ar["ar_review_intervals"] = [(START.isoformat(), None)]
    assert not _coverage_ready(evidence, production, earlier, [], {"LISTA_AR"})
    ar["ar_review_intervals"] = []
    later = Window("p", "HOUR", end, end + 2 * STEP, end + 2 * STEP)
    assert not _coverage_ready(evidence, production, later, [], {"LISTA_AR"})
    prepare(accredited)
    assert _coverage_ready(evidence, production, earlier, [], {FAMILY, "LISTA_AR"})


def test_silver_exact_empty_attestation_survives_without_bronze(tmp_path):
    from types import SimpleNamespace

    stamp = (START + STEP).isoformat()
    snapshot = SimpleNamespace(
        manifest={
            "identity": "worker",
            "tables": {FAMILY: {"slot_receipts": [[1, "empty", "AV23", stamp, 2]]}},
        }
    )
    storage = SimpleNamespace(exchange=tmp_path)
    policy = SimpleNamespace(window_seconds=600, live_batch_files=32)
    key = FAMILY, "AV23", slot_number(START + STEP, 600)
    assert confirmed_blanks(storage, snapshot, policy) == ({key: (1, "empty")}, {key: "empty"})
    snapshot.manifest["tables"][FAMILY]["slot_receipts"] = [[2, "pending", "AV23", stamp, False]]
    assert confirmed_blanks(storage, snapshot, policy) == ({key: (2, "pending")}, {})


def test_window_fingerprint_ignores_other_hours_and_origins(tmp_path):
    family = "CONT_ZC"
    index = FragmentIndex(tmp_path)
    slot = slot_number(START + STEP, 600)
    stamp = (START + STEP).isoformat()

    def part(origin, period, content):
        return {
            "partition": [origin, period],
            "hash": content,
            "rows": 1,
            "time_bounds": [stamp, stamp],
        }

    first = index.updated(None, {("AV32", slot): part("AV32", slot, "initial")})
    unrelated = index.updated(
        first,
        {
            ("AV31", slot): part("AV31", slot, "other-origin"),
            ("AV32", slot + 6): part("AV32", slot + 6, "other-hour"),
        },
    )
    corrected = index.updated(unrelated, {("AV32", slot): part("AV32", slot, "corrected")})
    hour = Window("production", "HOUR", START, START + 6 * STEP, START + 6 * STEP)
    assert not revised_components(
        {family: first}, {family: unrelated}, index, index, "AV32", hour, 600
    )
    assert revised_components(
        {family: first}, {family: corrected}, index, index, "AV32", hour, 600
    ) == {"ZC"}
    assert revised_components({family: first}, {family: None}, index, index, "AV32", hour, 600) == {
        "ZC"
    }
    warnings = {}
    assert revised_components(
        {family: first},
        {family: corrected},
        FragmentIndex(tmp_path / "archived"),
        index,
        "AV32",
        hour,
        600,
        warnings=warnings,
    ) == {"ZC"}
    assert warnings == {family: 1}


def test_a_stale_live_cursor_does_not_hide_newer_silver_data():
    from app.gold.independent_inputs import _source_horizon

    stored = START + timedelta(hours=27)
    assert (
        _source_horizon(
            [
                {
                    "source": "LISTA_RECH",
                    "live_until": START.isoformat(),
                    "covered_until": stored.isoformat(),
                },
                {
                    "source": "CONT_ZC",
                    "live_until": START.isoformat(),
                    "covered_until": stored.isoformat(),
                },
            ]
        )
        == stored
    )


def test_lagging_lista_rech_does_not_set_the_live_cut_for_cont_zc():
    from app.gold.independent_inputs import _source_horizon

    later = START + STEP
    assert (
        _source_horizon(
            [
                {"source": "LISTA_RECH", "live_until": START.isoformat()},
                {"source": "CONT_ZC", "covered_until": later.isoformat()},
            ]
        )
        == later
    )


def test_index_and_inline_match_without_bridging_missing_or_decoding_parquet(tmp_path):
    slots = [slot_number(START + STEP * i, 600) for i in range(1, 7)]
    parts = []
    for index, slot in enumerate(slots):
        if index == 2:
            continue
        stamp = (START + STEP * (index + 1)).isoformat()
        parts.append({"rows": 1, "partition": ["AV32", slot], "time_bounds": [stamp, stamp]})
    # Most nodes do not belong to the requested hour.
    partitions = {tuple(p["partition"]): p for p in parts}
    for slot in range(slots[0] - 1000, slots[0]):
        partitions["AV23", slot] = dict(parts[0], partition=["AV23", slot])
    writer = FragmentIndex(tmp_path)
    tree = writer.updated(None, partitions)
    index = FragmentIndex(tmp_path)
    hour = Window("production", "HOUR", START, START + 6 * STEP, START + 6 * STEP)
    receipts = BlankReceipts(tmp_path / "slots", 600)
    blank = (FAMILY, "AV32", slots[2])
    delivered = {
        (FAMILY, "AV32", slot): (10 + i, f"capture-{i}") for i, slot in enumerate(slots) if i != 2
    }

    def project(ref):
        row = dict(source=FAMILY, origin="AV32", estado="READY", live_until="11:10")
        projection = SlotCoverage(
            [row],
            seconds=600,
            indexed={FAMILY: (ref, [], 0)},
            tables={},
            index=index,
            receipts=receipts,
        )
        projection.prepare(hour.start, hour.cutoff)
        projection.finalize(hour.cutoff)
        return row

    assert missing_slots(project({"parts_root": tree}), hour) == [START + 3 * STEP]
    receipts.update(delivered, dict.fromkeys(delivered))
    inline = project({"parts": parts})
    indexed = project({"parts_root": tree})
    assert inline == indexed
    assert not covers(indexed, hour)
    assert missing_slots(indexed, hour) == [START + 3 * STEP]
    assert indexed["covered_from"] == "2026-11-25T08:30:00"
    assert indexed["covered_until"] == "2026-11-25T09:00:00"
    assert indexed["live_until"] == "11:10"
    assert index.pages_read < 6 * (DEPTH + 1)
    assert index.pages_read < writer.pages_written

    receipts.update({blank: (1, "empty")}, {blank: "empty"})
    assert covers(project({"parts_root": tree}), hour)
    assert project({"parts": parts}) == project({"parts_root": tree})
    # A newer file invalidates the empty proof until Silver verifies a replacement.
    receipts.update({blank: (2, "later-revision")}, {})
    assert not covers(project({"parts_root": tree}), hour)
    receipts.update({blank: (1, "empty")}, {blank: "empty"})
    assert not covers(project({"parts_root": tree}), hour)
    receipts.update({blank: (2, "later-revision")}, {blank: "later-revision"})
    assert covers(project({"parts_root": tree}), hour)
    assert BlankReceipts(tmp_path / "slots", 600).confirmed(*blank)


def test_an_empty_slot_needs_both_bronze_bytes_and_owner_confirmation(monkeypatch):
    from types import SimpleNamespace

    import pytest

    from app.gold.silver_coverage import confirmed_blanks

    bronze = pytest.importorskip("ingesta_delta_lake.pipeline_bronze")
    clock = (START + STEP).isoformat()

    class Feed:
        identity = "a"
        sequence = 4

        def __init__(self, storage):
            pass

        def captures(self, **limits):
            entries = (
                (1, "confirmed", "AV32", b" "),
                (2, "missing-silver", "AV21", b""),
                (3, "not-blank", "AV23", b"25/11/2026 07:50:00;old"),
                (4, "new-revision", "AV22", b""),
                (5, "ar-accepted", "AV31", b"x" * 5000),
            )
            for sequence, identity, origin, data in entries:
                if not limits["after"] < sequence <= limits["after"] + limits["limit"]:
                    continue
                yield SimpleNamespace(
                    family="LISTA_AR" if sequence == 5 else FAMILY,
                    input_id=identity,
                    sequence=sequence,
                    snapshot=SimpleNamespace(
                        origin=origin, producer_time=clock, source_path=origin, size=len(data)
                    ),
                    data=data,
                )

        def read(self, capture, **options):
            return capture.data

    monkeypatch.setattr(bronze, "BronzeFeed", Feed)
    snapshot = SimpleNamespace(
        manifest={
            "identity": "a",
            "tables": {
                FAMILY: {
                    "captured_ids": ["missing-silver"],
                    "observed_until": {"AV32": START.isoformat()},
                    "slot_receipts": [
                        [1, "confirmed", "AV32", clock, True],
                        [3, "not-blank", "AV23", clock, True],
                        [2, "old-revision", "AV22", clock, True],
                        [5, "absent-bronze", "AV31", clock, True],
                    ],
                }
            },
        }
    )
    seen, verified = confirmed_blanks(
        None, snapshot, SimpleNamespace(live_batch_files=64, window_seconds=600)
    )
    slot = slot_number(START + STEP, 600)
    assert seen[FAMILY, "AV22", slot] == (4, "new-revision")
    assert verified == {(FAMILY, "AV32", slot): "confirmed", (FAMILY, "AV23", slot): None}
    old_pin = SimpleNamespace(manifest={"identity": "a", "tables": {}})
    assert not confirmed_blanks(
        None, old_pin, SimpleNamespace(live_batch_files=64, window_seconds=600)
    )[1]
    # The exact published receipt is directly addressable even after the Bronze tail advances.
    Feed.sequence = 9000
    assert confirmed_blanks(
        None, snapshot, SimpleNamespace(live_batch_files=64, window_seconds=600), after=8999
    )[1] == {(FAMILY, "AV32", slot): "confirmed", (FAMILY, "AV23", slot): None}
    snapshot.manifest["controls"] = {
        "LISTA_AR": {"slot_receipts": [[5, "ar-accepted", "AV31", clock, True]]}
    }
    assert ("LISTA_AR", "AV31", slot) not in confirmed_blanks(
        None, snapshot, SimpleNamespace(live_batch_files=64, window_seconds=600), after=8999
    )[1]


def test_event_source_accepts_silence_but_rejects_actual_intake_and_review_gaps():
    from types import SimpleNamespace

    from app.gold.pipeline import _coverage_ready

    family = "LISTA_AR"
    row = dict(
        source=family,
        origin="AV21",
        estado="READY",
        reason_code="MANUAL_REVIEW",
        ar_event_source=True,
        ar_review_intervals=[(None, START.isoformat())],
    )
    evidence = SimpleNamespace(manifest={"lane": "live", "coverage": [row]})
    prod = dict(origen_fenix="AV21", id_produccion="p")
    end = START + 6 * STEP
    hour = Window("p", "HOUR", START, end, end)
    assert _coverage_ready(evidence, prod, hour, [], {family})
    row["ar_review_intervals"] = [((START - STEP).isoformat(), None)]
    assert not _coverage_ready(evidence, prod, hour, [], {family})
    row["ar_review_intervals"] = [(START.isoformat(), end.isoformat())]
    assert not _coverage_ready(evidence, prod, hour, [], {family})
    next_hour = Window("p", "HOUR", end, end + 6 * STEP, end + 6 * STEP)
    assert _coverage_ready(evidence, prod, next_hour, [], {family})
    row["ar_review_intervals"] = []
    row["ar_absence_pending"] = True
    assert not _coverage_ready(evidence, prod, hour, [], {family})
    assert _coverage_ready(evidence, prod, hour, [], {family}, accepted_ar=True)
    row["live_until"] = (end + 6 * STEP).isoformat()
    assert _coverage_ready(evidence, prod, hour, [], {family})
    open_hour = Window("p", "HOUR", end, end + 6 * STEP, end + STEP)
    assert not _coverage_ready(evidence, prod, open_hour, [], {family})
    other = dict(row, origin="AV23", ar_absence_pending=False)
    evidence.manifest["coverage"] = [row, other]
    assert not _coverage_ready(evidence, prod, open_hour, [], {family})
    assert _coverage_ready(evidence, dict(prod, origen_fenix="AV23"), open_hour, [], {family})
    row["ar_review_intervals"] = [(START.isoformat(), end.isoformat())]
    assert not _coverage_ready(evidence, prod, hour, [], {family}, accepted_ar=True)
    row["ar_review_intervals"] = []
    row.update(estado="WAITING_INPUT", reason_code="AR_INGESTION_PENDING")
    assert not _coverage_ready(evidence, prod, hour, [], {family})


def test_inherited_slot_survives_an_unverified_receipt(tmp_path):
    stop = START + STEP
    slot = slot_number(stop, 600)
    key = FAMILY, "AV23", slot
    receipt = BlankReceipts(tmp_path, 600)
    row = dict(source=FAMILY, origin="AV23", estado="READY")
    inherited = {(FAMILY, "AV23"): {slot}}
    hour = Window("p", "HOUR", START, stop, stop)
    old = SlotCoverage([row], seconds=600, indexed={}, tables={}, index=None, receipts=receipt)
    old.prepare(START, stop)
    assert not covers(row, hour)
    old.prepare(START, stop, inherited=inherited)
    assert covers(row, hour)
    receipt.update({key: (2, "revision")}, {})
    current = SlotCoverage([row], seconds=600, indexed={}, tables={}, index=None, receipts=receipt)
    current.prepare(START, stop, inherited=inherited)
    assert covers(row, hour)


def test_observed_silver_slot_stays_accredited_without_a_verified_receipt(tmp_path):
    stop = START + STEP
    slot = slot_number(stop, 600)
    receipt = BlankReceipts(tmp_path, 600, persist=False)
    receipt.update({(FAMILY, "AV23", slot): (2, "revision")}, {})
    indexed = {
        FAMILY: [{"parts": [{"partition": ["AV23", slot], "rows": 4, "time_bounds": [0, 1]}]}]
    }
    row = dict(source=FAMILY, origin="AV23", estado="READY")
    hour = Window("p", "HOUR", START, stop, stop)
    coverage = SlotCoverage(
        [row], seconds=600, indexed=indexed, tables={}, index=None, receipts=receipt
    )
    coverage.prepare(START, stop)
    assert covers(row, hour)
    waiting = dict(source=FAMILY, origin="AV23", estado="WAITING_INPUT")
    SlotCoverage(
        [waiting], seconds=600, indexed=indexed, tables={}, index=None, receipts=receipt
    ).prepare(START, stop)
    assert "confirmed_slots" not in waiting


def test_pending_revision_drops_a_receipt_only_slot_and_an_empty_fragment_does_not_count(tmp_path):
    stop = START + STEP
    slot = slot_number(stop, 600)
    hour = Window("p", "HOUR", START, stop, stop)
    receipt = BlankReceipts(tmp_path, 600, persist=False)
    receipt.page(slot)[1][f"{FAMILY}:AV23:{slot}"] = [2, "revision", False, True]
    historical = dict(source=FAMILY, origin="AV23", estado="READY", confirmed_slots=[slot])
    SlotCoverage(
        [historical], seconds=600, indexed={}, tables={}, index=None, receipts=receipt
    ).prepare(START, stop)
    assert not covers(historical, hour)
    notice = BlankReceipts(tmp_path / "notice", 600, persist=False)
    notice.page(slot)[1][f"{FAMILY}:AV23:{slot}"] = [2, "notice", False, False]
    kept = dict(source=FAMILY, origin="AV23", estado="READY", confirmed_slots=[slot])
    SlotCoverage([kept], seconds=600, indexed={}, tables={}, index=None, receipts=notice).prepare(
        START, stop
    )
    assert covers(kept, hour)
    empty = {FAMILY: [{"parts": [{"partition": ["AV23", slot], "rows": 0, "time_bounds": [0, 1]}]}]}
    blank = dict(source=FAMILY, origin="AV23", estado="READY")
    SlotCoverage(
        [blank], seconds=600, indexed=empty, tables={}, index=None, receipts=notice
    ).prepare(START, stop)
    assert not covers(blank, hour)


def test_three_field_blank_receipt_still_confirms_the_slot(tmp_path):
    stop = START + STEP
    slot = slot_number(stop, 600)
    receipt = BlankReceipts(tmp_path, 600, persist=False)
    receipt.page(slot)[1][f"{FAMILY}:AV23:{slot}"] = [1, "old-empty", True]
    row = dict(source=FAMILY, origin="AV23", estado="READY")
    hour = Window("p", "HOUR", START, stop, stop)
    coverage = SlotCoverage([row], seconds=600, indexed={}, tables={}, index=None, receipts=receipt)
    coverage.prepare(START, stop)
    assert covers(row, hour)


def test_three_field_receipt_keeps_an_accreditation_without_the_new_proof(tmp_path):
    stop = START + STEP
    slot = slot_number(stop, 600)
    receipt = BlankReceipts(tmp_path, 600, persist=False)
    receipt.page(slot)[1][f"{FAMILY}:AV23:{slot}"] = [1, "legacy-file", False]
    row = dict(source=FAMILY, origin="AV23", estado="READY", confirmed_slots=[slot])
    hour = Window("p", "HOUR", START, stop, stop)
    coverage = SlotCoverage([row], seconds=600, indexed={}, tables={}, index=None, receipts=receipt)
    coverage.prepare(START, stop)
    assert covers(row, hour)
    fresh = dict(source=FAMILY, origin="AV23", estado="READY")
    SlotCoverage([fresh], seconds=600, indexed={}, tables={}, index=None, receipts=receipt).prepare(
        START, stop
    )
    assert not covers(fresh, hour)


def test_legacy_range_and_exact_slots_share_the_effective_t0_start(monkeypatch):
    from types import SimpleNamespace

    from app.gold.pipeline import _coverage_ready

    t0 = START + 2 * STEP
    end = START + 6 * STEP
    monkeypatch.setenv("FENIX_LIVE_T0", t0.isoformat())
    row = dict(
        source=FAMILY,
        origin="AV32",
        estado="READY",
        covered_from=t0.isoformat(),
        covered_until=end.isoformat(),
    )
    evidence = SimpleNamespace(manifest={"coverage": [row]})
    prod = dict(origen_fenix="AV32", id_produccion="p")
    window = Window("p", "HOUR", START, end, end)
    assert _coverage_ready(evidence, prod, window, [], {FAMILY})
    row.update(
        slot_seconds=600, confirmed_slots=[slot_number(START + i * STEP, 600) for i in range(3, 7)]
    )
    assert _coverage_ready(evidence, prod, window, [], {FAMILY})
    row["confirmed_slots"].pop(1)
    diagnostics = {}
    assert not _coverage_ready(evidence, prod, window, [], {FAMILY}, diagnostics=diagnostics)
    assert diagnostics == {FAMILY: "UNCONFIRMED_SLOTS"}


def test_untimed_administrative_scope_cannot_override_exact_receipts(monkeypatch):
    from types import SimpleNamespace

    from app.gold.pipeline import _coverage_ready

    monkeypatch.delenv("FENIX_LIVE_T0", raising=False)
    end = START + 6 * STEP
    win = Window("p", "HOUR", START, end, end)
    confirmed = {
        "source": FAMILY,
        "origin": "AV32",
        "estado": "READY",
        "slot_seconds": 600,
        "confirmed_slots": [slot_number(START + i * STEP, 600) for i in range(1, 7)],
    }
    administrative = dict(source=FAMILY, origin="AV32", estado="WAITING_INPUT")
    evidence = SimpleNamespace(manifest={"coverage": [confirmed, administrative]})
    prod = dict(origen_fenix="AV32", id_produccion="p")
    assert _coverage_ready(evidence, prod, win, [], {FAMILY})
    assert _coverage_ready(evidence, prod, win, [administrative], {FAMILY})
    assert not _coverage_ready(
        evidence, prod, win, [dict(administrative, source_id="fact")], {FAMILY}
    )
    stale = SimpleNamespace(
        manifest={
            "coverage": [
                dict(confirmed, confirmed_slots=confirmed["confirmed_slots"][:-1]),
                dict(source=FAMILY, origin=None, estado="READY"),
            ]
        }
    )
    assert not _coverage_ready(stale, prod, win, [], {FAMILY})
    pending = dict(administrative, period_start=START, period_end=START + STEP)
    assert not _coverage_ready(evidence, prod, win, [pending], {FAMILY})


def test_event_intake_health_uses_discovery_age_and_silver_pin_not_csv_age(tmp_path):
    from datetime import UTC
    from types import SimpleNamespace

    from app.gold.common import atomic_json, digest
    from app.gold.independent_inputs import ar_blocked_origins

    storage = SimpleNamespace(exchange=tmp_path)
    config = SimpleNamespace(sources=[("AV21", None), ("AV23", None)])
    manifest = {"identity": "worker", "tables": {"LISTA_AR": {"table_id": "ar", "version": 230}}}
    clock = START.replace(tzinfo=UTC)
    status = {
        "identity": "worker",
        "pin": digest(["ar", 230, [None] * 4]),
        "discovered_at": clock.isoformat(),
        "blocked_origins": ["AV23"],
        "producer_cut": START.isoformat(),
        "discovered_through": dict.fromkeys(("AV21", "AV23"), START.isoformat()),
    }
    atomic_json(tmp_path / "ar-intake.json", status)
    assert ar_blocked_origins(storage, manifest, config, 300, now=clock) == ["AV23"]
    assert ar_blocked_origins(storage, manifest, config, 300, now=clock + STEP) is None
    frontiers = {}
    ar_blocked_origins(storage, manifest, config, 300, now=clock + STEP, discovered=frontiers)
    assert frontiers == {"AV21": START, "AV23": START - datetime.resolution}
    manifest["tables"]["LISTA_AR"]["version"] = 231
    assert ar_blocked_origins(storage, manifest, config, 300, now=clock) == ["AV23"]


def test_silver_reference_changes_invalidate_ar_input_but_not_discovery(tmp_path):
    from copy import deepcopy
    from datetime import UTC
    from types import SimpleNamespace

    import pytest

    from app.gold.common import atomic_json
    from app.gold.independent_inputs import ar_blocked_origins, ar_reference_controls
    from app.gold.live_hours import ar_pin

    ar = pytest.importorskip("ingesta_delta_lake.ar_storage")
    if not hasattr(ar, "ar_document_pin"):
        pytest.skip("semantic pin requires the matching Ingesta checkout")
    storage = SimpleNamespace(exchange=tmp_path)
    config = SimpleNamespace(sources=[("AV21", None), ("AV23", None)])
    status_ref = {"hash": "first-window", "ar_semantic_hash": "accepted-control"}
    manifest = {
        "identity": "worker",
        "tables": {
            "LISTA_AR": {"table_id": "ar", "version": 230},
            "SIP_DEFECTO_STATUS": {"table_id": "status", "version": 0, "schema_id": "dict"},
        },
        "controls": {"SIP_DEFECTO_STATUS": status_ref, "LISTA_AR": {"hash": "event-scope"}},
    }
    clock = START.replace(tzinfo=UTC)
    source = tmp_path / "ar-intake.json"
    legacy = {
        "identity": "worker",
        "pin": ar.ar_document_pin(manifest),
        "discovered_at": clock.isoformat(),
        "blocked_origins": ["AV23"],
    }
    atomic_json(source, legacy)
    assert ar_blocked_origins(storage, manifest, config, 600, now=clock) == ["AV23"]
    semantic = dict(legacy, semantic_pin=ar.ar_silver_pin(manifest))
    doc = {
        "ar_semantic_pin": semantic["semantic_pin"],
        "ar_reference_controls": ar_reference_controls(manifest),
        "bundle": {"cases": {}, "catalog_composition": {}},
        "registry": {},
        "association_cases": [],
    }
    previous_pin = ar_pin(doc, {})
    status_ref["hash"] = "next-window"
    doc["ar_reference_controls"] = ar_reference_controls(manifest)
    doc["ar_semantic_pin"] = ar.ar_silver_pin(manifest)
    assert ar_pin(doc, {}) == previous_pin
    assert ar_blocked_origins(storage, manifest, config, 600, now=clock) == ["AV23"]
    atomic_json(source, semantic)
    assert ar_blocked_origins(storage, manifest, config, 600, now=clock) == ["AV23"]
    assert ar_blocked_origins(storage, manifest, config, 600, now=clock + STEP) is None

    for field in ("version", "schema_id", "table_id"):
        revised = deepcopy(manifest)
        revised["tables"]["SIP_DEFECTO_STATUS"][field] = "changed"
        assert ar_blocked_origins(storage, revised, config, 600, now=clock) == ["AV23"]
        assert ar_pin(dict(doc, ar_semantic_pin=ar.ar_silver_pin(revised)), {}) != previous_pin

    status_ref["ar_semantic_hash"] = "reference-review"
    atomic_json(source, dict(semantic, pin=ar.ar_document_pin(manifest)))
    assert ar_blocked_origins(storage, manifest, config, 600, now=clock) == ["AV23"]
    assert ar_pin(dict(doc, ar_semantic_pin=ar.ar_silver_pin(manifest)), {}) != previous_pin
    status_ref["ar_semantic_hash"] = "accepted-control"
    manifest["controls"]["LISTA_AR"]["hash"] = "consecutive-event-scope"
    assert ar_blocked_origins(storage, manifest, config, 600, now=clock) == ["AV23"]
    assert ar_pin(dict(doc, ar_semantic_pin=ar.ar_silver_pin(manifest)), {}) != previous_pin


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def load(self, name, production):
        return self.rows.get((name, production), [])


def test_one_uncovered_position_does_not_drop_the_model_sample():
    start = datetime(2026, 12, 11, 8)
    end = start + timedelta(hours=1)
    sample = start + timedelta(minutes=10)

    def inspection(production, origin):
        return {
            "id_produccion": production,
            "linea": origin,
            "ramal": 1,
            "periodo_inicio": start,
            "periodo_fin": sample,
            "inspeccionadas": 1000,
        }

    def rejection(production, origin, rejects=40):
        return dict(
            inspection(production, origin),
            rechazos=rejects,
            espacio_defecto="fenix_mia",
            codigo_defecto="1",
        )

    ready = {
        "estado": "READY",
        "covered_from": start.isoformat(),
        "covered_until": end.isoformat(),
    }
    coverage = [
        dict(ready, source=family, origin="AV23") for family in ("LISTA_RECH", "LISTA_DEFECTOS")
    ]
    snapshot = SimpleNamespace(manifest={"coverage": coverage})
    first = {
        "id_produccion": "a",
        "origen_fenix": "AV23",
        "codigo_modelo_botella": "M",
        "fecha_inicio_zf": start,
        "fecha_fin_zf": end,
    }
    second = dict(first, id_produccion="b", origen_fenix="AV24")
    third = dict(first, id_produccion="c")
    windows = {name: [Window(name, "HOUR", start, end, end)] for name in ("a", "b", "c")}
    store = _Rows(
        {
            ("mia_rejections", "a"): [rejection("a", "AV23")],
            ("mia_inspections", "a"): [inspection("a", "AV23")],
            ("mia_rejections", "b"): [rejection("b", "AV24", 10)],
            ("mia_inspections", "b"): [inspection("b", "AV24")],
            ("mia_rejections", "c"): [
                rejection("c", "AV23", 10),
                dict(rejection("c", "AV23", 50), ramal=2),
            ],
            ("mia_inspections", "c"): [inspection("c", "AV23")],
        }
    )
    samples, requested, admitted = _live_mia_samples(
        snapshot, store, [first, second, third], windows, []
    )
    assert samples["M"] == {("fenix_mia", "1"): 4.0}
    assert admitted["M"] == {"a"}
    assert ("fenix_mia", "1") in requested["M"]


def test_owner_data_certificate_covers_a_slot_the_index_has_not_seen(tmp_path):
    stop = START + STEP
    row = dict(source=FAMILY, origin="AV23", estado="READY")
    hour = Window("p", "HOUR", START, stop, stop)
    owner = SimpleNamespace(lookup=lambda *_args: (1, "certificate", "data"))
    coverage = SlotCoverage(
        [row],
        seconds=600,
        indexed={},
        tables={},
        index=None,
        receipts=BlankReceipts(tmp_path, 600, persist=False),
        owner=owner,
    )
    coverage.prepare(START, stop)
    assert covers(row, hour)


def test_newer_pending_silver_delivery_cannot_be_certified_by_old_visible_rows(tmp_path):
    stop = START + STEP
    row = dict(source=FAMILY, origin="AV23", estado="READY")
    hour = Window("p", "HOUR", START, stop, stop)
    owner = SimpleNamespace(lookup=lambda *_args: (2, "new-capture", "pending"))
    coverage = SlotCoverage(
        [row],
        seconds=600,
        indexed={},
        tables={},
        index=None,
        receipts=BlankReceipts(tmp_path, 600, persist=False),
        owner=owner,
    )
    coverage.slots[FAMILY, "AV23"].add(slot_number(stop, 600))
    coverage.prepare(START, stop)
    assert not covers(row, hour)
    owner.lookup = lambda *_args: None
    coverage.examined.clear()
    coverage.prepare(START, stop)
    assert not covers(row, hour)


def test_open_hour_keeps_latest_credited_ten_minute_cut(monkeypatch):
    from app.gold.lanes import HourChunk
    from app.gold.pipeline import _accredited_open_cut
    from app.gold.silver_coverage import SLOT_FAMILIES

    monkeypatch.setenv("FENIX_LIVE_T0", START.isoformat())
    credited = START + 2 * STEP
    latest = START + 3 * STEP
    coverage = [
        {
            "origin": "AV23",
            "source": family,
            "estado": "READY",
            "confirmed_slots": list(
                range(slot_number(START, 600) + 1, slot_number(credited, 600) + 1)
            ),
            "slot_seconds": 600,
        }
        for family in SLOT_FAMILIES
    ]
    coverage.append({"origin": "AV23", "source": "LISTA_AR", "estado": "READY"})
    snapshot = SimpleNamespace(manifest={"coverage": coverage})
    position = {"origen_fenix": "AV23", "id_produccion": "p"}
    chunk = HourChunk("p", START, START + 6 * STEP, latest)
    assert _accredited_open_cut(snapshot, position, chunk, [], 600).cutoff == credited
    for row in coverage[:-1]:
        row["confirmed_slots"].append(slot_number(latest, 600))
    assert _accredited_open_cut(snapshot, position, chunk, [], 600).cutoff == latest
    unaligned = HourChunk("p", START, chunk.end, latest + timedelta(minutes=5))
    assert _accredited_open_cut(snapshot, position, unaligned, [], 600).cutoff == latest


def test_local_coverage_scopes_auxiliary_blocks_to_model_branch_and_interval(monkeypatch):
    from app.gold.facts import ar, mia
    from app.gold.independent_inputs import ar_review_intervals
    from app.gold.pipeline import _component_coverage, _pending_scope_rows, _scope_mia_issues

    monkeypatch.delenv("FENIX_LIVE_T0", raising=False)
    prod = dict(origen_fenix="origin", id_produccion="p", codigo_modelo_botella=" 001/A ")
    end = START + STEP
    win = Window("p", "HOUR", START, end, end)
    event = dict(origen_fenix="origin", MODELO="001/B", FECHA_ON=START.isoformat(), FECHA_OFF=None)
    ar_row = dict(
        source="LISTA_AR",
        origin="origin",
        estado="READY",
        ar_event_source=True,
        ar_review_intervals=ar_review_intervals([{"payload": event}], "origin"),
    )
    rows = [
        dict(
            source=f,
            origin="origin",
            estado="READY",
            slot_seconds=600,
            confirmed_slots=[slot_number(end, 600)],
        )
        for f in (FAMILY, "LISTA_RECH", "CONT_ZC")
    ]
    evidence = SimpleNamespace(manifest={"coverage": [ar_row, *rows]}, publication_id="pin")
    admin = [
        dict(source=f, origin="origin", estado="WAITING_DEPENDENCY", reason_code="SOURCE_REVIEW")
        for f in (FAMILY, "LISTA_AR")
    ]
    attribution = SimpleNamespace(
        targets=lambda family, row: (
            [],
            dict(
                source=family,
                estado="WAITING_DEPENDENCY",
                reason_code="SOURCE_REVIEW",
                source_id="fact",
            ),
        )
    )
    _, ar_issues = ar([event], attribution, [], [], [], [], [])
    _, issues = mia(
        FAMILY, [dict(origen_fenix="origin", LINEA=3, FECHA=end.isoformat())], attribution
    )
    branch = dict(id_produccion="other", vigente_desde=START, vigente_hasta=end)
    _scope_mia_issues(issues, {("origin", 3): [dict(branch, vigente_hasta=START)]})
    assert "id_produccion" not in issues[0]
    _scope_mia_issues(issues, {("origin", 3): [branch]})
    assert issues[0]["id_produccion"] == "other"
    saved = _pending_scope_rows(issues, evidence, end)[0]
    assert (saved["period_start"], saved["period_end"]) == (START, end)
    assert not _component_coverage(evidence, prod, win, admin + ar_issues + issues)
    assert _component_coverage(evidence, prod, win, [dict(issues[0], id_produccion="p")]) == {
        "MIA": "MIA_SOURCE_COVERAGE_PENDING"
    }
    for model in ("001/B", None):
        matching = dict(prod, codigo_modelo_botella=model)
        assert _component_coverage(evidence, matching, win, []) == {
            "AR": "AR_SOURCE_COVERAGE_PENDING"
        }
    ar_row["ar_review_intervals"] = []
    assert _component_coverage(
        evidence, prod, win, [dict(ar_issues[0], codigo_modelo_botella="001/A")]
    ) == {"AR": "AR_SOURCE_COVERAGE_PENDING"}
    rows[0]["confirmed_slots"] = []
    assert _component_coverage(evidence, prod, win, admin) == {"MIA": "MIA_SOURCE_COVERAGE_PENDING"}
