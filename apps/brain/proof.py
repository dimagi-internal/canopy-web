"""How a finding's fix stops its problem, and what was tried to show it does (`BrainOutput.fix_proof`): what an agent
says beside the references when it marks one done (`check`). "Merged" is not "fixed", and a rule in a document asks an
agent to behave, which the same agent already did not: most fixes that did not hold were one or the other.

`how` is one of `HOWS`:

  prevents   code, a setting or access makes the problem impossible
  catches    a check or an alert sees it happen, and somebody or something acts on that
  corrects   an instruction or a document said something FALSE, and now says what is true
  stopped    nothing was built for it: it was already fixed, overtaken, or could not be made to happen again

There is no word for a rule that only asks agents to do better: such a finding stays `accepted`, its `why` saying what
is there and what is missing. A `prevents` or `catches` whose pull requests, as far as GitHub shows them to anyone,
changed nothing but documents is refused for the same reason (`only_words`). `checked` is what was repeated and what
happened. A person is asked for neither."""
from __future__ import annotations

from django.db import models

from apps.common import github_public

from . import evidence


class How(models.TextChoices):
    PREVENTS = "prevents"
    CATCHES = "catches"
    CORRECTS = "corrects"
    STOPPED = "stopped"


HOWS = tuple(How.values)
MIN_CHECKED = 40
#: Files that are read by people and agents, not run.
_WORDS = (".md", ".mdx", ".rst", ".txt")
#: Files a release moves along with any change: they say nothing of what kind it is while one line of each changed.
_VERSIONS = ("VERSION", "plugin.json", "marketplace.json", "pyproject.toml", "package.json")
_PAGE = 100

NEEDS_HOW = ("an agent marking a finding done says how the fix works, in `how`: `prevents` (code, a setting or access "
             "makes it impossible), `catches` (a check or alert sees it, and somebody acts on that), `corrects` (an "
             "instruction said something false) or `stopped` (nothing was built: already fixed or overtaken). A rule that "
             "only asks agents to do better is none of them: leave the finding `accepted`, with what is missing in `why`")
NEEDS_CHECKED = ("an agent marking a finding done says, in `checked`, what it repeated of what went wrong, on what is live, "
                 f"and what happened (at least {MIN_CHECKED} characters). That it merged, or that tests pass, is not that. "
                 "When it cannot be repeated yet, leave the finding `accepted` and say so in `why`")
ONLY_WORDS = ("its pull requests changed only documents, so nothing there prevents or catches the problem. Build something "
              "that does, or leave the finding `accepted` with what is missing in `why`. When a document said something "
              "false and that was the problem, `how` is `corrects`")


class ProofRefusedError(ValueError):
    """A finding that may not be marked done yet (a 422 at the route), with why."""


def check(how: str, checked: str, refs) -> dict:
    """The proof to keep for a fix by `refs` (stored references); ProofRefusedError when it is not one."""
    checked = " ".join((checked or "").split())
    if how not in HOWS:
        raise ProofRefusedError(NEEDS_HOW)
    if len(checked) < MIN_CHECKED:
        raise ProofRefusedError(NEEDS_CHECKED)
    if how in (How.PREVENTS, How.CATCHES) and only_words(refs):
        raise ProofRefusedError(ONLY_WORDS)
    return {"how": str(how), "checked": checked}


def only_words(refs) -> bool:
    """Whether everything `refs` name is pull requests that changed only documents. False whenever that cannot be
    seen: another kind of reference, a private repository, GitHub not answering."""
    refs = [r for r in refs or [] if isinstance(r, dict)]
    return bool(refs) and all(r.get("kind") == evidence.PR and _is_words(str(r.get("url") or "")) for r in refs)


def _is_words(url: str) -> bool:
    named = evidence.pull_request(url)
    if named is None:
        return False
    try:
        files = github_public.pull_request_files(*named)
    except github_public.Unread:
        return False
    if not isinstance(files, list) or len(files) >= _PAGE:            # there may be more than one page of them
        return False
    said = [f for f in files if isinstance(f, dict) and not _is_version(f)]
    return bool(said) and all(str(f.get("filename") or "").lower().endswith(_WORDS) for f in said)


def _is_version(f: dict) -> bool:
    return str(f.get("filename") or "").rsplit("/", 1)[-1] in _VERSIONS and (f.get("additions") or 0) <= 2
