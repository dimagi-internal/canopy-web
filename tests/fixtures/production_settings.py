"""The environment of a process that boots `config.settings.production`, for a test that starts one."""
from __future__ import annotations

import os


def production_env() -> dict:
    return {**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings.production",
            "ALLOWED_HOSTS": "example.com", "SECRET_KEY": "a-real-strong-secret-value-not-the-default"}
