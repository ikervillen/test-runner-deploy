"""Regression and opt-in scale measurement for the Live MIA read index."""

from contextlib import closing
from datetime import datetime, timedelta
from os import environ
from time import perf_counter
from tracemalloc import get_traced_memory, start, stop

import pyarrow as pa
import pytest
from deltalake import CommitProperties, DeltaTable, WriterProperties, write_deltalake

from app.domain.score_math import _sample_sigma
from app.gold import mia_moments
from app.gold.mia_statistics import LIVE_SAMPLE, live_statistics
from app.gold.publications import Snapshot, promote, reference
from app.gold.schemas import SCHEMAS

CUT = datetime(2026, 11, 24, 16, 50)
DEFECT = ("fenix_mia", "15")
NAMES = ("mia_reference_sets", "mia_reference_values")


def calculate(samples, cut, sets=(), values=(), *, index=None, reuse=False):
    if index is not None:
        sets, values = index.at_cut(cut)
    return live_statistics(
        samples,
        cut,
        previous_sets=sets,
        previous_values=values,
        historical={},
        segments={},
        catalog="catalog",
        reuse_cut_sample=reuse,
        prefix=index.before_cut if index is not None else None,
    )


def stats(result, model="A"):
    row = result[1][model]["values"][0]
    return row["muestras"], row["media_percent"], row["sigma_percent"]


def test_provisional_observation_can_use_prior_statistics_without_creating_a_sample():
    earlier, _ = calculate({"A": {DEFECT: 5.0}}, CUT - timedelta(minutes=10))
    future, _ = calculate({"A": {DEFECT: 99.0}}, CUT + timedelta(minutes=10))
    stored, effective = live_statistics(
        {},
        CUT,
        previous_sets=earlier["sets"] + future["sets"],
        previous_values=earlier["values"] + future["values"],
        historical={},
        segments={},
        catalog="catalog",
        requested={"A": {DEFECT}, "B": {DEFECT}},
    )
    assert stored["sets"] == stored["values"] == []
    assert stats((stored, effective)) == (1, 5.0, 0.0)
    assert effective["B"]["values"][0]["estado"] == "WAITING_INPUT"


def test_unavailable_historical_mia_does_not_abort_the_live_score_job():
    from types import SimpleNamespace

    from app.gold.common import IntegrityError
    from app.gold.pipeline import _live_mia_references

    def unavailable(*_args, **_kwargs):
        raise IntegrityError("Historical reference is unavailable")

    previous = SimpleNamespace(
        manifest={"tables": [{"name": "mia_reference_sets"}]}, rows=unavailable
    )
    request = [(CUT, {"A": {DEFECT: 5.0}}, {}, {}, False, True)]
    telemetry = {}
    assert _live_mia_references(previous, request, {}, "catalog", 100, None, telemetry) == (
        {"sets": [], "values": [], "members": []},
        {},
    )
    assert telemetry["mia_reference_index"]["mode"] == "unavailable"


def _source(root, name, rows, operation, *, merge=False, row_group_size=None):
    path = root / "tables" / name
    data = pa.Table.from_pylist(rows, schema=SCHEMAS[name])
    properties = CommitProperties(custom_metadata={"gold_operation_id": operation})
    if merge:
        DeltaTable(path).merge(
            data,
            "t.reference_id = s.reference_id AND t.codigo_defecto = s.codigo_defecto",
            source_alias="s",
            target_alias="t",
            commit_properties=properties,
        ).when_matched_update_all().when_not_matched_insert_all().execute()
    else:
        write_deltalake(
            path,
            data,
            mode="append",
            commit_properties=properties,
            writer_properties=WriterProperties(max_row_group_size=row_group_size),
        )
    return reference(root, name, f"tables/{name}", DeltaTable(path).version(), operation)


def _promote(root, refs, operation):
    current = Snapshot.open(root, scoped=True) if (root / "current.json").exists() else None
    promote(
        root,
        refs,
        environment="test",
        plant="AIALA",
        input_id=None,
        operation_id=operation,
        previous=current.publication_id if current else None,
        generation=2 if current else 1,
        coverage=[],
    )
    return Snapshot.open(root, scoped=True)


