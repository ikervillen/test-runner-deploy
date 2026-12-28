"""Small independent workloads for the rolling collector and deployment mounts."""

import os
import shutil
import subprocess
from pathlib import Path
from time import time

import pytest

from ingesta_delta_lake.common import digest
from ingesta_delta_lake.pipeline_lots import _commit_pointer, maintain_lots, pin_reader
from ingesta_delta_lake.pipeline_publications import immutable_json


def test_collector_outpaces_continuous_publications_preserving_recent_and_reader(tmp_path):
    root = tmp_path / "lots"
    records = root / "records"
    records.mkdir(parents=True)
    before = time() - 86400

    def publish(i, *, young=False):
        data = {"lot_id": digest(i)}
        key = digest(data)
        path = records / f"{key}.json"
        immutable_json(path, data)
        doc = {"schema_id": "fenix-lots-v1", "lots": [{"hash": key}]}
        identity = digest(doc)
        head = root / f"{identity}.json"
        immutable_json(head, doc)
        _commit_pointer(root, identity)
        for obj in (path,) if young else (path, head):
            os.utime(obj, (before - 100, before - 100))
        return identity, path

    pinned, held = publish(0)
    _, recent = publish(1, young=True)
    backlog = [publish(i)[1] for i in range(2, 82)]
    plan = {}
    with pin_reader(root, pinned):
        for index in range(82, 122):
            _, current = publish(index)
            maintain_lots(root, plan, before=before, limit=16, check=lambda: True)
            assert all(p.exists() for p in (current, held, recent))
    assert not any(p.exists() for p in backlog)
    assert len(list(records.glob("*.json"))) < 10


@pytest.mark.skipif(not shutil.which("powershell"), reason="Uses Windows PowerShell")
def test_preserve_actual_ntfs_binds_without_creating_directories():
    source = Path("scripts/update_independent_workers.ps1").read_text(encoding="utf-8")
    helpers = source[
        source.index("function Test-FenixTechnicalTarget") : source.index(
            "function Assert-ApplicationBackend"
        )
    ]
    subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$ErrorActionPreference='Stop'\n"
            + helpers
            + r"""
foreach ($case in @(
    @{Service='gold-live'; Store='gold/published/evidence'; Write=$true},
    @{Service='backend'; Store='gold/published/evidence'; Write=$false},
    @{Service='ingesta-live'; Store='exchange'; Write=$true},
    @{Service='gold-live'; Store='exchange'; Write=$false}
)) {
    $target = "/pipelines/live/$($case.Store)"
    $path = "Fenix Data/$($case.Store)"
    $before = [pscustomobject]@{ Mounts=@([pscustomobject]@{
        Type='bind';Destination=$target;RW=$case.Write;Source="/run/desktop/mnt/host/d/$path"
    }) }
    $compose = [pscustomobject]@{volumes=@()}
    if ($case.Store -eq 'exchange') {
        $compose.volumes = @([pscustomobject]@{type='volume';source='live-exchange';target=$target})
    }
    Copy-FenixTechnicalBinds $before $compose $case.Service
    $bind = $compose.volumes[0]
    if ($compose.volumes.Count -ne 1 -or $bind.source -cne "D:/$path" -or
        $bind.bind.create_host_path -ne $false) { throw "Bind lost for $target" }
    $after = [pscustomobject]@{ Mounts=@([pscustomobject]@{
        Type=$bind.type;Destination=$bind.target;RW=(-not $bind.read_only);Source=$bind.source
    }) }
    Assert-FenixTechnicalBinds $before $after
}
$worker=[pscustomobject]@{ Mounts=@([pscustomobject]@{
    Type='bind';Destination='/pipelines/live/gold/inputs';RW=$true
    Source='/run/desktop/mnt/host/c/Fenix Data/inputs'
}) }
$definition=[pscustomobject]@{volumes=@()}
Copy-FenixTechnicalBinds $worker $definition 'gold-live'
Copy-FenixTechnicalBinds $worker $definition 'gold-live'
$item=$definition.volumes[0]
if ($definition.volumes.Count -ne 1 -or $item.source -cne 'C:/Fenix Data/inputs' -or
    $item.bind.create_host_path -ne $false -or $item.read_only) { throw 'Incorrect bind' }
$worker.Mounts[0].Source='C:\Fenix Data\inputs'
Copy-FenixTechnicalBinds $worker $definition 'gold-live'
$worker.Mounts[0].Source='C:\Wrong'
try { Copy-FenixTechnicalBinds $worker $definition 'gold-live' } catch { exit 0 }
throw 'Accepted changed source'
""",
        ],
        check=True,
    )


