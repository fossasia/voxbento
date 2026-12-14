"""Check the built floor-bot image's compressed download size.

Run after building the image:
    python tests/check_floor_bot_image_size.py --image voxbento-floor-bot-ci

The 900 MB budget applies to the complete image, including its Chromium browser
and system dependencies, rather than only the base image.
"""

from __future__ import annotations

import argparse
import subprocess

MAX_COMPRESSED_BYTES = 900_000_000


def compressed_image_size(image: str) -> int:
    """Stream a Docker image archive through gzip and count its compressed bytes."""
    docker = subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE)
    if docker.stdout is None:
        raise RuntimeError("Could not read docker save output")

    compressor = subprocess.Popen(["gzip", "-1"], stdin=docker.stdout, stdout=subprocess.PIPE)
    docker.stdout.close()
    if compressor.stdout is None:
        docker.kill()
        raise RuntimeError("Could not read compressed image output")

    size = 0
    while chunk := compressor.stdout.read(1024 * 1024):
        size += len(chunk)
    compressor.stdout.close()

    gzip_status = compressor.wait()
    docker_status = docker.wait()
    if docker_status != 0:
        raise RuntimeError(f"docker save failed with exit code {docker_status}")
    if gzip_status != 0:
        raise RuntimeError(f"gzip failed with exit code {gzip_status}")
    return size


def main() -> None:
    """Reject a built image that exceeds the production download budget."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True, help="Built Docker image name or tag")
    args = parser.parse_args()

    size = compressed_image_size(args.image)
    print(f"Floor-bot compressed image: {size:,} bytes (budget {MAX_COMPRESSED_BYTES:,})")
    if size > MAX_COMPRESSED_BYTES:
        raise ValueError("Floor-bot image exceeds download budget; reduce the image before deploying")


if __name__ == "__main__":
    main()
