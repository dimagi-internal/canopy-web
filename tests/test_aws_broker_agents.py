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
