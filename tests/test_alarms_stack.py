"""canopy-web's alarms (deploy/aws/canopy-web-alarms.cfn.yaml): off without a topic, and the log
patterns they count match the lines production writes. Deployed by hand, so checked on the template."""
from __future__ import annotations

import json
import logging
import re
from fnmatch import fnmatchcase

import pytest
from django.test import Client

from apps.agents import api_aws, api_credentials, api_machine_login
from apps.common.log_format import JsonFormatter
from apps.common.log_redact import RedactRequestDetail
from tests._source import ROOT
from tests.fixtures.cfn import load_template


@pytest.fixture(scope="module")
def resources() -> dict:
    return load_template("canopy-web-alarms.cfn.yaml")["Resources"]


def test_every_alarm_is_off_without_a_topic_and_goes_to_it(resources):
    alarms = {name: r for name, r in resources.items() if r["Type"] == "AWS::CloudWatch::Alarm"}
    assert len(alarms) == 4
    for name, alarm in alarms.items():
        assert alarm["Condition"] == "HasTopic", name
        assert alarm["Properties"]["AlarmActions"] == [{"Ref": "AlarmTopicArn"}], name
    template = load_template("canopy-web-alarms.cfn.yaml")
    assert template["Parameters"]["AlarmTopicArn"]["Default"] == ""


def test_the_alarms_watch_the_group_and_metrics_that_exist(resources):
    web = load_template("canopy-web.cfn.yaml")["Resources"]["LogGroup"]["Properties"]["LogGroupName"]
    assert load_template("canopy-web-alarms.cfn.yaml")["Parameters"]["LogGroupName"]["Default"] == web
    counted = {r["Properties"]["MetricTransformations"][0]["MetricName"] for r in resources.values()
               if r["Type"] == "AWS::Logs::MetricFilter"}
    watched = {r["Properties"]["MetricName"] for r in resources.values()
               if r["Properties"].get("Namespace") == "canopy-web"}
    assert counted == watched == {"ErrorLines", "RefusedCredentials"}


@pytest.mark.django_db
def test_a_refused_credential_request_is_a_line_the_pattern_counts(resources, caplog):
    pattern = resources["RefusedCredentialRequests"]["Properties"]["FilterPattern"]
    routes = re.findall(r'\$\.request = "([^"]+)"', pattern)
    with caplog.at_level(logging.WARNING, logger="django.request"):
        assert Client().get("/api/agents/hal/credentials/resolve").status_code == 401
    record = next(r for r in caplog.records if r.name == "django.request")
    RedactRequestDetail().filter(record)
    line = json.loads(JsonFormatter().format(record))
    assert line["status_code"] == 401 and "$.status_code = 401" in pattern
    assert any(fnmatchcase(line["request"], route) for route in routes), line["request"]
    paths = [path for module in (api_credentials, api_aws, api_machine_login) for path in module.router.path_operations]
    assert [r for r in routes if not any(fnmatchcase(p, r) for p in paths)] == []


def test_a_refused_stored_login_is_a_line_the_pattern_counts(resources):
    pattern = resources["RefusedStoredLogins"]["Properties"]["FilterPattern"]
    start = re.search(r'message = "([^"*]+)\*"', pattern).group(1)
    assert f'"{start}' in (ROOT / "apps/tokens/stored_login.py").read_text()
