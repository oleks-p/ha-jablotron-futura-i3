"""Diagnostics dump: raw register words plus the decoded view, for bug reports."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_CHANNELS, CONF_MAC, CONF_SEED, CONF_SERIAL, DOMAIN
from .coordinator import FuturaCoordinator
from .i3_client import SERIAL_ADDRESS
from .registers import REGISTERS, Table

#: Driven by the register map's `secret` flag, so a new code register cannot be
#: forgotten here.
SECRET_KEYS = {reg.key for reg in REGISTERS if reg.secret}

TO_REDACT = {CONF_SERIAL, CONF_MAC, "mac_address", "serial_number"} | SECRET_KEYS

#: The words of the serial number and the MAC, left out like the values.
_IDENTITY_RAW = ("input:1", "input:3")


def _redacted_raw(raw: dict[str, list[int]]) -> dict[str, list]:
    """Raw words by register, with the words of secret registers masked.

    The decoded `values` are redacted by key, but a register's raw words carry
    the same number, and the controller echoes whatever a code register holds.
    """
    secret_at = {
        (reg.table.value, reg.address + i)
        for reg in REGISTERS
        if reg.secret
        for i in range(reg.words)
    }
    out: dict[str, list] = {}
    for key, words in sorted(raw.items()):
        if key in _IDENTITY_RAW:
            continue
        table, _, start = key.partition(":")
        out[key] = [
            "**REDACTED**" if (table, int(start) + i) in secret_at else word
            for i, word in enumerate(words)
        ]
    return out


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    coordinator: FuturaCoordinator = hass.data[DOMAIN][entry.entry_id]
    client = coordinator.client
    data = coordinator.data
    serial_points = {
        ch.point
        for ch in client.channels
        if ch.table is Table.INPUT and ch.address == SERIAL_ADDRESS
    }
    entry_data = {
        k: v for k, v in entry.data.items() if k not in (CONF_CHANNELS, CONF_SEED)
    }
    return {
        "entry": {
            "data": async_redact_data(entry_data, TO_REDACT),
            "options": dict(entry.options),
        },
        "transport": {
            "controller": client.controller,
            "client_id": client.client_id,
            "word_order": client.word_order,
            "controller_restarts": client.restarts,
            "problem": client.problem(),
            "failed_channels": client.failed_channels(),
            "booting_channels": client.booting_channels(),
            "kept_static": client.kept_static(),
            # Raw, before any word order: what to look at when it is not learned.
            # The serial number's channel is left out, like the serial itself.
            "u32_published": {
                point: value
                for point, value in client.u32_values().items()
                if point not in serial_points
            },
        },
        "channels": [
            f"{ch.point} -> {ch.table.value} {ch.address}"
            f"{'' if ch.words == 1 else '-' + str(ch.address + 1)}"
            f" ({'rw' if ch.readable and ch.writable else 'r' if ch.readable else 'w'}"
            f"{'' if ch.multiplier == 1 else f' x{ch.multiplier:g}'}) {ch.name}"
            for ch in sorted(client.channels, key=lambda c: (c.table.value, c.address))
        ],
        "bridged": sorted(coordinator.polled_keys),
        "values": async_redact_data(dict(data.values), TO_REDACT),
        "flags": dict(data.flags),
        "present": sorted(data.present),
        "topology": data.topology,
        # Codes are never reported, so the log is safe to share.
        "write_log": list(coordinator.write_log),
        # Raw words reproduce a decoding problem without access to the unit.
        "raw_registers": _redacted_raw(data.raw),
    }
