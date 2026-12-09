"""ApplicationLive must adopt the four stopped Live containers without creating volumes."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT = "fenix-aiala-independent"
SERVICES = ("gold-live", "backend", "ingesta-live", "frontend")
GOLD_VOLUME = "fenix-aiala-independent-49e948e1579c-live-gold"
EXCHANGE_VOLUME = "fenix-aiala-independent-49e948e1579c-live-exchange"
T0 = "FENIX_LIVE_T0=2026-11-24T10:20:00"


def _worker(image, mounts, compose):
    return {
        "Id": "abcdef123456",
        "Image": image,
        "Config": {
            "Env": [T0, "APP_GOLD_HISTORY_ENABLED=false", "APP_AUTH_MODE=disabled"],
            "Labels": {"com.docker.compose.project.config_files": str(compose)},
        },
        "HostConfig": {"PidsLimit": 256},
        "Mounts": mounts,
    }


def _compose():
    configuration = "/configuration"
    return {
        "name": PROJECT,
        "services": {
            "gold-live": {
                "image": "old-gold",
                "environment": {},
                "healthcheck": {"test": ["NONE"], "timeout": "1s"},
                "volumes": [
                    {
                        "type": "volume",
                        "source": "live-gold",
                        "target": "/pipelines/live/gold",
                    }
                ],
            },
            "ingesta-live": {
                "image": "old-ingesta",
                "environment": {},
                "volumes": [
                    {
                        "type": "volume",
                        "source": "live-exchange",
                        "target": "/pipelines/live/exchange",
                    }
                ],
            },
            "backend": {
                "image": "old-backend",
                "command": ["python", "-m", "backend", "--port", "8011"],
                "environment": {"APP_GOLD_HISTORY_ENABLED": "false"},
                "healthcheck": {"test": ["NONE"], "timeout": "1s"},
                "volumes": [
                    {
                        "type": "volume",
                        "source": "live-gold",
                        "target": "/gold",
                        "read_only": True,
                    },
                    {
                        "type": "bind",
                        "source": "C:/ProgramData/FenixIngesta/independent-configuration",
                        "target": configuration,
                        "read_only": True,
                    },
                ],
            },
            "frontend": {"image": "old-frontend"},
        },
        "volumes": {
            "live-gold": {"name": GOLD_VOLUME},
            "live-exchange": {"name": EXCHANGE_VOLUME},
        },
    }


@pytest.mark.skipif(not shutil.which("powershell"), reason="Uses Windows PowerShell 5.1")
@pytest.mark.parametrize("difference", [None, "foreign-volume", "missing"])
def test_application_live_accepts_four_stopped_containers(tmp_path, difference):
    script = Path("scripts/update_independent_workers.ps1").resolve()
    revision, gold = "c" * 40, "d" * 40
    digest = "ghcr.io/ikervillen/test-runner-deploy@sha256:" + "a" * 64
    old_image, new_image, frontend_image = ("sha256:" + digit * 64 for digit in "567")
    compose_path = tmp_path / "compose.json"
    compose_path.write_text(json.dumps(_compose()), encoding="utf-8")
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
    mounts = {
        "gold-live": [
            {
                "Type": "volume",
                "Name": "foreign-gold" if difference == "foreign-volume" else GOLD_VOLUME,
                "Destination": "/pipelines/live/gold",
                "RW": True,
            }
        ],
        "ingesta-live": [
            {
                "Type": "volume",
                "Name": EXCHANGE_VOLUME,
                "Destination": "/pipelines/live/exchange",
                "RW": True,
            }
        ],
        "backend": [
            {
                "Type": "volume",
                "Name": GOLD_VOLUME,
                "Destination": "/gold",
                "RW": False,
            },
            {
                "Type": "bind",
                "Source": "C:/ProgramData/FenixIngesta/independent-configuration",
                "Destination": "/configuration",
                "RW": False,
            },
        ],
        "frontend": [],
    }
    present = [
        service for service in SERVICES if not (difference == "missing" and service == "gold-live")
    ]
    containers = {
        service: {
            "old": _worker(old_image, mounts[service], compose_path),
            "new": _worker(
                frontend_image if service == "frontend" else new_image,
                mounts[service],
                compose_path,
            ),
        }
        for service in present
    }
    (tmp_path / "fixture.json").write_text(
        json.dumps(
            {
                "containers": containers,
                "old_image": old_image,
                "new_image": new_image,
                "frontend_id": frontend_image,
                "loaded": {
                    "Id": new_image,
                    "Config": {
                        "Labels": {
                            "org.opencontainers.image.revision": revision,
                            "es.fenix.ingesta.gold.revision": gold,
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    wrapper = tmp_path / "invoke.ps1"
    wrapper.write_text(
        r"""
