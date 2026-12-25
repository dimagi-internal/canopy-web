"""What a process remembers between tests, dropped before each one (`conftest.py::_fresh_process_state`)
and before a world several tests share is built (`tests/fixtures/built_once.py`)."""
from __future__ import annotations


def forget_process_state() -> None:
    """Empty the cache and every module-level memo keyed by row id or wall time."""
    try:
        from django.core.cache import caches
    except Exception:  # a suite with no Django has nothing to clear
        return
    for cache in caches.all(initialized_only=True):
        cache.clear()
    from apps.connections import server_tokens
    from apps.harness.alerts import unclaimable as alerts_unclaimable
    from apps.host_grants import host_gateway

    alerts_unclaimable.forget()  # the fleet-wide unclaimable diagnosis, memoised for 30 s
    server_tokens._forget_all()  # access tokens by connection id, which the next test reuses
    host_gateway._VISIBILITY.clear()  # a host's tool visibility, by resource
