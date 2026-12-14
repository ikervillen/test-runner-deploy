param([switch]$Once, [string]$Contexto, [string]$Proyecto='fenix-aiala-independent', [string]$Casos)
$ErrorActionPreference = 'Stop'
$context = $env:FENIX_DOCKER_CONTEXT
if ($env:FENIX_SITE -and (Test-Path -LiteralPath $env:FENIX_SITE -PathType Leaf)) {
    $context = (Get-Content -LiteralPath $env:FENIX_SITE -Raw | ConvertFrom-Json).docker_context
}
if ($Contexto) { $context = $Contexto }
if (!$context) { $context = 'desktop-linux' }
function Worker($service) {
    $ids = @(docker --context $context ps -q --filter "label=com.docker.compose.project=$Proyecto" --filter "label=com.docker.compose.service=$service")
    if ($LASTEXITCODE -ne 0 -or $ids.Count -ne 1) { throw "Worker Live no identificado: $service" }
    $ids[0]
}

$ingest = Worker 'ingesta-live'
$gold = Worker 'gold-live'
$api = Worker 'backend'
$front = Worker 'frontend'

$silverCheck = @'
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from ingesta_delta_lake import ar_storage
from ingesta_delta_lake.pipeline_publications import SilverSnapshot

root = Path('/pipelines/live')
status = json.loads((root / 'exchange/ar-intake.json').read_text())
ss = SilverSnapshot.open(SimpleNamespace(exchange=root / 'exchange'))
ar = ss.manifest['tables'].get('LISTA_AR', {})
with sqlite3.connect((root / 'checkpoint/intake.sqlite').as_uri() + '?mode=ro', uri=True) as db:
    pending = dict(db.execute("""
        SELECT state, count(*) FROM inputs AS i WHERE family='LISTA_AR'
        AND state IN ('CAPTURED','LOT_WAIT','WAITING_REVIEW','WAITING_RETRY','TRANSFERRED')
        AND NOT EXISTS (SELECT 1 FROM inputs AS n WHERE n.family=i.family
                        AND n.source_path=i.source_path AND n.rowid>i.rowid)
        GROUP BY state
    """))
names = ('LISTA_AR', 'SIP_DEFECTO', 'SIP_DEFECTO_STATUS', 'SIP_DEFECTO_AR')
controls = {name: ss.manifest['controls'].get(name, {}).get('hash') for name in names}
semantic_pin = ar_storage.ar_silver_pin(ss.manifest) if 'semantic_pin' in status else None
document_pin = getattr(ar_storage, 'ar_document_pin', ar_storage.ar_silver_pin)
pin_matches = (status['semantic_pin'] == semantic_pin if semantic_pin is not None
               else status['pin'] == document_pin(ss.manifest))
print(json.dumps(dict(table=ar.get('table_id'), version=ar.get('version'), controls=controls, pending=pending,
                      pending_count=sum(pending.values()), blocked=status['blocked_origins'],
                      semantic_pin=semantic_pin,
                      pin_ok=status['identity']==ss.manifest['identity'] and pin_matches)))
'@
$goldCheck = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'verify_live_ar_events.py') -Raw
$caseArgs = @()
if ($Casos) {
    $bytes = [Text.Encoding]::UTF8.GetBytes((Get-Content -LiteralPath $Casos -Raw))
    $caseArgs = @([Convert]::ToBase64String($bytes))
}

$limit = [DateTimeOffset]::UtcNow.AddMinutes(8)
$stage = 'RECOVERY_PENDING'
$liveState = 'GOLD_CYCLE_NOT_HEALTHY'
do {
    $liveOk = $false
    docker --context $context exec $gold /bin/sh /opt/app/deployment/gold_health.sh | Out-Null
    if ($LASTEXITCODE -ne 0) {
        $liveState = 'GOLD_CYCLE_NOT_HEALTHY'
        if (!$Once -and [DateTimeOffset]::UtcNow -lt $limit) { Start-Sleep -Seconds 20 }
        continue
    }
    $silver = $silverCheck | docker --context $context exec -i $ingest python -B -
    $silverOk = $LASTEXITCODE -eq 0
    $scores = $goldCheck | docker --context $context exec -i $gold python -B - @caseArgs
    $scoresOk = $LASTEXITCODE -eq 0
    if ($silverOk -and $scoresOk) {
        $s = $silver | ConvertFrom-Json
        $g = $scores | ConvertFrom-Json
        $scoreJson = docker --context $context exec $front wget -q -O - -T 5 http://127.0.0.1:8080/api/live/scores
        $liveState = 'LIVE_SCORE_CHECK_UNAVAILABLE'
        if ($LASTEXITCODE -eq 0) {
            $live = ($scoreJson -join [Environment]::NewLine) | ConvertFrom-Json
            if ($live.publication_id -cne $g.publication) {
                $liveState = 'LIVE_SCORE_PIN_MISMATCH'
            } else {
                $rows = @($live.hours | Where-Object { $_.state -eq 'closed' } | ForEach-Object { $_.results })
                $official = @{}
                foreach ($row in $rows) {
                    if ($row.result_id -and $row.state -eq 'complete' -and $null -ne $row.total_penalty) {
                        $official[$row.result_id] = [datetime]$row.cutoff
                    }
                }
                $missing = @($g.expected_official | Where-Object {
                    $_ -and (!$official.ContainsKey($_.result) -or $official[$_.result] -ne [datetime]$_.cutoff)
                })
                $liveOk = $missing.Count -eq 0
                $liveState = if (!$liveOk) { 'READY_CLOSURES_WITHOUT_OFFICIAL_SCORE' }
                    elseif ($official.Count) { 'OFFICIAL_SCORES_VISIBLE' }
                    else { 'NO_ACCREDITED_CLOSURES' }
            }
        }
        $samePin = if ($s.semantic_pin) {
            $s.semantic_pin -ceq $g.semantic_pin
        } else {
            @($s.controls.PSObject.Properties | Where-Object {
                !$_.Value -or $_.Value -cne $g.controls.($_.Name)
            }).Count -eq 0
        }
        if ($liveOk -and $s.pin_ok -and $s.pending_count -eq 0 -and @($s.blocked).Count -eq 0 -and
            $s.table -eq $g.table -and $s.version -eq $g.version -and
            $g.gold_controls_verified -and $samePin) {
            if ($g.reference_checks_ok) { $stage = 'REFERENCE_CASES_VERIFIED'; break }
            if (!$Casos) { break }
        }
    }
    if (!$Once -and [DateTimeOffset]::UtcNow -lt $limit) { Start-Sleep -Seconds 20 }
} while (!$Once -and [DateTimeOffset]::UtcNow -lt $limit)
Write-Output "AR verification: $stage"
Write-Output "Silver: $silver"
if ($g -and $g.PSObject.Properties['expected_official']) {
    $g.PSObject.Properties.Remove('expected_official')
    $scores = $g | ConvertTo-Json -Compress -Depth 20
}
Write-Output "Gold: $scores"
docker --context $context inspect $ingest $gold $api $front --format '{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}} {{.RestartCount}}'
Write-Output "Live scores: $liveState missing=$(@($missing | Where-Object { $_ }).Count)"
if (!$liveOk) { throw "Gold Live verification failed: $liveState." }
if (!$silverOk -or !$scoresOk) { throw 'No se pudo completar la verificacion operativa AR.' }
