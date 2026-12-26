"""The canopy release a runner should be on — the second version a box runs.

The update doorbell keys on the runner's CODE (`Runner.expected_code_sha`), which a
canopy-web deploy moves. The canopy plugin + CLI is a separate program released from
dimagi-internal/canopy on every merge, and a cloud box only picks it up when its
bootstrap re-runs. The server must know the current release, or a box behind on
it rings nothing and catches up only on its 24h age refresh.

`expected()` is that release: canopy main's `plugins/canopy/.claude-plugin/plugin.json`,
read anonymously (canopy is public) and cached — the same file a box's marketplace
clone holds and its bootstrap installs the CLI from. Empty means UNKNOWN, never stale.

`refresh_owed()` is what the heartbeat reply turns into `refresh_pending`: a box that
reports a canopy version strictly BEHIND the release and has not bootstrapped since
canopy-web first saw that release. Ahead is a developer's install, left alone. A box
that bootstrapped after the release and is STILL behind is not asked again (its
bootstrap could not get there — a restart loop would not either); its `canopy.cli`
check says so instead.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime

import requests
from django.core.cache import cache

logger = logging.getLogger(__name__)

RAW_URL = "https://raw.githubusercontent.com/dimagi-internal/canopy/main/plugins/canopy/.claude-plugin/plugin.json"
#: Short: it can sit on a heartbeat's path once per TTL.
TIMEOUT = 2.0
TTL = 300
#: A failed read is retried sooner than a good one is refreshed.
FAIL_TTL = 60
#: How long canopy-web remembers when it first saw a release.
SEEN_TTL = 30 * 24 * 3600
CACHE_KEY = "harness:canopy_release"
_VERSION = re.compile(r"\d+\.\d+\.\d+")
#: The `canopy.cli` check detail an older box reports ("canopy 0.2.804",
#: "canopy CLI 0.2.804, but the plugin is …"): the first version in it is the CLI's.
_DETAIL = re.compile(r"^canopy (?:CLI )?(\d+\.\d+\.\d+)")


def parse(version) -> tuple[int, ...] | None:
    m = _VERSION.fullmatch(str(version or "").strip())
    return tuple(int(x) for x in m.group(0).split(".")) if m else None


def _raw_get(url: str):
    """The one GitHub read: anonymous, short. A seam so tests never reach GitHub
    (conftest `_no_live_canopy_release`)."""
    return requests.get(url, timeout=TIMEOUT)


def expected() -> str:
    """The released canopy plugin version, cached; "" when it cannot be read."""
    cached = cache.get(CACHE_KEY)
    if cached is not None:
        return cached
    version = ""
    try:
        resp = _raw_get(RAW_URL)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and parse(data.get("version")):
                version = str(data["version"]).strip()
    except (requests.RequestException, ValueError):
        logger.info("canopy release: could not read %s", RAW_URL, exc_info=True)
    cache.set(CACHE_KEY, version, TTL if version else FAIL_TTL)
    return version


def seen_at(version: str) -> float:
    """When canopy-web first saw `version` as the release (epoch seconds)."""
    key = f"{CACHE_KEY}:seen:{version}"
    cache.add(key, time.time(), SEEN_TTL)
    return float(cache.get(key) or time.time())


def reported(health: dict | None) -> str:
    """The canopy CLI version a box reported: its explicit `canopy_version`, else
    read from its `canopy.cli` check (a box from before the field). "" = unknown."""
    health = health or {}
    explicit = str(health.get("canopy_version") or "").strip()
    if parse(explicit):
        return explicit
    for check in health.get("checks") or []:
        if isinstance(check, dict) and check.get("name") == "canopy.cli":
            m = _DETAIL.match(str(check.get("detail") or ""))
            if m:
                return m.group(1)
    return ""


#: The first canopy CLI that reads zk-v3 (`zks3` values, RSA wraps). A value sealed to a machine is `zks3` only when every machine among its readers
#: runs this or later (`reads_vault_v3`); otherwise its writer keeps it `zks1`, as the runner
#: keeps a connection unstaged for a CLI older than CONNECTIONS_ZK_MIN_CLI
#: (runner/ec2/cloud_runner.py): the feature waits for the box rather than failing on it.
VAULT_V3_MIN_CLI = "0.2.988"


def reads_vault_v3(health: dict | None) -> bool:
    """Does the box report a canopy CLI that reads zk-v3? A box that reports none is not
    assumed to: a zks3 it cannot open costs it every secret sealed so."""
    have = parse(reported(health))
    return bool(have) and have >= parse(VAULT_V3_MIN_CLI)


#: The first canopy CLI that hands a turn a vault value with line breaks (docs/architecture/vault.md
#: § A value with line breaks); an older one leaves such a value out of the turn.
MULTILINE_MIN_CLI = "0.2.1118"


def drops_multiline(health: dict | None) -> bool:
    """Does the box report a canopy CLI too old to hand a turn a value with line breaks? One that
    reports none is not assumed to."""
    have = parse(reported(health))
    return bool(have) and have < parse(MULTILINE_MIN_CLI)


#: The first canopy CLI that reads and writes connections v3 (docs/vault/connections-v3/: `zks3`
#: envelopes, the RSA grant statement, writer signatures). An owner's browser writes a v3 share only
#: when every machine it is sealed to runs this or later (`reads_connections_v3`); otherwise the
#: share stays v1, and a connection already at v3 leaves such a machine out until it updates.
CONNECTIONS_V3_MIN_CLI = "0.2.998"


def reads_connections_v3(health: dict | None) -> bool:
    """Does the box report a canopy CLI that reads connections v3? A box that reports none is
    not assumed to: a v3 connection it cannot open is one it cannot use or refresh."""
    have = parse(reported(health))
    return bool(have) and have >= parse(CONNECTIONS_V3_MIN_CLI)


#: The first canopy CLI that reads a connection statement carrying fleet charters (`charters`,
#: docs/architecture/vault-connections-sealing.md). An older one refuses such a statement whole: it
#: stays sealed to and listed, is told to update when it asks (`tokens.material`, 409
#: `needs_update`), and reads the same statement once it has, with nothing shared again.
CONNECTION_CHARTERS_MIN_CLI = "0.2.1034"

_CLIENT = re.compile(r"^canopy[\w.-]*/(\d+\.\d+\.\d+)\b")


def client_version(header: str | None) -> str:
    """The canopy version a request's `X-Canopy-Client` header names (`canopy-cli/0.2.1034`);
    "" for none or another program."""
    m = _CLIENT.match(str(header or "").strip())
    return m.group(1) if m else ""


def reads_connection_charters(health: dict | None, client: str | None = None) -> bool:
    """Does the box run a canopy CLI that reads a statement with `charters`? `client`: the
    request's own `X-Canopy-Client` header, which names the version asking now and so wins over
    the last health report. One that reports none is not assumed to."""
    have = parse(client_version(client) or reported(health))
    return bool(have) and have >= parse(CONNECTION_CHARTERS_MIN_CLI)


#: The first canopy CLI that writes RSA-4096 (keepers, `canopy vault`). With
#: `CRYPTO_REFUSE_DOWNGRADE` on, a keeper older than this has every P-256 copy it makes for an
#: RSA holder refused: the copy waits, nothing breaks, but nothing is granted either.
RSA_WRITER_MIN_CLI = "0.2.989"
#: A health report older than this is a stale snapshot (laptops re-report on every beat).
STALE_REPORT_DAYS = 2


@dataclass(frozen=True)
class RsaWriter:
    """Can this box write the vault's RSA-4096 copies, from its health report.

    `state`: `current`; `behind` (its CLI is older than RSA_WRITER_MIN_CLI, or its runner is
    too old to report a version at all); `unknown` (the report is days old, so the version is
    a snapshot); `no_cli` (a fresh report from a runner that says which plugin it has but no
    canopy CLI answered `canopy --version`: a box from the downloadable installer has none by
    design). Both keepers, laptop and cloud, pass keys on only through `canopy vault zk keep`,
    so a box with no CLI makes no copies and the guard never refuses it."""

    state: str
    canopy_version: str = ""
    reported_at: str = ""
    note: str = ""

    @property
    def blocks(self) -> bool:
        """Counts against the guard: its copies would be refused, or might be."""
        return self.state in ("behind", "unknown")


def rsa_writer(health: dict | None, now: datetime) -> RsaWriter:
    """The one rule for "does this box write RSA", read by the downgrade guard's readiness
    and by the runner row its owner sees."""
    health = health or {}
    have = reported(health)
    reported_at = str(health.get("received_at") or "")
    if have and parse(have) >= parse(RSA_WRITER_MIN_CLI):
        return RsaWriter("current", have, reported_at)
    try:
        age = (now - datetime.fromisoformat(reported_at)).days if reported_at else None
    except (TypeError, ValueError):
        age = None
    if age is not None and age >= STALE_REPORT_DAYS:
        return RsaWriter("unknown", have, reported_at, (
            f"version unknown: its health report is {age} days old (last said {have or 'nothing'}). "
            "The box still checks in, but has not re-reported its canopy version since, so it may "
            "already be current. Run `canopy update` on it to refresh the report."))
    if not have:
        plugin = str(health.get("canopy_plugin_version") or "").strip()
        if parse(plugin):
            return RsaWriter("no_cli", "", reported_at, (
                f"no canopy CLI: the `canopy` command is missing or not working on this computer (its "
                f"canopy plugin, {plugin}, is separate). It passes on no vault keys, so the guard never "
                "refuses it. If it was set up with the command, put it back with `uv tool install "
                "--reinstall --force ~/.claude/plugins/marketplaces/canopy`; one set up with the "
                "downloadable installer never had it and needs nothing."))
        return RsaWriter("behind", "", reported_at,
                         "reports no canopy version (its runner is too old to say): run `canopy update` on it")
    return RsaWriter("behind", have, reported_at,
                     f"runs canopy {have}, needs {RSA_WRITER_MIN_CLI}: run `canopy update` on it")


def behind(have: str, want: str) -> bool:
    """Strictly lower. Either side unknown is not behind."""
    h, w = parse(have), parse(want)
    return bool(h and w and h < w)


def refresh_owed(health: dict | None) -> bool:
    """The box is behind the release and has not bootstrapped since it appeared."""
    have = reported(health)
    if not have:
        return False  # checked first: most boxes never need the release read
    want = expected()
    if not behind(have, want):
        return False
    try:
        booted = float((health or {}).get("bootstrapped_at") or 0)
    except (TypeError, ValueError):
        booted = 0.0
    return booted < seen_at(want)
