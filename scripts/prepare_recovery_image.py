"""Repackage the official filesystem on a clean runner, without a build or pull."""

import hashlib
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

REV = "cdd420b14962c1f865185560262da5a37beae2b1"
SOURCE = "sha256:1f793519ce5820cf1fbd0afa5f475af336372082c504edef504cff49cc61ede1"
ARCHIVE = "24206dfc2c67e7503da599782292f295c0c91e5cfa4859f44c7a9e9463bf2828"
TAG = f"fenix-independent:sha-{REV}"
CANDIDATE = "fenix-independent:verified-" + os.environ["GITHUB_RUN_ID"]
bundle = Path("bundle/image.tar.gz")


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def docker(*args, data=None):
    return subprocess.check_output(["docker", *args], input=data).decode().strip()


def inspect(tag):
    return json.loads(docker("image", "inspect", tag))[0]


def probe(tag):
    return json.loads(
        docker(
            "run",
            "--rm",
            "-i",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=128m,mode=1777",
            "--entrypoint",
            "python",
            tag,
            "-B",
            "-",
            data=Path("scripts/check_recovery_delta.py").read_bytes(),
        )
    )


if sha(bundle) != ARCHIVE:
    raise RuntimeError("Archive differs from live-image-proof of run 50283160241")
print(docker("image", "load", "-i", str(bundle)))
original = inspect(TAG)
if original["Id"] != SOURCE or original["Config"].get("Volumes"):
    raise RuntimeError("Incorrect source identity or non-exportable mounts")
expected = probe(TAG)
layer = Path("rootfs.tar")
container = docker("create", "--network=none", TAG)
try:
    docker("export", "-o", str(layer), container)
finally:
    docker("rm", container)

diff = "sha256:" + sha(layer)
if diff in original["RootFS"]["Layers"]:
    raise RuntimeError("Recovery must not share original layers")
# Preserve the complete runtime configuration; replace only physical layer history.
config = {
    "architecture": original["Architecture"],
    "os": original["Os"],
    "config": original["Config"],
    "created": original["Created"],
    "rootfs": {"type": "layers", "diff_ids": [diff]},
    "history": [{"created_by": "Fenix recovery 50283160241"}],
}
payload = json.dumps(config).encode()
name = hashlib.sha256(payload).hexdigest() + ".json"
manifest = [{"Config": name, "RepoTags": [CANDIDATE], "Layers": ["rootfs.tar"]}]
with tarfile.open("flat.tar", "w") as archive:
    for filename, content in [(name, payload), ("manifest.json", json.dumps(manifest).encode())]:
        entry = tarfile.TarInfo(filename)
        entry.size = len(content)
        archive.addfile(entry, io.BytesIO(content))
    archive.add(layer, arcname="rootfs.tar")
print(docker("image", "load", "-i", "flat.tar"))
clean = inspect(CANDIDATE)
if clean["Config"] != original["Config"] or clean["RootFS"]["Layers"] != [diff]:
    raise RuntimeError("Image configuration or filesystem changed")
if probe(CANDIDATE) != expected:
    raise RuntimeError("Dependency hashes differ")
Path("verified").mkdir()
output = Path("verified/recovery.tar.gz")
with output.open("wb") as stream:
    subprocess.run(["gzip", "-1c", "flat.tar"], stdout=stream, check=True)
proof = dict(**expected, layer=diff, size=layer.stat().st_size, sha=sha(output), tag=CANDIDATE)
Path("verified/proof.json").write_text(json.dumps(proof))
print(proof)
