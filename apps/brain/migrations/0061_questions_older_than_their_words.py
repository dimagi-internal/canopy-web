"""Mark the questions findings already hold that are older than their words: from now on a repeat writes down which words
a question was asked of (`judgment.repeated`), and for these nobody did. A question is taken to be older when a later emit
of the finding's own learner rewrote it (another's only adds a sighting) and nothing kept leaves a doubt: nobody set its
status, checked or restated it, and only one judgment ever came. In doubt it is left as it was: one old question asked is
better than a right one lost. `{}` is "asked of no words it has", so it stays so until a judgment comes.

Each row is read again under its lock, in a transaction of its own, so nothing written meanwhile is lost."""
import logging

from django.db import migrations, transaction
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)


def _judged_once(j):
    """Whether one judgment is all it ever had. A repeat's replaces how sure it is and leaves the claim waiting with how
    sure the first one was; once that is marked, the repeat's own claim is another one."""
    claims = [*(j.get("scored") or []), *([j["prediction"]] if j.get("prediction") else [])]
    return len(claims) == 1 and claims[0]["confidence"] == j["confidence"]


def _rewritten(out, BrainRun):
    """Whether a run that writes its words saw it after it was made, not counting what a merge brought."""
    brought = [s for rows in out.merged.values_list("sightings", flat=True) for s in rows]
    later = [s["run"] for s in out.sightings if s not in brought and parse_datetime(s["at"]) > out.created_at]
    return BrainRun.objects.filter(pk__in=[r for r in later if r], capability_id=out.capability_id,
                                   subject_type=out.subject_type, subject=out.subject).exists()


def _mark_one(pk, BrainOutput, BrainRun, Event):
    with transaction.atomic():
        out = BrainOutput.objects.select_for_update().get(pk=pk)
        j = out.judgment
        if (out.state != "active" or j.get("route") != "owner" or not (j.get("question") or "").strip() or "asked_of" in j
                or out.checked_at or out.status_at or not _judged_once(j)
                # one restated before `checked_at` was kept
                or Event.objects.filter(source="brain.output", kind="output.restated", payload__output=pk).exists()
                or not _rewritten(out, BrainRun)):
            return
        BrainOutput.objects.filter(pk=pk).update(judgment={**j, "asked_of": {}})


def mark(apps, schema_editor):
    BrainOutput, BrainRun = apps.get_model("brain", "BrainOutput"), apps.get_model("brain", "BrainRun")
    Event = apps.get_model("events", "Event")
    # a `finding` was never taken without its judgment
    asking = BrainOutput.objects.filter(state="active", judgment__route="owner").exclude(kind="finding")
    for pk in list(asking.values_list("pk", flat=True)):
        try:
            _mark_one(pk, BrainOutput, BrainRun, Event)
        except Exception:  # noqa: BLE001 — a row it cannot read stays as it is and never stops a deploy
            logger.warning("brain output %s: its question is left as it is", pk, exc_info=True)


class Migration(migrations.Migration):

    atomic = False                       # a lock is held for one row at a time; running it again changes nothing

    dependencies = [
        ("brain", "0060_fix_in_a_place"),
        ("events", "0013_usage_record"),
    ]

    operations = [
        migrations.RunPython(mark, migrations.RunPython.noop),
    ]
