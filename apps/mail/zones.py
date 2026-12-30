"""What a domain's OWN name servers say now, found the way the internet finds them: from its top-level domain down
through each delegation. A shared resolver keeps an old answer, and an old delegation, for as long as they were
published to last, so right after a change it describes the domain as it was."""
from __future__ import annotations

import ipaddress
import time

import dns.exception
import dns.flags
import dns.message
import dns.name
import dns.query
import dns.rcode
import dns.rdataclass
import dns.rdatatype
import dns.resolver

_SERVERS_TRIED = 4
_SERVER_SECONDS = 1.5
_NAME_SECONDS = 5
_ALL_SECONDS = 10  # for every question of one check: past it, nobody waits longer for slow name servers
_CNAMES_FOLLOWED = 5
_DELEGATIONS = 8


class Unreachable(Exception):
    """The domain's own name servers could not be asked, or did not answer for it."""


def texts(rdatas, rtype: str) -> list[str]:
    if rtype == "TXT":
        # A TXT rdata is a list of <=255-byte strings; the value is their concatenation.
        return [b"".join(r.strings).decode("utf-8", "replace") for r in rdatas]
    return [r.to_text() for r in rdatas]


def _public(addresses) -> list[str]:
    """Only addresses out on the internet: whoever owns a domain says where its name servers are, and may not point
    canopy at a machine inside its own network."""
    out = []
    for a in addresses:
        ip = ipaddress.ip_address(a)
        if ip.version == 4 and ip.is_global and not ip.is_multicast:
            out.append(a)
    return out


def _by_resolver(name, rtype: str) -> list[str]:
    try:
        return [r.to_text() for r in dns.resolver.resolve(name, rtype, lifetime=2)]
    except (dns.exception.DNSException, OSError):
        return []


def _send(question, server: str, timeout: float):
    return dns.query.udp_with_fallback(question, server, timeout=timeout)[0]


class Zones:
    """The lookups of one check: each zone's servers are found once."""

    def __init__(self):
        self._servers: dict[dns.name.Name, list[str]] = {}
        self._silent: set[str] = set()
        self._answered: set[dns.name.Name] = set()
        self._failed: dict[dns.name.Name, int] = {}
        self._until = time.monotonic() + _ALL_SECONDS

    def ask(self, name: str, rtype: str) -> list[str]:
        """The records of `name`, [] when it has none. `Unreachable` when its own servers do not say."""
        try:
            return self._ask(name, rtype)
        except dns.exception.DNSException as exc:  # not a name that can be asked for: one label or all of it too long
            raise Unreachable(f"{name} cannot be looked up") from exc

    def _ask(self, name: str, rtype: str) -> list[str]:
        want = dns.rdatatype.from_text(rtype)
        owner = dns.name.from_text(name)
        for _ in range(_CNAMES_FOLLOWED):
            answer = self._authoritative(owner, want)
            seen = set()
            while owner not in seen:
                seen.add(owner)
                rows = answer.get_rrset(answer.answer, owner, dns.rdataclass.IN, want)
                if rows is not None:
                    return texts(rows, rtype)
                alias = answer.get_rrset(answer.answer, owner, dns.rdataclass.IN, dns.rdatatype.CNAME)
                if alias is None:
                    break
                owner = alias[0].target
            if len(seen) == 1:
                return []
        raise Unreachable(f"{name} points on too many times")

    def _authoritative(self, name: dns.name.Name, want):
        for _ in range(_DELEGATIONS):
            zone = self._nearest(name)
            answer = self._first_answer(zone, name, want)
            child = self._delegation(answer, zone, name)
            if child is None:
                return answer
            self._servers[child.name] = self._addresses(answer, child)
        raise Unreachable(f"{name} is delegated too many times")

    def _nearest(self, name: dns.name.Name) -> dns.name.Name:
        """The closest zone above `name` whose servers are known; at first, its top-level domain."""
        above = name
        while len(above) > 2:
            if above in self._servers:
                return above
            above = above.parent()
        if above not in self._servers:
            hosts = _by_resolver(above, "NS")[:_SERVERS_TRIED]
            self._servers[above] = _public(a for h in hosts for a in _by_resolver(h, "A")[:1])
        return above

    def _first_answer(self, zone, name, want):
        question = dns.message.make_query(name, want, use_edns=0, payload=1232)
        question.flags &= ~dns.flags.RD
        until = min(self._until, time.monotonic() + _NAME_SECONDS)
        # One that let an earlier question wait goes last, so it costs a check its wait once and not for every name.
        for server in sorted(self._servers[zone], key=self._silent.__contains__):
            left = until - time.monotonic()
            if left <= 0:
                break
            try:
                answer = _send(question, server, min(_SERVER_SECONDS, left))
            except (dns.exception.DNSException, OSError, EOFError):
                self._silent.add(server)
                continue
            if answer.rcode() not in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN):
                continue
            if answer.flags & dns.flags.AA or self._delegation(answer, zone, name) is not None:
                self._answered.add(zone)
                return answer
        self._failed[zone] = self._failed.get(zone, 0) + 1
        if zone not in self._answered and self._failed[zone] > 1:
            self._servers[zone] = []  # it is the servers, not one name: not waited for again in this check
        raise Unreachable(f"no name server of {zone} answered")

    @staticmethod
    def _delegation(answer, zone, name):
        """The NS records that hand `name` on to a zone further down, None when `answer` is the zone's own."""
        if answer.flags & dns.flags.AA or answer.answer:
            return None
        return next((r for r in answer.authority if r.rdtype == dns.rdatatype.NS and name.is_subdomain(r.name)
                     and r.name != zone and r.name.is_subdomain(zone)), None)

    @staticmethod
    def _addresses(answer, child) -> list[str]:
        out = []
        # In one order, not as they came: where they disagree, two checks ask the same one.
        for host in sorted(r.target for r in child)[:_SERVERS_TRIED]:
            glue = answer.get_rrset(answer.additional, host, dns.rdataclass.IN, dns.rdatatype.A)
            out.append([r.address for r in glue] if glue is not None else _by_resolver(host, "A"))
        return _public(a for addresses in out for a in addresses[:1])
