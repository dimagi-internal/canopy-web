"""A product's own automatic mail (`apps/mail/product_mail.py`): real signed requests from the SDK's client, through the
real routes, with only the provider (SES) faked. What matters: off until an admin says so, never the caller's sender,
never twice, never more than its share, never again after a bounce, and nothing of what it said kept anywhere."""
from __future__ import annotations

import email
import json
import logging
import time
from datetime import timedelta
from email import policy
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from canopy_sdk import products as wire
from canopy_sdk.keys import generate_private_key, public_pem
from django.apps import apps as django_apps
from django.db import connection
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.mail import agent_mail, inbound, parse, product_html, product_mail, reputation, ses
from apps.mail.models import (
    MailDomain,
    MailInboundLog,
    MailMessage,
    MailProductSend,
    MailProductSender,
    MailProductSuppression,
    MailRoute,
)
from apps.products.models import Product, ProductKey
from apps.tokens.models import AppCredential
from tests._speed import limit
from tests.fixtures.accounts import logged_in, member_named, owned_workspace, user_named
from tests.fixtures.http_calls import send_json

pytestmark = pytest.mark.django_db
BASE = "https://canopy.example.org"
TOKEN = "Zx81sPq7LmN4vTb2"
SECRET = f"https://games.example.org/reset?token={TOKEN}"
CODE = "zebrafinch"                                               # a secret that is a plain word, not a link
TEXT = f"Set a new password:\n\n{SECRET}\nor say {CODE}\n"
HTML = (f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>Password</title></head><body><p>Or say {CODE} &amp; go</p>'
        f'<p><a href="{SECRET}" style="background:#1a56db;color:rgb(255,255,255);padding:12px 20px">Set a password</a></p>'
        '</body></html>')


@pytest.fixture
def w(settings, monkeypatch):
    settings.MAIL_ENABLED = True
    settings.CANOPY_PUBLIC_BASE_URL = BASE
    owner = user_named("olive")
    ws = owned_workspace("marsh", owner)
    key = generate_private_key("EdDSA")
    site = AppCredential.create_credential(name="games-site", created_by=owner, workspace=ws)
    site.public_keys = [public_pem(key)]
    site.save(update_fields=["public_keys"])
    product = Product.objects.create(slug="games", name="Marsh Games", workspace=ws, site=site)
    domain = MailDomain.objects.create(workspace=ws, name="marsh.org", status="verified", daily_send_cap=20)
    sent = []

    def send_raw(**kw):
        sent.append(kw)
        return f"ses-{len(sent)}"

    monkeypatch.setattr(ses, "send_raw", send_raw)
    return type("W", (), dict(owner=owner, ws=ws, key=key, product=product, domain=domain, sent=sent))


def _http(method, url, body, headers):
    path = urlsplit(url).path
    kw = {"HTTP_AUTHORIZATION": headers["Authorization"]}
    r = Client().get(path, **kw) if method == "GET" else Client().post(path, data=body, content_type="application/json", **kw)
    return r.status_code, r.content


def games(w, send=_http):
    return wire.ProductClient("games", canopy_url=BASE, site_name="games-site", signing_key=w.key, workspace="marsh", send=send)


def mail(w, to="pat@home.example", key="reset-0001", subject="Your new password", text=TEXT, html=None, **kw):
    return games(w, **kw).send_mail(to, subject, text, idempotency_key=key, html=html)


def refused(call):
    with pytest.raises(wire.ProductError) as e:
        call()
    return e.value.status, e.value.code


def setting_url(w, slug="games"):
    return f"/api/mail/domains/marsh/{w.domain.pk}/products/{slug}"


def turn_on(w, user=None, slug="games", **body):
    return send_json(logged_in(user or w.owner), "put", setting_url(w, slug),
                     {"enabled": True, "local_part": "games", "daily_cap": 5, **body})


def listed(w):
    return logged_in(w.owner).get(f"/api/mail/domains/marsh/{w.domain.pk}/products").json()


def event(kind, ses_id="ses-1", source="games@marsh.org", **kw):
    reputation.record({"eventType": kind, "mail": {"messageId": ses_id, "source": source,
                                                   "timestamp": timezone.now().isoformat()}, **kw})


