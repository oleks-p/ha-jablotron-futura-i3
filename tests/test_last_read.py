"""The sensor a separate platform reads as "the unit answered since"."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_mqtt_message

from custom_components.jablotron_futura_i3.registers import Table
from tests.conftest import settle
from tests.test_boot import _client

LAST_READ = "sensor.jablotron_futura_last_successful_read"
HOLD0 = (Table.HOLDING, 0)


def _state_time(hass: HomeAssistant):
    state = hass.states.get(LAST_READ)
    # The state carries whole seconds.
    return dt_util.parse_datetime(state.state)


def _seconds(moment):
    return moment.replace(microsecond=0)


async def test_last_read_moves_on_every_published_value(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    ch = controller.channel_at(*HOLD0)
    held = client.words_for(*HOLD0, 1)[0]

    before = client.last_read
    assert before is not None
    async_fire_mqtt_message(hass, controller.topic(ch), str(held))
    await settle(hass)
    # The word did not change, and the clock still moved, in the entity too.
    assert client.last_read > before
    assert _state_time(hass) == _seconds(client.last_read)

    again = client.last_read
    async_fire_mqtt_message(hass, controller.topic(ch), str(held + 1))
    await settle(hass)
    assert client.last_read > again
    assert _state_time(hass) == _seconds(client.last_read)


async def test_last_read_moves_when_a_channel_reports_available(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    ch = controller.channel_at(*HOLD0)
    async_fire_mqtt_message(hass, controller.topic(ch, "available"), "0")
    await settle(hass)
    before = client.last_read
    async_fire_mqtt_message(hass, controller.topic(ch, "available"), "1")
    await settle(hass)
    assert client.last_read > before
    assert _state_time(hass) == _seconds(client.last_read)


async def test_a_failed_channel_is_not_a_read(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    before = client.last_read
    ch = controller.channel_at(*HOLD0)
    async_fire_mqtt_message(hass, controller.topic(ch, "available"), "0")
    await settle(hass)
    assert client.last_read == before


async def test_last_read_is_unknown_until_the_first_value(
    hass: HomeAssistant, config_entry, controller
):
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await settle(hass)
    assert _client(hass, config_entry).last_read is None
    assert hass.states.get(LAST_READ).state == "unknown"

    controller.publish_all()
    await settle(hass)
    assert _client(hass, config_entry).last_read is not None
    assert _state_time(hass) == _seconds(_client(hass, config_entry).last_read)


async def test_boot_placeholders_are_not_a_read(
    hass: HomeAssistant, setup_integration, controller
):
    from tests.test_boot import _placeholders  # noqa: PLC0415

    client = _client(hass, setup_integration)
    controller.heartbeat(20)
    await settle(hass)
    before = client.last_read
    _placeholders(hass, controller)
    await settle(hass)
    assert client.last_read == before