def test_intermediate_publication_pins_old_record_between_batches(tmp_path):
    root = tmp_path / "lots"
    records = root / "records"
    records.mkdir(parents=True)
    before = time() - 86400
    data = {"lot_id": digest("shared")}
    key = digest(data)
    old = records / f"{key}.json"
    immutable_json(old, data)
    os.utime(old, (before - 10, before - 10))

    def publish(i, lots):
        doc = {"schema_id": "fenix-lots-v1", "generation": i, "lots": lots}
        identity = digest(doc)
        immutable_json(root / f"{identity}.json", doc)
        _commit_pointer(root, identity)

    publish(0, [])
    plan = {}

    def pause_at_records():
        return plan.get("folder") != 1

    maintain_lots(root, plan, before=before, limit=32, check=pause_at_records)
    assert plan["folder"] == 1
    publish(1, [{"hash": key}])
    publish(2, [])
    publish(3, [])
    maintain_lots(root, plan, before=before, limit=32, check=lambda: True)
    assert not plan
    assert old.is_file()


def test_resume_inventory_without_listing_twice(tmp_path, monkeypatch):
    from ingesta_delta_lake.technical_files import FileQueue

    for name in ("current.json", "one.json", "two.json"):
        (tmp_path / name).write_bytes(b"{}")
    queue = FileQueue(tmp_path)
    ticks = iter([True, False])
    assert not queue.prepare(lambda: next(ticks))
    assert queue.progress()["total_files"] is None
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", lambda _: pytest.fail("directory reopened"))
        assert queue.prepare(lambda: True)
    assert queue.progress()["total_files"] == 2
    first = queue.take()
    assert queue.progress()["percent"] == 50
    assert {first.name, queue.take().name} == {"one.json", "two.json"}
    assert queue.progress()["eta_seconds"] == 0
    assert queue.take() is None


def test_unsupported_ntfs_link_never_overwrites_a_winner(tmp_path, monkeypatch):
    import errno

    from ingesta_delta_lake.association_cas import install_immutable

    def denied(*args):
        raise OSError(errno.ENOTSUP, "links not supported")

    monkeypatch.setattr(os, "link", denied)
    dst = tmp_path / "ref"
    tmp = tmp_path / "tmp"
    tmp.write_bytes(b"first")
    install_immutable(tmp, dst)
    tmp.write_bytes(b"second")
    with pytest.raises(FileExistsError):
        install_immutable(tmp, dst)
    assert dst.read_bytes() == b"first"


@pytest.mark.skipif(not shutil.which("powershell"), reason="Uses Windows PowerShell")
def test_offline_tool_previews_with_readonly_real_mounts_before_apply():
    # A PowerShell function shadows the native executable throughout the child scope.
    command = r"""
$ErrorActionPreference='Stop'
$global:LASTEXITCODE=0
$global:runs=0
function docker {
    switch ($args[2]) {
        'ps' { return ($args[-1] -split '=')[-1] }
        'inspect' {
            $stores = if ($args[3] -eq 'gold-live') { 'gold' } else { @('checkpoint','exchange') }
            $mounts = @(foreach ($store in $stores) {
                @{ Destination="/pipelines/live/$store"; Type='volume'
                    RW=$true; Name="actual-$store" }
            })
            if ($args[3] -eq 'gold-live') {
                $mounts += @{Destination='/pipelines/live/gold/inputs'; Type='bind'; RW=$true
                    Source='/run/desktop/mnt/host/d/Fenix Data/inputs'}
            }
            return ConvertTo-Json -Depth 6 -InputObject @(@{State=@{Status='exited'}
                Mounts=$mounts; Image='sha256:example'})
        }
        'volume' { return }
        'run' {
            $specs=@($args | Where-Object { $_ -like 'type=*' })
            if ($specs.Count -ne 4 -or $args -notcontains 'app.gold.technical_cleanup' -or
                $args -notcontains 'sha256:example' -or
                -not ($specs -like 'type=bind,source=D:/Fenix Data/inputs,*')) { throw 'Mounts' }
            $ro=@($specs | Where-Object { $_ -like '*,readonly' }).Count
            if ($global:runs -eq 0 -and ($ro -ne 4 -or $args -contains '--apply')) {
                throw 'Preview'
            }
            if ($global:runs -eq 1 -and ($ro -ne 0 -or $args -notcontains '--apply')) {
                throw 'Apply'
            }
            $global:runs++
        }
        default { throw 'Unexpected command' }
    }
}
& .\scripts\Invoke-FenixTechnicalCleanup.ps1
& .\scripts\Invoke-FenixTechnicalCleanup.ps1 -Apply -Limit 5
if ($global:runs -ne 2) { throw 'Expected two simulated runs' }
"""
    subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        check=True,
    )