def bounce(address="pat@home.example", kind="Permanent", **kw):
    event("Bounce", bounce={"bounceType": kind, "bouncedRecipients": [{"emailAddress": address}]}, **kw)


def everything_stored():
    """Every row of every table, as text."""
    out = []
    for model in django_apps.get_models():
        if model._meta.managed and not model._meta.proxy:
            out += [repr(row) for row in model.objects.values_list()]
    return "\n".join(out)


# ---- off until an admin says so, and never the caller's sender ---------------------------------------------------

def test_off_until_an_admin_turns_it_on_then_sends_as_the_address_they_named(w):
    assert refused(lambda: mail(w)) == (409, "not_enabled")
    assert turn_on(w).status_code == 200
    assert mail(w) == {"status": "sent", "duplicate": False, "sent_today": 1, "daily_limit": 5}
    [one] = w.sent
    assert (one["from_addr"], one["to"], one["once"]) == ("games@marsh.org", ["pat@home.example"], True)
    msg = email.message_from_bytes(one["raw"], policy=policy.default)
    assert str(msg["From"]) == "Marsh Games <games@marsh.org>"
    assert (msg["To"], msg["Subject"], msg["Auto-Submitted"]) == ("pat@home.example", "Your new password", "auto-generated")
    assert msg.get_content_type() == "text/plain" and SECRET in msg.get_content()


def test_turning_it_off_stops_it(w):
    turn_on(w)
    turn_on(w, enabled=False)
    assert refused(lambda: mail(w)) == (409, "not_enabled")
    assert not w.sent


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_only_an_admin_or_owner_turns_it_on(w, role):
    assert turn_on(w, member_named(w.ws, "mel", role)).status_code == 403
    assert not MailProductSender.objects.exists()


def test_an_admin_may_and_a_stranger_may_not(w):
    assert turn_on(w, member_named(w.ws, "ann", "admin")).status_code == 200
    assert turn_on(w, user_named("stranger")).status_code == 404


def test_a_product_of_another_workspace_cannot_be_given_this_domain(w):
    Product.objects.create(slug="other", name="Other", workspace=owned_workspace("elsewhere", w.owner))
    assert turn_on(w, slug="other").status_code == 404


def test_a_product_that_moved_to_another_workspace_can_no_longer_send(w):
    turn_on(w)
    other = owned_workspace("elsewhere", w.owner)
    Product.objects.filter(pk=w.product.pk).update(workspace=other)
    _, key = ProductKey.mint(Product.objects.get(pk=w.product.pk), by=w.owner)
    body = json.dumps({"to": "pat@home.example", "subject": "s", "text": "t", "idempotency_key": "k-0000001"}).encode()
    status, raw = _http("POST", wire.endpoint_url(BASE, "mail"), body, {"Authorization": f"Bearer {key}"})
    assert status == 409 and b"not_enabled" in raw


@pytest.mark.parametrize("local", ["*", "canopy-forwarder", "dmarc", "two words", "a@b"])
def test_the_address_must_be_one_the_product_may_have(w, local):
    assert turn_on(w, local_part=local).status_code == 422


def test_an_agents_own_address_is_never_given_to_a_product(w):
    Agent.objects.create(slug="bailey", name="Bailey", email="bailey@marsh.org", workspace=w.ws)
    assert turn_on(w, local_part="bailey").status_code == 409


def test_two_products_never_share_an_address_and_one_never_has_two(w):
    turn_on(w)
    Product.objects.create(slug="second", name="Second", workspace=w.ws)
    assert turn_on(w, slug="second").status_code == 409
    w.domain = MailDomain.objects.create(workspace=w.ws, name="marsh.net", status="verified", daily_send_cap=20)
    assert turn_on(w).status_code == 409                          # still sends from the first


def test_the_caller_cannot_name_a_sender_or_anything_else(w):
    turn_on(w)
    for extra in ("from", "from_address", "sender", "cc", "reply_to"):
        status, raw = _signed(w, {"to": "pat@home.example", "subject": "s", "text": TEXT,
                                  "idempotency_key": "k-0000001", extra: "ceo@marsh.org"})
        assert status == 422 and TOKEN.encode() not in raw
    assert not w.sent


