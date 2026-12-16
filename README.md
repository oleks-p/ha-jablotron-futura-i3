# Jablotron Futura — Home Assistant integration (via an i3 controller)

Monitoring and control of a **Jablotron Futura** heat-recovery ventilation unit
whose Modbus link is mastered by an **i3** building controller. Home Assistant
never talks to the unit: the controller polls the registers it has channels for
and publishes them over MQTT, and this integration decodes them.

It is a fork of
[`ha-jablotron-futura-modbus`](https://github.com/oleks-p/ha-jablotron-futura-modbus)
with the transport replaced and nothing else. The register map, every entity,
the cards, the dashboards and the translations are that integration's, so it
produces **the same entities, with the same ids, states and attributes** —
`tests/test_equivalence.py` holds it to exactly that, against output recorded
from the Modbus integration.

## Why

A Futura accepts one Modbus TCP connection and drops the older one when a second
arrives. Where an i3 controller already reads and writes the unit — feeding it
room sensors, say — a Home Assistant Modbus integration on the same unit means
two masters evicting each other. This integration reads through the controller
instead, so the unit keeps a single master.

## How it works

```
Futura  ──Modbus──  i3 controller  ──MQTT──  Home Assistant
                     (one channel           /devices/<client>/events/<DEV>/<type>/<n>/value
                      per register)         /devices/<client>/commands/<DEV>/<type>/<n>/set
```

- **One channel per register.** Input registers use register type 1 (read),
  holding registers type 8 (read, and write on command).
- **32-bit registers need care.** The unit refuses a read that splits one, so a
  channel must read both words in one request: an `mb_u16` channel with data
  type 3 (uint32) does. But a Hydrogen N then holds the assembled value as a
  32-bit float and publishes only its low 16 bits, so each such channel delivers
  one word, chosen by its byte order, and only while the value fits 24 bits.
  Two channels per register are exact whenever the high word stays below 256:
  CDAB for the low word, BADC for the (byte-swapped) high word. That covers the
  mode, error and warning bitfields, the wall sensor mask and the hardware
  revision. The firmware and the valve masks are wider and do not change on a
  running unit: they keep the value last known — taken from the Modbus
  integration when it is replaced. The away times are not bridged.
  `tests/test_hydrogen.py` models the controller and holds the model to twelve
  readings taken on a real unit.
- **The map comes from the i3 app backup.** Setup takes the backup file and
  reads which channel carries which register from it. Nothing has to be typed.
- **The controller publishes only on change, and retains nothing.** A register
  that never moves — the serial number, a setpoint nobody touches — is published
  once after the controller boots. So the integration keeps every register word
  it has seen in Home Assistant's storage, and a restart shows the last known
  values rather than `unknown`.
- **On a controller that publishes 32-bit values whole**, the word order is
  learned: the Futura's firmware register carries a constant 9999 in its high
  word, and the registers that never change are compared with their last known
  values.
- **Liveness** comes from the controller's uptime heartbeat (about once a
  minute). A silent controller, or one whose every read of the unit fails, takes
  the entities unavailable. A single failed read leaves only that value unknown.
