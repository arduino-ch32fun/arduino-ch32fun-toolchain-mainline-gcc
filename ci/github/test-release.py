#!/usr/bin/env python3
"""Run the common archive tests using the hosted runner's existing Python."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile

# Require the Python version used by the shared archive-validation code.
if sys.version_info < (3, 12):
    raise RuntimeError("The hosted runner must supply Python 3.12 or newer")

# Select the single package downloaded by this host's Actions job.
archives = list(Path("build/releases").glob("*.tar.gz"))

# Fail on missing or multiple artifacts instead of guessing which archive to test.
if len(archives) != 1:
    raise RuntimeError(f"Expected one downloaded release archive, found {archives}")

# Keep Windows extraction near the drive root so GCC's nested paths fit even
# when the Actions workspace already has a long repository name.
temporary_root = os.environ["SystemDrive"] + "/" if os.name == "nt" else None

# Keep extraction temporary and propagate the common smoke test's failure to Actions.
with tempfile.TemporaryDirectory(prefix="ch32-test-", dir=temporary_root) as short:
    subprocess.run([sys.executable, "ci/smoke-release.py", "--archive", str(archives[0]), "--system", os.environ["PACKAGE_SYSTEM"], "--temporary-root", short,], check=True)
