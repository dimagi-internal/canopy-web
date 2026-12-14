"""The provider registry: every provider canopy can connect to, by `name`.

A provider is a class registered here; it is used bound to one workspace's
`ConnectionApp` (`for_app(app)`), which holds the OAuth client a workspace admin
configured. Nothing about a provider lives in Django settings.

ADDING A PROVIDER (Sage Intacct next) takes two modules: this one, and
`orchestrator/connections/providers/<name>.py` in the canopy CLI (the refresh and
revoke a machine runs). Services, views, routes, the frontend and the runner read
providers from this registry, and there is no settings step. The two modules agree
on `required_scopes` and `rotates_refresh_token`, which
`tests/test_connections_shared_names.py` pins, so add the provider there too. A
screen may call a provider only once `calls._RULES` has rules for it:

1. `providers/<name>.py`: a `Provider` subclass (`base.py` says what to fill in;
   `salesforce.py` and `google.py` are the worked examples) with `identity()`
   implemented, and `required_scopes`, `scope_choices`, `option_fields` (+
   `clean_options`), `locked_options`, `client_auth`,
   `authorize_params(owner_kind, owner)` (e.g. Google's agent `login_hint`) and
   `check_owner` where the provider needs them.
2. List the class in `CLASSES` below.
3. Each workspace that wants it configures the provider in its Settings: an
   admin creates an OAuth client at the provider, registers canopy's callback
   for that workspace, `/auth/connections/<provider>/<workspace>/callback/`,
   and saves the client id and secret (and any options) as the workspace's app.
   A provider with `register_url` needs none of this: canopy registers the client itself.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .base import (
    Access,
    Identity,
    OptionField,
    Provider,
    ProviderError,
    ProviderUnavailable,
    TokenResponse,
    UnknownProvider,
)
from .descript import DescriptProvider
from .google import GoogleProvider
from .salesforce import SalesforceProvider

if TYPE_CHECKING:
    from ..models import ConnectionApp

CLASSES: dict[str, type[Provider]] = {c.name: c for c in (SalesforceProvider, GoogleProvider, DescriptProvider)}


def get_class(name: str) -> type[Provider]:
    try:
        return CLASSES[name]
    except KeyError:
        raise UnknownProvider(name) from None


def browser_signins() -> list[type[Provider]]:
    """The providers a person may sign in to in their browser (`Provider.browser_signin`), in registry order:
    what Settings offers and what a screen's call may carry a browser token for. The one list; nothing else
    names them."""
    return [c for c in CLASSES.values() if c.browser_signin]


def for_app(app: ConnectionApp) -> Provider:
    """The app's provider, bound to its credentials and options."""
    return get_class(app.provider)(app)


__all__ = [
    "Access", "CLASSES", "browser_signins", "for_app", "get_class", "Identity", "OptionField", "Provider", "ProviderError",
    "ProviderUnavailable", "TokenResponse", "UnknownProvider",
]
