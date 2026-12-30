"""A mail domain is judged by what its own name servers say now, not by a shared resolver's old copy."""
import dns.flags
import dns.message
import dns.rcode
import dns.rrset
import pytest
from django.core.cache import cache

from apps.mail import dns as mail_dns
from apps.mail import domains, zones
from apps.mail.models import MailDomain, MailDomainShare
from apps.workspaces.models import Workspace, WorkspaceMembership
from apps.workspaces.testing import a_user
from tests.fixtures.accounts import logged_in

TLD, NEW, OLD = "192.5.6.30", "108.162.192.1", "97.74.100.1"
CANOPY = "10 inbound-smtp.us-east-1.amazonaws.com."
BEFORE = ["0 smtp.oldhost.example.", "10 mailstore1.oldhost.example."]


class Internet:
    """Name servers by address: what each holds, and to whom it hands a zone on."""

    def __init__(self):
        self.holds: dict[str, dict] = {TLD: {}, NEW: {}}
        self.delegates = {TLD: {"example.com.": [("ns1.newhost.net.", NEW)]}}
        self.down: set[str] = set()
        self.unanswered: set[str] = set()
        self.asked: list[str] = []
        self.resolver = {("com.", "NS"): ["a.gtld-servers.net."], ("a.gtld-servers.net.", "A"): [TLD]}

    def send(self, question, server, timeout):
        return dns.message.from_wire(self._answer(question, server).to_wire())

    def _answer(self, question, server):
        self.asked.append(server)
        q = question.question[0]
        if server in self.down or q.name.to_text() in self.unanswered:
            raise dns.exception.Timeout
        answer = dns.message.make_response(question)
        for zone, hosts in self.delegates.get(server, {}).items():
            if q.name.is_subdomain(dns.name.from_text(zone)):
                answer.authority.append(dns.rrset.from_text(zone, 60, "IN", "NS", *[h for h, _ in hosts]))
                answer.additional += [dns.rrset.from_text(h, 60, "IN", "A", a) for h, a in hosts if a]
                return answer
        if server not in self.holds:
            answer.set_rcode(dns.rcode.REFUSED)
            return answer
        answer.flags |= dns.flags.AA
        for rtype in (dns.rdatatype.to_text(q.rdtype), "CNAME"):
            values = self.holds[server].get((q.name.to_text(), rtype))
            if values:
                answer.answer.append(dns.rrset.from_text(q.name, 60, "IN", rtype, *values))
                break
        return answer


@pytest.fixture
def internet(monkeypatch):
    net = Internet()
    monkeypatch.setattr(zones.Zones, "ask", zones.Zones.ask.real)
    monkeypatch.setattr(zones, "_send", net.send)
    monkeypatch.setattr(zones, "_by_resolver", lambda name, rtype: net.resolver.get((str(name), rtype), []))
    monkeypatch.setattr(mail_dns, "_resolve", lambda *asked: BEFORE if asked == ("example.com", "MX") else [])
    return net


def _switch(net):
    net.holds[NEW] = {("example.com.", "MX"): [CANOPY],
                      ("t1._domainkey.example.com.", "CNAME"): ["t1.dkim.amazonses.com."],
                      ("example.com.", "TXT"): ['"v=spf1 include:amazonses.com " "-all"']}


@pytest.fixture
def domain(db):
    owner = a_user("mail@dimagi.com")
    ws = Workspace.objects.create(slug="mailers", display_name="Mailers", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role="owner")
    return MailDomain.objects.create(workspace=ws, name="example.com", status="verified", dkim_tokens=["t1"])


def _rows(d):
    return {r.purpose: r for r in domains.records(d)}


def test_right_after_a_switch_the_flag_and_the_rows_agree_with_the_domains_servers(internet, domain):
    _switch(internet)
    d = domains.refresh(domain, force=True)
    rows = _rows(d)
    assert (d.receiving, d.mx_provider) == (True, "canopy (Amazon SES)")
    assert (rows["mx"].ok, rows["mx"].found) == (True, [CANOPY])
    assert rows["dkim-1"].ok and rows["spf"].ok and not rows["dmarc"].ok
    assert {r.note for r in rows.values()} == {""}      # what is missing is really missing
    assert internet.asked.count(TLD) == 1               # the way there is found once


def test_when_its_servers_do_not_answer_the_rows_say_the_answer_may_be_old(internet, domain):
    _switch(internet)
    internet.down.add(NEW)
    d = domains.refresh(domain, force=True)
    rows = _rows(d)
    assert (d.receiving, rows["mx"].ok, rows["mx"].found) == (False, False, BEFORE)
    assert rows["mx"].note == mail_dns.MAYBE_OLD
    assert internet.asked.count(NEW) == 2               # one that is down is not waited for again on every row


def test_a_server_that_does_not_serve_the_domain_is_passed_over(internet):
    _switch(internet)
    internet.delegates[TLD]["example.com."] = [("ns0.newhost.net.", OLD), ("ns1.newhost.net.", NEW)]
    assert zones.Zones().ask("example.com", "MX") == [CANOPY]


def test_name_servers_named_without_an_address_are_looked_up(internet):
    _switch(internet)
    internet.delegates[TLD]["example.com."] = [("ns1.newhost.net.", "")]
    internet.resolver[("ns1.newhost.net.", "A")] = [NEW]
    assert zones.Zones().ask("example.com", "MX") == [CANOPY]


