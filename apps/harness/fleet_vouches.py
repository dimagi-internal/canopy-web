"""The fleet's machines vouch for the fleet's RSA key, to whoever approved the fleet.

A fleet approved before it had an RSA-4096 key needs its approver to approve that key too
(`fleet_charters.sign_rsa`), and they must know it is really the fleet's: canopy-web serves
the page, so its word is not enough. The machines hold the ECDH key the person already
approved, so they can say it: a MAC over

    canopy-vault/v3/charter-rsa-vouch|<tree root>|<fleet id>|<ECDH jkt>|rsa-oaep-4096|<RSA kid>|<signer's jkt>|<the charter's signature>

under a key from ECDH(the fleet's approved key, the signer's vault key) (canopy
`vault_zk.charter_vouch_mac`; checked by the signer's browser, `vault/charterVouch.ts`).
Only the fleet's key or the signer's can make one, so canopy-web, which carries it here,
can neither forge nor change it. It cannot check one either: `store` takes it only from a
machine holding the key the charter names, and a wrong one is refused in the browser.

A machine is asked in its keeper work (`wanted`), reads its RSA key from its own KMS key,
never from here, and answers once per charter and RSA key. A vouch grants nothing. Once a
fleet's machines have vouched, the signer gets one approval request for the key
(`apps/approvals/kinds/fleet_new_key.py`, filed from `waiting`).
"""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from . import device_keys, fleet_charters, fleet_rsa
from .models import FleetCharter, RunnerDeviceKey

#: How long a charter whose machines have not answered holds back the request for the others
#: the same person signed for the same fleet, so they are asked once for all of them.
WAIT_FOR_ALL = dt.timedelta(hours=1)


def holder_of(c: FleetCharter):
    return c.fleet_tree if c.fleet_tree_id else c.fleet


def key_wanted(c: FleetCharter) -> str:
    """The kid of the RSA key the live charter `c` should name and does not, or ""."""
    holder = holder_of(c)
    if not fleet_rsa.approved(holder) or not holder.ecdh_public_jwk:
        return ""
    kid = fleet_rsa.kid_of(holder)
    if c.rsa_kid == kid or device_keys.thumbprint(holder.ecdh_public_jwk) != c.ecdh_jkt:
        return ""
    return kid


def signer_jwk(c: FleetCharter) -> dict | None:
    """The signer's vault key, while it is still the one that signed `c`."""
    from apps.passkeys.models import UserVaultKeyset  # noqa: PLC0415 — passkeys imports harness

    ks = UserVaultKeyset.objects.filter(user_id=c.signer_id).first()
    if ks is None or not ks.public_jwk or device_keys.thumbprint(ks.public_jwk) != c.signer_jkt:
        return None
    return {k: ks.public_jwk[k] for k in ("kty", "crv", "x", "y")}


def _live(**where):
    return (fleet_charters.live(FleetCharter.objects.filter(**where))
            .select_related("fleet__owner", "fleet_tree__fleet__owner", "signer"))


def _of_runner(runner, **where):
    jkts = [j for j in RunnerDeviceKey.objects.filter(runner=runner, status=RunnerDeviceKey.ACTIVE)
            .values_list("ecdh_jkt", flat=True) if j]
    return _live(ecdh_jkt__in=jkts, **where) if jkts else FleetCharter.objects.none()


def wanted(runner) -> list[dict]:
    """The charters naming a key this machine holds that want a vouch for the fleet's RSA key."""
    out = []
    for c in _of_runner(runner):
        kid = key_wanted(c)
        if not kid or c.rsa_vouch_kid == kid:
            continue
        jwk = signer_jwk(c)
        if jwk is None:
            continue
        out.append({"id": str(c.pk), "tree_root": c.tree_root, "fleet_id": str(c.fleet_id), "ecdh_jkt": c.ecdh_jkt,
                    "aws_account": c.aws_account, "role_arn": c.role_arn, "owner": c.owner_email,
                    "issued_at": c.issued_at, "by_jkt": c.signer_jkt, "by_public_jwk": jwk, "sig": c.sig,
                    "rsa_kid": kid})
    return out


def store(runner, charter_id, *, rsa_kid: str, mac: str) -> bool:
    """Keep `runner`'s vouch. False unless the charter names a key it holds and wants `rsa_kid`."""
    c = _of_runner(runner, pk=charter_id).first()
    if c is None or not rsa_kid or key_wanted(c) != rsa_kid:
        return False
    if c.rsa_vouch_kid != rsa_kid:  # the first answer stands: every member's is the same
        FleetCharter.objects.filter(pk=c.pk).exclude(rsa_vouch_kid=rsa_kid).update(
            rsa_vouch_kid=rsa_kid, rsa_vouch=mac, rsa_vouched_at=timezone.now())
    return True


def waiting(now: dt.datetime | None = None) -> list[list[FleetCharter]]:
    """Vouched charters whose signer has yet to approve the RSA key, one list per fleet and
    signer. A fleet's list is held back while another of its trees has not been vouched for,
    for at most `WAIT_FOR_ALL` after the first."""
    now = now or timezone.now()
    groups: dict[tuple, list] = {}
    # A fleet with no vouch at all has nothing to ask about: most ticks end on this query.
    fleets = set(_live().exclude(rsa_vouch="").values_list("fleet_id", flat=True))
    for c in _live(fleet_id__in=fleets).order_by("tree_root") if fleets else ():
        kid = key_wanted(c)
        if kid and signer_jwk(c) is not None and fleet_charters.may_sign(c.signer, c.tree_root):
            groups.setdefault((c.fleet_id, c.signer_id), []).append((c, c.rsa_vouch_kid == kid))
    out = []
    for rows in groups.values():
        ready = [c for c, ok in rows if ok]
        if ready and (len(ready) == len(rows) or min(c.rsa_vouched_at for c in ready) <= now - WAIT_FOR_ALL):
            out.append(ready)
    return out
