"""`git push` to a stored agent's repository: a branch becomes a draft.

    GET  /git/<workspace>/<slug>.git/info/refs?service=git-receive-pack
    POST /git/<workspace>/<slug>.git/git-receive-pack

A push is another way to write what `POST …/definition/drafts` writes, held to the same
gate and the same policy:

* the credential is a PAT (a person's, or an agent's own login, a turn's included), sent as
  for a clone. The token middleware reads it, so a role cap and the person a turn answers
  to apply as on the API. A runner's token, a caller token and every other kind are refused;
* the pusher needs `agent_edit` on the agent (`access.may_edit_agent`), and a draft an agent
  pushes asks for approval exactly when one it sent to the API would (`api.draft_author`);
* `main`, `imported` and the tags never move by a push, for anyone: a change goes live only
  through `publish`. Deleting a branch discards its draft;
* the pack is unpacked in memory under caps, apart from the repository, and checked before
  anything is kept (`definition_git.read_pack`, `take_push`, `services.push_branch`).

Doc: `docs/architecture/stored-agents.md` § Pushing a branch.
"""
from __future__ import annotations

import io
import logging
import zlib

from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest, HttpResponse
from dulwich.protocol import Protocol, pkt_line

from apps.agents import access
from apps.agents import definition_git as git
from apps.agents.models import Agent
from apps.tokens import kinds
from apps.tokens.middleware import BearerTokenAuthMiddleware
from apps.workspaces import services as wsvc

from . import services

logger = logging.getLogger(__name__)

SERVICE = "git-receive-pack"
_ZERO = "0" * 40
#: `no-thin`: a pack holds every object its deltas are against, so it is read on its own.
_CAPABILITIES = b"report-status delete-refs ofs-delta no-thin side-band-64k object-format=sha1 agent=canopy"
_MAX_COMMANDS = 20
_MAX_BODY = git.MAX_PACK_BYTES + 64 * 1024


def _text(status: int, message: str) -> HttpResponse:
    return HttpResponse(message + "\n", status=status, content_type="text/plain; charset=utf-8")


def _error(message: str) -> HttpResponse:
    """A refusal git prints: `fatal: remote error: <message>`."""
    return _reply(pkt_line(f"# service={SERVICE}\n".encode()) + pkt_line(None)
                  + pkt_line(f"ERR {message}\n".encode()), "advertisement")


