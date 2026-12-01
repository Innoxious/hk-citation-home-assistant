"""Enable custom integrations in real Home Assistant tests."""

import pytest


@pytest.fixture(autouse=True)
def custom_integrations(enable_custom_integrations):
    """Allow this integration to be loaded by HA's config-entry machinery."""
    yield
