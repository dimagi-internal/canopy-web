"""A fleet member is built as a single box is (`fleet_template.py`): the fleet's
launch template carries runner.cfn.yaml's own cloud-init, with its name read from
the instance at boot and box.env saying it is a member — and nothing else changed."""
from __future__ import annotations

import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import fleet_template  # noqa: E402


@pytest.fixture
def rendered():
    return fleet_template.render((HERE / "fleet.cfn.yaml").read_text(), (HERE / "runner.cfn.yaml").read_text())


def test_the_members_cloud_init_is_the_boxs_own(rendered):
    box = fleet_template.runner_user_data((HERE / "runner.cfn.yaml").read_text())
    for line in box:
        if line.strip() and line.strip() != fleet_template.NAME_LINE:
            assert line.strip() in rendered, line


def test_a_member_is_named_by_its_instance_and_knows_its_group(rendered):
    assert "RUNNER_NAME=${FleetName}-$(" in rendered and "meta-data/instance-id" in rendered
    for line in fleet_template.FLEET_LINES:
        assert line in rendered
    assert "${RunnerName}" not in rendered and fleet_template.PLACEHOLDER not in rendered


def test_the_rendered_user_data_fits_ec2s_cap(rendered):
    start = rendered.index("#cloud-config")
    body = rendered[start:rendered.index("- GroupName:", start)]
    # Indentation is YAML's, not the user data's; strip it before measuring.
    assert len("\n".join(line.strip() for line in body.splitlines()).encode()) < 16 * 1024


def test_every_name_the_members_cloud_init_uses_is_one_the_fleet_template_has(rendered):
    # AWS refuses the whole template over one it lacks ("Unresolved resource dependencies").
    import re

    params = rendered[rendered.index("\nParameters:"):rendered.index("\nConditions:")]
    known = set(re.findall(r"^  (\w+):$", params, re.M)) | {"GroupName", "LifecycleHookName"}
    user_data = rendered[rendered.index("#cloud-config"):rendered.index("- GroupName:")]
    used = {n for n in re.findall(r"\$\{([^!}][^}]*)\}", user_data) if not n.startswith("AWS::")}
    assert used and used <= known, used - known


def test_a_box_template_without_its_name_line_is_refused():
    with pytest.raises(SystemExit):
        fleet_template.member_user_data(["#cloud-config", "RUNNER_WORKSPACE=x"])


def test_the_group_launches_only_in_the_zones_it_is_given(rendered):
    assert "AvailabilityZones: !If [HasZones, !Ref Zones, !GetAZs '']" in rendered
    assert "HasZones:" in rendered


def test_the_warm_pool_holds_exactly_its_size(rendered):
    # Uncapped, AWS prepares MaxSize - desired: a new, empty group's pool would launch
    # instances the stack waits on before the fleet even exists.
    assert "MaxGroupPreparedCapacity: !Ref WarmPoolSize" in rendered


def test_a_used_machine_is_deleted_and_never_put_back_in_the_warm_pool(rendered):
    # canopy-web replaces nothing in a group that keeps them (`RunnerFleet.group_problem`).
    assert "InstanceReusePolicy: { ReuseOnScaleIn: false }" in rendered


def test_a_member_runs_tree_runners_only_and_is_never_a_sensitive_data_box():
    """A multi-tree fleet's members run one runner per tree (`Runners`), never an
    agent's own runner, and `RunnerDataMode` stays fixed empty."""
    import re

    text = (HERE / "fleet.cfn.yaml").read_text()
    block = text[text.index("  Runners:"):text.index("  RunnerDataMode:")]
    pattern = re.search(r"AllowedPattern: '(.+)'", block).group(1)
    for ok in ("", "tree:dimagi", "tree:dimagi,tree:marshellis"):
        assert re.fullmatch(pattern, ok), ok
    for bad in ("agent:eva", "tree:dimagi,agent:eva", "tree:Bad", "tree:a,tree:b,tree:c,tree:d,tree:e,tree:f"):
        assert not re.fullmatch(pattern, bad), bad
    mode = text[text.index("  RunnerDataMode:"):text.index("  RunnerSeedSecret:")]
    assert "AllowedValues: ['']" in mode


def test_a_machine_that_never_says_it_is_ready_is_never_put_in_service(rendered):
    # With CONTINUE, AWS counted one whose first boot failed as working after an hour.
    assert "DefaultResult: ABANDON" in rendered and "DefaultResult: CONTINUE" not in rendered


def test_canopy_web_reads_the_boot_log_of_this_fleets_machines_only(rendered):
    rule = rendered[rendered.index("Sid: ReadThisFleetsBootLogs"):rendered.index("Outputs:")]
    assert "ec2:GetConsoleOutput" in rule and "aws:ResourceTag/canopy:fleet" in rule
