"""Explicit local commands: no deployment, API connection or production defaults."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from .common import IntegrityError, read_json
from .failures import PERMANENT, exit_code


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Confirmed Silver ??? Gold, isolated local validation"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze-legacy")
    freeze.add_argument("--data-root", type=Path, required=True)
    freeze.add_argument("--config-root", type=Path, required=True)
    freeze.add_argument("--output", type=Path, required=True)
    freeze.add_argument("--production", action="append", required=True)
    verify = commands.add_parser("verify-legacy")
    verify.add_argument("--reference", type=Path, required=True)
    parity = commands.add_parser("verify-mia-parity")
    parity.add_argument("--reference", type=Path, required=True)
    for name in ("build", "watch", "publish", "coverage"):
        build = commands.add_parser(name)
        build.add_argument("--settings", type=Path, required=True)
        if name == "build":
            build.add_argument("--recalculate-closed", action="append", default=[])
            build.add_argument("--reason")
            build.add_argument(
                "--cutoff", required=True, help="Local ceiling for every production, ISO format"
            )
        if name in ("publish", "watch"):
            build.add_argument(
                "--lane",
                choices=("live", "history", "all"),
                default="live",
                help="live: open hour; history: one closed hour; all: manual full build",
            )
        if name in ("publish", "coverage"):
            build.add_argument(
                "--at",
                required=True,
                help="Scheduled local wall-clock moment, ISO format; the ceiling of the attempt",
            )
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--root", type=Path, required=True)
    commands.add_parser("contracts")
    for name in ("backup", "restore"):
        maintenance = commands.add_parser(name)
        maintenance.add_argument("--source", type=Path, required=True)
        maintenance.add_argument("--destination", type=Path, required=True)
    for name in ("verify-backup", "inventory"):
        maintenance = commands.add_parser(name)
        maintenance.add_argument("--root", type=Path, required=True)
    restore_drill = commands.add_parser("restore-drill")
    restore_drill.add_argument("--root", type=Path, required=True)
    restore_drill.add_argument("--scratch", type=Path, required=True)
    archive = commands.add_parser("archive")
    archive.add_argument("--root", type=Path, required=True)
    archive.add_argument("--budget", type=int, default=32)
    archive_accredit = commands.add_parser("archive-accredit")
    archive_accredit.add_argument("--root", type=Path, required=True)
    archive_inventory = commands.add_parser("archive-inventory")
    archive_inventory.add_argument("--root", type=Path, required=True)
    compact = commands.add_parser("compact-results")
    compact.add_argument("--root", type=Path, required=True)
    compact.add_argument("--target", type=Path, required=True)
    compact.add_argument("--hours", type=int, default=8)
    compact.add_argument("--until", type=datetime.fromisoformat)
    compact.add_argument("--max-bytes", type=int, default=1_000_000_000)
    compact.add_argument("--until-complete", action="store_true")
    follow = commands.add_parser("compact-results-follow")
    follow.add_argument("--root", type=Path, required=True)
    follow.add_argument("--target", type=Path, required=True)
    follow.add_argument("--publications", type=int, default=4)
    follow.add_argument("--max-bytes", type=int, default=1_000_000_000)
    follow.add_argument("--until-caught-up", action="store_true")
    industrial = commands.add_parser("migrate-industrial")
    industrial.add_argument("--root", type=Path, required=True)
    maintain = commands.add_parser("maintain")
    maintain.add_argument("--root", type=Path, required=True)
    maintain.add_argument(
        "--keep-days",
        type=int,
        required=True,
        help="Publications younger than this stay fully readable for rollback",
    )
    release = commands.add_parser("release-space")
    release.add_argument(
        "--root",
        type=Path,
        required=True,
        help="Gold volume or its published directory. Removes obsolete Parquet only.",
    )
    release.add_argument(
        "--dry-run",
        action="store_true",
        help="Report recoverable physical bytes without deleting files.",
    )
    recovery = commands.add_parser("recover-storage")
    recovery.add_argument("--root", type=Path, required=True)
    recovery.add_argument("--offline", action="store_true", required=True)
    recovery.add_argument("--apply", action="store_true")
    recovery.add_argument("--turns", type=int, default=24)
    check = commands.add_parser("validate-gold")
    check.add_argument("--root", type=Path, required=True)
    check.add_argument("--max-rows", type=int, default=250_000)
    segments = commands.add_parser("import-segments")
    segments.add_argument("--workbook", type=Path, required=True)
    segments.add_argument("--bundle", type=Path, required=True)
    segments.add_argument("--output", type=Path, required=True)
    segments.add_argument("--common-profile")
    replay = commands.add_parser("local-replay")
    replay.add_argument("--ingestion-config", type=Path, required=True)
    replay.add_argument("--publication-root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "contracts":
            from .contracts import describe

            result = describe()
        elif args.command in {"backup", "restore", "verify-backup"}:
            from . import backup

            result = (
                backup.create(args.source, args.destination)
                if args.command == "backup"
                else backup.restore(args.source, args.destination)
                if args.command == "restore"
                else backup.verify(args.root)
            )
        elif args.command == "restore-drill":
            from .backup import drill

            result = drill(args.root, args.scratch)
        elif args.command == "archive":
            from .live_retention import migrate

            result = migrate(args.root, budget=args.budget)
        elif args.command == "archive-accredit":
            from .live_retention import accredit

            result = accredit(args.root)
        elif args.command == "archive-inventory":
            from .live_retention import inventory

            result = inventory(args.root)
        elif args.command == "compact-results":
            from .compact_results import migrate

            while True:
                result = migrate(
                    args.root,
                    args.target,
                    hours=args.hours,
                    max_bytes=args.max_bytes,
                    until=args.until,
                )
                if not args.until_complete or result["status"] != "PARTIAL":
                    break
                print(json.dumps(result, sort_keys=True), file=sys.stderr, flush=True)
        elif args.command == "compact-results-follow":
            from .compact_results import catch_up

            while True:
                result = catch_up(
                    args.root, args.target, publications=args.publications, max_bytes=args.max_bytes
                )
                if not args.until_caught_up or result["status"] != "PARTIAL":
                    break
                print(json.dumps(result, sort_keys=True), file=sys.stderr, flush=True)
        elif args.command == "migrate-industrial":
            from .industrial import migrate

            result = migrate(args.root)
        elif args.command == "maintain":
            from .maintenance import maintain

            result = maintain(args.root, keep_days=args.keep_days)
        elif args.command == "release-space":
            from .maintenance import release_space

            result = release_space(args.root, dry_run=args.dry_run)
        elif args.command == "recover-storage":
            from .offline_storage import recover

            result = recover(args.root, apply=args.apply, turns=args.turns)
        elif args.command == "inventory":
            from .publications import Snapshot

            snap = Snapshot.open(args.root, require_gold_contract=True)
            result = {"publication_id": snap.publication_id, "tables": {}}
            for ref in snap.manifest["tables"]:
                table = snap.table(ref["name"])
                files = [Path(p) for p in table.file_uris()]
                result["tables"][ref["name"]] = {
                    "delta_version": ref["delta_version"],
                    "files": len(files),
                    "bytes": sum(p.stat().st_size for p in files),
                    "partition_columns": table.metadata().partition_columns,
                }
        elif args.command == "validate-gold":
            from .contracts import CONTRACTS, contract_id, validate
            from .industrial import INDUSTRIAL, LEGACY_CONTRACT_ID, LEGACY_TABLES, industrial_id
            from .publications import Snapshot

            if not 1 <= args.max_rows <= 1_000_000:
                raise IntegrityError("Invalid explicit row budget")
            snap = Snapshot.open(args.root, require_gold_contract=True)
            identity = (snap.manifest.get("contract") or {}).get("id")
            names = (
                INDUSTRIAL
                if identity == industrial_id()
                else sorted(LEGACY_TABLES)
                if identity == LEGACY_CONTRACT_ID
                else CONTRACTS
            )
            tables = {
                name: snap.rows(name, max_rows=args.max_rows, _physical=True) for name in names
            }
            validate(tables, complete=identity == contract_id())
            result = {
                "status": "VALID",
                "publication_id": snap.publication_id,
                "contract_id": identity or contract_id(),
                "rows": {k: len(v) for k, v in tables.items()},
            }
        elif args.command == "import-segments":
            from .segments import save_import

            result = save_import(
                args.workbook,
                read_json(args.bundle),
                args.output,
                common_profile_id=args.common_profile,
            )
        elif args.command == "local-replay":
            from .local_replay import replay

            result = replay(args.ingestion_config, args.publication_root)
        elif args.command == "freeze-legacy":
            from .legacy import freeze

            result = freeze(args.data_root, args.config_root, args.output, args.production)
        elif args.command == "verify-legacy":
            from .legacy import verify

            result = verify(args.reference)
        elif args.command == "verify-mia-parity":
            from .parity import compare

            result = compare(args.reference)
            if result["status"] != "MATCH":
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
                return 2
        elif args.command == "inspect":
            from .publications import Snapshot

            snap = Snapshot.open(args.root)
            rows = snap.rows("publication_scope_status")
            result = {
                "publication_id": snap.publication_id,
                "tables": {r["name"]: r["delta_version"] for r in snap.manifest["tables"]},
                "scope_states": dict(Counter(r["estado"] for r in rows)),
                "pending_reasons": dict(
                    Counter(r["reason_code"] for r in rows if r["estado"] != "READY")
                ),
            }
        else:
            from .pipeline import run

            settings = read_json(args.settings)
            required = {
                "schema_id",
                "input_root",
                "output_root",
                "environment",
                "plant",
                "score_config",
                "catalog_bundle",
                "poll_seconds",
                "max_rows_per_source",
                "max_total_rows",
            }
            if set(settings) != required or settings["schema_id"] != "gold-settings-v1":
                raise IntegrityError("Settings must match gold-settings-v1 exactly")
            if not 1 <= settings["poll_seconds"] <= 3600:
                raise IntegrityError("Invalid poll interval")
            for name in ("max_rows_per_source", "max_total_rows"):
                if type(settings[name]) is not int or not 1 <= settings[name] <= 50_000_000:
                    raise IntegrityError("Invalid explicit row budget")

            def configured(name):
                path = Path(settings[name])
                return (
                    path.resolve()
                    if path.is_absolute()
                    else (args.settings.parent / path).resolve()
                )

            def execute(cutoff):
                return run(
                    configured("input_root"),
                    configured("output_root"),
                    bundle=read_json(configured("catalog_bundle")),
                    config=read_json(configured("score_config")),
                    cutoff=cutoff,
                    environment=settings["environment"],
                    plant=settings["plant"],
                    max_rows_per_source=settings["max_rows_per_source"],
                    max_total_rows=settings["max_total_rows"],
                    recalculate_closed_ids=getattr(args, "recalculate_closed", []),
                    recalculation_reason=getattr(args, "reason", None),
                    lane=getattr(args, "lane", "all"),
                )

            if args.command == "build":
                started = time.perf_counter()
                cutoff = datetime.fromisoformat(args.cutoff)
                if cutoff.tzinfo is not None:
                    raise IntegrityError(
                        "Use a local industrial cutoff; UTC conversion is not implicit"
                    )
                result = execute(cutoff)
                from .resources import peak_memory

                result["resources"] = {
                    "elapsed_seconds": round(time.perf_counter() - started, 3),
                    **peak_memory(),
                }
            else:
                from .schedule import attempt_cutoff, require_continuous_source

                require_continuous_source(configured("input_root"))
                if args.command == "coverage":
                    from .readiness import report

                    result = report(
                        configured("input_root"),
                        configured("output_root"),
                        attempt_cutoff(datetime.fromisoformat(args.at)),
                    )
                elif args.command == "publish" and getattr(args, "lane", "all") == "history":
                    from zoneinfo import ZoneInfo

                    from .lanes import history_yields

                    def plant_now():
                        return datetime.now(ZoneInfo("Europe/Madrid")).replace(tzinfo=None)

                    cutoff = attempt_cutoff(datetime.fromisoformat(args.at))
                    steps = []
                    result = {"status": "UNCHANGED", "lane": "history"}
                    while not history_yields(plant_now()):
                        result = execute(cutoff)
                        steps.append(result.get("status"))
                        if (
                            result.get("status") == "UNCHANGED"
                            or result.get("reason") == "LIVE_PRIORITY"
                        ):
                            break
                    result = {**result, "history_steps": steps}
                elif args.command == "publish":
                    result = execute(attempt_cutoff(datetime.fromisoformat(args.at)))
                else:
                    while True:
                        try:
                            result = execute(attempt_cutoff(datetime.now()))
                            if result["status"] != "UNCHANGED":
                                print(json.dumps(result, ensure_ascii=False), flush=True)
                        except Exception as exc:
                            print(
                                json.dumps({"status": "FAILED", "error": str(exc)}),
                                file=sys.stderr,
                                flush=True,
                            )
                        time.sleep(settings["poll_seconds"])
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, default=str))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        code = exit_code(exc)
        print(
            json.dumps(
                {
                    "status": "FAILED",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "retryable": code not in PERMANENT,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return code
