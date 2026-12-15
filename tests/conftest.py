import pytest


@pytest.fixture
def legacy_automatic(monkeypatch):
    """Exercise the previous release's behavior only in its explicit regression tests."""
    from toposync.runtime import automatic

    monkeypatch.setattr(automatic, "AUTOMATIC_AVAILABLE", True)
