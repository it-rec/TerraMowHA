"""Serving the map card and registering it as a Lovelace resource."""

from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.terramow import map_card
from custom_components.terramow.map_card import CARD_URL, async_setup_map_card


@pytest.fixture
def card_file(tmp_path):
    path = tmp_path / "card.js"
    path.write_text("// one")
    with patch.object(map_card, "CARD_FILE", path):
        yield path


def _resources(hass: HomeAssistant) -> list[dict]:
    return hass.data["lovelace"].resources.async_items()


async def test_nothing_is_registered_without_a_card(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "lovelace", {})
    with patch.object(map_card, "CARD_FILE", map_card.CARD_FILE / "missing"):
        await async_setup_map_card(hass)
    await hass.async_block_till_done()
    assert _resources(hass) == []


async def test_card_is_served_and_registered_once(
    hass: HomeAssistant, card_file, hass_client
) -> None:
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "lovelace", {})
    await async_setup_map_card(hass)
    await hass.async_block_till_done()

    [item] = _resources(hass)
    assert item["type"] == "js"
    assert item["url"].startswith(f"{CARD_URL}?v=")
    response = await (await hass_client()).get(item["url"])
    assert await response.text() == "// one"

    # A restart with the same file changes nothing.
    await map_card._async_register_resource(hass, item["url"])
    assert _resources(hass) == [item]


async def test_changed_card_updates_its_resource(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "lovelace", {})
    resources = hass.data["lovelace"].resources
    await resources.async_get_info()
    await resources.async_create_item({"res_type": "module", "url": "/other.js"})
    await map_card._async_register_resource(hass, f"{CARD_URL}?v=1")
    await map_card._async_register_resource(hass, f"{CARD_URL}?v=2")
    assert [item["url"] for item in _resources(hass)] == [
        "/other.js",
        f"{CARD_URL}?v=2",
    ]


def test_version_follows_the_file(card_file) -> None:
    before = map_card._card_version()
    card_file.write_text("// two")
    assert map_card._card_version() != before


async def test_yaml_mode_is_left_alone(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "lovelace", {"lovelace": {"mode": "yaml"}})
    before = list(_resources(hass))
    await map_card._async_register_resource(hass, f"{CARD_URL}?v=1")
    assert list(_resources(hass)) == before


async def test_registration_errors_do_not_break_setup(
    hass: HomeAssistant, card_file, caplog
) -> None:
    assert await async_setup_component(hass, "http", {})
    with patch.object(
        map_card, "_async_register_resource", side_effect=RuntimeError("changed API")
    ):
        await async_setup_map_card(hass)
        await hass.async_block_till_done()
    assert "Could not register the map card" in caplog.text
