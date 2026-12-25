"""One version of a narrative, as its review request."""
from __future__ import annotations

from apps.reviews.models import ReviewRequest


def narrative_review(slug: str, version: int, workspace: str) -> ReviewRequest:
    return ReviewRequest.objects.create(
        run_id=f"{slug}-2026-07-26-{version:03d}",
        request_json={
            "gate": "concept_change",
            "narrative_slug": slug,
            "narration": [{"id": "the-goal", "title": "T", "text": f"v{version}"}],
        },
        gate="concept_change", visibility="link", workspace_id=workspace, version=version)
