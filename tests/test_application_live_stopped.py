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
@pytest.mark.parametrize(
    "difference",
    [
        None,
        "foreign-volume",
        "missing",
        "no-site",
        "no-binding",
        "firewall",
        "ingestion-unhealthy",
        "corporate-lan",
        "corporate-ip-missing",
        "frontend-unhealthy",
        "frontend-wrong-binding",
        "recovery",
        "recovery-preflight-failed",
        "recovery-frontend-failed",
        "foreign-writer",
        "recovery-wrong-epoch",
        "cleanup-complete",
        "cleanup-paused",
    ],
)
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
    if difference in {"cleanup-complete", "cleanup-paused"}:
        mounts["ingesta-live"].append(
            {
                "Type": "bind",
                "Source": "D:/Checkpoint",
                "Destination": "/pipelines/live/checkpoint",
                "RW": True,
            }
        )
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
    for service, versions in containers.items():
        for container in versions.values():
            container.update(Id=f"abcdef123456-{service}", Name=f"/{service}")
    recovery = None
    if difference in {
        "recovery",
        "recovery-preflight-failed",
        "recovery-frontend-failed",
        "foreign-writer",
        "recovery-wrong-epoch",
    }:
        recovery = _worker(old_image, mounts["gold-live"], compose_path)
        recovery.update(
            Id="temporary-gold",
            Name="/foreign-writer"
            if difference == "foreign-writer"
            else "/fenix-gold-live-recovery",
        )
        recovery["HostConfig"]["RestartPolicy"] = {"Name": "always", "MaximumRetryCount": 0}
        if difference == "recovery-wrong-epoch":
            recovery["Config"]["Env"] = ["FENIX_LIVE_T0=2000-01-01T00:00:00"]
    (tmp_path / "fixture.json").write_text(
        json.dumps(
            {
                "containers": containers,
                "recovery": recovery,
                "scenario": difference,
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
$data = Get-Content -LiteralPath (Join-Path $FixtureRoot 'fixture.json') -Raw | ConvertFrom-Json
$env:FENIX_SITE = Join-Path $FixtureRoot 'site.json'
$env:FENIX_DOCKER_CONTEXT = 'fixture'
$site = @{
    docker_context='fixture'; drain_seconds=10
    frontend_bind_address='192.168.10.37'; frontend_remote_subnet='192.168.10.0/24'
}
if ($data.scenario -eq 'no-binding') { $site.Remove('frontend_bind_address') }
if ($data.scenario -like 'corporate-*') {
    $site.Remove('frontend_bind_address')
    $site.Remove('frontend_remote_subnet')
}
if ($data.scenario -ne 'no-site') {
    $site | ConvertTo-Json | Set-Content -LiteralPath $env:FENIX_SITE
}
$global:started = @{}
function Get-NetIPAddress {
    if ($data.scenario -eq 'corporate-ip-missing') { throw 'IP not assigned' }
    @{ InterfaceIndex=7 }
}
function Get-NetConnectionProfile { @{ NetworkCategory='Private' } }
function Get-NetFirewallProfile {
    if ($data.scenario -like 'corporate-*') { throw 'MpsSvc disabled: error 1753' }
    @{ Enabled='True'; DefaultInboundAction='Block' }
}
function Get-NetFirewallRule {
    @{ Enabled='True'; Direction='Inbound'; Action='Allow'; Profile='Private' }
}
function Get-NetFirewallPortFilter { @{ Protocol='TCP'; LocalPort='8011' } }
function Get-NetFirewallAddressFilter {
    $remote = if ($data.scenario -eq 'firewall') { 'Any' } else { '192.168.10.0/24' }
    @{ LocalAddress='192.168.10.37'; RemoteAddress=$remote }
}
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
            if (@($args | Where-Object { $_ -like 'volume=*' }).Count) {
                if ($global:recoveryRunning) { Write-Output 'temporary-gold' }
                foreach ($service in @('backend', 'gold-live')) {
                    if ($global:started.ContainsKey($service)) {
                        Write-Output "abcdef123456-$service"
                    }
                }
                return
            }
            $label = @($args | Where-Object { $_ -like 'label=com.docker.compose.service=*' })[0]
            $service = $label -replace '^label=com.docker.compose.service=', ''
            if ($service -in @('ingesta-history', 'gold-history')) { return }
            $known = @('gold-live', 'backend', 'ingesta-live', 'frontend')
            if ($service -notin $known) { throw "Unexpected service query: $service" }
            if ($null -eq $data.containers.$service) { return }
            $running = $args -notcontains '--all' -and $args -notcontains '-aq'
            if ($running -and -not $global:started.ContainsKey($service)) { return }
            if (-not $running -and -not $global:started.ContainsKey($service)) {
                Write-Host "seen-stopped $service"
            }
            return $service
        }
        'inspect' {
            $service = $args[3] -replace '^abcdef123456-', ''
            if ($service -ceq 'temporary-gold') {
                ConvertTo-Json -InputObject @($data.recovery) -Depth 8 -Compress
                return
            }
            $item = if ($global:started.ContainsKey($service)) {
                $data.containers.$service.new
            } else { $data.containers.$service.old }
            if ($data.scenario -like 'cleanup-*') {
                $item | Add-Member State @{Running=$false;Status='exited'} -Force
            }
            if ($service -eq 'frontend' -and $global:started.ContainsKey($service)) {
                $ip = if ($data.scenario -eq 'frontend-wrong-binding') {
                    '127.0.0.1'
                } else { '192.168.10.37' }
                $bindings = @{ '8080/tcp' = @(@{ HostIp=$ip; HostPort='8011' }) }
                $item.HostConfig | Add-Member PortBindings $bindings -Force
            }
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
        'update' {
            if ($args[-1] -cne 'temporary-gold') { throw "Unexpected update: $args" }
            Write-Host "action update $($args[3])"
            return
        }
        'stop' {
            if ($args[-1] -cne 'temporary-gold') { throw "Unexpected stop: $args" }
            $global:recoveryRunning = $false
            Write-Host 'action stop recovery'
            return
        }
        'start' {
            if ($args[-1] -cne 'temporary-gold' -or $global:started.ContainsKey('gold-live')) {
                throw 'Unexpected recovery start'
            }
            $global:recoveryRunning = $true
            Write-Host 'action start recovery'
            return
        }
        'volume' {
            if ($args[3] -eq 'inspect' -and $data.scenario -like 'cleanup-*') { return }
            throw "Refusing to create a volume: $args"
        }
        'run' {
            if ($global:started.Count -or $args -notcontains $data.new_image -or
                $args -notcontains 'app.gold.technical_cleanup' -or $args -notcontains '--apply') {
                throw 'Expected offline cleanup with verified image'
            }
            Write-Host 'action cleanup'
            @{mode='apply';status=$data.scenario.Substring(8)} | ConvertTo-Json -Compress
            return
        }
        'compose' {
            if ($args -contains 'config') { Write-Host 'action config'; return }
            if ($args -contains 'ps') { return }
            $live = @('gold-live', 'backend', 'ingesta-live', 'frontend')
            $services = @($args | Where-Object { $_ -in $live })
            if ($args -contains 'up') {
                if ($services -contains 'gold-live' -and $global:recoveryRunning) {
                    throw 'Two Gold writers would start'
                }
                if ($services -contains 'ingesta-live' -and $args -notcontains '--wait') {
                    if ($data.scenario -ne 'ingestion-unhealthy') {
                        throw 'Ingesta must become healthy before Gold starts'
                    }
                }
                if ($services -contains 'ingesta-live' -and $args -contains '--wait' -and
                    $data.scenario -eq 'ingestion-unhealthy') {
                    Write-Host 'fixture ingesta unhealthy'
                    $global:LASTEXITCODE = 1
                    return
                }
                $frontendFailures = @('frontend-unhealthy', 'recovery-frontend-failed')
                if ($services -contains 'frontend' -and $data.scenario -in $frontendFailures) {
                    $global:LASTEXITCODE = 1
                    return
                }
                foreach ($service in $services) {
                    $global:started[$service] = $true
                    Write-Host "action up $service"
                }
                return
            }
            if ($args -contains 'stop') {
                foreach ($service in $services) { $global:started.Remove($service) }
                Write-Host "action stop $($services -join ',')"
                return
            }
            if ($args -contains 'run') {
                if ($global:recoveryRunning) {
                    throw 'Preflight ran with an active recovery writer'
                }
                Write-Host 'action preflight'
                if ($data.scenario -eq 'recovery-preflight-failed') { $global:LASTEXITCODE = 1 }
                return
            }
            throw "Unexpected compose call: $args"
        }
        default { throw "Unexpected Docker call: $args" }
    }
}
$global:recoveryRunning = $null -ne $data.recovery
try {
    $corporateLan = $data.scenario -like 'corporate-*'
    & $Script -Bundle $FixtureRoot -Revision $Revision -GoldRevision $GoldRevision `
        -Image $Digest -ApplicationLive -IncludeIngestion -CorporateLan:$corporateLan `
        -CleanupBeforeLive:($data.scenario -like 'cleanup-*')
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
    if difference in {"cleanup-complete", "cleanup-paused"}:
        assert "action cleanup" in output, output
        assert output.index("action load") < output.index("action cleanup")
        if difference == "cleanup-paused":
            assert result.returncode != 0 and "action up" not in output
            return
        assert result.returncode == 0, output
        for service in SERVICES:
            assert output.index("action cleanup") < output.index(f"action up {service}")
        return
    if difference in {"foreign-writer", "recovery-wrong-epoch"}:
        assert result.returncode != 0, output
        assert "Escritor Gold no acreditado" in output
        assert "action up" not in output and "action stop recovery" not in output
        return
    if difference == "recovery-frontend-failed":
        assert result.returncode != 0, output
        assert output.index("action up gold-live") < output.rindex("action stop gold-live")
        assert output.rindex("action stop gold-live") < output.index("action start recovery")
        return
    if difference == "recovery-preflight-failed":
        assert result.returncode != 0, output
        assert "action up gold-live" not in output
        assert output.index("action stop recovery") < output.index("action preflight")
        assert output.index("action preflight") < output.index("action update --restart=always")
        assert output.index("action update --restart=always") < output.index(
            "action start recovery"
        )
        return
    if difference == "recovery":
        assert output.index("action update --restart=no") < output.index("action stop recovery")
        assert output.index("action stop recovery") < output.index("action preflight")
        assert output.index("action preflight") < output.index("action up gold-live")
        assert "action start recovery" not in output
    if difference == "ingestion-unhealthy":
        assert result.returncode != 0, output
        assert "fixture ingesta unhealthy" in output
        assert "Se conserva el lector compatible" not in output
        recorded = json.loads(next(tmp_path.glob("rollback.*.json")).read_text(encoding="utf-8"))
        assert not recorded["writer_activation_attempted"]
        return
    frontend_errors = {
        "no-site": "FENIX_SITE debe apuntar",
        "no-binding": "frontend_bind_address",
        "firewall": "El firewall efectivo",
        "corporate-ip-missing": "IP not assigned",
        "frontend-unhealthy": "Docker",
        "frontend-wrong-binding": "binding autorizado",
    }
    if difference in frontend_errors:
        assert result.returncode != 0, output
        assert frontend_errors[difference] in output
        assert "action up ingesta-live" in output
        assert "action up gold-live" in output
        assert ("action up frontend" in output) == (difference == "frontend-wrong-binding")
        assert output.count("action up backend") == 1
        assert output.count("action up ingesta-live") == 1
        assert output.count("action up gold-live") == 1
        return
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
    assert output.index("action up gold-live") < output.index("seen-stopped frontend")
    assert "inspect-image old-frontend" in output
    assert "action volume" not in output
    assert "Refusing to create a volume" not in output
    rollback = next(tmp_path.glob("rollback.*.json"))
    recorded = json.loads(rollback.read_text(encoding="utf-8"))
    assert recorded["t0"] == T0
    assert set(recorded["services"]) == set(SERVICES)
    assert recorded["services"]["gold-live"]["image"] == old_image
    candidate = json.loads(next(tmp_path.glob("frontend.*.json")).read_text(encoding="utf-8"))
    assert candidate["services"]["frontend"]["ports"] == ["192.168.10.37:8011:8080"]
    environment = candidate["services"]["ingesta-live"]["environment"]
    assert environment["FENIX_RELEASE"] == "off"
    assert environment["FENIX_HISTORY_ENABLED"] == "0"
    assert "192.168.10.37:8011:8080" in output
