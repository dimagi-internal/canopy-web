"""Mark the questions findings already hold that are older than their words: from now on a repeat writes down which words
a question was asked of (`judgment.repeated`), and for these nobody did. A question is taken to be older when a later emit
of the finding's own learner rewrote it (another's only adds a sighting) and nothing shows a judgment came with that or
after it. `{}` is "asked of no words it has", so it stays so until a judgment comes. A row the release before this one
writes during the rollout has no mark, which reads as current."""
from django.db import migrations
from django.utils.dateparse import parse_datetime


def _rewrote(out, BrainRun):
    """The sightings of `out` after its first by a run that writes its words, less those a merge brought."""
    brought = [s for rows in out.merged.values_list("sightings", flat=True) for s in rows or []]
    later = [s for s in out.sightings or [] if isinstance(s, dict) and s.get("run") and s.get("at") and s not in brought
             and parse_datetime(s["at"]) > out.created_at]
    own = set(BrainRun.objects.filter(pk__in={s["run"] for s in later}, capability_id=out.capability_id,
                                      subject_type=out.subject_type, subject=out.subject).values_list("pk", flat=True))
    return [s for s in later if s["run"] in own]


def _judged_since(out, later, Event):
    """Whether something kept shows a judgment that came with the last of `later` or after it."""
    said = list(Event.objects.filter(source="brain.output", kind="output.restated", payload__output=out.pk)
                .values_list("first_seen_at", flat=True))
    if said:
        return max(said) > max(parse_datetime(s["at"]) for s in later)
    # A repeat's judgment replaces how sure it is, and leaves the prediction waiting with how sure the first one was.
    first = (out.judgment.get("prediction") or {}).get("confidence")
    return len(later) == 1 and first is not None and first != out.judgment.get("confidence")


def mark(apps, schema_editor):
    BrainOutput, BrainRun = apps.get_model("brain", "BrainOutput"), apps.get_model("brain", "BrainRun")
    Event = apps.get_model("events", "Event")
    asking = BrainOutput.objects.filter(state="active", judgment__route="owner").exclude(kind="finding")
    for out in asking.iterator(chunk_size=200):          # a `finding` was never taken without its judgment
        if not out.judgment.get("question") or "asked_of" in out.judgment:
            continue
        later = _rewrote(out, BrainRun)
        if later and not _judged_since(out, later, Event):
            BrainOutput.objects.filter(pk=out.pk).update(judgment={**out.judgment, "asked_of": {}})


class Migration(migrations.Migration):

    dependencies = [
        ("brain", "0060_fix_in_a_place"),
        ("events", "0013_usage_record"),
    ]

    operations = [
        migrations.RunPython(mark, migrations.RunPython.noop),
    ]
