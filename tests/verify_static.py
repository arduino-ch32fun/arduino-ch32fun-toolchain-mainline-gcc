#!/usr/bin/env python3
"""Validate standalone Linux host binaries."""

import argparse
from pathlib import Path
import sys

# Import the same executable validator used by release packaging.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from host_platform import verify

if __name__ == "__main__":
    # Accept the installation to inspect without modifying or stripping its binaries.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    args = parser.parse_args()

    # Use the same dependency policy as packaging; this entry point does not
    # strip files or modify the installation being inspected.
    verify(args.prefix.resolve())