param($Script, $FixtureRoot, $Revision, $GoldRevision, $Digest)
$ErrorActionPreference = 'Stop'
$env:FENIX_SITE = ''
$env:FENIX_DOCKER_CONTEXT = 'fixture'
$data = Get-Content -LiteralPath (Join-Path $FixtureRoot 'fixture.json') -Raw | ConvertFrom-Json
$global:started = @{}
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
    $command = $args[2]
    switch ($command) {
        'ps' {
            $label = @($args | Where-Object { $_ -like 'label=com.docker.compose.service=*' })[0]
            $service = $label -replace '^label=com.docker.compose.service=', ''
            if ($service -in @('ingesta-history', 'gold-history')) { return }
            $known = @('gold-live', 'backend', 'ingesta-live', 'frontend')
            if ($service -notin $known) { throw "Unexpected service query: $service" }
            if ($null -eq $data.containers.$service) { return }
            $running = $args -notcontains '--all'
            if ($running -and -not $global:started.ContainsKey($service)) { return }
            if (-not $running -and -not $global:started.ContainsKey($service)) {
                Write-Host "seen-stopped $service"
            }
            return $service
        }
        'inspect' {
            $service = $args[3]
            $item = if ($global:started.ContainsKey($service)) {
                $data.containers.$service.new
            } else { $data.containers.$service.old }
            ConvertTo-Json -InputObject @($item) -Depth 8 -Compress
        }
        'image' {
            if ($args[3] -eq 'load') { Write-Host 'action load'; return }
            $name = $args[4]
            if ($args -contains '--format') {
                Write-Host "inspect-image $name"
                if ($name -like 'fenix-quality:*') { return $data.frontend_id }
                if ($name -like 'old-*') { return $data.old_image }
                return $data.new_image
            }
            ConvertTo-Json -InputObject @($data.loaded) -Depth 6 -Compress
        }
        'volume' { throw "Refusing to create a volume: $args" }
        'compose' {
            if ($args -contains 'config') { Write-Host 'action config'; return }
            if ($args -contains 'ps') { return }
            $live = @('gold-live', 'backend', 'ingesta-live', 'frontend')
            $services = @($args | Where-Object { $_ -in $live })
            if ($args -contains 'up') {
                foreach ($service in $services) {
                    $global:started[$service] = $true
                    Write-Host "action up $service"
                }
                return
            }
            if ($args -contains 'stop') { Write-Host "action stop $($services -join ',')"; return }
            if ($args -contains 'run') { Write-Host 'action preflight'; return }
            throw "Unexpected compose call: $args"
        }
        default { throw "Unexpected Docker call: $args" }
    }
}
try {
    & $Script -Bundle $FixtureRoot -Revision $Revision -GoldRevision $GoldRevision `
        -Image $Digest -ApplicationLive -IncludeIngestion
} catch {
    Write-Host $_.ScriptStackTrace
    throw
}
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
        timeout=60,
    )
    output = result.stdout + result.stderr
    if difference == "missing":
        assert result.returncode != 0, output
        assert "Se esperaba un contenedor identificable para gold-live" in output
        assert "action up" not in output
        assert "action load" not in output
        return
    if difference == "foreign-volume":
        assert result.returncode != 0, output
        assert "difieren del Compose activo" in output
        assert "action up" not in output
        assert "seen-stopped gold-live" in output
        return
    assert result.returncode == 0, output
    for service in SERVICES:
        assert f"seen-stopped {service}" in output
    assert output.index("seen-stopped frontend") < output.index("action up backend")
    assert "inspect-image old-frontend" in output
    assert "action volume" not in output
    assert "Refusing to create a volume" not in output
    rollback = next(tmp_path.glob("rollback.*.json"))
    recorded = json.loads(rollback.read_text(encoding="utf-8"))
    assert recorded["t0"] == T0
    assert set(recorded["services"]) == set(SERVICES)
    assert recorded["services"]["gold-live"]["image"] == old_image
    assert "puerto publicado" in output
