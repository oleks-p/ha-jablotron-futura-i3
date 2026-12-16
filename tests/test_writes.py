"""Every write is judged by the controller's echo and reported on the event bus.

A person tapping a control sees the error; an automation or a schedule does
not, so the outcome has to be an event someone else can listen for. The fake
controller answers each command the way an i3 does, and each test bends it to
make a write that is echoed, echoed differently, or never echoed.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_mqtt_message,
)

from custom_components.jablotron_futura_i3.const import DOMAIN
from custom_components.jablotron_futura_i3.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.jablotron_futura_i3.i3_layout import Channel
from custom_components.jablotron_futura_i3.registers import Table
from tests.conftest import (
    CLIENT_ID,
    CONTROLLER,
    FakeController,
    full_layout,
    golden_store,
    make_entry,
    settle,
)

#: The contract the platform listens for, spelled out rather than imported.
EVENT = "jablotron_futura_i3_written"
FIELDS = {"entry_id", "at", "key", "table", "address", "old", "new",
          "read_back", "applied", "outcome"}
FAN = "fan.jablotron_futura"
HOLD0 = (Table.HOLDING, 0)


def cmd(point: str) -> str:
    return f"/devices/{CLIENT_ID}/commands/{CONTROLLER}/{point}/set"


@pytest.fixture
def coordinator(hass: HomeAssistant, setup_integration):
    return hass.data[DOMAIN][setup_integration.entry_id]


@pytest.fixture
def events(hass: HomeAssistant):
    return async_capture_events(hass, EVENT)


@pytest.fixture
def short_timeout():
    """A deadline a test can wait out."""
    with patch(
        "custom_components.jablotron_futura_i3.coordinator.ECHO_TIMEOUT", 0.05
    ):
        yield


async def set_level(hass: HomeAssistant, percentage: int, **kwargs) -> None:
    await hass.services.async_call(
        "fan", "set_percentage", {"entity_id": FAN, "percentage": percentage},
        blocking=True, **kwargs,
    )


async def test_an_echoed_write_is_applied(
    hass: HomeAssistant, setup_integration, coordinator, events
):
    await set_level(hass, 40)
    await hass.async_block_till_done()

    (event,) = events
    assert set(event.data) == FIELDS
    assert event.data["entry_id"] == setup_integration.entry_id
    assert (event.data["key"], event.data["table"], event.data["address"]) == (
        "ventilation", "holding", 0)
    assert (event.data["old"], event.data["new"], event.data["read_back"]) == (
        6, 2, 2)
    assert event.data["outcome"] == "applied"
    assert event.data["applied"] is True
    assert list(coordinator.write_log) == [
        {k: v for k, v in event.data.items() if k != "entry_id"}]


async def test_a_different_echo_is_not_applied_and_raises(
    hass: HomeAssistant, setup_integration, controller, events
):
    controller.echo = lambda _ch, _number: 3
    with pytest.raises(HomeAssistantError) as raised:
        await set_level(hass, 40)

    assert raised.value.translation_key == "write_not_applied"
    assert raised.value.translation_placeholders == {
        "key": "ventilation", "expected": "2", "actual": "3"}
    (event,) = events
    assert event.data["outcome"] == "not_applied"
    assert event.data["applied"] is False
    assert (event.data["old"], event.data["new"], event.data["read_back"]) == (
        6, 2, 3)
    # Level 3 of 5: what the unit holds, not what was asked for.
    assert hass.states.get(FAN).attributes["percentage"] == 60


async def test_no_echo_is_no_answer_and_the_old_value_comes_back(
    hass: HomeAssistant, setup_integration, controller, coordinator, events,
    short_timeout,
):
    controller.echo = "silent"
    with pytest.raises(HomeAssistantError) as raised:
        await set_level(hass, 40)

    assert raised.value.translation_key == "write_no_answer"
    assert raised.value.translation_placeholders == {
        "key": "ventilation", "expected": "2", "actual": "6"}
    (event,) = events
    assert event.data["outcome"] == "no_answer"
    assert event.data["applied"] is False
    assert (event.data["old"], event.data["new"], event.data["read_back"]) == (
        6, 2, None)
    assert coordinator.client.words_for(*HOLD0, 1) == [6]
    assert hass.states.get(FAN).attributes["preset_mode"] == "auto"


async def test_a_silent_controller_gets_nothing_published(
    hass: HomeAssistant, setup_integration, coordinator, events, mqtt_mock
):
    # The client measures silence on the monotonic clock.
    coordinator.client._last_beat -= coordinator.client.heartbeat_timeout + 60  # noqa: SLF001
    assert coordinator.client.problem() is not None
    mqtt_mock.async_publish.reset_mock()

    with pytest.raises(HomeAssistantError) as raised:
        await set_level(hass, 40)

    assert raised.value.translation_key == "write_no_answer"
    mqtt_mock.async_publish.assert_not_called()
    (event,) = events
    assert event.data["outcome"] == "no_answer"
    assert (event.data["old"], event.data["new"], event.data["read_back"]) == (
        6, 2, None)
    assert coordinator.client.words_for(*HOLD0, 1) == [6]


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("unlock_service", {"code": 40729}),            # a secret
        ("write_register", {"address": 0, "value": 6}),  # a word already held
    ],
)
async def test_a_silent_controller_refuses_even_an_unjudged_write(
    hass: HomeAssistant, setup_integration, coordinator, events, mqtt_mock,
    service, data,
):
    coordinator.client._last_beat -= coordinator.client.heartbeat_timeout + 60  # noqa: SLF001
    mqtt_mock.async_publish.reset_mock()

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(DOMAIN, service, data, blocking=True)

    # Nothing was sent, so nothing was refused: not the service code's error.
    assert not isinstance(raised.value, ServiceValidationError)
    assert raised.value.translation_key == "write_no_answer"
    assert "40729" not in str(raised.value.translation_placeholders)
    mqtt_mock.async_publish.assert_not_called()
    assert events == []


async def test_a_failed_publish_is_no_answer(
    hass: HomeAssistant, setup_integration, coordinator, events, mqtt_mock
):
    lost = HomeAssistantError("MQTT is not connected")
    mqtt_mock.async_publish.side_effect = lost

    with pytest.raises(HomeAssistantError) as raised:
        await set_level(hass, 40)

    assert raised.value.translation_key == "write_no_answer"
    assert raised.value.__cause__ is lost
    (event,) = events
    assert event.data["outcome"] == "no_answer"
    assert (event.data["old"], event.data["new"], event.data["read_back"]) == (
        6, 2, None)
    assert coordinator.client.words_for(*HOLD0, 1) == [6]
    assert hass.states.get(FAN).attributes["preset_mode"] == "auto"


async def test_a_failed_publish_of_the_service_code_keeps_its_wording(
    hass: HomeAssistant, setup_integration, events, mqtt_mock
):
    mqtt_mock.async_publish.side_effect = HomeAssistantError("MQTT is not connected")

    with pytest.raises(
        ServiceValidationError, match="refused the service code.*MQTT is not connected"
    ) as raised:
        await hass.services.async_call(
            DOMAIN, "unlock_service", {"code": 40729}, blocking=True
        )

    assert "40729" not in str(raised.value)
    assert events == []


async def test_the_setpoint_echo_with_two_decimals_is_applied(
    hass: HomeAssistant, mqtt_mock, golden, events
):
    channels = [
        ch if not (ch.table is Table.HOLDING and ch.address == 10) else Channel(
            type="mb_float", n=900, table=Table.HOLDING, address=10,
            readable=True, writable=True, multiplier=0.1, name="setpoint",
        )
        for ch in full_layout()
    ]
    entry = make_entry(channels)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    fake = FakeController(hass, golden_store(golden), channels)
    fake.attach(mqtt_mock)
    fake.heartbeat()
    fake.publish_all()
    await settle(hass)

    with patch(
        "tests.conftest.async_fire_mqtt_message", wraps=async_fire_mqtt_message
    ) as answered:
        await hass.services.async_call(
            "number", "set_value",
            {"entity_id": "number.jablotron_futura_target_temperature", "value": 24.5},
            blocking=True,
        )

    assert mqtt_mock.async_publish.call_args.args[:2] == (
        cmd("mb_float/900"), "24.5")
    setpoint = fake.channel_at(Table.HOLDING, 10)
    assert answered.call_args.args[1:] == (fake.topic(setpoint), "24.50")
    (event,) = events
    assert event.data["outcome"] == "applied"
    assert (event.data["old"], event.data["new"], event.data["read_back"]) == (
        24.0, 24.5, 24.5)


async def test_a_countdown_echo_a_little_lower_is_applied(
    hass: HomeAssistant, setup_integration, controller, coordinator, events
):
    lower = {"by": 3}
    controller.echo = lambda _ch, number: number - lower["by"]

    await coordinator.async_write("boost_timer", 1800)
    assert events[-1].data["outcome"] == "applied"
    assert (events[-1].data["new"], events[-1].data["read_back"]) == (1800, 1797)

    lower["by"] = 10
    with pytest.raises(HomeAssistantError) as raised:
        await coordinator.async_write("boost_timer", 1800)
    assert raised.value.translation_key == "write_not_applied"
    assert events[-1].data["outcome"] == "not_applied"
    assert events[-1].data["read_back"] == 1790

    lower["by"] = 0
    await coordinator.async_write("boost_timer", 0)
    assert events[-1].data["outcome"] == "applied"
    assert events[-1].data["read_back"] == 0
    assert len(events) == 3


async def test_a_write_that_changes_nothing_is_sent_and_not_reported(
    hass: HomeAssistant, setup_integration, controller, coordinator, events,
    mqtt_mock,
):
    assert coordinator.client.words_for(*HOLD0, 1) == [6]
    controller.echo = "silent"  # it owes no echo for a value it already holds
    mqtt_mock.async_publish.reset_mock()

    async with asyncio.timeout(1):  # well inside the echo deadline
        await hass.services.async_call(
            "fan", "set_preset_mode", {"entity_id": FAN, "preset_mode": "auto"},
            blocking=True,
        )

    ch = controller.channel_at(*HOLD0)
    assert mqtt_mock.async_publish.call_args.args[:2] == (cmd(ch.point), "6")
    assert events == []
    assert list(coordinator.write_log) == []


async def test_stop_all_reports_each_changed_timer(
    hass: HomeAssistant, setup_integration, controller, events, mqtt_mock
):
    controller.set_word(Table.HOLDING, 1, 600)    # boost
    controller.set_word(Table.HOLDING, 4, 1200)   # night
    await settle(hass)
    mqtt_mock.async_publish.reset_mock()

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.jablotron_futura_stop_all_functions"},
        blocking=True,
    )

    topics = [c.args[0] for c in mqtt_mock.async_publish.call_args_list]
    assert topics == [
        cmd(controller.channel_at(Table.HOLDING, a).point) for a in range(1, 6)]
    assert [(e.data["key"], e.data["old"], e.data["new"], e.data["outcome"])
            for e in events] == [
        ("boost_timer", 600, 0, "applied"),
        ("night_timer", 1200, 0, "applied"),
    ]


async def test_two_quick_writes_to_one_register_are_both_applied(
    hass: HomeAssistant, setup_integration, coordinator, events, mqtt_mock
):
    """Quick taps: neither write may take the other's echo for its own."""
    answer = mqtt_mock.async_publish.side_effect

    async def publish(*args, **kwargs):
        # A real controller answers about a second after the command.
        hass.loop.call_later(
            0.01, lambda: hass.async_create_task(answer(*args, **kwargs))
        )

    mqtt_mock.async_publish.side_effect = publish

    results = await asyncio.gather(
        coordinator.async_write("ventilation", 2),
        coordinator.async_write("ventilation", 3),
        return_exceptions=True,
    )
    await hass.async_block_till_done()

    assert results == [None, None]
    assert [(e.data["old"], e.data["new"], e.data["read_back"], e.data["outcome"])
            for e in events] == [
        (6, 2, 2, "applied"),
        (2, 3, 3, "applied"),
    ]


