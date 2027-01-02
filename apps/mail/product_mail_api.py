"""A product's own mail, both sides (`product_mail`).

    THE PRODUCT   POST /api/product/v1/mail   send one message to one person
                  GET  /api/product/v1/mail   whether it could send now, and what is left today; sends nothing
    ITS ADMINS    …/api/mail/domains/{workspace}/{domain_id}/products   turn it on, name its address and limit, see
                                                                        what bounced and allow an address again

The first two are the product's own API: the same credential, and the same single use of a signed request, as its
reports (`products.product_auth`). They live here because sending is this app's, and leave with it.
"""
from __future__ import annotations

import datetime as dt

from django.db.models import Count
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import ProblemError, refusals
from apps.api.route_gates import gate
from apps.events import audit
from apps.products.models import Product
from apps.products.product_auth import ProductAuth
from apps.workspaces import permissions as perms
from apps.workspaces.gates import workspace_for

from . import domains, product_mail
from .models import MailDomain, MailProductSend, MailProductSender, MailProductSuppression
from .schemas import (
    ProductMailAdminListOut,
    ProductMailAdminOut,
    ProductMailIn,
    ProductMailReadyOut,
    ProductMailSentOut,
    ProductMailSettingIn,
)

product_router = Router(auth=ProductAuth(), tags=["product-api"])
router = Router(auth=session_auth, tags=["mail"])

SUPPRESSED_SHOWN = 100


@product_router.post("/v1/mail", response={200: ProductMailSentOut, **refusals(401, 403, 409, 422, 429, 502, 503)},
                     summary="Send one automatic message to one person")
@gate("product-key", kind="action")
def product_send_mail(request: HttpRequest, payload: ProductMailIn) -> dict:
    """Off until an admin of the product's workspace turns it on and names the address it sends from. One person,
    plain text, and if you like `html` beside it for mail programs that show it. The same `idempotency_key` never sends twice: a retry answers what became of the first. Canopy keeps no copy
    of what it says. A refusal's `detail` starts with its code: `not_enabled`, `suppressed`, `key_reused`,
    `in_progress`, `outcome_unknown`, `domain_suspended`, `domain_not_verified`, `bad_recipient`, `bad_html`, `daily_limit`,
    `domain_limit`, `provider_refused` or `mail_off`."""
    try:
        got = product_mail.send(request.auth.product, to=payload.to, subject=payload.subject, text=payload.text, html=payload.html,
                                idempotency_key=payload.idempotency_key)
    except product_mail.Refused as r:
        title = "The message may have been sent" if r.code == "outcome_unknown" else "The message was not sent"
        raise ProblemError(r.status, title, detail=f"{r.code}: {r.message}") from None
    return {"status": got.status, "duplicate": got.duplicate, "sent_today": got.sent_today,
            "daily_limit": got.daily_limit}


@product_router.get("/v1/mail", response={200: ProductMailReadyOut, **refusals(401, 403, 409, 429)},
                    summary="Whether this product could send mail now")
@gate("product-key")
def product_get_mail(request: HttpRequest) -> dict:
    """Checks the set-up and today's limit and sends nothing. `code` is the refusal a send would get now, "" when
    `ready`."""
    product = request.auth.product
    sender, code, reason = product_mail.readiness(product)
    return {"ready": not code, "code": code, "reason": reason,
            "from_address": sender.address if sender else "",
            "sent_today": product_mail.sent_today(sender.domain, product) if sender else 0,
            "daily_limit": sender.daily_cap if sender else 0}


# ---- its admins --------------------------------------------------------------------------------------------------

def _own_domain(user, workspace: str, domain_id: int) -> MailDomain:
    ws = workspace_for(user, workspace, perms.INTEGRATIONS)
    domain = MailDomain.objects.filter(pk=domain_id, workspace=ws).first()
    if domain is None:
        raise HttpError(404, "no such domain")
    return domain


def _product(domain: MailDomain, slug: str) -> Product:
    """Only a product of the domain's own workspace: its admins decide both, so no other product can mail as them."""
    product = Product.objects.filter(slug=slug, workspace_id=domain.workspace_id).first()
    if product is None:
        raise HttpError(404, "no such product")
    return product


