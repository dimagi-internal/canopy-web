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
