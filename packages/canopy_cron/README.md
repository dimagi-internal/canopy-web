# canopy-cron

The Django-free **cron slot math** for canopy-web's scheduled turns, brain targets and project
check-ins (imported by `apps/harness/schedule_clock.py`, `apps/harness/schedule_services.py`,
`apps/huddles/checkins.py` and `apps/brain/targets.py`).

## Why this is a package

Every place that reads a cron expression asks the same functions: the server's clock that fires
due schedules (`due_slot`, `apps/harness/schedule_clock.py`), the editor's preview of the next fire
times (`next_slots`), and edit-time validation. One implementation means the preview and the firing
cannot disagree ("the UI says Fridays but it fires Thursdays"), and a DST fix lands in one place.
It stays Django-free so it is tested with plain pytest, and so the runner packaging, which still
installs it by path (`runner/canopy_runner/pyproject.toml`), needs no Django. The runner fires no
schedule itself.

## What's in here

- `canopy_cron.validate_cron` / `validate_timezone` — reject at edit time. A cron
  typo that silently never fires is the worst failure a scheduler has.
- `canopy_cron.due_slot` — which slot is due: at most one, never a backfill.
  Three weeks offline yields the newest occurrence only (the supersede rule
  applied at firing time).
- `canopy_cron.next_slots` — preview the next N fire times.
- `canopy_cron.slots_between` — every fire time in a half-open window `[start, end)`.

All datetimes in and out are timezone-aware UTC; the local wall-clock
interpretation happens inside, against the schedule's IANA zone.

## Django-free guarantee

`import canopy_cron` imports only `datetime`, `zoneinfo`, and `croniter`. No
Django, no `django.conf.settings`, no models.

## Install

```bash
pip install canopy-cron
```

The `croniter` bound (`>=6.0,<7.0`) is pinned here deliberately: a major bump
changing `get_prev()` / DST semantics would mean "the schedule silently never
fires."

## Tests

```bash
cd packages/canopy_cron && pytest -q   # plain pytest, no Django, no DB
```

The DST cases are the valuable part — 9am ET must stay 9am ET across the shift,
and `due_slot` and `next_slots` do their zone conversion independently, so both
are pinned.
