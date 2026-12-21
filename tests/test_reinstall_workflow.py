"""The clean reinstall workflow must rebuild from original CSVs on the validated Live stack."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/reinstall-fenix-clean.yml").read_text(encoding="utf-8")
VALIDATION = (ROOT / ".github/workflows/independent.yml").read_text(encoding="utf-8")
SHA = re.compile(r"^[0-9a-f]{40}$")


def _env_pin(text, name):
    match = re.search(rf"^\s*{name}:\s*([0-9a-f]{{40}})\s*$", text, re.MULTILINE)
    assert match, f"missing {name}"
    return match.group(1)


def test_reinstall_is_manual_and_builds_the_dispatched_develop_revision():
    assert re.search(r"^on:\s*\n\s*workflow_dispatch:\s*$", WORKFLOW, re.MULTILINE)
    assert "push:" not in WORKFLOW.split("jobs:", 1)[0]
    assert "950bcbc59b4d761f5f19c1d583b60f98d7b2f671" not in WORKFLOW
    assert "APPROVED_REVISION" not in WORKFLOW
    assert "github.sha" in WORKFLOW
    assert "REVISION=$GITHUB_SHA" in WORKFLOW or "REVISION=${{ github.sha }}" in WORKFLOW
    assert (
        "fenix-independent:sha-$GITHUB_SHA" in WORKFLOW
        or "fenix-independent:sha-${{ github.sha }}" in WORKFLOW
    )


def test_gold_and_frontend_pins_match_the_validated_independent_workflow():
    for name in ("GOLD_CONTEXT_COMMIT", "GOLD_SOURCE_COMMIT", "FRONTEND_CONTEXT_COMMIT"):
        pin = _env_pin(WORKFLOW, name)
        assert SHA.fullmatch(pin)
        assert pin == _env_pin(VALIDATION, name)


def test_reinstall_keeps_csv_integrity_and_the_server_delta_gate_before_any_delete():
    csv = WORKFLOW.index("Hay CSV originales ilegibles")
    delta = WORKFLOW.index("La prueba Delta de la imagen nueva ha fallado")
    delete = WORKFLOW.index("volume rm")
    assert csv < delta < delete
    assert "C:\\DataSharing\\Fenix" in WORKFLOW
    assert "C:\\DataSharing\\Fenix-Recovery" in WORKFLOW
    assert "DELTA_ROUNDTRIP_OK" in WORKFLOW
    assert "No se ha borrado ningun almacen" in WORKFLOW


def test_reinstall_rebuilds_history_from_live_without_independent_history_workers():
    assert "with_history=True" not in WORKFLOW
    assert "--profile history" not in WORKFLOW
    assert 'FENIX_HISTORY_ENABLED"] = "1"' not in WORKFLOW
    assert 'APP_GOLD_HISTORY_ENABLED"] = "true"' not in WORKFLOW
    started = WORKFLOW.split("foreach ($service", 1)[-1]
    assert "ingesta-history" not in started
    assert "gold-history" not in started
    assert "render(site, pipelines)" in WORKFLOW
    assert "FENIX_HISTORY_ENABLED -cne '0'" in WORKFLOW
    assert "FENIX_LIVE_T0" in WORKFLOW
    assert "CSV originales" in WORKFLOW and "T0" in WORKFLOW
    assert "Floor($clock.TimeOfDay.TotalMinutes / 10) + 1" not in WORKFLOW
    assert "Get-CsvClock" in WORKFLOW


def test_reinstall_keeps_existing_maintenance_without_scheduled_tasks_or_new_services():
    assert "schtasks" not in WORKFLOW.lower()
    assert "c-reserve.ps1" not in WORKFLOW
    assert "Fenix-C-Reserve" not in WORKFLOW
    assert "maintain" in WORKFLOW.lower() or "mantenimiento" in WORKFLOW.lower()
    assert "FENIX_RELEASE" in WORKFLOW
    assert "5GB" in WORKFLOW
    assert "10GB" not in WORKFLOW
    assert "5 GiB" in WORKFLOW


def test_reinstall_requires_real_bronze_silver_and_gold_progress():
    assert "live_bronze_files" in WORKFLOW
    assert "live_silver" in WORKFLOW
    assert "live_gold" in WORKFLOW
    assert "history_bronze_files" not in WORKFLOW
    assert "history_silver" not in WORKFLOW
    progress = WORKFLOW[WORKFLOW.index("live_bronze_files") :]
    assert "live_gold" in progress
    assert "Bronze y Silver" not in WORKFLOW or "Gold" in WORKFLOW