def _signed(w, payload):
    url, body = wire.endpoint_url(BASE, "mail"), json.dumps(payload).encode()
    token = wire.request_token("games-site", w.key, url, "games", body=body, method="POST", workspace="marsh")
    return _http("POST", url, body, {"Authorization": f"Bearer {token}"})


@pytest.mark.parametrize("change", [
    {"to": ["a@home.example", "b@home.example"]}, {"to": "a@home.example, b@home.example"}, {"to": "pat"},
    {"to": "pat@home.example\nBcc: x@y.example"}, {"subject": "two\nlines"}, {"subject": "s" * 201}, {"subject": "  "},
    {"text": ""}, {"text": "t" * 10_001}, {"idempotency_key": "short"},
    {"html": ""}, {"html": "h" * 50_001}, {"text": None, "html": HTML},
])
def test_one_person_one_line_and_a_bounded_text(w, change):
    turn_on(w)
    status, _ = _signed(w, {"to": "pat@home.example", "subject": "s", "text": "t", "idempotency_key": "k-0000001", **change})
    assert status == 422 and not w.sent and not MailProductSend.objects.exists()


def test_the_longest_text_and_subject_go(w):
    turn_on(w)
    assert mail(w, subject="s" * 200, text="t" * 10_000)["status"] == "sent"


def test_a_product_key_works_too_and_a_person_does_not(w):
    turn_on(w)
    _, key = ProductKey.mint(w.product, by=w.owner)
    client = wire.ProductClient("games", canopy_url=BASE, key=key, send=_http)
    assert client.send_mail("pat@home.example", "s", TEXT, idempotency_key="k-0000001")["status"] == "sent"
    assert logged_in(w.owner).post("/api/product/v1/mail", data="{}", content_type="application/json").status_code == 401


# ---- HTML beside the text ----------------------------------------------------------------------------------------

def test_html_goes_beside_the_text(w):
    turn_on(w)
    assert mail(w, html=HTML)["status"] == "sent"
    msg = email.message_from_bytes(w.sent[0]["raw"], policy=policy.default)
    assert msg.get_content_type() == "multipart/alternative"
    plain, rich = msg.iter_parts()                                # the last part is the one a mail program prefers
    assert (plain.get_content_type(), plain.get_content()) == ("text/plain", TEXT)
    assert (rich.get_content_type(), rich.get_content().strip()) == ("text/html", HTML)


def test_no_html_and_null_are_the_same_message(w):
    turn_on(w)
    mail(w)
    status, raw = _signed(w, {"to": "pat@home.example", "subject": "Your new password", "text": TEXT, "html": None,
                              "idempotency_key": "reset-0001"})
    assert status == 200 and json.loads(raw)["duplicate"] is True


def test_a_text_only_message_keeps_the_hash_stored_before_there_was_html():
    """Keys live for 30 days, so a retry across the release that added HTML must still match."""
    assert product_mail._message("a@b.example", "s", "text", None) == "11:a@b.example1:s4:text"


def test_the_html_is_part_of_what_the_key_stands_for(w):
    turn_on(w)
    mail(w, html=HTML)
    assert mail(w, html=HTML)["duplicate"] is True
    assert refused(lambda: mail(w, html=HTML.replace("Or", "And"))) == (409, "key_reused")
    assert refused(lambda: mail(w)) == (409, "key_reused")
    mail(w, key="reset-0002")
    assert refused(lambda: mail(w, key="reset-0002", html=HTML)) == (409, "key_reused")
    assert len(w.sent) == 2


