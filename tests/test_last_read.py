"""The sensor a separate platform reads as "the unit answered since"."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from custom_components.jablotron_futura_i3.const import LIVENESS_INTERVAL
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


async def _interval_passes(hass: HomeAssistant, freezer=None) -> None:
    """Let the sensor's interval between two states run out."""
    if freezer is not None:
        freezer.tick(timedelta(seconds=LIVENESS_INTERVAL + 1))
        async_fire_time_changed(hass)
    else:
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=LIVENESS_INTERVAL + 1)
        )
    await hass.async_block_till_done()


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
    # The word did not change, and the clock still moved; the entity shows
    # it within its interval.
    assert client.last_read > before
    await _interval_passes(hass)
    assert _state_time(hass) == _seconds(client.last_read)

    again = client.last_read
    async_fire_mqtt_message(hass, controller.topic(ch), str(held + 1))
    await settle(hass)
    assert client.last_read > again
    await _interval_passes(hass)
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
    await _interval_passes(hass)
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


async def test_the_sensor_writes_its_state_at_most_once_per_interval(
    hass: HomeAssistant, freezer, setup_integration, controller
):
    """The unit publishes every second or so; the recorder must not."""
    client = _client(hass, setup_integration)
    ch = controller.channel_at(*HOLD0)
    await _interval_passes(hass, freezer)  # what setup showed is out of the way
    states = async_capture_events(hass, EVENT_STATE_CHANGED)

    def shown() -> list:
        return [e.data["new_state"].state for e in states
                if e.data["entity_id"] == LAST_READ]

    for word in range(1, 6):  # five values, two seconds apart
        freezer.tick(timedelta(seconds=2))
        async_fire_mqtt_message(hass, controller.topic(ch), str(word))
        await settle(hass)
        if word == 1:
            first = client.last_read
    assert client.last_read > first
    # The first at once, the rest held back.
    assert len(shown()) == 1
    assert _state_time(hass) == _seconds(first)

    # Once the interval has passed, the latest shows, without another value.
    await _interval_passes(hass, freezer)
    assert len(shown()) == 2
    assert _state_time(hass) == _seconds(client.last_read)

    # Nothing held back: the next value after the interval shows at once.
    await _interval_passes(hass, freezer)
    assert len(shown()) == 2
    freezer.tick(timedelta(seconds=2))
    async_fire_mqtt_message(hass, controller.topic(ch), "7")
    await settle(hass)
    assert len(shown()) == 3
    assert _state_time(hass) == _seconds(client.last_read)
