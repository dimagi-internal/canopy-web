"""The image installs what CI tested: the versions in uv.lock (see the Dockerfile).

`uv pip install .` resolves afresh from pyproject.toml's ranges, so it installs releases
that no test has run against."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_image_installs_python_deps_from_the_lock():
    code = "\n".join(line for line in (ROOT / "Dockerfile").read_text().splitlines()
                     if not line.lstrip().startswith("#"))
    assert "uv sync --frozen" in code
    assert "uv pip install" not in code
