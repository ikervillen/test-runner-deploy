from dataclasses import replace

from deltalake import DeltaTable

from ingesta_delta_lake.mia_defect_catalog import FAMILY
from ingesta_delta_lake.service import run


def test_original_mia_catalog_preserves_zone_and_replays_without_writes(config):
    cfg = replace(config, family=FAMILY, encoding="cp1252")
    source = cfg.sources[0][1] / f"20261014_{FAMILY}.csv"
    source.write_bytes(
        "16;15;Pared;Pared..;0;;;1;\n"
        "80;15;Pared ZC;Pared;0;;;0;\n"
        "13;12;Ovalización;Oval.;0;;;1;\n"
        "16;15;Pared;Pared..;0;;;1;\n".encode("cp1252")
    )
    assert run(cfg)["status"] == "APPLIED"
    table = DeltaTable(str(cfg.table_path))
    rows = {r["clave_defecto_mia"]: r for r in table.to_pyarrow_table().to_pylist()}
    assert rows["1:15"]["descripcion"] == "Pared"
    assert rows["1:15"]["id_defecto_fenix"] == 16
    assert rows["1:15"]["codigo_defecto"] == 15
    assert rows["1:15"]["codigo_zona"] == 1
    assert rows["0:15"]["descripcion"] == "Pared ZC"
    assert rows["0:15"]["codigo_zona"] == 0
    assert rows["1:12"]["descripcion"] == "Ovalización"
    assert len(list(cfg.bronze_root.rglob("*.csv"))) == 1
    assert run(cfg)["status"] == "NO_CHANGE"
    assert DeltaTable(str(cfg.table_path)).version() == table.version()

    source.write_bytes(b"16;15;Contradiction;Pared;0;;;1;\n")
    assert run(cfg)["status"] == "BLOCKED"
    assert DeltaTable(str(cfg.table_path)).version() == table.version()


def test_malformed_mia_catalog_cannot_publish(config):
    cfg = replace(config, family=FAMILY)
    (cfg.sources[0][1] / f"{FAMILY}.csv").write_text("16;15;Pared;\n", encoding="utf-8")
    assert run(cfg)["status"] == "BLOCKED"
    assert not cfg.table_path.exists()