- **Writes** go to the channel's `set` topic and show at once. The controller
  publishes the register again once its value has changed, about a second
  later, and that echo confirms the write (see [Events](#events)).

## Setting up

### 1. Give the controller the channels

[`tools/i3_channels.py`](tools/i3_channels.py) edits a backup exported from the
i3 app. It reuses any channel that already reads a needed register, adds the
rest, and with `--prune` removes the unit's channels nothing needs — never one
an automation refers to.

A write-only channel is left as it is, with a read channel added beside it.
The i3 rewrites a write-only channel every period, but a read/write one only
when its value changes. That matters for the external sensor slots: the Futura
drops a sensor that has not been written for about two minutes, and a supply
zone without its sensor raises warning bit 9, "incorrect configuration of a
supply ventilation zone".

```bash
python3 tools/i3_channels.py backup.json --controller A1B2 --slave 1 \
    --ext-sensors 1,2,4,8 --prune --out backup-futura.json
```

Pass the slots that are in use (`--ext-sensors`, `--ext-buttons`, `--wall-ui`,
`--wall-sensors`, `--alfa`); only those get per-slot channels. The tool prints
every channel it keeps, changes, adds or removes, and the polling load it adds.
Import the result through the i3 app, then export a fresh backup.

What is bridged by default: everything the Modbus integration polled, except
the MAC address (three registers; an i3 channel reads at most two — it comes
from configuration instead), the Modbus statistics counters, the UIN voltages,
the digital inputs, the identify bitfield and the service registers. All of
those back entities that are disabled by default.

### 2. Add the integration

Requires the MQTT integration, connected to the broker the controller publishes
to.

1. HACS → Custom repositories → add this repository (category Integration),
   install **Jablotron Futura (via i3)**, restart.
2. Settings → Devices & services → Add integration → **Jablotron Futura (via i3)**.
3. Upload the fresh backup, enter the controller's MQTT client id (the second
   topic level), and the controller id if more than one has channels for the
   unit.

### Replacing the Modbus integration

If `jablotron_futura_modbus` is set up, the second step offers to replace it,
and fills in the unit's serial number, MAC and name from its device. Replacing:

- moves every one of its entities here **in the registry**, so entity ids,
  areas, custom names and icons, and disabled and hidden flags all survive, and
  so does the device with its area;
- takes its last readings as the starting point, so values the controller will
  not republish until they change are there from the first second;
- moves the card resource to this integration's copy of the same bundle;
- then removes the Modbus entry.

Dashboards keep working unchanged. Automations that call the Modbus
integration's services (`jablotron_futura_modbus.set_function` and so on) need
the domain changed to `jablotron_futura_i3`; the bundled control card already
calls the new one.

## Services

Every service takes an optional `device_id`, needed only with more than one unit.

| Service | Purpose |
| --- | --- |
| `set_away` / `clear_away` | Set or clear the holiday period, as local wall-clock time. |
| `set_function` | Start boost, circulation, overpressure, night or party for a number of seconds. |
| `set_external_sensor` | Write a reading into one of the unit's external sensor slots. Needs channels for that slot. |
| `unlock_service` | Not available: the service registers have no channel. |
| `write_register` | Write a holding register that has a channel but no entity. |

## Events

`jablotron_futura_i3_written` fires once for every register a write was asked to
change, after the controller's echo has been waited for and before any error
reaches the caller, so an automation can hear a command the unit did not take,
whether a person or a schedule sent it. Fields: `entry_id`, `at` (UTC, ISO),
`key` (the register's key, or `holding_<address>` for one the map does not
model), `table`, `address`, `old` (the value held before the write), `new` (the
value written), `read_back` (the last value the controller published for the
register during the wait, `null` if none came),
`applied` (true only for `applied`) and `outcome`:

| `outcome` | When |
|---|---|
| `applied` | the controller published the value written |
| `not_applied` | at the deadline, the last value the controller published for the register is not the value written |
| `no_answer` | the controller published nothing for the register within the wait, or nothing was sent because it is silent or cannot read the unit |

A write is judged by the controller's echo. The controller publishes a channel
**only when its value changes**: it does not answer a command as such. So:

- **A write that changes nothing is sent, and neither waited for nor
  reported.** A value equal to the one held produces no echo to wait for. It
  is still sent, as the held word may be stale.
- **Only a matching echo ends the wait early.** The wait, up to 10 seconds,
  ends as soon as every register the write changes has published the value
  written (a countdown timer may read up to 5 s lower, as it starts counting
  at once). Anything else that arrives first is not taken for the answer: a
  running timer changes on every read, so the controller republishes it every
  period, and that routine count can land in the second before the controller
  acts on the command. Otherwise each register is judged at the deadline on
  the last value it published — `not_applied` — or `no_answer` if it
  published none. A write the unit does not take is therefore reported after
  10 seconds, not one.
- **A failed channel is still judged.** A register whose channel last failed
  to read keeps its last known value, and a write to it is owed an echo like
  any other. When the controller cannot read the unit at all, nothing is sent
  and every register the write would change reports `no_answer`.
- **A write that cannot be sent is refused up front.** If no channel writes
  the register, or it is a 32-bit register while the controller's word order
  is not yet known, the caller gets an error saying so, nothing is sent and no
  event fires: the configuration is wrong, not the unit.
- **A cancelled write is still reported.** If the caller is cancelled while
  the write waits (a script stopped, say), each register is judged on what
  had arrived by then, its event fires and its value is put back as below,
  and only then does the cancellation go on.

Some writes are sent and **not reported** at all, because there is nothing to
judge them by:

- **The service code.** Its register reads back a lock state, not what was
  written, and the code is a secret: it is never put in an event, a log or the
  diagnostics.
- **A register whose value was never published.** Without a word held, there is
  nothing to compare the echo with.

A write that does not go out, because the controller is silent or cannot read
the unit, or the command could not be published, raises an error to the caller
after reporting `no_answer` for the registers it could have judged; a failed
publish is also logged with its traceback. When a write is not applied or gets
no answer, the entity goes back to what the controller holds — the last value
it published for the register, or else the value before the write — rather
than showing a change the unit never made. One write runs at a time, so two
writes to one register cannot take each other's echo for their own. The
diagnostics carry the last 20 writes in the same form.

The diagnostic sensor **Last successful read**
(`sensor.jablotron_futura_last_successful_read`) holds the time the controller
last gave a reading of the unit: any published value that was not a boot
placeholder, or a channel reporting a good read. The entities keep their last
values when the unit stops answering, so this is what shows whether it has
answered since an event. The unit publishes up to about once a second, so the
state moves at most once every 30 seconds, to the latest time then: it is never
more than 30 seconds behind, and the recorder keeps a row per 30 seconds rather
than one a second. It stays available while the controller is silent, showing
the last time it answered, and is unknown after a Home Assistant restart until
the first value arrives, which shows at once.

## Options

- **Heartbeat timeout** (default 240 s, minimum 180: heartbeats are round-robin
  and anything lower flaps).
- **32-bit word order** — automatic by default.
- **New backup** — re-reads the channel map after channels change in the app.

## Dashboard, cards and languages

Exactly as in the Modbus integration: copy
[`dashboards/futura.yaml`](dashboards/futura.yaml) (or `futura.uk.yaml`), and the
eight cards register themselves. English and Ukrainian ship. See that
repository's README for the card reference and the design tokens.

## Known limitations

- **The controller's channel limit is not documented.** A unit with four external
  sensor slots in use needs about 86 channels on one controller. Check that the
  app accepts them before relying on it.
- **Bus load.** Each channel is one request per period: the defaults (10 s for
  the level and mode bits, 20 s for the function timers, 30 s for
  measurements, 60 s for settings, 600 s for identity and fitted peripherals)
  come to about two requests a second.
- **The away period is not shown or settable** through a Hydrogen N: its
  timestamps are too wide for the float the controller rounds through.
- **One 32-bit word order per controller.** It is learned from the first
  32-bit channel that publishes the firmware or serial register, and applied
  to all of them. That needs the controller to publish those channels at least
  once with this integration listening: after adding them, or after a
  controller restart.
- **A value that changes while Home Assistant is down is missed** until it
  changes again, because the controller does not repeat it. Countdown timers and
  measurements move constantly and recover within a period; a setting changed
  from the i3 app during a restart shows its old value until the next change or
  controller restart.
- **After a controller restart, a value that went to 0 while it was down
  shows its old value for up to twice the channel period plus two minutes.** A
  booting controller publishes 0 for every channel before it has read anything,
  and its first real read comes about one period later plus up to 90 s. So a 0
  then only counts once the controller reports a good read of that channel, or
  once that time has passed with nothing else published. Until then the last
  known value stays, so fitted sensors do not read as absent and the
  ventilation does not read as off for the first minutes after every restart.
- **External sensor slots must be rewritten at least every minute.** The Futura
  drops a slot that has not been written for about two minutes and raises
  warning bit 9 if a supply zone is left without a sensor. A controller rule
  that writes only on change stops refreshing a steady value, so run the rules
  that feed the slots on a one-minute schedule.
- **The away period does not arm from a write** — a limitation of the unit, the
  same as over Modbus TCP.
- Everything in the Modbus integration's list of unit limitations applies.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest -q

npm --prefix cards install
npm --prefix cards run typecheck
npm --prefix cards run build             # rebuilds the committed bundle
```

`tests/fixtures/modbus_golden.json` is the Modbus integration's output against
its model of a reference unit: the register words, and every entity's registry
fields, state and attributes. The tests publish the same words as a controller
would and require the same result.

## Credits

The register map and everything above the transport are
[`ha-jablotron-futura-modbus`](https://github.com/oleks-p/ha-jablotron-futura-modbus),
which credits the community work it builds on. Not affiliated with or endorsed by
Jablotron or i3.

## License

MIT — see [LICENSE](LICENSE).
