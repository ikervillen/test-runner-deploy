"""Read-only admission check for the handoff to the Gold Live writer."""

import json
import re
import sys
from pathlib import Path


def pending_publication(root: Path) -> str:
    operations = root / "published" / "operations"
    if not operations.is_dir():
        raise ValueError("Gold Live has no operations directory at its declared mount")
    pending = []
    for path in operations.glob("*.json"):
        operation = json.loads(path.read_text(encoding="utf-8"))
        state = operation["state"]
        if state == "ACKNOWLEDGED":
            continue
        identity = operation["operation_id"]
        source = operation["input_publication_id"]
        if (
            state not in {"PREPARED", "VERIFIED"}
            or re.fullmatch(r"[a-f0-9]{64}", identity) is None
            or re.fullmatch(r"[a-f0-9]{64}", source) is None
            or path.stem != identity
        ):
            raise ValueError(f"Unrecognized Gold journal: {path.name}")
        pending.append((identity, source))

    if not pending:
        return ""
    if len(pending) != 1:
        raise ValueError("Gold Live has multiple unfinished publications")

    identity, source = pending[0]
    pointer = root / "published" / "current.json"
    promoted = (
        pointer.exists()
        and json.loads(pointer.read_text(encoding="utf-8"))["publication_id"] == identity
    )
    if not promoted and not (root / "inputs" / f"{source}.json").is_file():
        raise ValueError(f"Gold publication {identity} is missing its original input {source}")
    return identity


if __name__ == "__main__":
    print(pending_publication(Path(sys.argv[1])))
