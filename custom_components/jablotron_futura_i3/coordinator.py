"""Coordinator: decodes the register words an i3 controller publishes.

The Modbus integration this is forked from polled the unit in blocks. Here the
words arrive on their own, one channel at a time, so there is nothing to poll:
every publish updates the client's word cache, and a short debounce later the
whole register map is decoded again from that cache -- with exactly the decoding
the Modbus integration uses, so every entity reads the same.

A periodic refresh remains, but it reads nothing. It re-checks the controller's
heartbeat so a silent controller does take the entities unavailable.

A write is a command to the controller, which publishes a channel when its
value changes. So each write that changes a register waits for the controller
to publish what was written, is judged by what it publishes, and is reported on
the event bus, as the Modbus integration reports its read-backs.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.core import CALLBACK_TYPE, Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as ha_dt

from .const import (
    COUNTDOWN_TOLERANCE,
    DEFAULT_NAME,
    DOMAIN,
    ECHO_TIMEOUT,
    EVENT_WRITTEN,
    LIVENESS_INTERVAL,
    MIN_FIRMWARE,
    NTC_DISCONNECTED_RAW,
    PUBLISH_DEBOUNCE,
    STORE_SAVE_DELAY,
    STORE_VERSION,
)
from .i3_client import FuturaI3Client, Slot
from .registers import (
    BY_KEY,
    CONFIG_BITS,
    DIGITAL_INPUT_BITS,
    ERROR_BITS,
    EXT_SENSOR_INVALID_BITS,
    MODE_BITS,
    REGISTERS,
    WARNING_BITS,
    Kind,
    Reg,
    Table,
    decode_valve_topology,
)

_LOGGER = logging.getLogger(__name__)

#: Room-sensor families and how many slots each can hold. External sensors are
#: room readings too, just written into the unit rather than measured by it.
PERIPHERAL_FAMILIES: tuple[tuple[str, int], ...] = (
    ("wall_ui", 3),
    ("wall_sensor", 8),
    ("alfa", 8),
    ("ext_sensor", 8),
)

#: External slots, each declaring itself in use in its own first register.
EXTERNAL_SLOTS: tuple[str, ...] = ("ext_sensor", "ext_button")


def decode_u32(words: list[int], offset: int) -> int:
    """Futura uint32: the first register holds the low 16 bits."""
    return (words[offset + 1] << 16) | words[offset]


def decode_i16(word: int) -> int:
    return word - 0x10000 if word & 0x8000 else word


def decode_mac(words: list[int]) -> str:
    """Futura MAC array: the two bytes inside each register are swapped."""
    octets: list[int] = []
    for word in words:
        octets.append(word & 0xFF)
        octets.append(word >> 8)
    return ":".join(f"{octet:02x}" for octet in octets)


def decode_firmware(words: list[int]) -> str:
    """Futura firmware: the low register packs major and minor as bytes."""
    return f"FUA.P.{words[0] >> 8:02d}.{words[0] & 0xFF:02d}"


def firmware_tuple(words: list[int]) -> tuple[int, int]:
    return (words[0] >> 8, words[0] & 0xFF)


def encode_u32(value: int) -> list[int]:
    """Split a uint32 into [low, high] for an FC16 write."""
    return [value & 0xFFFF, (value >> 16) & 0xFFFF]


def decode_register(reg: Reg, words: list[int], offset: int) -> Any:
    """Turn the raw words at `offset` into the register's logical value."""
    if reg.kind is Kind.MAC:
        return decode_mac(words[offset : offset + 3])
    if reg.kind is Kind.FIRMWARE:
        return decode_firmware(words[offset : offset + 2])
    if reg.kind in (Kind.U32, Kind.BITS32):
        raw: int = decode_u32(words, offset)
    elif reg.kind is Kind.I16:
        raw = decode_i16(words[offset])
    else:
        raw = words[offset]

    if reg.kind in (Kind.BITS16, Kind.BITS32):
        return raw
    if reg.scale != 1.0:
        return round(raw * reg.scale, 3)
    return raw


#: The five registers `async_stop_all_functions` clears, in address order.
_FUNCTION_TIMERS = (
    "boost_timer",
    "circulation_timer",
    "overpressure_timer",
    "night_timer",
    "party_timer",
)

#: Single-register holding values by address, so a raw write to a modelled
#: address is reported under that register's name and treated by its rules.
_HOLDING_BY_ADDRESS: dict[int, Reg] = {
    reg.address: reg
    for reg in REGISTERS
    if reg.table is Table.HOLDING and reg.words == 1
}