@pytest.mark.parametrize("part", [
    '<img src="https://x.example/p.png">', '<IMG SRC=x>', '<img src="data:image/png;base64,AA">', "<script>x()</script>",
    "<form action='https://x.example'></form>", "<button>Go</button>", "<input name=a>", "<iframe src='https://x.example'></iframe>",
    "<style>p{color:red}</style>", '<link rel="stylesheet" href="https://x.example/a.css">', '<base href="https://x.example">',
    "<svg></svg>", "<!-- hidden -->", "<!--[if mso]><p>x</p><![endif]-->", "<![CDATA[x]]>", "<?xml version='1.0'?>",
    '<!DOCTYPE html SYSTEM "https://x.example/a.dtd">', '<p onclick="x()">a</p>', '<table background="https://x.example/p.png"></table>',
    '<meta http-equiv="refresh" content="0;url=https://x.example">', '<a href="javascript:x()">a</a>', '<a href="http://x.example">a</a>',
    '<a href="&#106;avascript:x()">a</a>', '<a href="/reset">a</a>', "<a href>a</a>", '<a href="https://x.example/a b">a</a>',
    '<p style="background:url(https://x.example/p.png)">a</p>', '<p style="background:URL (x)">a</p>',
    '<p style="background:u\\72l(x)">a</p>', '<p style="background:u/**/rl(x)">a</p>', '<p style="background:&#117;rl(x)">a</p>',
    "<p style='background:image-set(\"https://x.example/p.png\" 1x)'>a</p>", '<p style="@import x">a</p>',
    "1 < 2", "</img>", "<img src=x", "<p", '<a href="http\u017f://x.example">a</a>', '<meta charset="utf-7">',
    f'<p title="&#{"9" * 4400}">a</p>', f"&#{'9' * 4400};", '<p style="background:calc(url(x))">a</p>',
])
def test_html_that_fetches_runs_or_submits_is_refused_and_nothing_is_sent(w, part):
    turn_on(w)
    assert refused(lambda: mail(w, html=f"<p>Hello</p>{part}")) == (422, "bad_html")
    assert not w.sent and not MailProductSend.objects.exists()


@pytest.mark.parametrize("html", ["   ", "<p>&nbsp;</p>", "<title>Only a title</title>", "<p></p>"])
def test_html_that_shows_nothing_is_refused(w, html):
    turn_on(w)
    assert refused(lambda: mail(w, html=html)) == (422, "bad_html")


@pytest.mark.parametrize("html", ["&#72;&#105;", "<p>&copy;</p>", '<p style="color:RGB (1,2,3);width:calc(1px + 2px)">a</p>',
                                  '<a href="HTTPS://x.example/?a=1&amp;b=2">a</a>', '<a href="mailto:pat@home.example">a</a>'])
def test_ordinary_html_goes(w, html):
    turn_on(w)
    assert mail(w, html=html)["status"] == "sent"


@pytest.mark.parametrize("style", ["a" * 49_000, " " * 49_000, "a" + " " * 49_000, "rgb(" * 12_000, "(" * 49_000])
def test_a_long_style_is_judged_at_once(style):
    """Quadratic, this took 20 seconds and held the whole worker."""
    started = time.process_time()
    product_html._style_ok(style)
    assert time.process_time() - started < limit(1)


def test_a_refusal_says_where_and_never_quotes_the_message(w):
    turn_on(w)
    with pytest.raises(wire.ProductError) as e:
        mail(w, html=f"<p>Hello</p>\n<{CODE} {TOKEN}>")
    assert "line 2, column 1" in str(e.value) and CODE not in str(e.value) and TOKEN not in str(e.value)
    status, raw = _signed(w, {"to": "pat@home.example", "subject": "s", "text": TEXT, "idempotency_key": "k-0000001",
                              "html": SECRET * 2000})
    assert status == 422 and TOKEN.encode() not in raw


def test_the_longest_html_goes(w):
    turn_on(w)
    assert mail(w, html="<p>" + "h" * 49_997)["status"] == "sent"


# ---- never twice -------------------------------------------------------------------------------------------------

def test_a_retry_with_the_same_key_answers_and_sends_nothing(w):
    turn_on(w)
    mail(w)
    assert mail(w) == {"status": "sent", "duplicate": True, "sent_today": 1, "daily_limit": 5}
    event("Delivery")
    assert mail(w)["status"] == "delivered"
    assert len(w.sent) == 1


@pytest.mark.parametrize("change", [{"to": "sam@home.example"}, {"subject": "Other"}, {"text": "Other"}])
def test_a_key_used_for_another_message_is_refused(w, change):
    turn_on(w)
    mail(w)
    assert refused(lambda: mail(w, **change)) == (409, "key_reused")
    assert len(w.sent) == 1


