"""canopy-web at a public address, with walkthrough uploads stored nowhere."""
from __future__ import annotations

from apps.walkthroughs import storage

PUBLIC = "https://canopy.example.org"


def at_public_address(settings, monkeypatch):
    """Fixture body."""
    settings.CANOPY_PUBLIC_BASE_URL = PUBLIC
    settings.WALKTHROUGHS_ENABLED = True
    monkeypatch.setattr(storage, "store_upload", lambda **kw: storage.StoredFile(file_id="f", folder_id="d"))