def _samples(steps):
    sets, values = [], []
    for when, models in steps:
        stored, _ = calculate({key: {DEFECT: value} for key, value in models.items()}, when)
        sets.extend(stored["sets"])
        values.extend(stored["values"])
    return sets, values


def test_delta_bootstrap_replay_and_corrected_sample_are_pinned(tmp_path, monkeypatch):
    root, index_path = tmp_path / "gold", tmp_path / "mia.sqlite"
    monkeypatch.setattr(mia_moments, "BOOTSTRAP_FILES", 1)
    first, second = CUT - timedelta(hours=2), CUT - timedelta(minutes=10)
    for i, (when, models) in enumerate(((first, {"A": 1.0, "B": 99.0}), (second, {"A": 3.0}))):
        sets, values = _samples([(when, models)])
        op = f"confirmed-{i}"
        refs = [
            _source(root, name, rows, op) for name, rows in zip(NAMES, (sets, values), strict=True)
        ]
        previous = _promote(root, refs, op)

    with closing(mia_moments.LiveMoments(index_path)) as index:
        assert not index.advance(previous)
        assert index.checkpoint()["after"]
        assert index.checkpoint()["version"] is None

    # A real MERGE writes a correction while the resumable seed is in progress.
    _, (correction,) = _samples([(second, {"A": 7.0})])
    revision = _source(root, NAMES[1], [correction], "corrected", merge=True)
    desired = {"A": {DEFECT: 5.0}}
    with closing(mia_moments.LiveMoments(index_path)) as index:
        assert index.advance(previous)
        assert stats(calculate(desired, CUT, index=index))[:2] == (3, 3.0)
        assert index.checkpoint()["version"] == previous.ref(NAMES[1])["delta_version"]
        assert index.advance(previous)
        assert stats(calculate(desired, CUT, index=index))[:2] == (3, 3.0)

    current = _promote(root, [previous.ref(NAMES[0]), revision], "corrected")
    with closing(mia_moments.LiveMoments(index_path)) as index:
        assert index.advance(current)
        sets, values = (current.rows(name) for name in NAMES)
        continuous = calculate(desired, CUT, index=index)
        assert continuous == calculate(desired, CUT, sets, values)
        assert stats(continuous) == (3, pytest.approx(13 / 3), pytest.approx((28 / 3) ** 0.5))
        earlier = calculate({"A": {DEFECT: 100.0}}, second, index=index, reuse=True)
        assert stats(earlier) == (2, 4.0, pytest.approx(18**0.5))
        assert not index.advance(previous)

    deleted = {
        **correction,
        "estado": "WAITING_INPUT",
        "muestras": 0,
        "media_percent": None,
        "sigma_percent": None,
    }
    last = _source(root, NAMES[1], [deleted], "withdrawn", merge=True)
    latest = _promote(root, [previous.ref(NAMES[0]), last], "withdrawn")
    with closing(mia_moments.LiveMoments(index_path)) as index:
        assert index.advance(latest)
        assert stats(calculate(desired, CUT, index=index)) == (2, 3.0, pytest.approx(8**0.5))
        assert index.advance(latest)
        assert stats(calculate(desired, CUT, index=index))[0] == 2


def test_bootstrap_read_budget_falls_back_to_the_same_reference(tmp_path, monkeypatch):
    from app.gold.pipeline import _live_mia_references

    root, path = tmp_path / "gold", tmp_path / "checkpoint.sqlite"
    monkeypatch.setattr(mia_moments, "BOOTSTRAP_FILES", 1)
    for i in range(2):
        op = f"sample-{i}"
        sets, values = _samples([(CUT - timedelta(minutes=20 - 10 * i), {"A": float(i)})])
        refs = [
            _source(root, name, rows, op) for name, rows in zip(NAMES, (sets, values), strict=True)
        ]
        snapshot = _promote(root, refs, op)
    request = [(CUT, {"A": {DEFECT: 2.0}}, {}, {}, False, True)]
    first, second = {}, {}
    assert _live_mia_references(snapshot, request, {}, "catalog", 100, path, first) == (
        _live_mia_references(snapshot, request, {}, "catalog", 100, path, second)
    )
    assert first["mia_reference_index"]["mode"] == "bootstrap"
    assert second["mia_reference_index"]["mode"] == "incremental"


