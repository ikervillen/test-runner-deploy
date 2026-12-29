"""Run via stdin in the isolated candidate. No production mounts."""

import hashlib
import json
import os
import sys
import tempfile
from importlib.metadata import version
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

    if sys.version_info[:2] != (3, 12):
        raise RuntimeError(f"Unexpected Python: {sys.version}")
    # Production locks at cdd420b / 9dcf105. The image has no lockfiles at runtime.
    expected = {
        "deltalake": "1.6.6",
        "pyarrow": "23.0.1",
        "portalocker": "3.2.0",
        "tzdata": "2026.6",
        "ijson": "3.6.0",
        "arro3-core": "0.9.1",
    }
    installed = {key: version(key) for key in expected}
    if installed != expected:
        raise RuntimeError(f"Unexpected shared dependencies: {installed}")
    if deltalake.__version__ != expected["deltalake"] or not Worker or not PipelineWorker:
        raise RuntimeError("Unexpected runtime")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        uri = tmp + "/probe"
        for value in (1, 2):
            deltalake.write_deltalake(uri, pa.table({"probe": [value]}), mode="append")
        table = deltalake.DeltaTable(uri)
        # Drain the native Delta stream before removing the temporary store.
        # An Arrow dataset scan can still have filesystem callbacks at interpreter exit.
        query = deltalake.QueryBuilder()
        query.register("probe_table", table)
        rows = pa.table(query.execute("SELECT probe FROM probe_table"))
        if table.version() != 1 or sorted(rows["probe"].to_pylist()) != [1, 2]:
            raise RuntimeError("Delta round trip failed")


smoke()
print(json.dumps(proof))
