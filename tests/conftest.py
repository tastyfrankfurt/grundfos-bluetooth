"""Shared fixtures."""

from __future__ import annotations

import pytest

# Import the integration before the Home Assistant test plugin loads, so that
# "custom_components" resolves to this repository and not to the plugin's own
# testing_config package.
from custom_components.grundfos_bluetooth.const import DOMAIN

pytest_plugins = "pytest_homeassistant_custom_component"

__all__ = ["DOMAIN"]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow loading the integration from custom_components."""
    return
