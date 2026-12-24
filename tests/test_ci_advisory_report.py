"""scripts/ci_advisory_report.py: a failed advisory check warns, and never fails the job."""
from __future__ import annotations

from scripts import ci_advisory_report as report

XML = """<testsuites><testsuite>
<testcase classname="tests.test_words" name="test_ok"/>
<testcase classname="tests.test_words" name="test_bad"><failure message="line one&#10;100% wrong">trace</failure></testcase>
<testcase classname="tests.test_words" name="test_broken"><error message="no fixture"/></testcase>
</testsuite></testsuites>"""


def test_each_failure_is_one_line_warning_and_the_job_passes(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    (tmp_path / "a.xml").write_text(XML)
    assert report.main([str(tmp_path / "a.xml"), "--markdown", str(tmp_path / "out.md")]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if "test_bad" in line][0].endswith("line one%0A100%25 wrong")
    assert "2 advisory check(s) failed." in lines
    assert "test_bad" in (tmp_path / "out.md").read_text() and "test_ok" not in (tmp_path / "out.md").read_text()


def test_a_run_that_wrote_no_report_is_said_not_read_as_clean(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert report.main([str(tmp_path / "missing.xml")]) == 0
    assert "did not run" in capsys.readouterr().out
