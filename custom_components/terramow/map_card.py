"""Serve the map card's JavaScript and register it with Lovelace.

The card itself is added in a separate change. While its file is not part of
the integration, nothing is served or registered.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.helpers.start import async_at_started

_LOGGER = logging.getLogger(__name__)

CARD_FILE = Path(__file__).parent / "frontend" / "terramow-map-card.js"
CARD_URL = "/terramow-frontend/terramow-map-card.js"
# A classic script runs on every page load. An ES module served from the
# browser cache may not be evaluated in time, which shows up as an
# intermittent "Configuration error" on the dashboard.
CARD_RESOURCE_TYPE = "js"


def _card_version() -> str | None:
    """Fingerprint of the bundled card, or None if there is no card."""
    try:
        return hashlib.sha256(CARD_FILE.read_bytes()).hexdigest()[:12]
    except FileNotFoundError:
        return None


async def async_setup_map_card(hass: HomeAssistant) -> None:
    """Serve the card and register it once Home Assistant has started."""
    version = await hass.async_add_executor_job(_card_version)
    if version is None:
        return
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_FILE), cache_headers=True)]
    )
    # The query changes with the file, so browsers never keep an old card.
    url = f"{CARD_URL}?v={version}"

    async def register(hass: HomeAssistant) -> None:
        try:
            await _async_register_resource(hass, url)
        except Exception:
            # The card is optional; the mower must work without it.
            _LOGGER.exception("Could not register the map card with Lovelace")

    async_at_started(hass, register)


async def _async_register_resource(hass: HomeAssistant, url: str) -> None:
    """Add the card to the Lovelace resources, or update its URL.

    Only storage mode can be written. In YAML mode users list the URL in
    their own configuration.
    """
    resources: Any = getattr(hass.data.get("lovelace"), "resources", None)
    if resources is None or not hasattr(resources, "async_create_item"):
        _LOGGER.debug("Lovelace resources are not writable; add %s manually", url)
        return
    # Loads the collection if no dashboard has done so yet.
    await resources.async_get_info()
    data = {"res_type": CARD_RESOURCE_TYPE, "url": url}
    for item in resources.async_items():
        if item["url"].partition("?")[0] == CARD_URL:
            if item["url"] != url or item["type"] != CARD_RESOURCE_TYPE:
                await resources.async_update_item(item["id"], data)
            return
    await resources.async_create_item(data)
