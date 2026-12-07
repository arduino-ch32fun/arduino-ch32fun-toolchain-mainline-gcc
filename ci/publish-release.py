#!/usr/bin/env python3
"""Publish the required verified packages as one GitHub or Gitea release."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from host_platform import SYSTEMS


def release_files(directory, tag, systems=SYSTEMS):
    """Validate the complete platform set before creating any remote release."""

    version = tag.removeprefix("v")

    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?", version):
        raise ValueError("Release tag must be v<semver>")

    # GitHub downloads and Gitea shared storage both use platform directories.
    # Reject duplicates as well as missing packages so stale outputs cannot be
    # silently selected for a release.
    files = []

    for system in systems:

        name = f"toolchain-riscv-{version}-picolibc-static-{system}.tar.gz"

        matches = list(directory.rglob(name))

        if len(matches) != 1:
            raise RuntimeError(f"Expected exactly one {name}, got {len(matches)}")

        archive = matches[0]

        checksum = archive.with_name(name + ".sha256")

        # Verify compressed bytes and embedded identity, not just the artifact filename.
        with archive.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()

        if checksum.read_text().strip() != f"{actual}  {name}":
            raise RuntimeError(f"Invalid checksum for {name}")

        with tarfile.open(archive) as tar:
            package = json.load(tar.extractfile("package.json"))

        if package["system"] != [system] or package["version"] != version:
            raise RuntimeError(f"Incorrect package identity: {name}")

        files.extend((archive, checksum))

    return files


def publish(provider, server, repository, tag, files, *, date_tag=False, target=None, check_auth=False):
    """Upload a complete draft, then make it public only after every asset succeeds."""

    token = os.environ.get("RELEASE_TOKEN", "").strip()
    if not token:
        raise ValueError("RELEASE_TOKEN is empty; supply the Actions job token or a repository-write token")

    api = server.rstrip("/") + ("/api/v1" if provider == "gitea" else "")

    # Provider authentication and endpoint layout differ; asset validation is shared.
    repo = "/repos/" + "/".join(
        urllib.parse.quote(part, safe="") for part in repository.split("/")
    )

    def request(method, url, data=None, content_type="application/json"):
        """Send an authenticated API request without logging the release token."""

        if not url.startswith("https://"):
            raise ValueError("Release API requires HTTPS")

        if isinstance(data, dict):
            data = json.dumps(data).encode()

        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": ("token " if provider == "gitea" else "Bearer ")
                + token,
                "Content-Type": content_type,
                "Accept": "application/json",
            },
        )

        with urllib.request.urlopen(req, timeout=300) as response:

            body = response.read()

            return json.loads(body) if body else None

    if check_auth:
        # An invalid Authorization header is rejected even on a public repository.
        # This read-only check runs before building; it creates no tag or draft.
        request("GET", api + repo)
        print("Release API authentication check passed.", flush=True)
        return

    if date_tag:
        if provider != "gitea" or not target or not re.fullmatch(r"[0-9a-fA-F]{40}", target):
            raise ValueError("Date-tag publication requires Gitea and the built commit SHA")

        # Reserve a tag only after package validation and successful CI tests.
        # Check Git tags, not just releases: an unpublished tag also occupies a name.
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        suffix = 0

        while True:
            tag = date if suffix == 0 else f"{date}-{suffix}"
            tag_url = api + repo + "/tags/" + tag

            try:
                request("GET", tag_url)
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
            else:
                suffix += 1
                continue

            try:
                request("POST", api + repo + "/tags", {"tag_name": tag, "target": target})
            except urllib.error.HTTPError as error:
                if error.code not in (409, 422):
                    raise

                # Another run may have claimed this name after our GET. Only
                # retry a confirmed collision; permissions/validation errors fail.
                request("GET", tag_url)
                suffix += 1
                continue

            print(f"Created tag {tag} at {target}", flush=True)
            break

    # Never silently overwrite an existing release or its assets.
    try:
        request(
            "GET", api + repo + "/releases/tags/" + urllib.parse.quote(tag, safe="")
        )
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
    else:
        raise RuntimeError(
            "Release already exists; remove the failed draft or use a new tag"
        )

    # Leave failed uploads as a draft so a partial release is never published.
    release = request(
        "POST",
        api + repo + "/releases",
        {
            "tag_name": tag,
            "name": tag,
            "draft": True,
            "prerelease": False if date_tag else "-" in tag,
            "body": "Standalone CH32 GCC toolchains for the platforms attached to this release. "
            "Includes picolibc single/multi libraries from compiler_matrix.json and SHA-256 checksums.",
        },
    )

    for path in files:

        query = urllib.parse.urlencode({"name": path.name})

        # GitHub accepts raw bytes; Gitea expects an attachment multipart field.
        if provider == "github":
            url = release["upload_url"].split("{", 1)[0] + "?" + query

            request("POST", url, path.read_bytes(), "application/octet-stream")
        else:
            boundary = uuid.uuid4().hex

            payload = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="attachment"; '
                f'filename="{path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()

            payload += path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()

            request(
                "POST",
                api + repo + f"/releases/{release['id']}/assets?" + query,
                payload,
                f"multipart/form-data; boundary={boundary}",
            )

        print(f"Uploaded {path.name}", flush=True)

    # This is the only step that exposes the release publicly.
    request("PATCH", api + repo + f"/releases/{release['id']}", {"draft": False})

    print(f"Published {tag} with {len(files)} assets.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--provider", choices=("github", "gitea"), required=True)
    parser.add_argument(
        "--server", required=True, help="GitHub API base URL or Gitea instance URL"
    )
    parser.add_argument("--repository", required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--check-auth", action="store_true", help="Check API credentials without publishing")
    selection.add_argument("--tag")
    selection.add_argument("--date-tag", action="store_true", help="Create a unique UTC date tag (Gitea)")
    parser.add_argument("--target", help="Exact commit SHA built by this run")
    parser.add_argument("--package-version", help="Embedded package version for date-tag releases")
    parser.add_argument("--directory", type=Path, default=Path("build/releases"))

    # Workflows may explicitly select a subset; the default still requires all five.
    parser.add_argument("--systems", nargs="+", choices=SYSTEMS, default=SYSTEMS)

    args = parser.parse_args()

    # Reject missing credentials before reading large archives or touching the API.
    if not os.environ.get("RELEASE_TOKEN", "").strip():
        parser.error("RELEASE_TOKEN is empty; supply the Actions job token or a repository-write token")

    if args.check_auth:
        publish(args.provider, args.server, args.repository, None, [], check_auth=True)
        sys.exit(0)

    # Finish validating the entire platform set before the first API mutation.
    # One bad checksum must not create a partially populated release draft.
    if args.date_tag and (args.provider != "gitea" or not args.package_version or not args.target):
        parser.error("--date-tag requires Gitea, --target and --package-version")

    # Date tags identify the release; PlatformIO packages retain their compiler
    # version and the checksums of the exact archives that passed native testing.
    files = release_files(args.directory, args.package_version if args.date_tag else args.tag, args.systems)

    publish(args.provider, args.server, args.repository, args.tag, files,
            date_tag=args.date_tag, target=args.target)
