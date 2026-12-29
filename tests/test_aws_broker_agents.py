"""The box broker's agents are canopy-web's standing list, so the two cannot drift."""
from __future__ import annotations

import importlib.util
import pathlib

from django.conf import settings

_PATH = pathlib.Path(__file__).resolve().parent.parent / "runner" / "ec2" / "aws_broker.py"


def test_the_broker_vends_a_role_to_exactly_the_agents_standing_for_it():
    spec = importlib.util.spec_from_file_location("aws_broker_for_agents", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for role, (role_name, agents) in mod.ROLES.items():
        assert settings.CANOPY_AWS_ROLES[role].endswith(f":role/{role_name}")
        assert set(settings.CANOPY_AWS_ROLE_AGENTS[role]) == set(agents)


def test_the_broker_opens_approved_sessions_of_exactly_the_roles_there_are():
    spec = importlib.util.spec_from_file_location("aws_broker_for_roles", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert set(mod.SEALED_ROLES) == set(settings.CANOPY_AWS_ROLES)
    for role, role_name in mod.SEALED_ROLES.items():
        assert settings.CANOPY_AWS_ROLES[role].endswith(f":role/{role_name}")


def test_the_broker_opens_what_canopy_web_seals_and_names():
    from types import SimpleNamespace

    from apps.agents import aws_sealed

    spec = importlib.util.spec_from_file_location("aws_broker_for_names", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.SESSION_NAME == aws_sealed.SESSION_NAME
    assert mod._GRANT.fullmatch(aws_sealed.session_binding(SimpleNamespace(pk=87)))
    stamp = aws_sealed.sts_request(SimpleNamespace(slug="connect-helper"), "labs-config", grant=None, caller="x", seconds=3600)
    assert stamp["role_session_name"] == mod.sts_name("canopy-connect-helper")
