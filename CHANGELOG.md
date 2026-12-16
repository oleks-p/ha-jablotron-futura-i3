# Changelog

## 0.2.0 - 2026-12-16

- **Every write is reported:** every write that changes a register waits for the
  controller's echo of it and fires `jablotron_futura_i3_written` once per
  register, whatever happens, before any error reaches the caller. Fields:
  `entry_id`, `at`, `key`, `table`, `address`, `old`, `new`, `read_back`,
  `applied` and `outcome` (`applied`, `not_applied` or `no_answer`). Only an echo
  of the value written ends the wait early: a running timer's routine count is
  not taken for the answer, and otherwise each register is judged at the 10 s
  deadline on the last value it published. A register whose channel last failed
  to read is still judged. A write that is not applied, or gets no answer,
  raises a translated error, and the entity goes back to what the controller
  holds. A cancelled write is judged on what had arrived and reported before the
  cancellation goes on. The service code, a register whose value was never
  published and a write that changes nothing are sent and not reported. When the
  controller is silent or cannot read the unit nothing is sent and the caller
  gets an error; a write no channel can send (or a 32-bit one before the word
  order is known) is refused with the reason, before anything is sent or
  reported. The last 20 writes are kept in the diagnostics, with the secret
  registers redacted.
- **Last successful read:** a diagnostic timestamp sensor,
  `sensor.jablotron_futura_last_successful_read`, the same entity as the Modbus
  integration's. The time it shows moves with every published value that is not
  a boot placeholder and whenever a channel reports a good read; its state moves
  at most once every 30 s, to the latest time, so it is never more than 30 s
  behind and does not fill the recorder. It stays available while the controller
  is silent.
