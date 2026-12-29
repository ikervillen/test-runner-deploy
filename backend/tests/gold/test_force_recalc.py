import json
from datetime import datetime, timedelta

import pyarrow as pa
import pyarrow.dataset as ds

from app.gold.force_recalc import load_progress, pending, select_hours
from app.gold.live_hours import recover_closures
from app.gold.metrics import Window

START = datetime(2026, 12, 13, 0)
END = START + timedelta(hours=1)


class FixtureSnapshot:
    publication_id = "a" * 64

    def __init__(self, tables):
        self.manifest = {"created_at": "2026-12-13T01:05:00+00:00"}
        self.tables = tables

    def rows(self, name, *, expression, **options):
        return (
            ds.dataset(pa.Table.from_pylist(self.tables[name]))
            .to_table(filter=expression)
            .to_pylist()
        )


def test_force_request_pages_official_hours_without_reusing_them(tmp_path):
    production = dict(
        id_produccion="official",
        origen_fenix="AV31",
        linea="AV31",
        id_maquina_fenix=31,
        fecha_inicio_zc=START,
        fecha_inicio_operativo_zc=START,
        fecha_inicio_zf=START,
        fecha_fin_zf=None,
    )
    hour = Window("official", "HOUR", START, END, END)
    snapshot = FixtureSnapshot(
        {
            "productions": [production],
            "publication_scope_status": [
                dict(
                    scope_id=hour.identity,
                    id_produccion="official",
                    period_start=START,
                    period_end=END,
                    reason_code=None,
                    estado="READY",
                    source="quality_scores",
                )
            ],
            "quality_scores": [
                dict(
                    id_resultado=hour.identity,
                    **hour.key,
                    formula_version="shared",
                    estado_interpretacion="complete",
                    estado="READY",
                    motivo=None,
                    vigente=True,
                )
            ],
        }
    )
    coverage = [
        dict(source=family, origin="AV31", estado="READY")
        for family in ("LISTA_RECH", "LISTA_DEFECTOS", "CONT_ZC", "LISTA_AR")
    ]
    request = {
        "schema": "force-score-recalc-v1",
        "request_id": "req-1",
        "start": START.isoformat(),
        "end": (END + timedelta(hours=1)).isoformat(),
        "origins": ["AV31"],
        "reuse_prior_results": False,
    }
    exchange = tmp_path / "exchange"
    gold = tmp_path / "gold"
    exchange.mkdir()
    (exchange / "force_score_recalc.json").write_text(json.dumps(request), encoding="utf-8")
    assert pending(exchange, gold)
    selected, nxt = select_hours(
        snapshot,
        coverage,
        request,
        load_progress(gold, request),
        prepare=lambda *args, **kwargs: None,
        dependency_changed=lambda *_: False,
    )
    later = END + timedelta(hours=1)
    assert selected == [
        ["official", START.isoformat(), END.isoformat(), END.isoformat()],
        ["official", END.isoformat(), later.isoformat(), later.isoformat()],
    ]
    assert nxt["request_id"] == "req-1"
    ordinary = recover_closures(
        snapshot,
        coverage,
        (START, END),
        100,
        prepare=lambda *args, **kwargs: None,
        dependency_changed=lambda *_: False,
    )
    assert ordinary == []
