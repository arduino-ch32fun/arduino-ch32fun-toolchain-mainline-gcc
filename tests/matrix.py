"""Shared release matrix and RISC-V attribute helpers for integration tests."""

import json
from pathlib import Path
import re

# Read the repository matrix once so integration coverage follows the declared release variants.
PROFILES = json.loads((Path(__file__).resolve().parents[1] / "compiler_matrix.json").read_text())["profiles"]

# Include every ISA/ABI required by either threading profile.
TARGETS = tuple((row["march"], row["mabi"]) for row in PROFILES if row["single_thread_required"] or row["multi_thread_required"])


def profile_targets(profile):
    """Keep library tests aligned with the variants requested for this profile."""

    # Select only variants required by the requested profile, preserving matrix order.
    return tuple((row["march"], row["mabi"]) for row in PROFILES if row[f"{profile}_thread_required"])


def extensions(architecture):
    """Remove ISA version suffixes so comparisons survive assembler version changes."""

    # Split canonical ELF ISA strings and remove version suffixes before comparing extension sets.
    return {
        re.sub(r"\d+p\d+$", "", part) for part in architecture.strip('"').split("_")
    }


def archive_architectures(attributes):
    """Collect architecture tags from every reported archive member, not just one."""

    # Collect each reported member's architecture rather than assuming an archive has one ISA tag.
    return re.findall(r"Tag_RISCV_arch:\s*(\S+)", attributes)