def _setting(sender: MailProductSender | None) -> dict | None:
    return None if sender is None else {
        "address": sender.address, "enabled": sender.enabled, "daily_cap": sender.daily_cap}


def _out(domain: MailDomain, product: Product) -> dict:
    sender = MailProductSender.objects.filter(product=product).select_related("domain").first()
    here = sender if sender is not None and sender.domain_id == domain.pk else None
    week = (MailProductSend.objects.filter(domain=domain, product=product,
                                           created_at__gte=timezone.now() - dt.timedelta(days=7))
            .values("status").annotate(n=Count("pk")).order_by("status"))
    return {"slug": product.slug, "name": product.name, "enabled": bool(here and here.enabled),
            "local_part": here.local_part if here else "", "address": here.address if here else "",
            "daily_cap": here.daily_cap if here else min(product_mail.DEFAULT_CAP, product_mail.products_cap(domain)),
            "sends_elsewhere": sender.address if sender is not None and here is None and sender.enabled else "",
            "sent_today": product_mail.sent_today(domain, product),
            "last_7_days": {row["status"]: row["n"] for row in week},
            "suppressed": [{"id": s.pk, "address": s.address_hint, "reason": s.reason, "at": s.created_at.isoformat()}
                           for s in MailProductSuppression.objects.filter(product=product)[:SUPPRESSED_SHOWN]]}


@router.get("/domains/{workspace}/{domain_id}/products", response=ProductMailAdminListOut,
            summary="Which products send their own mail from a domain (admin or owner)")
@gate("integrations")
def list_product_mail(request: HttpRequest, workspace: str, domain_id: int) -> dict:
    """The workspace's products, whether each may send, how its mail went, and the addresses canopy stopped writing
    to. An address is shown as a hint, and nothing a product wrote is kept to show."""
    domain = _own_domain(request.user, workspace, domain_id)
    return {"most": product_mail.products_cap(domain),
            "items": [_out(domain, p) for p in Product.objects.filter(workspace_id=domain.workspace_id, built_in=False)]}


@router.put("/domains/{workspace}/{domain_id}/products/{slug}",
            response={200: ProductMailAdminOut, **refusals(403, 404, 409, 422)},
            summary="Let a product send its own mail, from one address and up to a daily limit (admin or owner)")
@gate("integrations", setting=True)
def set_product_mail(request: HttpRequest, workspace: str, domain_id: int, slug: str,
                     payload: ProductMailSettingIn) -> dict:
    """The product sends as `<local_part>@<domain>` and cannot choose another. `daily_cap` is its own limit; all
    products together may use at most half of the domain's."""
    domain = _own_domain(request.user, workspace, domain_id)
    product = _product(domain, slug)
    before = _setting(MailProductSender.objects.filter(product=product).select_related("domain").first())
    try:
        sender = product_mail.configure(domain, product, enabled=payload.enabled, local_part=payload.local_part,
                                        daily_cap=payload.daily_cap)
    except domains.DomainError as exc:
        raise HttpError(exc.status, str(exc)) from None
    audit.note_change(scope=f"mail.product:{product.slug}", before=before, after=_setting(sender))
    return _out(domain, product)


@router.delete("/domains/{workspace}/{domain_id}/products/{slug}/suppressed/{suppressed_id}",
               response={200: ProductMailAdminOut, **refusals(403, 404)},
               summary="Let a product write to an address again after a bounce or complaint (admin or owner)")
@gate("integrations", setting=True)
def allow_product_mail_address(request: HttpRequest, workspace: str, domain_id: int, slug: str,
                               suppressed_id: int) -> dict:
    domain = _own_domain(request.user, workspace, domain_id)
    product = _product(domain, slug)
    row = MailProductSuppression.objects.filter(product=product, pk=suppressed_id).first()
    if row is None:
        raise HttpError(404, "no such address")
    audit.note_change(scope=f"mail.product:{product.slug}/suppressed",
                      before={"address": row.address_hint, "reason": row.reason}, after=None)
    row.delete()
    return _out(domain, product)
