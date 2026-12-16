"""The client's watch for the controller's echo of a register it was told to write."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_fire_mqtt_message

from custom_components.jablotron_futura_i3.i3_client import join_u32
from custom_components.jablotron_futura_i3.i3_layout import Channel
from custom_components.jablotron_futura_i3.registers import Table
from tests.conftest import (
    FakeController,
    full_layout,
    golden_store,
    make_entry,
    settle,
)
from tests.test_boot import _client, _placeholders

HOLD0 = (Table.HOLDING, 0)
HOLD1 = (Table.HOLDING, 1)


def fire(hass: HomeAssistant, controller, ch: Channel, payload: str) -> None:
    async_fire_mqtt_message(hass, controller.topic(ch), payload)


def echoed(*slots):
    """Done once each of `slots` has a word, whatever the word."""
    return lambda words: all(slot in words for slot in slots)


async def test_watch_collects_the_echo_of_each_slot(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    ch = controller.channel_at(*HOLD0)
    watch = client.watch([HOLD0])
    fire(hass, controller, ch, "3")
    assert await watch.wait(1, echoed(HOLD0)) == {HOLD0: 3}


async def test_an_echo_before_wait_is_kept(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    watch = client.watch([HOLD0])
    fire(hass, controller, controller.channel_at(*HOLD0), "2")
    await hass.async_block_till_done()
    assert await watch.wait(0.01, echoed(HOLD0)) == {HOLD0: 2}


async def test_an_unchanged_value_still_counts_as_an_echo(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    held = client.words_for(*HOLD0, 1)[0]
    watch = client.watch([HOLD0])
    fire(hass, controller, controller.channel_at(*HOLD0), str(held))
    assert await watch.wait(0.01, echoed(HOLD0)) == {HOLD0: held}


async def test_a_scaled_float_echo_decodes_to_the_raw_word(
    hass: HomeAssistant, mqtt_mock, golden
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
    fake.heartbeat()
    fake.publish_all()
    await settle(hass)
    watch = _client(hass, entry).watch([(Table.HOLDING, 10)])
    fire(hass, fake, fake.channel_at(Table.HOLDING, 10), "24.50")
    assert await watch.wait(0.01, echoed((Table.HOLDING, 10))) == {
        (Table.HOLDING, 10): 245}


async def test_a_u32_echo_gives_both_words(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    assert client.word_order == "hi_lo"
    slots = [(Table.HOLDING, 6), (Table.HOLDING, 7)]
    watch = client.watch(slots)
    ch = controller.channel_at(Table.HOLDING, 6)
    fire(hass, controller, ch, str(join_u32(0x0001, 0x0002, "hi_lo")))
    assert await watch.wait(0.01, echoed(*slots)) == {slots[0]: 1, slots[1]: 2}


async def test_no_echo_is_none_after_the_timeout(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    watch = client.watch([HOLD0, HOLD1])
    fire(hass, controller, controller.channel_at(*HOLD0), "1")
    assert await watch.wait(0.01, echoed(HOLD0, HOLD1)) == {HOLD0: 1, HOLD1: None}


async def test_wait_removes_the_watch(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    watch = client.watch([HOLD0])
    await watch.wait(0.01, echoed(HOLD0))
    assert client._watches == []
    watch.close()


async def test_a_boot_placeholder_is_not_an_echo(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    controller.heartbeat(20)
    await settle(hass)
    watch = client.watch([HOLD0])
    _placeholders(hass, controller)
    await settle(hass)
    assert await watch.wait(0.01, echoed(HOLD0)) == {HOLD0: None}


async def test_the_fake_controller_echoes_a_command(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    watch = client.watch([HOLD0])
    await hass.services.async_call(
        "fan", "set_preset_mode",
        {"entity_id": "fan.jablotron_futura", "preset_mode": "auto"}, blocking=True,
    )
    assert (await watch.wait(0.01, echoed(HOLD0)))[HOLD0] is not None


async def test_a_silent_fake_controller_does_not_echo(
    hass: HomeAssistant, setup_integration, controller
):
    controller.echo = "silent"
    client = _client(hass, setup_integration)
    watch = client.watch([HOLD0])
    await client.write_single(0, 1)
    assert await watch.wait(0.01, echoed(HOLD0)) == {HOLD0: None}


async def test_wait_ends_early_only_once_until_holds(
    hass: HomeAssistant, setup_integration, controller
):
    """A word that is not the one awaited -- a timer's routine count -- waits on."""
    client = _client(hass, setup_integration)
    ch = controller.channel_at(*HOLD0)
    watch = client.watch([HOLD0])
    fire(hass, controller, ch, "3")
    hass.loop.call_later(0.02, fire, hass, controller, ch, "2")

    started = hass.loop.time()
    words = await watch.wait(5, lambda words: words.get(HOLD0) == 2)

    assert words == {HOLD0: 2}
    assert hass.loop.time() - started < 1


async def test_a_slot_keeps_its_last_word(
    hass: HomeAssistant, setup_integration, controller
):
    client = _client(hass, setup_integration)
    ch = controller.channel_at(*HOLD0)
    watch = client.watch([HOLD0])
    fire(hass, controller, ch, "3")
    fire(hass, controller, ch, "4")
    assert await watch.wait(0.01, lambda _words: False) == {HOLD0: 4}
