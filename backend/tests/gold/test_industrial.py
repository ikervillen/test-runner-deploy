from datetime import datetime

from app.gold.common import canonical, digest
from app.gold.evidence import referenced_files
from app.gold.industrial import INDUSTRIAL, fold, legacy_rows
from app.gold.schemas import SCHEMAS


def _row(name, **values):
    row = {}
    for field in SCHEMAS[name]:
        if field.name in values:
            row[field.name] = values[field.name]
        elif field.nullable:
            row[field.name] = None
        elif str(field.type).startswith("timestamp"):
            row[field.name] = datetime(2026, 11, 24, 10, 20)
        elif str(field.type).startswith("int") or str(field.type).startswith("double"):
            row[field.name] = 1
        elif str(field.type).startswith("bool"):
            row[field.name] = True
        else:
            row[field.name] = "x"
    row.update(values)
    return row


def test_fold_keeps_the_score_and_the_numeric_base():
    start = datetime(2026, 11, 24, 11, 0)
    end = datetime(2026, 11, 24, 12, 0)
    score = _row(
        "quality_scores",
        id_resultado="hour",
        id_produccion="prod",
        tipo_ventana="HOUR",
        inicio=start,
        fin=end,
        corte=end,
        seleccion_id="all",
        config_id="cfg",
        formula_version="shared-score-math-v1",
        total_penalty=4.0,
        normalized_score=4.0,
        evaluated_weight=1.0,
        estado_interpretacion="OK",
        fecha_calculo=end,
        basis_publication_id="old-publication",
    )
    base = _row(
        "mia_window_bases",
        id_produccion="prod",
        tipo_ventana="HOUR",
        inicio=start,
        fin=end,
        corte=end,
        seleccion_id="all",
        espacio_defecto="fenix_mia",
        codigo_defecto="9",
        rechazos=3,
        inspected_basis_id="base",
    )
    stored = fold(
        {
            "quality_scores": [score],
            "productions": [
                _row(
                    "productions",
                    id_produccion="prod",
                    planta="AV",
                    linea="L1",
                    estado_produccion="OPEN",
                    estado_dato="VALID",
                )
            ],
            "quality_score_components": [
                _row(
                    "quality_score_components",
                    id_resultado="hour",
                    componente="MIA",
                    score=4.0,
                    peso=1.0,
                    contribucion=4.0,
                    basis_reference="base",
                )
            ],
            "mia_window_bases": [base],
        }
    )
    assert set(stored) == set(INDUSTRIAL)
    assert stored["quality_scores"][0]["linea"] == "L1"
    assert stored["quality_scores"][0]["total_penalty"] == 4.0
    assert stored["quality_scores"][0]["basis_publication_id"] is None
    restored = legacy_rows(stored["calculation_bases"], "mia_window_bases")
    assert restored[0]["rechazos"] == 3
    assert restored[0]["codigo_defecto"] == "9"


def test_referenced_files_includes_a_direct_uri(tmp_path):
    target = tmp_path / "data" / "part.parquet"
    target.parent.mkdir()
    target.write_bytes(b"parquet")
    body = {"tables": [{"name": "scores", "uri": "data/part.parquet", "hash": "abc", "rows": 1}]}
    identity = digest(body)
    (tmp_path / f"{identity}.json").write_bytes(canonical(body))
    assert target.resolve() in referenced_files(tmp_path, identity)
