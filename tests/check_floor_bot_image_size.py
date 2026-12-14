"""Check the built floor-bot image's compressed download size.

Run after building the image:
    python tests/check_floor_bot_image_size.py --image voxbento-floor-bot-ci

The 900 MB budget applies to the complete image, including its Chromium browser
and system dependencies, rather than only the base image.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tarfile
import zlib
from typing import IO

MAX_COMPRESSED_BYTES = 900_000_000
_GZIP_MAGIC = b"\x1f\x8b"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _independent_blob_size(stream: IO[bytes], declared_size: int) -> int:
    """Return a blob's compressed byte count without cross-layer compression."""
    head = stream.read(4)
    if not head:
        return 0
    if head.startswith(_GZIP_MAGIC) or head.startswith(_ZSTD_MAGIC):
        while stream.read(1024 * 1024):
            pass
        return declared_size

    compressor = zlib.compressobj(level=6, wbits=31)
    compressed_size = len(compressor.compress(head))
    while chunk := stream.read(1024 * 1024):
        compressed_size += len(compressor.compress(chunk))
    compressed_size += len(compressor.flush())
    return compressed_size


def compressed_layers_size(archive_stream: IO[bytes]) -> int:
    """Sum independently compressed layer blob sizes from a `docker save` tar stream."""
    manifest_layers: list[str] | None = None
    blob_sizes: dict[str, int] = {}

    with tarfile.open(fileobj=archive_stream, mode="r|") as archive:
        for member in archive:
            if not member.isfile():
                continue
            name = member.name.lstrip("./")
            entry = archive.extractfile(member)
            if entry is None:
                continue
            if name == "manifest.json":
                manifest = json.load(entry)
                if not manifest or not isinstance(manifest, list) or not manifest[0].get("Layers"):
                    raise ValueError("docker save manifest.json is missing image layers")
                manifest_layers = [layer.lstrip("./") for layer in manifest[0]["Layers"]]
            elif not name.endswith(".json") and name != "repositories":
                blob_sizes[name] = _independent_blob_size(entry, member.size)

    if not manifest_layers:
        raise ValueError("docker save output did not contain manifest.json with layers")

    missing = [layer for layer in manifest_layers if layer not in blob_sizes]
    if missing:
        raise ValueError(f"docker save output missing layer blobs: {missing}")

    return sum(blob_sizes[layer] for layer in manifest_layers)


def compressed_image_size(image: str) -> int:
    """Measure the sum of independently compressed layer blobs for a built image."""
    docker = subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE)
    if docker.stdout is None:
        raise RuntimeError("Could not read docker save output")

    try:
        size = compressed_layers_size(docker.stdout)
    finally:
        docker.stdout.close()

    docker_status = docker.wait()
    if docker_status != 0:
        raise RuntimeError(f"docker save failed with exit code {docker_status}")
    return size


def main() -> None:
    """Reject a built image that exceeds the production download budget."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True, help="Built Docker image name or tag")
    args = parser.parse_args()

    size = compressed_image_size(args.image)
    print(f"Floor-bot compressed image layers: {size:,} bytes (budget {MAX_COMPRESSED_BYTES:,})")
    if size > MAX_COMPRESSED_BYTES:
        raise ValueError("Floor-bot image exceeds download budget; reduce the image before deploying")


if __name__ == "__main__":
    main()