@dataclass
class _WriteItem:
    """One register of a write: what was sent for it, and how to judge it."""

    key: str
    address: int
    words: list[int]
    #: None for an address the map does not model.
    reg: Reg | None

    @property
    def slots(self) -> list[Slot]:
        return [(Table.HOLDING, self.address + i) for i in range(len(self.words))]

    def got(self, echoes: Mapping[Slot, int | None]) -> list[int] | None:
        """This register's words among `echoes`, or None if any is missing."""
        words = [echoes.get(slot) for slot in self.slots]
        return None if None in words else [word for word in words if word is not None]

    @property
    def secret(self) -> bool:
        return self.reg is not None and self.reg.secret

    def decode(self, words: list[int]) -> Any:
        if self.reg is None:
            return words[0]
        return decode_register(self.reg, words, 0)

    def matches(self, got: list[int]) -> bool:
        """Raw words, compared exactly, so a scaled value needs no tolerance."""
        if self.reg is not None and self.reg.countdown:
            # Already counting down by the time it was echoed; a 0 stays 0
            # because nothing can read below it.
            written = self.words[0]
            return written - COUNTDOWN_TOLERANCE <= got[0] <= written
        return got == self.words


def bits_to_flags(value: int, table: dict[int, str], prefix: str) -> dict[str, bool]:
    return {f"{prefix}{name}": bool(value >> bit & 1) for bit, name in table.items()}


@dataclass
class FuturaData:
    """One poll's worth of decoded state."""

    values: dict[str, Any] = field(default_factory=dict)
    flags: dict[str, bool] = field(default_factory=dict)
    present: set[str] = field(default_factory=set)
    topology: dict[str, list[dict[str, int]]] = field(default_factory=dict)
    raw: dict[str, list[int]] = field(default_factory=dict)
    stale_blocks: list[str] = field(default_factory=list)

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)


