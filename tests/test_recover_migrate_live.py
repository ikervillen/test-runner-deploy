from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "scripts" / "recover_migrate_live.ps1").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github" / "workflows" / "recover-migrate-deploy-live.yml").read_text(
    encoding="utf-8"
)


def test_preflight_accepts_restored_beabec9_without_dropping_integrity_gates():
    assert "beabec97931250f0b0689920f216ab2ddf58c6bf" in SCRIPT
    assert "3a116f0a9ec888fb66afd44428865d93475c2f13" in SCRIPT
    assert "04ecef220d2798a84acc84cf0e51c8a9c38ac10e" in SCRIPT
    assert "04ecef220d2798a84acc84cf0e51c8a9c38ac10e" in WORKFLOW
    assert "cdd420b14962c1f865185560262da5a37beae2b1" not in SCRIPT
    assert "5GB" in SCRIPT
    assert "recover-storage" in SCRIPT
    assert "T0 mismatch" in SCRIPT
    assert "Mount mismatch" in SCRIPT
    assert "Gold dependency lock differs from the restored image" in SCRIPT
    assert "Industrial contract accreditation failed" in SCRIPT
    assert "workflow_dispatch" in WORKFLOW
    assert "recover_migrate_live.ps1" in WORKFLOW
    assert "VerifyLiveAr" not in WORKFLOW


def test_recovery_guards_the_writable_phase_and_reserves_rollout_time():
    assert "timeout-minutes: 300" in WORKFLOW
    assert "AddMinutes(195)" in SCRIPT
    assert "$Reserve = 5GB" in SCRIPT
    assert "$estimate" not in SCRIPT and "$imageBudget" not in SCRIPT
    assert "EXPANDED_BYTES" not in WORKFLOW and "COMPRESSED_BYTES" not in WORKFLOW
    assert "WaitOne(500)" in SCRIPT
    assert "AvailableFreeSpace -le $Reserve" in SCRIPT
    assert "stop --time $site.drain_seconds $name" in SCRIPT
    assert "VERIFIED: 6 industrial tables, 0 pending legacy directories" in SCRIPT
    assert WORKFLOW.index("$free -le 5GB") < WORKFLOW.index("pattern: live-image-*")
    assert WORKFLOW.index("./scripts/recover_migrate_live.ps1") < WORKFLOW.index(
        "./scripts/update_independent_workers.ps1 -GuardWindowsDisk"
    )