def test_a_captured_request_cannot_be_replayed(w):
    turn_on(w)
    seen = []

    def capture(*request):
        seen.append(request)
        return _http(*request)

    mail(w, send=capture)
    status, raw = _http(*seen[0])
    assert status == 401 and b"replayed" in raw and len(w.sent) == 1


def test_the_key_is_taken_before_the_provider_is_called(w, monkeypatch):
    turn_on(w)
    during = []

    def send_raw(**kw):
        during.append((MailProductSend.objects.get().status, refused(lambda: mail(w))))
        return "ses-1"

    monkeypatch.setattr(ses, "send_raw", send_raw)
    mail(w)
    assert during == [("sending", (409, "in_progress"))]


def test_no_lock_is_held_while_the_provider_is_called(w, monkeypatch, django_capture_on_commit_callbacks):
    """The claim's transaction has ended by then: only the test's own is open."""
    turn_on(w)
    depth = len(connection.savepoint_ids)
    seen = []
    monkeypatch.setattr(ses, "send_raw", lambda **kw: seen.append(len(connection.savepoint_ids)) or "ses-1")
    product_mail.send(w.product, to="pat@home.example", subject="s", text="t", idempotency_key="k-0000001")
    assert seen == [depth]


def test_when_the_provider_never_answers_the_key_stays_spent(w, monkeypatch):
    turn_on(w)

    def silent(**kw):
        raise ReadTimeoutError(endpoint_url="https://ses")

    monkeypatch.setattr(ses, "send_raw", silent)
    assert refused(lambda: mail(w)) == (502, "outcome_unknown")
    assert refused(lambda: mail(w)) == (409, "outcome_unknown")
    assert games(w).mail_ready()["sent_today"] == 1


def _client_error(status, code):
    return ClientError({"Error": {"Code": code, "Message": SECRET}, "ResponseMetadata": {"HTTPStatusCode": status}}, "SendEmail")


@pytest.mark.parametrize("exc", [_client_error(400, "MessageRejected"), _client_error(429, "TooManyRequestsException"),
                                 EndpointConnectionError(endpoint_url="https://ses")])
def test_when_the_provider_refuses_the_same_key_may_be_retried(w, monkeypatch, exc, caplog):
    turn_on(w)
    working = ses.send_raw

    def refuses(**kw):
        raise exc

    monkeypatch.setattr(ses, "send_raw", refuses)
    with caplog.at_level(logging.DEBUG):
        assert refused(lambda: mail(w)) == (502, "provider_refused")
    assert TOKEN not in caplog.text and "pat@" not in caplog.text
    monkeypatch.setattr(ses, "send_raw", working)
    assert mail(w)["duplicate"] is False


@pytest.mark.parametrize("exc", [_client_error(500, "InternalFailure"), ValueError("odd")])
def test_a_fault_at_the_provider_leaves_the_outcome_unknown(w, monkeypatch, exc):
    turn_on(w)

    def fails(**kw):
        raise exc

    monkeypatch.setattr(ses, "send_raw", fails)
    assert refused(lambda: mail(w)) == (502, "outcome_unknown")


def test_a_send_orphaned_by_a_crash_is_unknown_not_resent(w):
    turn_on(w)
    mail(w)
    MailProductSend.objects.update(status="sending", created_at=timezone.now() - timedelta(minutes=3))
    assert refused(lambda: mail(w)) == (409, "outcome_unknown")
    assert MailProductSend.objects.get().status == "unknown" and len(w.sent) == 1


