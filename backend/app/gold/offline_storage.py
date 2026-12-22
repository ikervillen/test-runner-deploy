"""Reclaim the existing Gold filesystem with the deployed Docker owner stopped."""

import portalocker

from .business_history import OPERATION, advance, resume
from .calculation_storage import MIGRATION, acknowledge_upgrade, upgrade
from .common import IntegrityError, read_json
from .industrial import acknowledge_promoted_migration, is_industrial, migrate
from .maintenance import _layout, _pending_operations, maintain_live
from .publications import Snapshot, envelope


def recover(root, *, apply=False, turns=24):
    if not 1 <= turns <= 120:
        raise IntegrityError("Use between 1 and 120 bounded storage turns per command")
    published, _ = _layout(root)
    current = Snapshot.open(published, require_gold_contract=True, scoped=True)
    if not apply:
        progress = published / "history-cutover.json"
        state = read_json(progress) if progress.is_file() else {}
        return {
            "status": "DRY_RUN",
            "publication": current.publication_id,
            "business_history": current.manifest.get("business_history"),
            "history_progress": {
                key: state[key] for key in ("verified", "recovered", "floor") if key in state
            },
            "tables": [ref["uri"] for ref in current.manifest["tables"]],
            "pending": [path.name for path, _ in _pending_operations(published)],
        }
    worker = published.parent / "checkpoint"
    marker = worker / "identity.json"
    if not marker.is_file() or read_json(marker).get("lane") != "live":
        raise IntegrityError("Select the original stopped Gold Live volume")
    acknowledged: set = set()
    reclaimed = 0
    phase = 0
    maintenance: dict = {}
    with portalocker.Lock(worker / "worker.lock", timeout=0):
        for path, pending in _pending_operations(published, acknowledged):
            if pending.get("kind") == OPERATION:
                resume(published, path, pending)
            elif pending.get("kind") == MIGRATION:
                acknowledge_upgrade(published, path, pending)
            elif pending.get("kind") == "industrial-migration":
                acknowledge_promoted_migration(published, path, pending)
            else:
                raise IntegrityError(f"Original Gold writer must recover {path.name}")
        if not is_industrial(envelope(published)[1]):
            migrate(published, cleanup=False)
        else:
            upgrade(published, Snapshot.open(published, scoped=True))
        outcome = {}
        if not envelope(published)[1].get("business_history"):
            outcome = advance(published, seconds=45, protected_clear=True)
            if outcome["status"] != "INDEPENDENT":
                return outcome
        for _ in range(turns):
            outcome = maintain_live(
                published,
                seconds=30,
                phase=phase,
                offline=True,
                acknowledged=acknowledged,
                plan=maintenance,
            )
            reclaimed += outcome.get("physical_bytes_released", 0)
            phase += 1
            if outcome["status"] == "READER_PINNED":
                break
    return {**outcome, "physical_bytes_released": reclaimed, "completed_sweeps": phase}
