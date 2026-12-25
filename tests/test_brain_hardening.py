"""Brain's sharper edges, each held: a refused emit never echoes a closed session, implied consent reaches the
removal sweep, patterns count people (not agents) and carry no ids, the whole session is compared, a finding's first
decision is recorded once, the auto-decider's floor can pass, and Pulse takes any number of weeks."""
from __future__ import annotations

import pytest

from apps.agents.models import Agent
from apps.brain import aggregate, autodecide, bounds, cascade, consent, emit, facts
from apps.brain.models import AGGREGATE, LearningConsent
from apps.canopy_sessions.models import Message
from apps.events import activity
from apps.events.models import Activity
from apps.pulse import service, weeks
from tests.fixtures.brain_aggregate import aggregate_world
from tests.fixtures.brain_aggregate import emit_pattern as _emit
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def w():
    return aggregate_world()


def test_consent_to_system_counts_as_consent_to_aggregate_for_the_removal_sweep(w):
    LearningConsent.objects.filter(user=w["people"][0]).update(classes=["system"])
    assert cascade.ever_agreed(w["people"][0].pk, AGGREGATE)
    assert not cascade.ever_agreed(w["alice"].pk, AGGREGATE)


def test_an_emit_citing_a_session_taken_out_since_it_was_read_is_refused_first(w):
    consent.exclude(w["people"][0], w["sources"][0])
    with pytest.raises(emit.EmitRefusedError, match="no longer open to this run"):
        _emit(w)


def test_sessions_started_by_agents_count_for_no_one(w):
    for i in (0, 1):
        Agent.objects.create(slug=f"bot{i}", name=f"Bot {i}", owner=w["owner"], workspace=w["ws"],
                             user=w["people"][i])
    with pytest.raises(emit.EmitRefusedError, match="started by 4"):
        _emit(w)


@pytest.mark.parametrize("words", ["see /w/acme/sessions/9 for it", "https://example.org/x", "run 4412987 failed",
                                   "id 0b4f1a2c-1111-2222-3333-444455556666"])
def test_a_pattern_holding_a_link_path_or_id_is_refused(w, words):
    with pytest.raises(emit.EmitRefusedError, match="link, path or id"):
        _emit(w, body={"pattern": f"Deploys stall when credentials lapse; {words}.", "type": "failure"})


def test_words_copied_from_deep_in_a_long_session_are_caught(w, monkeypatch):
    monkeypatch.setattr(aggregate, "PAGE_ROWS", 2)
    s = w["sources"][0].session
    for i in range(1, 6):
        Message.objects.create(session=s, role=Message.USER, turn_index=i, plaintext=f"filler line number {i}",
                               author={"user_id": w["people"][0].pk})
    Message.objects.create(session=s, role=Message.USER, turn_index=6,
                           plaintext="the staging queue silently dropped every retry after the first timeout",
                           author={"user_id": w["people"][0].pk})
    with pytest.raises(emit.EmitRefusedError, match="own words"):
        _emit(w, body={"pattern": "the staging queue silently dropped every retry after the first timeout",
                       "type": "failure"})


def test_a_findings_first_decision_is_recorded_once(w):
    out = _emit(w)
    facts.decided(out, by=None, status="accepted")
    facts.decided(out, by=None, status="dismissed")
    assert Activity.objects.filter(kind=activity.BRAIN_FINDING_DECIDED).count() == 1


def test_the_band_floor_is_one_a_perfect_record_can_pass():
    n = autodecide.MIN_BAND_DECIDED
    assert bounds.wilson_lower(n, n) >= autodecide.MIN_BAND_PRECISION
    assert bounds.wilson_lower(n - 3, n - 3) < autodecide.MIN_BAND_PRECISION


@pytest.mark.parametrize("asked,shown", [(0, 1), (1, 1), (26, 26), (999, weeks.MAX_WEEKS)])
def test_pulse_shows_the_weeks_asked_for_within_its_range(asked, shown):
    counted, out = service._weeks(asked)
    assert len(out) == shown and len(counted) == shown + 1
    assert service.last_complete(out) in out


