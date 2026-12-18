"""Run via stdin in the isolated candidate. No production mounts."""

import hashlib
import json
import os
import tempfile
from pathlib import Path


def fingerprint():
    digest = hashlib.sha256()
    count = 0
    native = None
    for root in ("/opt", "/usr/local"):
        for path in sorted(Path(root).rglob("*")):
            if path.is_symlink():
                value = "link:" + os.readlink(path)
            elif path.is_file():
                with path.open("rb") as stream:
                    value = hashlib.file_digest(stream, "sha256").hexdigest()
                count += 1
                if path.as_posix().endswith("/deltalake/_internal.abi3.so"):
                    native = value
            else:
                continue
            digest.update(f"{path}\0{value}\n".encode())
    if not native:
        raise RuntimeError("Missing native Delta library")
    return {"files": count, "dependencies": digest.hexdigest(), "native": native}


proof = fingerprint()
if os.environ.get("EXPECTED_NATIVE") and (
    os.environ["EXPECTED_NATIVE"] != proof["native"]
    or os.environ["EXPECTED_DEPS"] != proof["dependencies"]
):
    raise RuntimeError(f"Image integrity failure {proof}")


def smoke():
    import deltalake
    import pyarrow as pa
    from app.gold.independent_runtime import Worker

    from ingesta_delta_lake.pipeline_runtime import PipelineWorker

    if deltalake.__version__ != "1.6.6" or not Worker or not PipelineWorker:
        raise RuntimeError("Unexpected runtime")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        uri = tmp + "/probe"
        for value in (1, 2):
            deltalake.write_deltalake(uri, pa.table({"probe": [value]}), mode="append")
        table = deltalake.DeltaTable(uri)
        rows = table.to_pyarrow_dataset().to_table(use_threads=False)
        if table.version() != 1 or sorted(rows["probe"].to_pylist()) != [1, 2]:
            raise RuntimeError("Delta round trip failed")


smoke()
print(json.dumps(proof))
