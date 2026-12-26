"""What reads as a mistake or as spam in one email, and what must NOT (docs/architecture/app-email.md)."""
from __future__ import annotations

import datetime as dt

import pytest

from apps.workspace_apps.app_email import checks

NOW = dt.datetime(2030, 1, 10, 12, tzinfo=dt.UTC)


def _codes(reasons):
    return [r.code for r in reasons]


@pytest.mark.parametrize("addr,code", [
    ("ada@example.org", "address"), ("a@b", "address"), ("a..b@dimagi.com", "address"), ("a b@dimagi.com", "address"),
    ("x@site.test", "address"), ("test@dimagi.com", "address_test"), ("ada@gmial.com", "address_typo"),
    ("ada@gmail.co", "address_typo"), ("ada@hotmial.com", "address_typo"), ("ada@yahooo.com", "address_typo")])
def test_an_address_that_is_broken_reserved_or_mistyped(addr, code):
    assert _codes(checks.address(addr)) == [code]


@pytest.mark.parametrize("addr", ["ada@gmail.com", "o'neill+jobs@mail.com", "ada@ymail.com", "ada@dimagi.com",
                                  "a.very-long_name@sub.domain.co.uk", "info@gmx.de", "contest@dimagi.com"])
def test_an_ordinary_address_is_fine(addr):
    assert checks.address(addr) == []


@pytest.mark.parametrize("subject,body,values,missing,code", [
    ("Hi", "Dear ,", [], ["name"], "unfilled"), ("Hi", "Hi {{name}}", [], [], "unfilled"),
    ("Hi", "Hi null", [("name", "null")], [], "unfilled"), ("Hi", "Hi None,", [], [], "unfilled"),
    ("Hi", "Hi [object Object]", [], [], "unfilled"), ("Hi", "Total: NaN", [], [], "unfilled"),
    ("Hi", "It is undefined", [], [], "unfilled"), ("Hi [First Name]", "x", [], [], "unfilled"),
    ("Hi", "Hi <<Name>>", [], [], "unfilled"), ("", "text", [], [], "empty"), ("s", "  \n", [], [], "empty"),
    ("a\nBcc: x@y.com", "text", [], [], "header"), ("Hi", "lorem ipsum dolor", [], [], "test_words"),
    ("test", "words", [], [], "test_words"), ("Hi", "test test", [], [], "test_words"),
    ("Hi", "TODO write this", [], [], "test_words")])
def test_words_that_read_as_a_mistake(subject, body, values, missing, code):
    assert _codes(checks.words(subject, body, values=values, missing=missing)) == [code]


@pytest.mark.parametrize("body", [
    "None of the times work for us.", "The offer is null and void after Friday.", "You will take a coding test.",
    "Testing engineer, QA team", "Todo el equipo te espera.", "Bring your test results to the interview.",
    "We tested several options [see below].", "Latest news from the Contest team", "Thank you, Nan", "The Null Island crew"])
def test_ordinary_prose_is_not_a_mistake(body):
    assert checks.words("About your application", body, values=[("name", "Ada")], missing=[]) == []


@pytest.mark.parametrize("text,code", [
    ("see https://bit.ly/x", "shortener"), ("see www.tinyurl.com/x", "shortener"), ("https://1.2.3.4/a", "link_odd"),
    ("https://dimagi.com@evil.io/a", "link_odd"), ("https://dіmagi.com/", "link_odd"), ("http://evil.io/a", "link"),
    ("https://evil.io\\.dimagi.com/x", "link_odd"), ("https://bit.ly./x", "shortener"), ("see bit.ly/x", "shortener"),
    ("log in at evil.io/login", "link"), ("https://evil.io:443/a", "link"), ("https://[::1]/a", "link_odd"),
    ("https://notdimagi.com/", "link"), ("https://dimagi.com.evil.io/", "link")])
def test_a_link_the_app_did_not_name(text, code):
    assert _codes(checks.link_reasons(text, hosts={"dimagi.com"}, exact=set())) == [code]


def test_links_the_app_named_are_fine():
    text = "See https://www.dimagi.com/jobs. Or https://meet.x.io/abc, or (https://help.dimagi.com/a)."
    assert checks.link_reasons(text, hosts={"dimagi.com"}, exact={"https://meet.x.io/abc"}) == []


@pytest.mark.parametrize("name,ok", [
    ("Ada Lovelace", True), ("Siobhán O’Neill-Smith", True), ("अमृता शेरगिल", True), ("José Á. da Silva, Jr.", True), ("李小龍", True),
    ("Buy now at evil.io", False), ("http://evil.io", False), ("You won! Click", False), ("call 555 1234", False),
    ("a@b.com", False), ("x" * 61, False), ("one two three four five six seven", False)])
def test_what_reads_as_a_name(name, ok):
    assert checks.reads_as_name(name) is ok


def test_canopys_name_cannot_be_borrowed():
    assert _codes(checks.passes_as_canopy("C4nopy Support, Acme", "Hi")) == ["imitates"]
    assert _codes(checks.passes_as_canopy("Саnоpy, Acme", "Hi")) == ["imitates"]  # Cyrillic letters
    assert _codes(checks.passes_as_canopy("Hiring, Acme", "Your Canopy password")) == ["imitates"]
    assert checks.passes_as_canopy("Hiring, Acme", "Rainforest canopy researcher") == []


def test_an_invite_for_a_past_or_unread_time():
    ago = NOW - dt.timedelta(hours=1)
    assert _codes(checks.invite(start=ago, zoned=True, now=NOW)) == ["past"]
    assert _codes(checks.invite(start=ago, zoned=False, now=NOW)) == ["invite_zone"]  # not past everywhere yet
    assert _codes(checks.invite(start=NOW - dt.timedelta(days=2), zoned=False, now=NOW)) == ["past"]
    assert _codes(checks.invite(start=None, zoned=True, now=NOW)) == ["invite_time"]
    assert checks.invite(start=NOW + dt.timedelta(hours=1), zoned=True, now=NOW) == []


@pytest.mark.parametrize("text", ["Either and/or both, 24/7.", "Write to a@evil.io/x", "e.g. this", "on 12.05/13.05",
                                  "https://www.dimagi.com:443/jobs, dimagi.com/jobs."])
def test_what_is_no_link_of_somebody_elses(text):
    assert checks.link_reasons(text, hosts={"dimagi.com"}, exact=set()) == []
