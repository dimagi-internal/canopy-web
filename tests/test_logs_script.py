"""scripts/logs.py: what it puts in a query, and that a value is never cut without saying so."""
import importlib.util
import pathlib

import pytest

_spec = importlib.util.spec_from_file_location(
    "logs_script", pathlib.Path(__file__).resolve().parent.parent / "scripts" / "logs.py")
logs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(logs)


@pytest.mark.parametrize("text", ['a" or 1=1', "a | delete", "a\nb", "it's"])
def test_a_text_that_could_change_the_query_is_refused(text):
    with pytest.raises(SystemExit):
        logs.queries("refused", where=text)
    with pytest.raises(SystemExit):
        logs.queries("request", text)


def test_a_runner_is_looked_up_by_the_name_its_key_is_logged_under():
    assert 'credential = "runner_key:box-1"' in logs.queries("runner", "box-1")[1][1]


def test_a_brokers_records_are_found_by_runner_agent_or_turn():
    [(_, query)] = logs.queries("broker", "box-1")
    assert 'caller = "box-1" or agent = "box-1" or turn = "box-1"' in query
    assert "caller =" not in logs.queries("broker")[0][1]


def test_a_cut_value_says_it_was_cut_and_a_traceback_gets_room():
    text = logs.show([{"message": "m" * 400, "exc_info": "e" * 900, "@ptr": "p", "ms": "12.75"}])
    assert "m" * 300 + "…" in text and "e" * 900 in text and "ms=13" in text


def _aws_with_profiles(monkeypatch, *here):
    """An `aws` that knows only the profiles in `here`; returns the profiles it was asked with."""
    asked = []

    def run(cmd, **kwargs):
        profile = cmd[cmd.index("--profile") + 1] if "--profile" in cmd else ""
        asked.append(profile)
        if profile not in here:
            said = (f"The config profile ({profile}) could not be found" if profile
                    else "An error occurred (NoCredentials): Unable to locate credentials.")
            return logs.subprocess.CompletedProcess(cmd, 255, "", said)
        out = '{"queryId": "q"}' if "start-query" in cmd else '{"status": "Complete", "results": []}'
        return logs.subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(logs.subprocess, "run", run)
    return asked


@pytest.mark.parametrize("args", [["--profile", "hal-read"], []])
def test_a_machine_without_the_profile_reads_with_labs_read_and_says_so(monkeypatch, capsys, args):
    asked = _aws_with_profiles(monkeypatch, "labs-read")
    assert logs.main(["runner", "box-1", *args]) == 0
    said = capsys.readouterr()
    assert said.err.count("read with 'labs-read' instead") == 1 and "(nothing)" in said.out
    assert asked.count("labs-read") == 4, "the second query goes straight to the profile that worked"


def test_with_no_profile_at_all_it_names_the_command_that_adds_one(monkeypatch):
    _aws_with_profiles(monkeypatch)
    with pytest.raises(SystemExit, match="canopy aws profile --role labs-read"):
        logs.main(["errors", "--profile", "hal-read"])