async def test_the_service_code_is_sent_and_not_reported(
    hass: HomeAssistant, setup_integration, controller, coordinator, events,
    mqtt_mock,
):
    mqtt_mock.async_publish.reset_mock()
    await hass.services.async_call(
        DOMAIN, "unlock_service", {"code": 40729}, blocking=True
    )
    await hass.async_block_till_done()

    ch = controller.channel_at(Table.HOLDING, 900)
    assert mqtt_mock.async_publish.call_args.args[:2] == (cmd(ch.point), "40729")
    assert events == []
    assert list(coordinator.write_log) == []


async def test_the_event_carries_the_callers_context(
    hass: HomeAssistant, setup_integration, events
):
    from_entity = Context()
    await set_level(hass, 40, context=from_entity)
    from_service = Context()
    await hass.services.async_call(
        DOMAIN, "set_function", {"function": "boost", "duration": 600},
        blocking=True, context=from_service,
    )
    await hass.async_block_till_done()

    assert [(e.data["key"], e.context.id) for e in events] == [
        ("ventilation", from_entity.id),
        ("boost_timer", from_service.id),
    ]


async def test_diagnostics_hold_the_write_log(
    hass: HomeAssistant, setup_integration, coordinator, events
):
    await set_level(hass, 40)
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_integration)

    (event,) = events
    assert diagnostics["write_log"] == [
        {k: v for k, v in event.data.items() if k != "entry_id"}]
    assert diagnostics["write_log"] == list(coordinator.write_log)


async def test_diagnostics_hold_no_secret_value(
    hass: HomeAssistant, setup_integration, coordinator, events
):
    # The fake controller echoes what it is given, so each value reaches the
    # word cache, the decoded values and the raw words, as a real leak would.
    secrets = {"user_password": 31907, "password_timeout": 52613}
    for key, value in secrets.items():
        await coordinator.async_write(key, value)
    await hass.services.async_call(
        DOMAIN, "unlock_service", {"code": 40729}, blocking=True
    )
    await settle(hass)
    assert coordinator.client.words_for(Table.HOLDING, 900, 1) == [40729]
    assert coordinator.data.get("password_timeout") == 52613

    diagnostics = await async_get_config_entry_diagnostics(hass, setup_integration)

    assert events == []
    assert diagnostics["write_log"] == []
    for key in ("access_code", "user_password", "password_timeout"):
        assert diagnostics["values"][key] == "**REDACTED**"
    for address in (900, 920, 922):
        assert diagnostics["raw_registers"][f"holding:{address}"] == ["**REDACTED**"]
    where = json.dumps(diagnostics, default=str)
    for value in (*secrets.values(), 40729):
        assert str(value) not in where
