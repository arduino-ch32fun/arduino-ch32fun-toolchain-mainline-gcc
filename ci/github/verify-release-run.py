#!/usr/bin/env python3
"""Select complete, tested artifacts from a previous GitHub build."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from host_platform import SYSTEMS


def validate_run(run, jobs, artifacts, repository):
    """Reject incomplete builds and return the exact commit and artifact IDs."""

    # Only this repository's normal release build can supply published packages.
    if run["path"] != ".github/workflows/release.yml" or run["head_repository"]["full_name"] != repository or run["event"] not in ("push", "workflow_dispatch"):
        raise ValueError("Choose a Toolchain release run from this repository")

    # A skipped publishing job is fine; skipped or failed build/test jobs are not.
    if run["status"] != "completed" or run["conclusion"] != "success":
        raise ValueError("The selected run must have completed successfully")

    required = {"Build RISC-V libraries once and Linux x64 package"}
    foreign = set(SYSTEMS) - {"linux_x86_64"}
    required.update(f"Cross-build {system} on Linux" for system in foreign)
    required.update(f"Native test {system}" for system in foreign)
    successful = {job["name"] for job in jobs if job["conclusion"] == "success" and job["head_sha"] == run["head_sha"]}

    if required - successful:
        raise ValueError(f"Missing successful jobs: {sorted(required - successful)}")

    # Require exactly one unexpired artifact for every supported package host.
    selected = []

    for system in SYSTEMS:

        matches = [item for item in artifacts if item["name"] == f"toolchain-{system}"]

        if len(matches) != 1 or matches[0]["expired"]:
            raise ValueError(f"Missing, duplicate or expired artifact: toolchain-{system}")

        selected.append(str(matches[0]["id"]))

    # Bound the output format before passing this identity to another workflow step.
    if not re.fullmatch(r"[0-9a-f]{40}", run["head_sha"]):
        raise ValueError("Expected a SHA-1 build commit")

    return run["head_sha"], ",".join(selected)


if __name__ == "__main__":
    # Inputs arrive through environment variables, never interpolated into shell code.
    run_id = os.environ["SOURCE_RUN_ID"]
    repository = os.environ["GITHUB_REPOSITORY"]
    tag = os.environ["RELEASE_TAG"]

    if not run_id.isdecimal() or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-[0-9]+)?", tag):
        raise ValueError("Supply a numeric run ID and a YYYY-MM-DD or YYYY-MM-DD-N tag")

    # Read run identity and all pages of job/artifact metadata using the job token.
    endpoint = f"repos/{repository}/actions/runs/{run_id}"
    run = json.loads(subprocess.check_output(["gh", "api", endpoint], text=True))
    records = {}

    for kind in ("jobs", "artifacts"):

        pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", f"{endpoint}/{kind}?per_page=100"], text=True))
        records[kind] = [item for page in pages for item in page[kind]]

    commit, artifact_ids = validate_run(run, records["jobs"], records["artifacts"], repository)

    # Subsequent steps download these IDs and tag this commit, not the current branch.
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"commit={commit}\nartifact_ids={artifact_ids}\n")

    print(f"Verified run {run_id}: {commit}, all seven packages and required tests passed.")
