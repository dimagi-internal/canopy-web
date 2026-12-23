"""canopy's runners report their errors with this SDK straight off a checkout, on machines where nothing is installed
beside it (a cloud box's system Python). So the reporter must import with the standard library alone."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def test_the_error_reporter_needs_nothing_installed():
    code = (f"import sys; sys.path.insert(0, {str(SRC)!r}); from canopy_sdk import errors; "
            "from canopy_sdk.products import ProductError; errors.Reporter(None).capture(ValueError()); "
            "print(sorted(m for m in ('jwt', 'cryptography', 'django') if m in sys.modules))")
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, timeout=60)
    assert (out.returncode, out.stdout.strip()) == (0, "[]"), out.stderr