def test_an_alias_is_followed_to_the_other_domains_servers(internet):
    internet.holds[NEW] = {("_dmarc.example.com.", "CNAME"): ["policy.example.net."],
                           ("policy.example.net.", "TXT"): ['"v=DMARC1; p=none"']}
    internet.resolver[("net.", "NS")] = ["a.gtld-servers.net."]
    internet.delegates[TLD]["example.net."] = [("ns1.newhost.net.", NEW)]
    assert zones.Zones().ask("_dmarc.example.com", "TXT") == ["v=DMARC1; p=none"]
    internet.holds[NEW] = {("a.example.com.", "CNAME"): ["b.example.com."],
                           ("b.example.com.", "CNAME"): ["a.example.com."]}
    with pytest.raises(zones.Unreachable):
        zones.Zones().ask("a.example.com", "TXT")


@pytest.mark.parametrize("inside", ["10.0.0.2", "127.0.0.1", "169.254.169.253", "100.64.0.1", "224.0.0.251"])
def test_a_domain_cannot_send_canopy_to_a_machine_inside_its_network(internet, inside):
    _switch(internet)
    internet.delegates[TLD]["example.com."] = [("ns1.newhost.net.", inside)]
    with pytest.raises(zones.Unreachable):
        zones.Zones().ask("example.com", "MX")
    assert inside not in internet.asked


def test_slow_servers_do_not_hold_a_check_up(internet, monkeypatch):
    _switch(internet)
    look = zones.Zones()
    look._until = 0
    with pytest.raises(zones.Unreachable):
        look.ask("example.com", "MX")
    assert internet.asked == []


def test_one_name_nobody_answers_for_does_not_make_the_other_rows_old(internet, domain):
    _switch(internet)
    internet.unanswered = {"t1._domainkey.example.com.", "t2._domainkey.example.com."}
    domain.dkim_tokens = ["t1", "t2"]
    d = domains.refresh(domain, force=True)
    rows = _rows(d)
    assert [rows[p].note for p in ("dkim-1", "dkim-2")] == [mail_dns.MAYBE_OLD] * 2
    assert rows["spf"].ok and rows["dmarc"].note == rows["mail-from-mx"].note == ""
    assert d.receiving and rows["mx"].ok


def test_every_answer_about_a_domain_agrees_with_itself(internet, domain):
    """However long ago it was refreshed: the page's list, a changed setting, a refresh too soon after another."""
    c = logged_in(domain.workspace.created_by)
    url = "/api/mail/domains/mailers"

    def answers():
        yield c.patch(f"{url}/{domain.pk}", {"daily_send_cap": 50}, content_type="application/json").json()
        yield c.get(url).json()["items"][0]
        yield c.post(f"{url}/{domain.pk}/refresh").json()

    for switched in (False, True):
        if switched:
            _switch(internet)
        else:
            internet.holds[NEW] = {("example.com.", "MX"): BEFORE}
        cache.clear()                                   # the rows' minute is over, whatever the domain's last check says
        for out in answers():
            row = next(r for r in out["records"] if r["purpose"] == "mx")
            assert (out["receiving"], row["ok"]) == (switched, switched), out


def test_a_name_too_long_to_look_up_is_an_answer_not_a_crash(internet):
    with pytest.raises(zones.Unreachable):
        zones.Zones().ask("_dmarc." + "a" * 60 + ("." + "b" * 60) * 3 + ".com", "TXT")


def test_a_silent_name_server_costs_a_check_its_wait_once(internet, domain, monkeypatch):
    """Two of four never answer: the others are asked first from then on, and no row falls back to an old answer."""
    _switch(internet)
    silent = ["97.74.100.1", "97.74.100.2"]
    internet.down.update(silent)
    internet.delegates[TLD]["example.com."] = [(f"ns{n}.newhost.net.", a) for n, a in enumerate([*silent, NEW])]
    clock = [0.0]
    monkeypatch.setattr(zones.time, "monotonic", lambda: clock[0])

    def send(question, server, timeout):
        if server in silent:
            clock[0] += timeout
        return internet.send(question, server, timeout)
    monkeypatch.setattr(zones, "_send", send)
    d = domains.refresh(domain, force=True)
    assert d.receiving and {r.note for r in _rows(d).values()} == {""}
    assert clock[0] == 2 * zones._SERVER_SECONDS


def test_a_change_made_just_after_the_page_was_opened_is_seen_by_the_next_refresh(internet, domain):
    owner = domain.workspace.created_by
    shared = Workspace.objects.create(slug="sister", display_name="Sister", created_by=owner)
    WorkspaceMembership.objects.create(workspace=shared, user=owner, role="owner")
    MailDomainShare.objects.create(domain=domain, workspace=shared, daily_send_cap=10)
    c = logged_in(owner)
    assert not c.get("/api/mail/domains/mailers").json()["items"][0]["receiving"]
    _switch(internet)
    assert c.post(f"/api/mail/domains/mailers/{domain.pk}/refresh").json()["receiving"]
    assert c.get("/api/mail/domains/sister").json()["items"][0]["receiving"]


def test_a_workspace_a_domain_is_shared_with_does_not_wait_for_its_owner_to_look(internet, domain):
    owner = domain.workspace.created_by
    shared = Workspace.objects.create(slug="sister", display_name="Sister", created_by=owner)
    WorkspaceMembership.objects.create(workspace=shared, user=owner, role="owner")
    MailDomainShare.objects.create(domain=domain, workspace=shared, daily_send_cap=10)
    _switch(internet)
    assert logged_in(owner).get("/api/mail/domains/sister").json()["items"][0]["receiving"]
