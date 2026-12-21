"""Run the generated Compose with synthetic input on a GitHub-hosted runner."""

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from uuid import uuid4

from deployment.independent import ContainerPipelines, read, render
from ingesta_delta_lake.pipeline_policy import LANES, STORES

T0 = "2026-10-14T12:00:00"
GOLD_TABLES = (
    "quality_scores",
    "score_components",
    "calculation_bases",
    "mia_references",
    "productions",
    "processing_state",
)


def synthetic_stack(root, image, gold_context):
    config = root / "configuration"
    config.mkdir()
    incoming = root / "incoming"
    origin = incoming / "AV21"
    origin.mkdir(parents=True)
    (origin / "SIP_MODELO.csv").write_text("1;MODEL/1;1;\n2;MODEL/2;1;\n", encoding="utf-8")
    (origin / "SIP_DEFECTO.csv").write_text("501;15;15: Synthetic;Synth;0;\n", encoding="utf-8")
    (origin / "SIP_DEFECTO_STATUS.csv").write_text("21;1;Tiempo Real;1;TR;2;1;\n", encoding="utf-8")
    (origin / "SIP_DEFECTO_AR.csv").write_text("71;3;Aviso ZF;2;\n", encoding="utf-8")
    (origin / "SIP_MAQUINA_MOLDEO.csv").write_text(
        "13;AV21A;1;13;10;2;0;01/01/1900;;21;\n", encoding="utf-8"
    )
    (origin / "SIP_LINEA_ZF.csv").write_text("16;1;LV;LV;13;01/01/1900;;\n", encoding="utf-8")
    mp9 = []
    ident = 100
    # Day 14 observations close at 13:00 so the scored hour starts at T0.
    for day, model, hour in ((14, 1, 13), (15, 2, 12)):
        start = f"{day}/10/2026 {hour - 1:02d}:00:00"
        mid = f"{day}/10/2026 {hour:02d}:00:00"
        end = f"{day}/10/2026 {hour + 1:02d}:00:00"
        stamp = f"{day}102026_{hour:02d}0000"
        mp9.append(f"{ident};{model};{start};{end};13;1;1;;2;1;\n")
        mp9.append(f"{ident + 1};{model};{start};{end};13;1;2;{ident};2;1;\n")
        ident += 2
        (origin / f"{stamp}_LISTA_DEFECTOS.csv").write_text(
            f"{mid};0;1;13;15;96;2;2;0;0;0;0;0;0;0;0;0;;\n", encoding="utf-8"
        )
        (origin / f"{stamp}_LISTA_RECH.csv").write_text(
            f"{mid};0;1;13;96;8;0;;;\n", encoding="utf-8"
        )
        (origin / f"{stamp}_CONT_ZC.csv").write_text(
            f"21;{mid};100;100;100;100;0;180;0;100;100;0;0;80.00;80.00;0;1;\n",
            encoding="utf-8",
        )
        (origin / f"{stamp}_LISTA_AR.csv").write_text(
            f"15;{mid};1;2F;1;3;MODEL/{model};{end};O;PS;34;1;\n", encoding="utf-8"
        )
    (origin / "MP9_CAMBIO_MODELO.csv").write_text("".join(mp9), encoding="utf-8")

    site = read(Path("deployment/independent.example.json"))
    project = f"fenix-smoke-{uuid4().hex[:12]}"
    site.update(project=project, input_bind=str(incoming), configuration_bind=str(config))
    site["volumes"] = {
        lane: {store: f"{project}-{lane}-{store}" for store in STORES} for lane in LANES
    }
    # The runner only needs two CPUs: live has one reserved CPU and the others share one.
    for name, limits in site["resources"].items():
        limits.update(cpus="1", cpuset="0" if name == "ingesta-live" else "1", memory="1g")

    (config / site["source_file"]).write_text(
        f'environment = "test"\nplant = "AIALA"\ninput_root = "{site["input_target"]}"\n'
        'bronze_root = "/unused/bronze"\nsilver_root = "/unused/silver"\n'
        'control_root = "/unused/control"\ntimestamp_policy = "local_naive_test_v1"\n'
        "topology_enabled = true\n"
        '[sources]\nAV21 = "AV21"\n[line_by_origin]\nAV21 = "AV21"\n'
        "[line_code_by_origin]\nAV21 = 21\n",
        encoding="utf-8",
    )
    (config / site["catalogs_file"]).write_text(
        json.dumps(
            {
                "schema_id": "quality-catalog-bundle-v1",
                "defect_categories": {"13": None, "15": "Menor", "39": "Leve", "999": "Menor"},
                "mia_labels": {"15": "Synthetic defect"},
                "zone_rules": {"1": "ZF"},
                "profiles": [
                    {
                        "id": "profile",
                        "segment_id": "wine",
                        "groups": [
                            {
                                "id": "synth",
                                "label": "Synthetic",
                                "normalized_codes": [15],
                            }
                        ],
                    }
                ],
                "model_segments": [
                    {
                        "codigo_modelo_botella": code,
                        "segmento_marble": "Wine",
                        "segmento_calidad": "wine",
                        "profile_id": "profile",
                        "tipo_cierre": None,
                        "estado_correspondencia": "CONFIRMED",
                        "estado_dar": "CONFIRMED",
                    }
                    for code in ("MODEL/1", "MODEL/2")
                ],
            }
        ),
        encoding="utf-8",
    )
    (config / site["api_env_file"]).write_text("", encoding="utf-8")
    shutil.copyfile("deployment/pipelines.example.json", config / site["pipelines_file"])
    shutil.copyfile(gold_context / "config/customer_score.json", config / site["score_file"])
    stack = render(site, ContainerPipelines(read(config / site["pipelines_file"])))
    for name in ("ingesta-live", "gold-live", "backend"):
        stack["services"][name].setdefault("environment", {})["FENIX_LIVE_T0"] = T0
    for service in stack["services"].values():
        # Compose uses the actual image built in this job instead of a registry reference.
        service.update(image=image, pull_policy="never", network_mode="none")
    del stack["services"]["backend"]["ports"]
    return stack