def test_bootstrap_resumes_inside_a_parquet_without_reapplying_groups(tmp_path, monkeypatch):
    root, path = tmp_path / "gold", tmp_path / "index.sqlite"
    monkeypatch.setattr(mia_moments, "BOOTSTRAP_ROW_GROUPS", 1)
    sets, values = _samples((CUT - timedelta(minutes=10 * i), {"A": float(i)}) for i in range(1, 4))
    refs = [
        _source(root, name, rows, "seed", row_group_size=1)
        for name, rows in zip(NAMES, (sets, values), strict=True)
    ]
    snapshot = _promote(root, refs, "seed")
    for group in range(1, 4):
        with closing(mia_moments.LiveMoments(path)) as index:
            assert index.advance(snapshot) == (group == 3)
            assert index.decoded == 2  # one group from each table in each invocation
            assert index.checkpoint().get("next_group") == (group if group < 3 else None)
    with closing(mia_moments.LiveMoments(path)) as index:
        assert index.advance(snapshot)
        assert stats(calculate({"A": {DEFECT: 4.0}}, CUT, index=index))[:2] == (4, 2.5)


@pytest.mark.skipif(not environ.get("FENIX_MIA_SCALE"), reason="explicit local scale measurement")
@pytest.mark.parametrize("days", [7, 30, 90, 180, 365])
def test_scale_one_cut_with_delta(days, tmp_path):
    root, path = tmp_path / "gold", tmp_path / "index.sqlite"
    size = days * 144
    steps = (
        (CUT - timedelta(minutes=10 * (size - i)), {"A": (i % 199) / 137.0}) for i in range(size)
    )
    sets, values = _samples(steps)
    last_set, last_value = sets.pop(), values.pop()
    refs = [
        _source(root, name, rows, "seed", row_group_size=144)
        for name, rows in zip(NAMES, (sets, values), strict=True)
    ]
    baseline = _promote(root, refs, "seed")
    del sets, values
    setup = perf_counter()
    with closing(mia_moments.LiveMoments(path)) as seed:
        while not seed.advance(baseline):
            pass
    bootstrap = perf_counter() - setup
    snapshot = _promote(
        root,
        [
            _source(root, name, [row], "one-cut")
            for name, row in zip(NAMES, (last_set, last_value), strict=True)
        ],
        "one-cut",
    )

    def measured(func):
        started = perf_counter()
        start()
        try:
            actual = func()
            return actual, (perf_counter() - started) * 1000, get_traced_memory()[1]
        finally:
            stop()

    def legacy():
        eligible = {
            row["reference_id"]
            for row in snapshot.rows(NAMES[0])
            if row["reference_rule_id"] == LIVE_SAMPLE and row["valor"] == "A"
        }
        rates = [
            row["media_percent"]
            for row in sorted(snapshot.rows(NAMES[1]), key=lambda item: item["reference_id"])
            if row["reference_id"] in eligible
        ]
        rates.append(0.75)
        mean = sum(rates) / len(rates)
        return len(rates), mean, _sample_sigma(rates, mean)

    old, legacy_ms, legacy_ram = measured(legacy)
    with closing(mia_moments.LiveMoments(path)) as index:

        def incremental():
            assert index.advance(snapshot)
            return stats(calculate({"A": {DEFECT: 0.75}}, CUT, index=index))

        new, index_ms, index_ram = measured(incremental)
        print(
            f"{days:3} d | ms={legacy_ms:.2f}/{index_ms:.2f} "
            f"| Python KiB={legacy_ram / 1024:.1f}/{index_ram / 1024:.1f} "
            f"| source rows={2 * size}/{index.decoded} | nodes={index.nodes_read} "
            f"| index KiB={path.stat().st_size / 1024:.1f} | seed s={bootstrap:.2f}"
        )
        assert new == pytest.approx(old, rel=1e-13)
        assert index.decoded < 1000
