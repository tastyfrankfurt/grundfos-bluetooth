"""Smoke tests: the integration loads and its metadata is consistent."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from custom_components.grundfos_bluetooth.const import DOMAIN

ROOT = Path(__file__).parent.parent
COMPONENT = ROOT / "custom_components" / "grundfos_bluetooth"


def test_manifest_is_valid() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    assert manifest["domain"] == DOMAIN
    assert manifest["config_flow"] is True
    assert "bluetooth" in manifest["dependencies"]
    assert manifest["version"].count(".") == 2


def test_hacs_json_is_valid() -> None:
    hacs = json.loads((ROOT / "hacs.json").read_text())
    assert hacs["name"]
    assert hacs["homeassistant"]


@pytest.mark.parametrize(
    "module",
    [
        "",
        ".const",
        ".config_flow",
        ".coordinator",
        ".grundfos_device",
        ".sensor",
        ".switch",
        ".binary_sensor",
        ".genibus",
    ],
)
def test_modules_import(module: str) -> None:
    importlib.import_module(f"custom_components.{DOMAIN}{module}")


async def test_integration_is_found(hass: HomeAssistant) -> None:
    integration = await async_get_integration(hass, DOMAIN)
    assert integration.domain == DOMAIN
    assert integration.config_flow