def _reply(body: bytes, kind: str) -> HttpResponse:
    resp = HttpResponse(body, content_type=f"application/x-{SERVICE}-{kind}")
    resp["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
    return resp


def _sign_in(request: HttpRequest, raw: str) -> bool:
    """Sign the request in with `raw` as the API would, whatever session came with it."""
    request.user = AnonymousUser()
    request.META["HTTP_AUTHORIZATION"] = f"Bearer {raw}"
    if BearerTokenAuthMiddleware._authenticate(request) is not None:
        return False
    cred = getattr(request, "auth_credential", None) or {}
    return request.user.is_authenticated and cred.get("type") == kinds.PAT


def _advertisement(agent: Agent) -> HttpResponse:
    lines = [f"{sha} {name}".encode() for name, sha in sorted(git.refs_of(agent.pk).items())]
    lines[0] += b"\0" + _CAPABILITIES
    return _reply(pkt_line(f"# service={SERVICE}\n".encode()) + pkt_line(None)
                  + b"".join(pkt_line(line + b"\n") for line in lines) + pkt_line(None), "advertisement")


def _read(request: HttpRequest) -> bytes | None:
    """The body, ungzipped, or None when it is too large or not valid gzip. Read as a stream:
    Django's own cap on a request body is for the API's JSON."""
    inflate = zlib.decompressobj(47) if request.META.get("HTTP_CONTENT_ENCODING", "").lower() == "gzip" else None
    out, size = [], 0
    while chunk := request.read(1024 * 1024):
        if inflate is not None:
            try:
                chunk = inflate.decompress(chunk, _MAX_BODY + 1)
            except zlib.error:
                return None
        size += len(chunk)
        if size > _MAX_BODY or (inflate is not None and inflate.unconsumed_tail):
            return None
        out.append(chunk)
    return b"".join(out)


def _commands(body: bytes) -> tuple[list[tuple[str, str, str]], set[bytes], bytes]:
    """`(old, new, ref)` for each ref the push moves, the client's capabilities, the pack."""
    stream = io.BytesIO(body)
    commands: list[tuple[str, str, str]] = []
    caps: set[bytes] = set()
    for line in Protocol(stream.read, lambda _data: None).read_pkt_seq():
        line, _, rest = line.partition(b"\0")
        caps |= set(rest.split())
        old, new, ref = line.decode("utf-8").rstrip("\n").split(" ", 2)
        if len(old) != 40 or len(new) != 40:
            raise ValueError("not a ref update")
        int(old, 16), int(new, 16)
        commands.append((old, new, ref))
    return commands, caps, stream.read()


def _apply(request: HttpRequest, agent: Agent, old: str, new: str, ref: str, pack) -> str:
    """One ref update; returns what to tell the pusher. Raises services.Refused."""
    from .api import draft_author  # noqa: PLC0415 — api is a router module; only a push needs it here

    if not ref.startswith(git.BRANCH_PREFIX):
        raise services.Refused("only a branch can be pushed; canopy tags each published revision itself", 409,
                               code="protected_ref")
    branch = ref.removeprefix(git.BRANCH_PREFIX)
    if new == _ZERO:
        rev = services.delete_branch(agent, branch, old=old, by=request.user)
        return f"Discarded draft {rev.number} ({branch})."
    rev = services.push_branch(agent, branch, old="" if old == _ZERO else old, new=new, pack=pack,
                               **draft_author(request, agent))
    if rev.approval_id:
        return (f"Draft {rev.number} ({branch}). An owner or admin of {agent.slug} has been asked to publish it.")
    return (f"Draft {rev.number} ({branch}). To make it live: "
            f"canopy agent definition publish --slug {agent.slug} {rev.number}")


def serve(request: HttpRequest, ws: str, slug: str, *, advertise: bool) -> HttpResponse:
    from .git_http import (  # noqa: PLC0415 — git_http imports this module
        not_found,
        raw_token,
        stored_agent,
        unauthorized,
    )

    if request.method != ("GET" if advertise else "POST"):
        return HttpResponse(status=405)
    raw = raw_token(request)
    if not raw or not _sign_in(request, raw):
        return unauthorized()
    agent = stored_agent(ws, slug)
    if agent is None or agent.workspace_id not in wsvc.member_scope(request.user):
        return not_found()
    if not access.may_edit_agent(request.user, agent):
        return _error(access.edit_refusal(agent)) if advertise else _text(403, access.edit_refusal(agent))
    if agent.definition_exported_to:
        moved = f"{slug}'s definition moved to github.com/{agent.definition_exported_to}: push there"
        return _error(moved) if advertise else _text(409, moved)
    if advertise:
        return _advertisement(agent)

    body = _read(request)
    if body is None:
        return _text(413, "the push is too large or not valid gzip")
    try:
        commands, caps, pack_bytes = _commands(body)
    except Exception:  # noqa: BLE001 — anything unreadable is one answer to the client
        return _text(400, "not a git push")
    if not commands:
        return _reply(b"", "result")  # git's probe before a large push
    if len(commands) > _MAX_COMMANDS:
        return _text(413, f"push at most {_MAX_COMMANDS} branches at a time")

    said: list[str] = []
    try:
        pack = git.read_pack(pack_bytes)
    except git.GitError as exc:
        report = [f"unpack {exc}", *(f"ng {ref} unpacker error" for _, _, ref in commands)]
    else:
        report = ["unpack ok"]
        for old, new, ref in commands:
            try:
                said.append(_apply(request, agent, old, new, ref, pack))
                report.append(f"ok {ref}")
            except services.Refused as exc:
                said.append(f"{ref}: {exc}")
                report.append(f"ng {ref} {exc.code or 'refused'}")
    status = b"".join(pkt_line(line.replace("\n", " ").encode()[:1000] + b"\n") for line in report) + pkt_line(None)
    if b"side-band-64k" not in caps:
        return _reply(status, "result")
    told = b"".join(pkt_line(b"\x02" + line.encode()[:4000] + b"\n") for line in said)
    return _reply(told + pkt_line(b"\x01" + status) + pkt_line(None), "result")