def smoke(image, gold_context):
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("This container test requires an isolated GitHub-hosted runner")
    with TemporaryDirectory(prefix="fenix-compose-") as directory:
        root = Path(directory)
        stack = synthetic_stack(root, image, gold_context)
        path = root / "compose.json"
        path.write_text(json.dumps(stack), encoding="utf-8")
        compose = ["docker", "compose", "-f", str(path)]
        services = stack["services"]
        active = {
            name
            for name, service in services.items()
            if "history" not in service.get("profiles", [])
        }
        if active != {"initialize", "ingesta-live", "gold-live", "backend"}:
            raise RuntimeError(f"Unexpected active services: {sorted(active)}")

        def run(*args, capture_output=False, check=True):
            return subprocess.run(
                [*compose, *args],
                check=check,
                timeout=180,
                capture_output=capture_output,
                text=True,
            )

        def once(service):
            completed = run(
                "run",
                "--rm",
                "--no-deps",
                "-T",
                service,
                *services[service]["command"],
                "--once",
                capture_output=True,
                check=False,
            )
            print(completed.stdout, end="", flush=True)
            if completed.stderr:
                print(completed.stderr, end="", flush=True)
            completed.check_returncode()
            events = [
                json.loads(line) for line in completed.stdout.splitlines() if line.startswith("{")
            ]
            if any(event.get("result", event).get("status") == "FAILED" for event in events):
                raise RuntimeError(f"{service} reported a failed family or publication")

        def probe(service, script):
            completed = run(
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--entrypoint",
                "python",
                service,
                "-c",
                script,
                capture_output=True,
                check=False,
            )
            print(completed.stdout, end="", flush=True)
            if completed.stderr:
                print(completed.stderr, end="", flush=True)
            return completed.returncode == 0, completed.stdout

        try:
            run("config", "--quiet")
            run("run", "--rm", "--no-deps", "-T", "initialize")
            recovered = False
            for _ in range(8):
                once("ingesta-live")
                recovered, _ = probe(
                    "ingesta-live",
                    dedent("""
                        from deltalake import DeltaTable
                        from pyarrow.parquet import ParquetFile

                        root = '/pipelines/live/silver/AIALA'

                        def values(table, column):
                            files = DeltaTable(root + '/' + table).file_uris()
                            result = []
                            for path in files:
                                with ParquetFile(path) as parquet:
                                    result.extend(
                                        parquet.read(columns=[column], use_threads=False)
                                        [column].to_pylist()
                                    )
                            return result

                        days = {date.day for date in values('lista_defectos', 'FECHA')}
                        productions = values('catalogo_producciones', 'id_produccion')
                        raise SystemExit(0 if days == {14, 15} and len(productions) == 2 else 1)
                    """),
                )
                if recovered:
                    break
            if not recovered:
                raise RuntimeError("Live did not rebuild synthetic history from both CSV dates")
            current_only = False
            published = False
            for _ in range(12):
                once("gold-live")
                published, output = probe(
                    "gold-live",
                    dedent(f"""
                        from pathlib import Path

                        from app.gold.publications import Snapshot

                        published = Snapshot.open(
                            Path('/pipelines/live/gold/published'), require_gold_contract=True
                        )
                        tables = {GOLD_TABLES!r}
                        for name in tables:
                            published.rows(name)
                        scores = published.rows('quality_scores')
                        productions = published.rows('productions')
                        days = sorted({{row['corte'].day for row in scores}})
                        print('SCORE_DAYS', days, 'n', len(scores), 'productions', len(productions))
                        if not scores:
                            raise SystemExit(1)
                        if days == [15]:
                            raise SystemExit(2)
                        ready = days == [14, 15] and len(productions) == 2
                        raise SystemExit(0 if ready else 1)
                    """),
                )
                if "SCORE_DAYS [15]" in output:
                    current_only = True
                if published:
                    break
            if not current_only:
                raise RuntimeError("Gold Live did not score current production before history")
            if not published:
                raise RuntimeError(
                    "Gold Live did not publish current and historical quality_scores"
                )
            maintained, _ = probe(
                "gold-live",
                dedent("""
                    from pathlib import Path

                    from app.gold.maintenance import maintain_live
                    from app.gold.publications import Snapshot

                    root = Path('/pipelines/live/gold')
                    published = Snapshot.open(root / 'published', require_gold_contract=True)
                    before = published.rows('quality_scores')
                    assert before
                    for phase in range(8):
                        maintain_live(root, seconds=10, phase=phase)
                    after = Snapshot.open(
                        root / 'published', require_gold_contract=True
                    ).rows('quality_scores')
                    days = {row['corte'].day for row in after}
                    raise SystemExit(0 if after == before and days == {14, 15} else 1)
                """),
            )
            if not maintained:
                raise RuntimeError("Gold maintenance lost published quality_scores")
            run(
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--entrypoint",
                "python",
                "backend",
                "-c",
                dedent("""
                    import json
                    import os
                    from pathlib import Path

                    from main import app
                    from app.gold.catalogs import VERSIONED_AR_SEVERITY
                    from app.gold.publications import Snapshot

                    root = Path(os.environ["APP_GOLD_ROOT"])
                    live = Snapshot.open(root, require_gold_contract=True)
                    tables = (
                        "quality_scores",
                        "score_components",
                        "calculation_bases",
                        "mia_references",
                        "productions",
                        "processing_state",
                    )
                    assert app
                    for name in tables:
                        live.rows(name)
                    scores = live.rows("quality_scores")
                    assert scores
                    days = {row["corte"].day for row in scores}
                    assert days == {14, 15}
                    expected = json.loads(
                        VERSIONED_AR_SEVERITY.read_text(encoding="utf-8")
                    )["defect_categories"]
                    configs = list((root / "configs").glob("*.json"))
                    assert len(configs) == 1
                    frozen = json.loads(configs[0].read_text(encoding="utf-8"))
                    categories = frozen["catalogs"]["defect_categories"]
                    assert {code: categories[code] for code in expected} == expected
                    assert categories["999"] == "Menor"
                """),
            )
        finally:
            run("down", "--volumes", "--remove-orphans")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument("gold_context", type=Path)
    args = parser.parse_args()
    smoke(args.image, args.gold_context)
