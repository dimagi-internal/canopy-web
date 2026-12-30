"""The REAL Claude Code draws a multi-question dialog, and the runner's own driver must answer it.

Claude Code redraws this dialog without notice. Each time, web answers filled in and were
never sent, for two weeks once, while every captured screen in the other tests still passed.
This one captures nothing: a scripted model on localhost asks, `claude` draws in a private
tmux, and the answers have to arrive back at the model. No account and no tokens.

    CANOPY_LIVE_DIALOG=1 pytest tests/test_live_dialog.py

Nightly in `.github/workflows/live-dialog.yml`, on the version the runners install next.
"""
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from canopy_runner import hooks, menu

pytestmark = pytest.mark.skipif(
    os.environ.get("CANOPY_LIVE_DIALOG") != "1",
    reason="set CANOPY_LIVE_DIALOG=1, with `claude` and `tmux` installed",
)

_API = Path(__file__).parents[2] / "canopy_acp" / "tests" / "scripted_api.py"
KEY = "not-a-key-only-for-the-scripted-api"


def _scripted_api():
    spec = importlib.util.spec_from_file_location("scripted_api", _API)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ask(question, header, *labels, multi=False):
    return {"question": question, "header": header, "multiSelect": multi,
            "options": [{"label": label, "description": f"About {label}"} for label in labels]}


class Terminal:
    """What the driver needs of `cdp_control`, on a tmux pane instead of emdash's."""

    def __init__(self, tmp_path):
        self.tmux = ["tmux", "-S", str(tmp_path / "tmux.sock"), "-f", "/dev/null"]

    def run(self, *args):
        return subprocess.run([*self.tmux, *args], check=True, capture_output=True, text=True).stdout

    def read_terminal(self, _session, **_):
        return self.run("capture-pane", "-p", "-t", "ask")

    def send_keys(self, _session, keys, **_):
        for key in keys:
            words = key.removeprefix(menu.TEXT_PREFIX)
            self.run("send-keys", "-t", "ask", "-l", "--", words)
            time.sleep(0.3)   # as separate key presses, not one paste


@pytest.fixture
def dialog(tmp_path):
    """dialog(questions) -> (terminal, api), with the dialog on screen."""
    for tool in ("claude", "tmux"):
        assert shutil.which(tool), f"{tool} is not installed"
    opened = []

    def go(questions):
        scripted = _scripted_api()
        api = scripted.ScriptedApi([[scripted.tool("toolu_1", "AskUserQuestion", questions=questions)],
                                    [scripted.text("DONE")]])
        opened.append(api.server.shutdown)
        cwd, config = tmp_path / "work", tmp_path / "claude"
        cwd.mkdir()
        config.mkdir()
        # Past the first-run screens: theme, this key, trust in this folder.
        (config / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True, "theme": "dark",
            "customApiKeyResponses": {"approved": [KEY[-20:]], "rejected": []},
            "projects": {str(cwd): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}}}))
        # Nothing of this machine's own sign-in, settings or session reaches it.
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TERM": "xterm-256color", "LANG": "C.UTF-8",
               "CLAUDE_CONFIG_DIR": str(config), "ANTHROPIC_BASE_URL": api.url, "ANTHROPIC_API_KEY": KEY,
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}
        terminal = Terminal(tmp_path)
        command = shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()), "claude", "CONTRACT-PROMPT"])
        terminal.run("new-session", "-d", "-s", "ask", "-x", "140", "-y", "50", "-c", str(cwd), command)
        opened.append(lambda: terminal.run("kill-server"))
        deadline = time.time() + 45
        while time.time() < deadline:
            if api.calls and menu.find_menu(terminal.read_terminal("ask")):
                return terminal, api
            time.sleep(0.3)
        pytest.fail("the runner sees no dialog on this screen:\n" + terminal.read_terminal("ask"))

    yield go
    for close in reversed(opened):
        close()


def _answer(monkeypatch, terminal, api, questions, selections, texts=None):
    monkeypatch.setattr(hooks, "held_questions", lambda *_: [
        {"index": i, **q} for i, q in enumerate(questions)])
    outcome, screen = hooks.answer_menu_with(terminal, "ask", None, selections=selections, texts=texts)
    assert outcome == hooks.ANSWERED, f"{outcome}: {screen}\n{terminal.read_terminal('ask')}"
    deadline = time.time() + 20
    while len(api.calls) < 2 and time.time() < deadline:
        time.sleep(0.2)
    assert len(api.calls) == 2, "the answers never reached the model:\n" + terminal.read_terminal("ask")
    return api.calls[1].split('"tool_result"')[-1]


def test_every_question_is_answered_and_sent(dialog, monkeypatch):
    questions = [ask("Which colours should we use?", "Colours", "Red", "Blue", "Green", multi=True),
                 ask("Which size should it be?", "Size", "Small", "Large")]
    terminal, api = dialog(questions)
    got = _answer(monkeypatch, terminal, api, questions, [[1, 3], [2]])
    assert "Red" in got and "Green" in got and "Large" in got
    assert "Blue" not in got and "Small" not in got


def test_words_of_your_own_are_sent_with_the_picks(dialog, monkeypatch):
    questions = [ask("Which colours should we use?", "Colours", "Red", "Blue", multi=True),
                 ask("Which size should it be?", "Size", "Small", "Large")]
    terminal, api = dialog(questions)
    got = _answer(monkeypatch, terminal, api, questions, [[2], []], ["and some teal", "between the two"])
    assert "Blue" in got and "and some teal" in got and "between the two" in got


def test_one_question_is_answered_with_its_number(dialog, monkeypatch):
    questions = [ask("Which size should it be?", "Size", "Small", "Large")]
    terminal, api = dialog(questions)
    assert "Large" in _answer(monkeypatch, terminal, api, questions, [[2]])
