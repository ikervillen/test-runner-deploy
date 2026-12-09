"""Exercise ApplicationOnly on Windows PowerShell with Docker inspect fixtures."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("powershell"), reason="Uses Windows PowerShell 5.1")
@pytest.mark.parametrize(
    "difference", [None, "desktop-alias", "image", "t0", "volume", "bind", "drive", "writable"]
)
def test_application_only_accredits_effective_mount_identity_and_rolls_back(tmp_path, difference):
    script = Path("scripts/update_independent_workers.ps1").resolve()
    project = "fenix-aiala-independent"
    revision, gold = "a" * 40, "b" * 40
    digest = "ghcr.io/ikervillen/test-runner-deploy@sha256:" + "1" * 64
    old_image, new_image, frontend_image = ("sha256:" + digit * 64 for digit in "234")
    t0 = "FENIX_LIVE_T0=2026-11-24T10:20:00"
    volume = "fenix-gold-current"
    config_path = "Users/rdtiv001/AppData/Local/FenixIngesta/independent/87ede4b"
    bind_host = f"C:/{config_path}"
    bind_desktop = f"/run/desktop/mnt/host/c/{config_path}"
    compose = tmp_path / "compose.json"
    compose.write_text(
        json.dumps(
            {
                "name": project,
                "services": {
                    "frontend": {"image": "old-frontend", "ports": ["127.0.0.1:8011:8080"]},
                    "backend": {
                        "image": "old-backend",
                        "volumes": [{"type": "volume", "source": "live-gold", "target": "/gold"}],
                    },
                },
                "volumes": {"live-gold": {"name": volume, "external": True}},
            }
        ),
        encoding="utf-8",
    )
    archive = tmp_path / "image.tar.gz"
    archive.write_bytes(b"synthetic-image")
    (tmp_path / "image.json").write_text(
        json.dumps(
            {
                "registry_ref": digest,
                "local_tag": f"fenix-independent:sha-{revision}",
                "image_id": new_image,
                "frontend_id": frontend_image,
                "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )

    def container(image, mounts, env):
        return {
            "Image": image,
            "Config": {
                "Env": [*env, "APP_GOLD_HISTORY_ENABLED=false"],
                "Labels": {"com.docker.compose.project.config_files": str(compose)},
            },
            "Mounts": mounts,
        }

    old_mounts = [
        {
            "Type": "volume",
            "Name": volume,
            "Source": "/driver/old/data",
            "Destination": "/gold",
            "RW": False,
        },
        {"Type": "bind", "Source": bind_host, "Destination": "/configuration", "RW": False},
    ]
    new_mounts = [
        {
            **old_mounts[0],
            "Source": "/driver/new/data",
            "Name": "foreign-volume" if difference == "volume" else volume,
            "RW": difference == "writable",
        },
        {
            **old_mounts[1],
            "Source": {
                "desktop-alias": bind_desktop,
                "bind": f"{bind_desktop}-other",
                "drive": f"/run/desktop/mnt/host/d/{config_path}",
            }.get(difference, bind_host),
        },
    ]
    (tmp_path / "fixture.json").write_text(
        json.dumps(
            {
                "old_backend": container(old_image, old_mounts, [t0]),
                "new_backend": container(
                    "unexpected-image" if difference == "image" else new_image,
                    new_mounts[::-1],
                    [t0 + "1" if difference == "t0" else t0],
                ),
                "old_frontend": container(old_image, [], []),
                "new_frontend": container(frontend_image, [], []),
                "image": {
                    "Id": new_image,
                    "Config": {
                        "Labels": {
                            "org.opencontainers.image.revision": revision,
                            "es.fenix.ingesta.gold.revision": gold,
                        }
                    },
                },
                "frontend_id": frontend_image,
            }
        ),
        encoding="utf-8",
    )
    wrapper = tmp_path / "invoke.ps1"
    wrapper.write_text(
        """
param($Script, $FixtureRoot, $Revision, $GoldRevision, $Digest)
$ErrorActionPreference = 'Stop'
$env:FENIX_SITE = Join-Path $FixtureRoot 'site.json'
'{"docker_context":"fixture","frontend_bind_address":"127.0.0.1","drain_seconds":10}' |
    Set-Content -LiteralPath $env:FENIX_SITE
$data = Get-Content -LiteralPath (Join-Path $FixtureRoot 'fixture.json') -Raw | ConvertFrom-Json
$script:backendUpdated = $false
$script:frontendUpdated = $false
function Get-FileHash($LiteralPath, $Algorithm) {
    if ($Algorithm -ne 'SHA256') { throw 'Unexpected algorithm' }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        @{ Hash = [BitConverter]::ToString($sha.ComputeHash(
            [IO.File]::ReadAllBytes($LiteralPath))).Replace('-', '') }
    } finally { $sha.Dispose() }
}
function docker {
    $global:LASTEXITCODE = 0
    switch ($args[2]) {
        'ps' {
            if ($args -contains 'label=com.docker.compose.service=backend') { 'backend' }
            elseif ($args -contains 'label=com.docker.compose.service=frontend') { 'frontend' }
            else { throw "Non-application service queried: $args" }
        }
        'inspect' {
            $item = switch ($args[3]) {
                'backend' {
                    if ($script:backendUpdated) { $data.new_backend } else { $data.old_backend }
                }
                'frontend' {
                    if ($script:frontendUpdated) { $data.new_frontend } else { $data.old_frontend }
                }
                default { throw "Unexpected inspect: $args" }
            }
            ConvertTo-Json -InputObject @($item) -Depth 10 -Compress
        }
        'image' {
            if ($args[3] -eq 'load') { return }
            if ($args[4] -like 'old-*') { $data.old_backend.Image }
            elseif ($args[4] -like 'fenix-quality:*') { $data.frontend_id }
            else { ConvertTo-Json -InputObject @($data.image) -Depth 10 -Compress }
        }
        'compose' {
            if ($args -contains 'config') { return }
            $service = $args[-1]
            $rollback = $args[6] -like '*compose.json'
            $mode = if ($rollback) { 'rollback' } else { 'update' }
            Write-Host "fixture $mode $service"
            if ($service -eq 'backend') { $script:backendUpdated = -not $rollback }
            elseif ($service -eq 'frontend') { $script:frontendUpdated = -not $rollback }
            else { throw "Unexpected service: $args" }
        }
        default { throw "Unexpected Docker call: $args" }
    }
}
& $Script -Bundle $FixtureRoot -Revision $Revision -GoldRevision $GoldRevision `
    -Image $Digest -ApplicationOnly
""",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(wrapper),
            str(script),
            str(tmp_path),
            revision,
            gold,
            digest,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if difference in (None, "desktop-alias"):
        assert result.returncode == 0, result.stdout + result.stderr
        assert "fixture update frontend" in result.stdout
        assert "127.0.0.1:8011:8080" in result.stdout
        assert "fixture rollback" not in result.stdout
    else:
        assert result.returncode != 0
        assert "fixture update frontend" not in result.stdout
        assert "Backend mounts" in result.stdout, result.stdout + result.stderr
        assert result.stdout.index("Backend mounts") < result.stdout.index(
            "fixture rollback backend"
        )
        assert "Backend image expected=" in result.stdout
        assert "Backend T0 expected=" in result.stdout
