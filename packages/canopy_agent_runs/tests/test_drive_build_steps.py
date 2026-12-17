"""Pin _build_steps' step-status inference + _extract_step_statuses.

Ported from ace-web apps/opps/tests/test_build_steps.py. Primary source of
truth is run_state.yaml's declared status (``phases.<phase>.steps.<skill>.
status``); falls back to artifact-presence when no status is declared.
"""
from dataclasses import dataclass

import pytest

from canopy_agent_runs.drive.parsers import (
    ArtifactRef,
    QAResult,
    _build_steps,
    _extract_step_statuses,
)


@dataclass
class _StubSkill:
    name: str
    phase: str = "idea-to-design"
    ordinal: int = 1


def _artifact(name: str, path: str | None = None) -> ArtifactRef:
    return ArtifactRef(
        name=name,
        drive_file_id=f"id-{name}",
        drive_web_link="",
        size_bytes=0,
        mime_type="application/octet-stream",
        path=path or name,
    )


# --- Artifact-presence fallback (run_state.yaml absent / no status field) ---


@pytest.mark.parametrize(
    "artifact_names, expected",
    [
        (["idea-to-pdd.md"], "complete"),  # a real output artifact
        (["decisions.yaml"], "pending"),  # decisions alone is not output
        (["decisions.yml"], "pending"),  # nor its .yml variant
        (["decisions.yaml", "idea-to-pdd.md"], "complete"),
        ([], "pending"),
    ],
)
def test_step_status_falls_back_to_artifact_presence(artifact_names, expected):
    skills = [_StubSkill("idea-to-pdd")]
    arts = {"idea-to-pdd": [_artifact(n) for n in artifact_names]} if artifact_names else {}
    [step] = _build_steps(skills, arts, {}, "folder-id")
    assert step.step.status == expected


# --- run_state.yaml as primary source of truth ---


@pytest.mark.parametrize(
    "declared, expected",
    [
        ("done", "complete"),
        ("complete", "complete"),
        ("running", "running"),
        ("in_progress", "running"),
        ("skipped", "skipped"),
        ("no-op", "skipped"),
        ("failed", "error"),
    ],
)
def test_run_state_status_wins_without_artifacts(declared, expected):
    skills = [_StubSkill("synthetic-summary", phase="synthetic-data-and-workflows")]
    [step] = _build_steps(
        skills, {}, {}, "folder-id",
        step_status_by_skill={"synthetic-summary": declared},
    )
    assert step.step.status == expected


@pytest.mark.parametrize(
    "statuses, expected",
    [
        ({"idea-to-pdd": "pending"}, "pending"),  # declared pending beats artifacts
        ({}, "complete"),  # nothing declared: artifacts decide
        ({"idea-to-pdd": "weird-new-status-2031"}, "complete"),  # unknown: artifacts decide
    ],
)
def test_run_state_with_a_real_artifact(statuses, expected):
    skills = [_StubSkill("idea-to-pdd")]
    arts = {"idea-to-pdd": [_artifact("idea-to-pdd.md")]}
    [step] = _build_steps(skills, arts, {}, "folder-id", step_status_by_skill=statuses)
    assert step.step.status == expected


# --- _extract_step_statuses helper ---


def test_extract_step_statuses_shape_a_steps_dict():
    state = {
        "phases": {
            "commcare-setup": {
                "status": "running",
                "steps": {
                    "pdd-to-learn-app": {"status": "done", "artifacts": {"app_id": "abc"}},
                    "pdd-to-deliver-app": {"status": "running"},
                    "app-deploy": {"status": "pending"},
                },
            },
        },
    }
    out = _extract_step_statuses(state)
    assert out == {
        "pdd-to-learn-app": "done",
        "pdd-to-deliver-app": "running",
        "app-deploy": "pending",
    }


def test_extract_step_statuses_shape_b_bare_strings():
    state = {
        "phases": {
            "idea-to-design": {"idea-to-pdd": "done", "pdd-to-work-order": "pending"},
        },
    }
    out = _extract_step_statuses(state)
    assert out == {"idea-to-pdd": "done", "pdd-to-work-order": "pending"}


def test_extract_step_statuses_skips_phase_level_status_key():
    state = {
        "phases": {
            "ocs-setup": {"status": "complete", "steps": {"ocs-agent-setup": {"status": "done"}}},
        },
    }
    out = _extract_step_statuses(state)
    assert "status" not in out
    assert out == {"ocs-agent-setup": "done"}


def test_extract_step_statuses_handles_missing_phases():
    assert _extract_step_statuses({}) == {}
    assert _extract_step_statuses({"phases": None}) == {}
    assert _extract_step_statuses({"phases": "bogus"}) == {}


def test_extract_step_statuses_handles_malformed_phase_entries():
    state = {
        "phases": {
            "broken-phase": "complete",  # malformed; should be a dict
            "good-phase": {"steps": {"good-skill": {"status": "done"}}},
        },
    }
    out = _extract_step_statuses(state)
    assert out == {"good-skill": "done"}


# --- Cross-check semantics (QA-fail overrides) ---


def test_qa_failed_overrides_run_state_complete():
    skills = [_StubSkill("ocs-chatbot-qa", phase="ocs-setup")]
    qa = {
        "ocs-chatbot-qa": QAResult(
            skill="ocs-chatbot-qa", target_skill="ocs-chatbot-qa", verdict="fail",
        ),
    }
    arts = {"ocs-chatbot-qa": [_artifact("ocs-chatbot-qa.md")]}
    [step] = _build_steps(
        skills, arts, {}, "folder-id",
        qa_results_by_skill=qa,
        step_status_by_skill={"ocs-chatbot-qa": "done"},
    )
    assert step.step.status == "qa-failed"
