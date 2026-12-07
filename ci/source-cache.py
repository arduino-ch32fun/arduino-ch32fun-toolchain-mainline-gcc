#!/usr/bin/env python3
"""Prepare portable shallow Git archives, or restore pinned sources without upstream access."""

import argparse
import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

# Choose whether to fetch portable source archives or restore them without upstream access.
parser = argparse.ArgumentParser(description=__doc__)

parser.add_argument("action", choices=("prepare", "restore"))
parser.add_argument("--cache", type=Path)
parser.add_argument("--artifacts", type=Path, default=Path("build/source-artifacts"))

# Resolve caller-supplied cache paths relative to the invocation directory.
args = parser.parse_args()

root = Path(__file__).resolve().parents[1]

artifacts = args.artifacts.resolve()

# Shared-cache mode reads/writes archives in place; artifact mode uses job storage.
cache = args.cache.resolve() / "ch32-sources-v1" if args.cache else artifacts

# Create cache storage only for preparation; restoration must find an existing cache.
if args.action == "prepare":
    cache.mkdir(parents=True, exist_ok=True)

# Read fixed pins and URLs from this checkout, never a moving upstream branch.
modules = subprocess.check_output(["git", "config", "--file", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"], cwd=root, text=True,).splitlines()

for row in modules:
    # Pair each declared submodule with its intended source directory.
    key, relative = row.split(maxsplit=1)
    destination = root / relative

    # Reject submodule paths that would restore files outside the source tree.
    if not destination.resolve().is_relative_to(root / "sources"):
        raise RuntimeError(f"Unexpected submodule path: {relative}")

    # Read the URL belonging to this submodule entry rather than assuming an upstream host.
    url = subprocess.check_output(["git", "config", "--file", ".gitmodules", "--get", key[:-4] + "url"], cwd=root, text=True,).strip()

    # Read the exact submodule commit recorded in this checkout.
    revision = subprocess.check_output(["git", "rev-parse", f"HEAD:{relative}"], cwd=root, text=True).strip()

    # Require a full SHA-1 or SHA-256 object ID so moving refs cannot enter the cache identity.
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        raise RuntimeError(f"Invalid source revision: {relative}")

    # Include the remote URL as well as the pin so forks do not share a cache
    # identity merely because they currently point at the same commit.
    identity = hashlib.sha256(f"{url}\n{revision}\n".encode()).hexdigest()
    filename = f"{destination.name}-{identity}.tar.gz"
    archive = cache / filename

    if args.action == "prepare":
        # A runner-local lock prevents concurrent workflows replacing the same entry.
        import fcntl

        with (cache / (filename + ".lock")).open("w") as lock:
            
            fcntl.flock(lock, fcntl.LOCK_EX)
            cached = cache / filename

            # Fetch only missing archives; a cached exact revision avoids repeated upstream downloads.
            if not cached.is_file():

                with tempfile.TemporaryDirectory(prefix="fetch-", dir=cache) as temporary:
                    # Build an isolated bare repository with the object format required by the pin.
                    repository = Path(temporary) / "repository.git"
                    object_format = "sha1" if len(revision) == 40 else "sha256"  # The source pin determines the upstream object format.

                    # Explicitly set the format so the runner's Git defaults cannot change this source repository.
                    subprocess.run(["git", "init", "--bare", f"--object-format={object_format}", str(repository)], check=True)

                    # Fetch only the pinned commit and its shallow history, without unrelated tags.
                    subprocess.run(["git", "-C", str(repository), "fetch", "--depth=1", "--no-tags", url, revision], check=True)

                    # Keep the fetched commit reachable under a stable branch name inside the portable archive.
                    subprocess.run(["git", "-C", str(repository), "update-ref", "refs/heads/pinned", revision], check=True)

                    # Point HEAD at that stable branch so restoration does not depend on FETCH_HEAD.
                    subprocess.run(["git", "-C", str(repository), "symbolic-ref", "HEAD", "refs/heads/pinned"], check=True)

                    # No alternates or absolute worktree paths travel between machines.
                    (repository / "FETCH_HEAD").unlink(missing_ok=True)  # Do not ship the runner-local fetch record.
                    packed = Path(temporary) / filename

                    # Archive only the portable bare repository, then atomically publish the completed file.
                    with tarfile.open(packed, "w:gz", compresslevel=1) as tar:
                        tar.add(repository, arcname="repository.git")

                    packed.replace(cached)

            # Publish metadata atomically under the same lock as the archive.
            # Existing archive-only caches acquire metadata without fetching again.
            with archive.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()

            # Store URL, revision, and compressed-byte checksum alongside the archive.
            metadata = archive.with_suffix(archive.suffix + ".json")

            with tempfile.NamedTemporaryFile(mode="w", dir=cache, delete=False) as stream:
                temporary = Path(stream.name)

                stream.write(json.dumps({"url": url, "revision": revision, "sha256": checksum}) + "\n")

            try:
                # Preparation may run as root; other runners must read metadata.
                # NamedTemporaryFile defaults to owner-only permissions.
                temporary.chmod(0o644)
                temporary.replace(metadata)

            finally:
                # Clean up an unpublished metadata file if writing or replacement failed.
                temporary.unlink(missing_ok=True)

        print(f"Prepared {relative} at {revision}", flush=True)

    else:
        # Validate both provenance and bytes before extracting Git objects. A
        # filename alone does not establish that a shared cache entry is intact.
        metadata = json.loads(archive.with_suffix(archive.suffix + ".json").read_text())

        with archive.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()

        if metadata != {"url": url, "revision": revision, "sha256": checksum}:
            raise RuntimeError(f"Source artifact identity/checksum mismatch: {relative}")

        # Do not overwrite an initialized checkout or local edits during restoration.
        if destination.exists() and any(destination.iterdir()):
            raise RuntimeError(f"Refusing to replace existing source checkout: {destination}")

        # Create the empty destination before unpacking the verified Git database into it.
        destination.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="restore-", dir=destination.parent) as temporary:
            # Apply tar's data filter while unpacking, then install the restored database as .git.
            with tarfile.open(archive) as tar:
                tar.extractall(temporary, filter="data")

            shutil.move(str(Path(temporary) / "repository.git"), destination / ".git")

        # Turn the portable bare repository into a working checkout locally;
        # no original runner paths or filesystem links are required to restore it.
        subprocess.run(["git", "-C", str(destination), "config", "core.bare", "false"], check=True)
        # Preserve source LF bytes even when the runner's global Windows settings request conversion.
        subprocess.run(["git", "-C", str(destination), "config", "core.autocrlf", "false"], check=True)

        # Restore the upstream identity omitted by the portable bare cache.
        # actions/checkout cleanup queries every submodule's origin URL; a missing
        # setting makes that query fail even after a successful build and upload.
        subprocess.run(["git", "-C", str(destination), "config", "remote.origin.url", url], check=True)

        # Materialize exactly the pinned commit without fetching or following an upstream branch.
        subprocess.run(["git", "-C", str(destination), "checkout", "--detach", revision], check=True)

        # Store the restored Git database in the parent repository's standard submodule layout.
        subprocess.run(["git", "submodule", "absorbgitdirs", "--", relative], cwd=root, check=True)

        print(f"Restored {relative} at {revision} without upstream access", flush=True)
