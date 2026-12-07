"""Shared release matrix and RISC-V attribute helpers for integration tests."""

import json
from pathlib import Path
import re

PROFILES = json.loads(
    (Path(__file__).resolve().parents[1] / "compiler_matrix.json").read_text()
)["profiles"]

TARGETS = tuple(
    (row["march"], row["mabi"])
    for row in PROFILES
    if row["single_thread_required"] or row["multi_thread_required"]
)


def profile_targets(profile):
    """Keep library tests aligned with the variants requested for this profile."""

    return tuple(
        (row["march"], row["mabi"])
        for row in PROFILES
        if row[f"{profile}_thread_required"]
    )


def extensions(architecture):
    """Remove ISA version suffixes so comparisons survive assembler version changes."""

    return {
        re.sub(r"\d+p\d+$", "", part) for part in architecture.strip('"').split("_")
    }


def archive_architectures(attributes):
    """Collect architecture tags from every reported archive member, not just one."""

    return re.findall(r"Tag_RISCV_arch:\s*(\S+)", attributes)