class FuturaCoordinator(DataUpdateCoordinator[FuturaData]):
    """Decodes the Futura's register map from the words its i3 publishes."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: FuturaI3Client,
        options: dict[str, Any] | None = None,
        device_name: str = DEFAULT_NAME,
        store_key: str | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=LIVENESS_INTERVAL),
        )
        self.client = client
        self.device_name = device_name
        self._options = options or {}
        #: Registers every word of which some channel (or the configuration,
        #: or a kept static value) provides. Only these get entities, as only
        #: polled ones did before. Worked out again once the cache is loaded.
        self._registers: tuple[Reg, ...] = ()
        self.update_registers()
        self._store: Store[dict[str, Any]] | None = (
            Store(hass, STORE_VERSION, store_key) if store_key else None
        )
        self._pending: CALLBACK_TYPE | None = None
        # One write sequence at a time: a second write to the same register
        # must not take the first one's echo for its own.
        self._write_lock = asyncio.Lock()
        #: What the last writes did, same record as the event minus the entry.
        self.write_log: deque[dict[str, Any]] = deque(maxlen=20)
        self.data = FuturaData()
        client.add_listener(self._on_publish)

    def update_registers(self) -> None:
        covered = self.client.covered()
        self._registers = tuple(
            reg
            for reg in REGISTERS
            if all((reg.table, reg.address + i) in covered for i in range(reg.words))
        )

    @property
    def serial(self) -> int:
        return self.client.serial

    @property
    def registers(self) -> tuple[Reg, ...]:
        return self._registers

    @property
    def polled_keys(self) -> set[str]:
        """Keys of the registers that are bridged, which decides the entities."""
        return {reg.key for reg in self._registers}

    # -- lifecycle -------------------------------------------------------

    async def async_load(self) -> None:
        """Take the word cache back from the last run."""
        if self._store is None:
            return
        saved = await self._store.async_load()
        self.client.restore(saved)
        self.update_registers()

    async def async_save_now(self) -> None:
        if self._store is not None:
            await self._store.async_save(self.client.snapshot())

    def _schedule_save(self) -> None:
        if self._store is not None:
            self._store.async_delay_save(self.client.snapshot, STORE_SAVE_DELAY)

    async def async_shutdown(self) -> None:
        if self._pending is not None:
            self._pending()
            self._pending = None
        await self.async_save_now()
        await super().async_shutdown()

    # -- updates ---------------------------------------------------------

    @callback
    def _on_publish(self) -> None:
        """A channel moved: decode again once the burst it belongs to is over.

        The controller publishes a polling round as a run of messages a few
        milliseconds apart, and decoding the whole map for each would redo the
        same work dozens of times.
        """
        self._schedule_save()
        if self._pending is not None:
            return
        self._pending = async_call_later(self.hass, PUBLISH_DEBOUNCE, self._flush)

    @callback
    def _flush(self, _now: Any = None) -> None:
        self._pending = None
        problem = self.client.problem()
        if problem is not None:
            if self.last_update_success:
                # Let the periodic refresh report it, with the reason logged once.
                self.hass.async_create_task(self.async_request_refresh())
            return
        data = self._build()
        self._check_firmware(data)
        self.async_set_updated_data(data)

    async def _async_update_data(self) -> FuturaData:
        problem = self.client.problem()
        if problem is not None:
            raise UpdateFailed(problem)
        data = self._build()
        self._check_firmware(data)
        return data

    def _build(self) -> FuturaData:
        """Decode every bridged register currently known."""
        data = FuturaData(stale_blocks=self.client.failed_channels())
        for reg in self._registers:
            words = self.client.words_for(reg.table, reg.address, reg.words)
            if words is None:
                continue
            data.raw[f"{reg.table.value}:{reg.address}"] = words
            data.values[reg.key] = decode_register(reg, words, 0)
        self._decode(data)
        return data

    # -- decoding --------------------------------------------------------

    def _decode(self, data: FuturaData) -> None:
        self._decode_flags(data)
        self._decode_presence(data)
        self._decode_derived(data)

    @staticmethod
    def _decode_flags(data: FuturaData) -> None:
        for key, table, prefix in (
            ("mode_bits", MODE_BITS, "mode_"),
            ("error_bits", ERROR_BITS, "error_"),
            ("warning_bits", WARNING_BITS, "warning_"),
            ("config_bits", CONFIG_BITS, "config_"),
            ("digital_inputs", DIGITAL_INPUT_BITS, "input_"),
        ):
            value = data.values.get(key)
            if value is not None:
                data.flags.update(bits_to_flags(int(value), table, prefix))

        data.flags["any_error"] = bool(data.values.get("error_bits") or 0)
        data.flags["any_warning"] = bool(data.values.get("warning_bits") or 0)

    @staticmethod
    def _decode_presence(data: FuturaData) -> None:
        """Work out which peripherals exist and which features are available.

        A set bit maps to slot ``bit + 1``; the slots are not densely packed, so
        a unit with five sensors can occupy slots 2 to 6 and leave slot 1 empty.
        """
        def slots(mask: int | None, count: int, prefix: str) -> None:
            if mask is None:
                return
            for slot in range(1, count + 1):
                if int(mask) >> (slot - 1) & 1:
                    data.present.add(f"{prefix}_{slot}")

        slots(data.values.get("connected_wall_ui"), 3, "wall_ui_present")
        slots(data.values.get("connected_wall_sensors"), 8, "wall_sensor_present")
        slots(data.values.get("connected_alfa"), 8, "alfa_present")
        slots(data.values.get("connected_buttons"), 16, "button_present")

        for family in EXTERNAL_SLOTS:
            for slot in range(1, 9):
                if data.values.get(f"{family}_{slot}_present"):
                    data.present.add(f"{family}_present_{slot}")

        if data.flags.get("config_bypass"):
            data.present.add("has_bypass")
        if data.flags.get("config_internal_heating") or data.flags.get(
            "config_coolbreeze_heating"
        ):
            data.present.add("has_heating")
        if data.flags.get("config_coolbreeze_cooling"):
            data.present.add("has_cooling")

        supply = data.values.get("connected_valve_supply")
        exhaust = data.values.get("connected_valve_exhaust")
        if supply is not None:
            data.topology["supply"] = decode_valve_topology(int(supply), exhaust=False)
        if exhaust is not None:
            data.topology["exhaust"] = decode_valve_topology(int(exhaust), exhaust=True)

    @staticmethod
    def _decode_derived(data: FuturaData) -> None:  # noqa: C901
        values = data.values

        # The external NTC reports -99 C when nothing is plugged in. The `is not
        # None` has to come first: the comparison would raise on a missing reading.
        if (
            values.get("temp_outdoor_ntc") is not None
            and round(values["temp_outdoor_ntc"] * 10) == NTC_DISCONNECTED_RAW
        ):
            values["temp_outdoor_ntc"] = None

        # Whatever feeds an external sensor marks the values it has no reading
        # for, and the register then holds a meaningless number -- usually 0.
        for slot in range(1, 9):
            invalid = int(values.get(f"ext_sensor_{slot}_invalid") or 0)
            for bit, flag in EXT_SENSOR_INVALID_BITS.items():
                if invalid >> bit & 1:
                    values[f"ext_sensor_{slot}_{flag.removesuffix('_invalid')}"] = None

        power = values.get("power_consumption")
        recovered = values.get("heat_recovered")
        if power and recovered is not None:
            values["performance_factor"] = round(recovered / power, 2)
        elif recovered is not None:
            values["performance_factor"] = None

        # The app's headline indoor figures are the mean across the connected
        # room sensors, not the extract-air duct probe. Only present slots may be
        # counted: an unpopulated slot reads 0 and would drag the mean down, and
        # the ALFA's optional NTC probe reads 0 when nothing is wired to it.
        def peripheral_readings(metric: str) -> list[float]:
            found: list[float] = []
            for family, slots in PERIPHERAL_FAMILIES:
                for slot in range(1, slots + 1):
                    if f"{family}_present_{slot}" not in data.present:
                        continue
                    value = values.get(f"{family}_{slot}_{metric}")
                    if isinstance(value, (int, float)):
                        found.append(float(value))
            return found

        for metric, key in (("temperature", "temp_mean_indoor"),
                            ("humidity", "humidity_mean_indoor")):
            readings = peripheral_readings(metric)
            values[key] = (
                round(sum(readings) / len(readings), 1) if readings else None
            )

        co2_readings = peripheral_readings("co2")
        if co2_readings:
            worst = max(co2_readings)
            values["co2_max"] = worst
            values["air_quality"] = (
                "good" if worst < 800 else "moderate" if worst < 1200 else "poor"
            )

        ventilation = values.get("ventilation")
        if ventilation is not None:
            values["ventilation_text"] = (
                "off" if ventilation == 0
                else "auto" if ventilation == 6
                else str(ventilation)
            )

        variant = values.get("variant")
        if variant is not None:
            values["model"] = "Futura M" if variant == 2 else "Futura L"

        for key in ("away_begin", "away_end"):
            raw = values.get(key)
            if raw is None:
                continue
            values[f"{key}_set"] = bool(raw)
            # The unit stores local wall-clock seconds, so the offset has to come
            # back off before this is a real instant. 0 means "not set".
            if not raw:
                values[f"{key}_at"] = None
                continue
            naive = dt.datetime.fromtimestamp(int(raw), dt.UTC).replace(tzinfo=None)
            values[f"{key}_at"] = naive.replace(
                tzinfo=ha_dt.DEFAULT_TIME_ZONE
            )

    def _check_firmware(self, data: FuturaData) -> None:
        raw = data.raw.get("input:8")
        if not raw:
            return
        version = firmware_tuple(raw)
        if version < MIN_FIRMWARE and not getattr(self, "_warned_firmware", False):
            self._warned_firmware = True
            _LOGGER.warning(
                "Futura firmware FUA.P.%02d.%02d is older than FUA.P.%02d.%02d; "
                "parts of the register map may be missing",
                version[0], version[1], MIN_FIRMWARE[0], MIN_FIRMWARE[1],
            )

    # -- writing ---------------------------------------------------------

    def _after_write(self) -> None:
        """Show a write straight away; the controller's echo confirms it."""
        self._schedule_save()
        if self.client.problem() is None:
            self.async_set_updated_data(self._build())

    async def _write(
        self, items: list[_WriteItem], context: Context | None = None
    ) -> None:
        """Write a run of consecutive holding registers, and report it.

        A write the client cannot send in full -- no channel writes one of the
        registers, or one is 32-bit while the controller's word order is not
        known -- is refused here: nothing is sent, nothing is reported, and the
        caller is told why. It is the configuration that is wrong, not the unit.
        """
        address = items[0].address
        words: list[int] = []
        for item in items:
            if item.address != address + len(words):
                raise ValueError("a write is one run of consecutive registers")
            words += item.words
        reason = self.client.unsendable(address, len(words))
        if reason is not None:
            keys = ", ".join(item.key for item in items)
            raise ServiceValidationError(f"Cannot write {keys}: {reason}")

        async def send() -> None:
            await self.client.write_multiple(address, words)

        await self._reported_write(items, send, context)

    async def _reported_write(
        self,
        items: list[_WriteItem],
        send: Callable[[], Awaitable[None]],
        context: Context | None = None,
    ) -> None:
        """Send one write, wait for the controller's echo, report each register.

        `items` are the holding registers `send` writes. The controller
        publishes a channel only when its value changes, so a register whose
        word is already held owes no echo: it is sent -- the held word may be
        stale -- and neither waited for nor reported. Nor is a code, whose
        register reads back a lock state, or a register never published, with
        no word to compare the echo with. Every other register is judged, even
        one whose channel last failed to read: the word it holds is still the
        last the unit gave.

        Only a matching echo ends the wait early: once every judged register's
        latest word is what was written. A running countdown is republished
        every period, and its routine count can arrive just before the
        controller acts on the command, so a word that does not match is not
        taken for the answer. Otherwise the wait runs to ECHO_TIMEOUT, and each
        register is judged on the last word it published, or as no answer if
        it published none.

        Whatever happens to the others, one event per judged register fires
        before this raises, so a schedule or a scene that nobody is watching
        is heard as well as a person tapping a control. That holds for a
        cancelled write too: it is judged on what had arrived by then, and the
        cancellation goes on. A write that does not go out -- the controller is
        silent or cannot read the unit, or the command could not be published
        -- always raises, judged registers or not.
        """
        failure: Exception | None = None
        # One sequence at a time: a second write to the same register must not
        # be armed, sent or judged while this one waits for its echo.
        async with self._write_lock:
            held = [
                self.client.held_words(Table.HOLDING, item.address, len(item.words))
                for item in items
            ]
            judged: list[tuple[_WriteItem, list[int]]] = [
                (item, old)
                for item, old in zip(items, held, strict=True)
                if not item.secret and old is not None and old != item.words
            ]

            def answered(words: Mapping[Slot, int]) -> bool:
                return all(
                    (got := item.got(words)) is not None and item.matches(got)
                    for item, _ in judged
                )

            echoes: Mapping[Slot, int | None] = {}
            offline = self.client.problem() is not None
            if not offline:
                # Armed before the command goes out: the echo can come back
                # before the publish call has even returned.
                watch = self.client.watch(
                    slot for item, _ in judged for slot in item.slots
                )
                try:
                    try:
                        await send()
                    except Exception as err:
                        # Part of a run of commands may have gone out, and been
                        # answered, before the one that failed.
                        failure = err
                        _LOGGER.warning(
                            "The write of %s could not be sent",
                            ", ".join(item.key for item in items), exc_info=True,
                        )
                    else:
                        self._after_write()
                        await watch.wait(ECHO_TIMEOUT, answered)
                except asyncio.CancelledError:
                    watch.close()
                    self._conclude(judged, watch.words, context)
                    raise
                finally:
                    watch.close()
                echoes = watch.words

            records = self._conclude(judged, echoes, context)

        if offline or failure is not None:
            raise self._not_sent_error(items, held, records) from failure
        for record in records:
            if record["outcome"] != "applied":
                raise self._write_error(record)

    def _conclude(
        self,
        judged: list[tuple[_WriteItem, list[int]]],
        echoes: Mapping[Slot, int | None],
        context: Context | None,
    ) -> list[dict[str, Any]]:
        """Judge each register, hold what the controller holds, and report it."""
        records = self._records(judged, echoes)
        # Nothing moves for a write never sent: the old words are still held.
        if self._hold(judged, echoes):
            self._after_write()
        for record in records:
            self.write_log.append(record)
            self._fire_written(record, context)
        return records

    def _hold(
        self,
        judged: list[tuple[_WriteItem, list[int]]],
        echoes: Mapping[Slot, int | None],
    ) -> bool:
        """Hold each register's last word, or the words before the write if none came.

        A write is shown at once; once it is judged the entity shows what the
        controller holds, not a change the unit never made.
        """
        words: dict[Slot, int] = {}
        for item, old in judged:
            got = item.got(echoes)
            words.update(zip(item.slots, old if got is None else got, strict=True))
        return self.client.hold(words)

    @staticmethod
    def _records(
        judged: list[tuple[_WriteItem, list[int]]],
        echoes: Mapping[Slot, int | None],
    ) -> list[dict[str, Any]]:
        """One record per register: what was asked, what was seen, what came of it."""
        at = ha_dt.utcnow().isoformat()
        records: list[dict[str, Any]] = []
        for item, old in judged:
            got = item.got(echoes)
            read_back = None
            if got is None:
                outcome = "no_answer"
            else:
                read_back = item.decode(got)
                outcome = "applied" if item.matches(got) else "not_applied"
            records.append(
                {
                    "at": at,
                    "key": item.key,
                    "table": Table.HOLDING.value,
                    "address": item.address,
                    "old": item.decode(old),
                    "new": item.decode(item.words),
                    "read_back": read_back,
                    "applied": outcome == "applied",
                    "outcome": outcome,
                }
            )
        return records

    def _fire_written(
        self, record: dict[str, Any], context: Context | None = None
    ) -> None:
        """Tell the bus. Reporting must never be what breaks a write."""
        try:
            self.hass.bus.async_fire(
                EVENT_WRITTEN,
                {**record, "entry_id": self.config_entry.entry_id},
                context=context,
            )
        except Exception:  # noqa: BLE001 - the caller's error matters more
            _LOGGER.warning("Could not report the write of %s", record["key"],
                            exc_info=True)

    @classmethod
    def _not_sent_error(
        cls,
        items: list[_WriteItem],
        held: list[list[int] | None],
        records: list[dict[str, Any]],
    ) -> HomeAssistantError:
        """No answer, for a write that did not go out, judged or not.

        Named after the first register left without an echo, or else the
        first register of the write, whose code, if it is one, stays hidden.
        """
        for record in records:
            if record["outcome"] == "no_answer":
                return cls._write_error(record)
        item, old = items[0], held[0]
        if item.secret:
            expected = actual = "***"
        else:
            expected = str(item.decode(item.words))
            actual = "?" if old is None else str(item.decode(old))
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="write_no_answer",
            translation_placeholders={
                "key": item.key, "expected": expected, "actual": actual,
            },
        )

    @staticmethod
    def _write_error(record: dict[str, Any]) -> HomeAssistantError:
        """The caller's error: not applied shows the echo, no answer what stays."""
        not_applied = record["outcome"] == "not_applied"
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=f"write_{record['outcome']}",
            translation_placeholders={
                "key": record["key"],
                "expected": str(record["new"]),
                "actual": str(record["read_back"] if not_applied else record["old"]),
            },
        )

    async def async_write(
        self, key: str, value: float, context: Context | None = None
    ) -> None:
        """Write a register by key, scaling and encoding as its type requires."""
        reg = BY_KEY[key]
        if not reg.writable or reg.table is not Table.HOLDING:
            raise ValueError(f"{key} is not writable")

        if reg.kind is Kind.U32:
            words = encode_u32(int(value))
        else:
            raw = int(round(value / reg.scale)) if reg.scale != 1.0 else int(value)
            words = [raw & 0xFFFF]

        await self._write([_WriteItem(key, reg.address, words, reg)], context)

    async def async_write_raw(
        self, table: str, address: int, value: int, context: Context | None = None
    ) -> None:
        """Escape hatch for registers the map does not model."""
        if table != Table.HOLDING.value:
            raise ValueError("only holding registers are writable")
        words = [value & 0xFFFF]
        # A modelled address keeps its name, scale and flags: a raw write of the
        # service code is still a secret, and a raw write of a timer a countdown.
        reg = _HOLDING_BY_ADDRESS.get(address)
        key = reg.key if reg else f"holding_{address}"
        await self._write([_WriteItem(key, address, words, reg)], context)

    async def async_stop_all_functions(self, context: Context | None = None) -> None:
        """Clear boost, circulation, overpressure, night and party at once.

        Five commands, one per timer channel; only the timers that were running
        owe an echo, so only those are reported.
        """
        items = [
            _WriteItem(key, reg.address, [0], reg)
            for key in _FUNCTION_TIMERS
            for reg in (BY_KEY[key],)
        ]
        await self._write(items, context)

    async def async_write_away(
        self, begin: int, end: int, context: Context | None = None
    ) -> None:
        """Set the away period: both timestamps, reported per timestamp."""
        words = encode_u32(begin) + encode_u32(end)
        items = [
            _WriteItem("away_begin", 6, words[:2], BY_KEY["away_begin"]),
            _WriteItem("away_end", 8, words[2:], BY_KEY["away_end"]),
        ]
        await self._write(items, context)

    async def async_clear_away(self, context: Context | None = None) -> None:
        """Clear the away period: both timestamps to 0."""
        await self.async_write_away(0, 0, context)