def test_the_client_library_never_repeats_the_send_itself(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    assert ses._sesv2_send(once=True).meta.config.retries["total_max_attempts"] == 1


def test_a_key_is_forgotten_after_thirty_days(w):
    turn_on(w)
    mail(w)
    MailProductSend.objects.update(created_at=timezone.now() - timedelta(days=31))
    assert mail(w)["duplicate"] is False
    assert MailProductSend.objects.count() == 1


# ---- never more than its share -----------------------------------------------------------------------------------

def test_its_own_daily_limit(w):
    turn_on(w, daily_cap=2)
    mail(w, key="reset-0001")
    mail(w, key="reset-0002")
    assert refused(lambda: mail(w, key="reset-0003")) == (429, "daily_limit")
    assert mail(w, key="reset-0002")["duplicate"] is True         # a retry is answered at the limit
    MailProductSend.objects.update(created_at=timezone.now() - timedelta(hours=25))
    assert mail(w, key="reset-0003")["status"] == "sent"


def test_products_together_never_use_more_than_half_of_the_domains_cap(w):
    assert turn_on(w, daily_cap=11).status_code == 422
    assert turn_on(w, daily_cap=10).status_code == 200
    second = Product.objects.create(slug="second", name="Second", workspace=w.ws)
    MailProductSend.objects.bulk_create(
        MailProductSend(domain=w.domain, product=second, key_hash=str(i), message_hash="", address_hint="", status="sent")
        for i in range(10))
    assert refused(lambda: mail(w)) == (429, "domain_limit")


def test_the_domains_own_cap_counts_products_and_people_alike(w):
    turn_on(w)
    mail(w)
    assert agent_mail.sent_today(w.domain) == 1
    assert agent_mail.sent_today(w.domain, w.ws.pk) == 1
    MailDomain.objects.update(daily_send_cap=2)
    Agent.objects.create(slug="bailey", name="Bailey", email="bailey@marsh.org", workspace=w.ws)
    route = MailRoute.objects.create(domain=w.domain, workspace=w.ws, local_part="bailey", kind="agent",
                                     agent=Agent.objects.get(slug="bailey"))
    agent_mail.send(route, to=["a@home.example"], subject="s", text="t")
    with pytest.raises(agent_mail.SendRefused):
        agent_mail.send(route, to=["b@home.example"], subject="s", text="t")


@pytest.mark.parametrize(("change", "want"), [
    ({"status": "suspended"}, (409, "domain_suspended")), ({"status": "pending"}, (409, "domain_not_verified"))])
def test_a_domain_that_may_not_send_refuses(w, change, want):
    turn_on(w)
    MailDomain.objects.update(**change)
    assert refused(lambda: mail(w)) == want
    assert games(w).mail_ready()["code"] == want[1]


def test_mail_off_on_the_deployment(w, settings):
    turn_on(w)
    settings.MAIL_ENABLED = False
    assert refused(lambda: mail(w)) == (503, "mail_off")


# ---- the check that sends nothing --------------------------------------------------------------------------------

def test_the_set_up_can_be_checked_without_sending(w):
    off = games(w).mail_ready()
    assert (off["ready"], off["code"], off["from_address"]) == (False, "not_enabled", "")
    turn_on(w)
    assert games(w).mail_ready() == {"ready": True, "code": "", "reason": "", "from_address": "games@marsh.org",
                                     "sent_today": 0, "daily_limit": 5}
    assert not w.sent and not MailProductSend.objects.exists()


# ---- bounces and complaints --------------------------------------------------------------------------------------

@pytest.mark.parametrize(("report", "reason"), [
    (bounce, "bounced"),
    (lambda: event("Complaint", complaint={"complainedRecipients": [{"emailAddress": "Pat@Home.example"}]}), "complained")])
def test_an_address_that_bounced_or_complained_gets_no_more_until_an_admin_allows_it(w, report, reason):
    turn_on(w)
    mail(w)
    report()
    assert refused(lambda: mail(w, key="reset-0002")) == (409, "suppressed")
    assert mail(w, to="sam@home.example", key="reset-0003")["status"] == "sent"
    [item] = listed(w)["items"]
    [held] = item["suppressed"]
    assert (held["address"], held["reason"], item["last_7_days"]) == ("p***@home.example", reason, {reason: 1, "sent": 1})
    url = f"{setting_url(w)}/suppressed/{held['id']}"
    assert logged_in(member_named(w.ws, "ed", "editor")).delete(url).status_code == 403
    assert logged_in(w.owner).delete(url).json()["suppressed"] == []
    assert mail(w, key="reset-0002")["status"] == "sent"


def test_a_passing_bounce_stops_nothing(w):
    turn_on(w)
    mail(w)
    bounce(kind="Transient")
    assert mail(w, key="reset-0002")["status"] == "sent"


def test_a_bounce_of_somebody_elses_mail_is_not_the_products(w):
    turn_on(w)
    bounce(source="bailey@marsh.org")
    assert not MailProductSuppression.objects.exists()


def test_a_bounce_reported_before_the_send_is_recorded_still_counts(w, monkeypatch):
    turn_on(w)

    def send_raw(**kw):
        bounce()
        return "ses-1"

    monkeypatch.setattr(ses, "send_raw", send_raw)
    mail(w)
    assert refused(lambda: mail(w, key="reset-0002")) == (409, "suppressed")


def test_a_changed_secret_key_forgets_neither_a_bounce_nor_a_key(w, settings):
    turn_on(w)
    mail(w)
    bounce()
    settings.SECRET_KEY_FALLBACKS, settings.SECRET_KEY = [settings.SECRET_KEY], "another-secret-key-entirely"
    assert mail(w)["duplicate"] is True
    assert refused(lambda: mail(w, key="reset-0002")) == (409, "suppressed")


# ---- nothing of what it said is kept -----------------------------------------------------------------------------

def test_nothing_it_said_nor_the_address_is_stored_or_logged(w, caplog):
    turn_on(w)
    with caplog.at_level(logging.DEBUG):
        mail(w, html=HTML)
        refused(lambda: mail(w, text=TEXT + "x"))
        refused(lambda: mail(w, key="reset-0002", html=f"{HTML}<{TOKEN}>"))
        bounce()
    stored = everything_stored()
    assert "p***@home.example" in stored                          # the search sees these tables
    for private in (TOKEN, CODE, "pat@home.example", "Your new password", "reset-0001"):
        assert private not in stored and private not in caplog.text, private
    assert not MailMessage.objects.exists()


QUOTED = f"On Sat, Marsh Games <games@marsh.org> wrote:\n> Set a new password:\n>\n> {SECRET}\n> or say {CODE}\n"
REPLIES = {
    "quoted lines": f"This was not me!\n\n{QUOTED}",
    "answered below": f"> Set a new password: {SECRET}\n> or say {CODE}\n\nThis was not me!\n",
    "another language, unquoted": f"This was not me!\n\nLe sam., Marsh Games <games@marsh.org> a écrit :\n{TEXT}",
    "outlook": f"This was not me!\n\n-----Original Message-----\nSubject: x\n{TEXT}",
    "wrapped link": f"This was not me!\nhttps://games.example.org/reset?\ntoken={TOKEN}abcdef",
    "bare link": f"This was not me! games.example.org/reset?token={TOKEN}",
}


def _raw(text, to="games@marsh.org", subject="Re: Your new password", html=False, attach=False, cc=""):
    msg = email.message.EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = "Pat <pat@home.example>", to, subject
    if cc:
        msg["Cc"] = cc
    msg["Message-ID"] = "<reply-1@home.example>"
    msg.set_content(text)
    if html:
        msg.add_alternative(f"<p>{text}</p>", subtype="html")
    if attach:
        msg.add_attachment(TEXT.encode(), maintype="message", subtype="rfc822-headers", filename="original.eml")
    return msg.as_bytes()


@pytest.fixture
def replies_to_bailey(w, monkeypatch):
    turn_on(w)
    bailey = Agent.objects.create(slug="bailey", name="Bailey", email="bailey@marsh.org", workspace=w.ws)
    for local in ("games", "bailey"):
        MailRoute.objects.create(domain=w.domain, workspace=w.ws, local_part=local, kind="agent", agent=bailey)

    def no_copy(key):
        raise AssertionError("the raw message must not be kept")

    monkeypatch.setattr(ses, "keep", no_copy)
    return bailey


def _receive(raw, *recipients, spam="PASS"):
    return {"notificationType": "Received", "mail": {"messageId": "m1", "commonHeaders": {"subject": f"Re: {SECRET}"}},
            "receipt": {"recipients": list(recipients), "spamVerdict": {"status": spam},
                        "action": {"objectKey": "incoming/m1"}}}


@pytest.mark.parametrize("text", REPLIES.values(), ids=REPLIES.keys())
def test_a_reply_reaches_the_agent_without_what_it_quotes(w, replies_to_bailey, monkeypatch, text):
    monkeypatch.setattr(ses, "get_object", lambda key: _raw(text, html=True, attach=True))
    assert inbound.handle(_receive(None, "games@marsh.org")) == [{"recipient": "games@marsh.org", "outcome": "agent"}]
    msg = MailMessage.objects.get()
    assert "This was not me!" in msg.text and "canopy left out what this message quoted" in msg.text
    assert (msg.html, msg.raw_key, msg.attachments.count(), msg.subject) == ("", "", 0, "Re: Your new password")
    assert TOKEN not in everything_stored() and CODE not in everything_stored()


def test_a_reply_written_only_in_html_keeps_nothing_of_the_button_it_quotes(w, replies_to_bailey, monkeypatch):
    msg = email.message.EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = "Pat <pat@home.example>", "games@marsh.org", "Re: Your new password"
    msg["Message-ID"] = "<reply-2@home.example>"
    msg.set_content(f"<p>This was not me!</p><div>On Sat, Marsh Games &lt;games@marsh.org&gt; wrote:</div>"
                    f"<blockquote>{HTML}</blockquote>", subtype="html")
    monkeypatch.setattr(ses, "get_object", lambda key: msg.as_bytes())
    inbound.handle(_receive(None, "games@marsh.org"))
    assert "This was not me!" in MailMessage.objects.get().text
    assert TOKEN not in everything_stored() and CODE not in everything_stored()


def test_a_copy_to_another_address_and_spam_are_stripped_too(w, replies_to_bailey, monkeypatch):
    monkeypatch.setattr(ses, "get_object", lambda key: _raw(REPLIES["quoted lines"], to="bailey@marsh.org", cc="games@marsh.org"))
    inbound.handle(_receive(None, "bailey@marsh.org"))
    inbound.handle(_receive(None, "games@marsh.org", spam="FAIL"))
    assert MailMessage.objects.count() == 2 and TOKEN not in everything_stored()


def test_a_dropped_message_leaves_no_link_in_the_ledger(w, replies_to_bailey):
    notification = _receive(None, "games@marsh.org")
    notification["receipt"]["virusVerdict"] = {"status": "FAIL"}
    inbound.handle(notification)
    assert MailInboundLog.objects.get().subject == f"Re: {product_mail.REMOVED}"


def test_a_reply_forwarded_to_a_person_is_stripped_and_still_answers_the_sender(w, monkeypatch):
    turn_on(w)
    MailRoute.objects.create(domain=w.domain, workspace=w.ws, local_part="*", kind="forward", forward_to=w.owner, keep_copy=True)
    monkeypatch.setattr(ses, "get_object", lambda key: _raw(REPLIES["quoted lines"], attach=True))
    assert inbound.handle(_receive(None, "games@marsh.org"))[0]["outcome"] == "forwarded"
    passed_on = email.message_from_bytes(w.sent[-1]["raw"], policy=policy.default)
    assert "This was not me!" in passed_on.get_content() and TOKEN not in w.sent[-1]["raw"].decode()
    assert passed_on["Reply-To"] == "Pat <pat@home.example>"


def test_mail_to_any_other_address_is_left_whole(w, monkeypatch):
    turn_on(w)
    bailey = Agent.objects.create(slug="bailey", name="Bailey", email="bailey@marsh.org", workspace=w.ws)
    MailRoute.objects.create(domain=w.domain, workspace=w.ws, local_part="bailey", kind="agent", agent=bailey)
    monkeypatch.setattr(ses, "get_object", lambda key: _raw(f"See {SECRET}", to="bailey@marsh.org"))
    monkeypatch.setattr(ses, "keep", lambda key: "kept/m1")
    inbound.handle(_receive(None, "bailey@marsh.org"))
    assert SECRET in MailMessage.objects.get().text


def test_an_automatic_answer_still_says_it_is_one_when_it_is_passed_on():
    raw = b"From: a@b.example\nTo: games@marsh.org\nAuto-Submitted: auto-replied\nMessage-ID: <1@b.example>\n\nAway"
    assert parse.parse(product_mail.as_raw(product_mail.without_quotes(parse.parse(raw), {"games@marsh.org"}))).automated
