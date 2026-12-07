#!/usr/bin/env python3
"""Create gzip archives with pigz, 7-Zip, or gzip and verify their payload."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def digest(stream):
    """Hash a stream in bounded chunks without loading the archive into memory."""

    # Accumulate one SHA-256 value while bounding memory usage for large toolchain archives.
    result = hashlib.sha256()

    for block in iter(lambda: stream.read(1024 * 1024), b""):

        result.update(block)

    return result.hexdigest()


def compress_tar(source, archive, jobs=None):
    """Compress and verify a tar payload before replacing the release archive."""

    # Default to available CPUs but reject an explicitly nonpositive compression limit.
    jobs = jobs if jobs is not None else (os.cpu_count() or 1)

    if jobs < 1:
        raise ValueError("jobs must be positive")

    # Normalize path arguments and hash the original tar as the round-trip reference.
    source, archive = Path(source), Path(archive)

    with source.open("rb") as stream:
        expected = digest(stream)

    # Prefer parallel pigz, then 7-Zip's gzip writer, then standard gzip.
    compressor = shutil.which("pigz")

    if compressor:
        command = [compressor, "-9", "-p", str(jobs), "-n", "-c", str(source)]
        compression = {"compressor": compressor, "level": 9, "jobs": jobs, "block_size_kib": 128}

    else:
        compressor = next((path for name in ("7zz", "7z", "7za") if (path := shutil.which(name))), None)

        if compressor:
            command = [compressor, "a", "-tgzip", "-mx=9", "-so", "-bso0", "-bsp0", "dummy.gz", str(source)]
            compression = {"compressor": compressor, "level": 9}

        else:
            compressor = shutil.which("gzip")

            if not compressor:
                raise RuntimeError("No gzip compressor available: install pigz, 7-Zip (7zz/7z/7za), or gzip")

            command = [compressor, "-9", "-n", "-c", str(source)]
            compression = {"compressor": compressor, "level": 9}

    # Keep the replaced archive size for the compression report, if this is a recompression.
    previous_size = archive.stat().st_size if archive.exists() else None

    # Keep the published archive intact until compression and validation pass.
    fd, name = tempfile.mkstemp(prefix=archive.name + ".", suffix=".tmp", dir=archive.parent)

    temporary = Path(name)

    try:
        print("Compressing with:", " ".join(command), flush=True)

        # Stream compressor output directly to the temporary file; fail on compressor errors.
        with os.fdopen(fd, "wb") as stream:
            subprocess.run(command, stdout=stream, check=True)

        print("Verifying decompressed payload SHA-256 and gzip integrity...", flush=True)

        # Read through EOF: gzip checks its trailer/CRC there. Hashing the full
        # decompressed stream also proves that the tar payload was preserved.
        with gzip.open(temporary, "rb") as stream:
            actual = digest(stream)

        if actual != expected:
            raise RuntimeError("Compressed payload differs from the input tar")

        # The sidecar hashes gzip bytes; the check above hashes decompressed tar bytes.
        with temporary.open("rb") as stream:
            checksum = digest(stream)

        # Make the validated archive readable to other CI jobs before publishing it.
        temporary.chmod(0o644)

        # The temporary file is beside the destination so replacement stays on
        # one filesystem. Write the sidecar only after the validated archive wins.
        temporary.replace(archive)

        archive.with_name(archive.name + ".sha256").write_text(f"{checksum}  {archive.name}\n")

        # Compression details belong in logs, not as another release asset.
        metadata = {
            **compression,
            "tar_sha256": expected,
            "archive_sha256": checksum,
            "archive_bytes": archive.stat().st_size,
            "previous_archive_bytes": previous_size,
        }

        print(json.dumps(metadata, indent=2), flush=True)

    finally:
        # Remove any unpublished temporary output after either success or failure.
        temporary.unlink(missing_ok=True)


def main():
    """Recompress an existing gzip archive while preserving its exact tar payload."""
    # Expose recompression of an existing release without rebuilding its tar contents.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("archive", type=Path)
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()

    # Reject invalid parallelism before unpacking a potentially large archive.
    if args.jobs < 1:
        parser.error("jobs must be positive")

    # Stage the decompressed tar beside the archive so final replacement stays on one filesystem.
    archive = args.archive.resolve()

    with tempfile.TemporaryDirectory(prefix="compress-", dir=archive.parent) as directory:

        source = Path(directory) / "payload.tar"

        print("Extracting the original gzip payload without changing tar contents...", flush=True)

        with gzip.open(archive, "rb") as incoming, source.open("wb") as outgoing:

            # Copy the tar byte-for-byte rather than extracting and repacking its entries.
            for block in iter(lambda: incoming.read(1024 * 1024), b""):
                outgoing.write(block)

        # Recompress and verify the preserved payload using the same release-archive procedure.
        compress_tar(source, archive, args.jobs)


# Keep the compression helper importable by the packaging script.
if __name__ == "__main__":
    main()
