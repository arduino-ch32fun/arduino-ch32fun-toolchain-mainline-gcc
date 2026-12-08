#!/usr/bin/env python3
"""Publish the required verified packages as one GitHub or Gitea release."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Share the supported package-host list with build and validation scripts.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from host_platform import SYSTEMS


def release_files(directory, tag, systems=SYSTEMS):
    """Validate the complete platform set before creating any remote release."""

    # Derive the embedded package version from the requested release tag.
    version = tag.removeprefix("v")

    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?", version):
        raise ValueError("Release tag must be v<semver>")

    # GitHub downloads and Gitea shared storage both use platform directories.
    # Reject duplicates as well as missing packages so stale outputs cannot be
    # silently selected for a release.
    files = []

    for system in systems:

        # Locate exactly one archive for each required host, including nested downloaded artifact folders.
        name = f"toolchain-riscv-{version}-picolibc-static-{system}.tar.gz"
        matches = list(directory.rglob(name))

        if len(matches) != 1:
            raise RuntimeError(f"Expected exactly one {name}, got {len(matches)}")

        # Pair the selected archive with its checksum sidecar before inspecting package identity.
        archive = matches[0]
        checksum = archive.with_name(name + ".sha256")

        # Verify compressed bytes and embedded identity, not just the artifact filename.
        with archive.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()

        if checksum.read_text().strip() != f"{actual}  {name}":
            raise RuntimeError(f"Invalid checksum for {name}")

        # Read the embedded identity without extracting or executing release contents.
        with tarfile.open(archive) as tar:
            package = json.load(tar.extractfile("package.json"))

        if package["system"] != [system] or package["version"] != version:
            raise RuntimeError(f"Incorrect package identity: {name}")

        # Upload the verified archive and its matching checksum as a pair.
        files.extend((archive, checksum))

    return files


def release_notes(root, target, tag=None):
    """List commits since the nearest earlier release tag reachable from the built revision."""

    # A shallow checkout could omit the previous tag and report an incomplete first release.
    shallow = subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"], cwd=root, text=True).strip()

    if shallow == "true":
        raise RuntimeError("Release notes require full Git history and tags; use checkout fetch-depth: 0")

    # Resolve once so the notes describe the built revision, even if another branch advances.
    revision = subprocess.check_output(["git", "rev-parse", "--verify", "--end-of-options", f"{target}^{{commit}}"], cwd=root, text=True).strip()

    # Ignore unrelated tags and tags from branches not included in this release.
    tags = subprocess.check_output(["git", "tag", "--merged", revision], cwd=root, text=True).splitlines()
    candidates = [name for name in tags if name != tag and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-[0-9]+)?", name)]

    if candidates:

        # Git chooses by ancestry, rather than lexical version order or tag creation date.
        matches = [argument for name in candidates for argument in ("--match", name)]
        previous = subprocess.check_output(["git", "describe", "--tags", "--abbrev=0", *matches, revision], cwd=root, text=True).strip()
        commit_range = f"refs/tags/{previous}..{revision}"
        heading = f"## Changes since {previous}"
        
    else:
        # The first release has no baseline; include the history leading to its exact revision.
        commit_range = revision
        heading = "## Changes in the first release"

    # Keep merge commits and list subjects oldest first, with short hashes for reference.
    changes = subprocess.check_output(["git", "log", "--reverse", "--format=- %s (%h)", commit_range, "--"], cwd=root, text=True).strip()

    return heading + "\n\n" + (changes or "No new commits since the previous release tag.")


def publish(provider, server, repository, tag, files, *, date_tag=False, target=None, check_auth=False, notes=None):
    """Upload a complete draft, then make it public only after every asset succeeds."""

    # Read credentials from the environment so they are not embedded in source or CLI arguments.
    token = os.environ.get("RELEASE_TOKEN", "").strip()

    if not token:
        raise ValueError("RELEASE_TOKEN is empty; supply the Actions job token or a repository-write token")

    # Use the provider's API root while preserving the caller's configured server.
    api = server.rstrip("/") + ("/api/v1" if provider == "gitea" else "")

    # Provider authentication and endpoint layout differ; asset validation is shared.
    repo = "/repos/" + "/".join(urllib.parse.quote(part, safe="") for part in repository.split("/"))

    def request(method, url, data=None, content_type="application/json"):
        """Send an authenticated API request without logging the release token."""

        # Require TLS for every request that carries the release credential.
        if not url.startswith("https://"):
            raise ValueError("Release API requires HTTPS")

        # Encode API objects as JSON; binary asset bodies are already prepared by the caller.
        if isinstance(data, dict):
            data = json.dumps(data).encode()

        # Apply provider-specific authentication and the content type required by this request.
        req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": ("token " if provider == "gitea" else "Bearer ") + token, "Content-Type": content_type, "Accept": "application/json",})

        # Bound the request wait and decode a JSON response only when a body is present.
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
        # Require an exact built commit for Gitea date tags so publication cannot tag a moving branch.
        if provider != "gitea" or not target or not re.fullmatch(r"[0-9a-fA-F]{40}", target):
            raise ValueError("Date-tag publication requires Gitea and the built commit SHA")

        # Reserve a tag only after package validation and successful CI tests.
        # Check Git tags, not just releases: an unpublished tag also occupies a name.
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        suffix = 0

        while True:
            # Try the UTC date first, then increasing suffixes when earlier runs occupied that date.
            tag = date if suffix == 0 else f"{date}-{suffix}"
            tag_url = api + repo + "/tags/" + tag

            try:
                # Probe tag existence; only a 404 means this candidate can be reserved.
                request("GET", tag_url)
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
            else:
                suffix += 1

                continue

            try:
                # Reserve the candidate tag at the built commit and handle a concurrent name collision below.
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
        request("GET", api + repo + "/releases/tags/" + urllib.parse.quote(tag, safe=""))
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
    else:
        raise RuntimeError("Release already exists; remove the failed draft or use a new tag")

    if provider == "github" and target:
        # Explicitly reserve the tag at the tested commit. GitHub otherwise uses
        # the default branch when creating a release whose tag does not exist.
        if not re.fullmatch(r"[0-9a-f]{40}", target):
            raise ValueError("GitHub release target must be an exact SHA-1 commit")

        try:
            # The refs endpoint returns 404 for a missing tag. The commits
            # endpoint can return 422 for an unresolved name instead.
            existing = request("GET", api + repo + "/git/ref/tags/" + urllib.parse.quote(tag, safe=""))

        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise

            try:
                request("POST", api + repo + "/git/refs", {"ref": "refs/tags/" + tag, "sha": target})
            except urllib.error.HTTPError as creation_error:
                # Include GitHub's explanation: HTTP status alone hides token
                # permission failures, protected-tag rules, and validation errors.
                response_body = creation_error.read().decode(errors="replace")

                try:
                    detail = json.loads(response_body).get("message", response_body)
                except json.JSONDecodeError:
                    detail = response_body

                # Never echo credentials even if an upstream error contains them.
                detail = str(detail).replace(token, "[redacted]")
                guidance = ""

                if creation_error.code == 403:
                    guidance = " For an older commit with different workflow files, configure the RELEASE_PAT Actions secret with repository Contents: write and Workflows: write. If that token is already configured, check repository tag rules and organization token policies."

                raise RuntimeError(f"GitHub refused to create tag {tag} at {target}: HTTP {creation_error.code}: {detail}.{guidance}") from None
            
        else:
            # Lightweight tags point directly to a commit. Annotated tags point
            # to tag objects, which must be followed to their final commit.
            referenced = existing["object"]

            while referenced["type"] == "tag":
                annotation = request("GET", api + repo + "/git/tags/" + referenced["sha"])
                referenced = annotation["object"]

            # Never reuse a tag that identifies other source code or a non-commit object.
            if referenced["type"] != "commit" or referenced["sha"] != target:
                raise RuntimeError("Release tag points to a different commit than the tested build")

    # Include the changes in the draft from the start, so failed uploads retain their release notes.
    body = "Standalone CH32 GCC toolchains for the platforms attached to this release. Includes picolibc single/multi libraries from compiler_matrix.json and SHA-256 checksums."

    if notes:
        body += "\n\n" + notes

    # Leave failed uploads as a draft so a partial release is never published.
    release = request("POST", api + repo + "/releases", {"tag_name": tag, "name": tag, "draft": True, "prerelease": False if date_tag or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-[0-9]+)?", tag) else "-" in tag, "body": body})

    for path in files:
        # URL-encode the asset filename independently from its upload body.
        query = urllib.parse.urlencode({"name": path.name})

        # GitHub accepts raw bytes; Gitea expects an attachment multipart field.
        if provider == "github":
            url = release["upload_url"].split("{", 1)[0] + "?" + query

            request("POST", url, path.read_bytes(), "application/octet-stream")
        else:
            # Create a unique multipart boundary for Gitea's attachment upload format.
            boundary = uuid.uuid4().hex

            payload = (f'--{boundary}\r\nContent-Disposition: form-data; name="attachment"; ' f'filename="{path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()

            # Append the asset bytes and closing multipart delimiter before sending the attachment.
            payload += path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()

            request("POST", api + repo + f"/releases/{release['id']}/assets?" + query, payload, f"multipart/form-data; boundary={boundary}")

        print(f"Uploaded {path.name}", flush=True)

    # This is the only step that exposes the release publicly.
    request("PATCH", api + repo + f"/releases/{release['id']}", {"draft": False})
    print(f"Published {tag} with {len(files)} assets.")


if __name__ == "__main__":
    # Select the provider, repository, authentication check, or release publication mode.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--provider", choices=("github", "gitea"), required=True)
    parser.add_argument("--server", required=True, help="GitHub API base URL or Gitea instance URL")
    parser.add_argument("--repository", required=True)

    # Choose authentication checking or one release-tag mode.
    selection = parser.add_mutually_exclusive_group(required=True)

    selection.add_argument("--check-auth", action="store_true", help="Check API credentials without publishing")
    selection.add_argument("--tag")
    selection.add_argument("--date-tag", action="store_true", help="Create a unique UTC date tag (Gitea)")

    parser.add_argument("--target", help="Exact commit SHA built by this run")
    parser.add_argument("--package-version", help="Embedded package version for date-tag releases")
    parser.add_argument("--directory", type=Path, default=Path("build/releases"))

    # Workflows may explicitly select a subset; the default requires every supported platform.
    parser.add_argument("--systems", nargs="+", choices=SYSTEMS, default=SYSTEMS)
    args = parser.parse_args()

    # Reject missing credentials before reading large archives or touching the API.
    if not os.environ.get("RELEASE_TOKEN", "").strip():
        parser.error("RELEASE_TOKEN is empty; supply the Actions job token or a repository-write token")

    # Allow an early credentials probe without reading packages or creating remote objects.
    if args.check_auth:
        publish(args.provider, args.server, args.repository, None, [], check_auth=True)
        sys.exit(0)

    # Finish validating the entire platform set before the first API mutation.
    # One bad checksum must not create a partially populated release draft.
    if args.date_tag and (args.provider != "gitea" or not args.package_version or not args.target):
        parser.error("--date-tag requires Gitea, --target and --package-version")

    # Date tags identify the release; PlatformIO packages retain their compiler
    # version and the checksums of the exact archives that passed native testing.
    files = release_files(args.directory, args.package_version or args.tag, args.systems)

    # Generate notes before reserving a date tag or creating any remote release objects.
    notes = release_notes(Path(__file__).resolve().parents[1], args.target or args.tag, None if args.date_tag else args.tag)

    # Publish only after local validation has accepted every required archive and checksum.
    publish(args.provider, args.server, args.repository, args.tag, files, date_tag=args.date_tag, target=args.target, notes=notes)
