"""Since when a kind of computer has had no runner release."""
from __future__ import annotations

from django.db import models


class RunnerReleaseGap(models.Model):
    """No release since `since` was out for `platform` when canopy looked. Outlives the releases themselves: a new one
    every hour or so would otherwise restart the clock each time. Written by `alerts/runner_release.py` alone, and
    deleted when the release in use has the platform."""

    #: A key of `runner_releases.PLATFORMS`.
    platform = models.CharField(max_length=40, unique=True)
    #: The commit time of the first release that lacked it.
    since = models.DateTimeField()

    def __str__(self) -> str:  # pragma: no cover
        return f"runner-release-gap:{self.platform}"
