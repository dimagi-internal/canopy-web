"""The image installs what CI tested: the versions in uv.lock (see the Dockerfile), and no test tool.

`uv pip install .` resolves afresh from pyproject.toml's ranges, so it installs releases
that no test has run against. `uv sync` and `uv run` add the default `dev` group unless told not to."""
import re
import shlex

import pytest

from tests._source import ROOT
from tests._uv import dev_tools, would_install

pytestmark = pytest.mark.guard


def _code() -> str:
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#")).replace("\\\n", " ")


def test_the_image_installs_python_deps_from_the_lock():
    code = _code()
    assert "uv sync --frozen" in code
    assert "uv pip install" not in code


def test_the_image_gets_no_test_tool(tmp_path):
    """Asks uv what the Dockerfile's own line would install, rather than reading its flags."""
    code = _code()
    assert not re.search(r"\buv run\b", code), "`uv run` installs the default group into the image"
    syncs = re.findall(r"\buv sync\b([^&|;\n]*)", code)
    assert syncs
    for n, flags in enumerate(syncs):
        installs = would_install(tmp_path / str(n), *shlex.split(flags))
        assert {"django", "uvicorn"} <= installs
        assert not dev_tools() & installs, f"the image would hold test tools: `uv sync{flags}` needs --no-default-groups"
