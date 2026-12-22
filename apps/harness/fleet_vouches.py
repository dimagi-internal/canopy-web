"""The fleet's machines vouch for the fleet's RSA key, to whoever approved the fleet.

A fleet approved before it had an RSA-4096 key needs its approver to approve that key too
(`fleet_charters.sign_rsa`), and they must know it is really the fleet's: canopy-web serves
the page, so its word is not enough. The machines hold the ECDH key the person already
approved, so they can say it: a MAC over

    canopy-vault/v3/charter-rsa-vouch|<tree root>|<fleet id>|<ECDH jkt>|rsa-oaep-4096|<RSA kid>|<signer's jkt>|<the charter's signature>

under a key from ECDH(the fleet's approved key, the signer's vault key) (canopy
`vault_zk.charter_vouch_mac`; checked by the signer's browser, `vault/charterVouch.ts`).
Only the fleet's key or the signer's can make one, so canopy-web, which carries it here,
can neither forge nor change it. It cannot check one either: `store` takes it only from the
fleet's own machines, and a wrong one is refused in the browser. So a machine is asked again
(`ASK_AGAIN`) until the key is approved, and the latest answer replaces the one before: one
machine's bad answer never stands for good.

A machine is asked in its keeper work (`wanted`), reads its RSA key from its own KMS key,
never from here, and answers per charter and RSA key. A vouch grants nothing. Once a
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
#: How often a vouch is made afresh while its key waits for the signer. Longer than
#: `WAIT_FOR_ALL`, which is counted from the latest one.
ASK_AGAIN = dt.timedelta(hours=6)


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


def can_approve(c: FleetCharter) -> bool:
    """The signer could add a key to `c` today: still an admin there, with the key that signed it."""
    return fleet_charters.signer_jwk(c) is not None and fleet_charters.may_sign(c.signer, c.tree_root)


def _live(**where):
    return (fleet_charters.live(FleetCharter.objects.filter(**where))
            .select_related("fleet__owner", "fleet_tree__fleet__owner", "signer"))


def _of_runner(runner, **where):
    """The live charters of the fleet (and tree) `runner` is a member of, naming its approved key.
    Any runner may register any public key as its own, so holding the key's name is not enough."""
    if runner.fleet_id is None:
        return FleetCharter.objects.none()
    jkts = [j for j in RunnerDeviceKey.objects.filter(runner=runner, status=RunnerDeviceKey.ACTIVE,
                                                      ecdh_approved_at__isnull=False)
            .values_list("ecdh_jkt", flat=True) if j]
    return _live(ecdh_jkt__in=jkts, fleet_id=runner.fleet_id, fleet_tree_id=runner.fleet_tree_id, **where)


def wanted(runner, now: dt.datetime | None = None) -> list[dict]:
    """The charters of this fleet machine's key that want a (fresh) vouch for the fleet's RSA key."""
    fresh = (now or timezone.now()) - ASK_AGAIN
    out = []
    for c in _of_runner(runner):
        kid = key_wanted(c)
        if not kid or (c.rsa_vouch_kid == kid and c.rsa_vouched_at and c.rsa_vouched_at > fresh):
            continue
        jwk = fleet_charters.signer_jwk(c)
        if jwk is None:
            continue
        out.append({"id": str(c.pk), "tree_root": c.tree_root, "fleet_id": str(c.fleet_id), "ecdh_jkt": c.ecdh_jkt,
                    "aws_account": c.aws_account, "role_arn": c.role_arn, "owner": c.owner_email,
                    "issued_at": c.issued_at, "by_jkt": c.signer_jkt, "by_public_jwk": jwk, "sig": c.sig,
                    "rsa_kid": kid})
    return out


def store(runner, charter_id, *, rsa_kid: str, mac: str) -> bool:
    """Keep `runner`'s vouch, in place of an earlier one. False unless it is a machine of the
    charter's fleet holding the key it names, and the charter wants `rsa_kid`."""
    c = _of_runner(runner, pk=charter_id).first()
    if c is None or not rsa_kid or key_wanted(c) != rsa_kid:
        return False
    FleetCharter.objects.filter(pk=c.pk).update(rsa_vouch_kid=rsa_kid, rsa_vouch=mac, rsa_vouched_at=timezone.now())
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
        if kid and can_approve(c):
            groups.setdefault((c.fleet_id, c.signer_id), []).append((c, c.rsa_vouch_kid == kid))
    out = []
    for rows in groups.values():
        ready = [c for c, ok in rows if ok]
        if ready and (len(ready) == len(rows) or min(c.rsa_vouched_at for c in ready) <= now - WAIT_FOR_ALL):
            out.append(ready)
    return out
