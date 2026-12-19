"""Tests for the WebSocket commands."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unclouded.const import DOMAIN


async def test_entries_command(hass: HomeAssistant, hass_ws_client) -> None:
    """The panel gets one classified row per config entry."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    MockConfigEntry(domain="met", title="Home").add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/entries"})
    msg = await client.receive_json()
    assert msg["success"]
    rows = {row["domain"]: row for row in msg["result"]["entries"]}
    assert rows["met"]["reach"] == "cloud"
    assert rows[DOMAIN]["reach"] == "internal"


async def test_non_admin_is_refused(
    hass: HomeAssistant, hass_ws_client, hass_read_only_access_token
) -> None:
    """Only admins can query Unclouded."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json_auto_id({"type": f"{DOMAIN}/entries"})
    msg = await client.receive_json()
    assert not msg["success"]
    assert msg["error"]["code"] == "unauthorized"


async def test_outages_command_and_period_validation(
    hass: HomeAssistant, hass_ws_client
) -> None:
    """Outages command validates periods and handles naive ISO timestamps."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_ws_client(hass)

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/outages", "start": "2026-11-01T10:00:00"}
    )
    msg = await client.receive_json()
    assert not msg["success"]
    assert msg["error"]["code"] == "invalid_period"

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/outages",
            "start": "2026-11-01T11:00:00",
            "end": "2026-11-01T10:00:00",
        }
    )
    msg = await client.receive_json()
    assert not msg["success"]
    assert msg["error"]["code"] == "invalid_period"

    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value=({}, []))
    with patch("homeassistant.components.recorder.get_instance", return_value=recorder):
        await client.send_json_auto_id(
            {
                "type": f"{DOMAIN}/outages",
                "start": "2026-11-01T10:00:00",
                "end": "2026-11-01T10:30:00",
            }
        )
        msg = await client.receive_json()
    assert msg["success"]
    assert msg["result"]["online"] is True
    assert len(msg["result"]["evaluated"]) == 1
