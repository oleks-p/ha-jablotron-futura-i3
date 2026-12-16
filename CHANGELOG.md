# Changelog

## 0.2.0 - 2026-12-16

- **Every write is reported:** every write waits for the controller's echo of the
  register and fires `jablotron_futura_i3_written` once per register, whatever
  happens, before any error reaches the caller. Fields: `entry_id`, `at`, `key`,
  `table`, `address`, `old`, `new`, `read_back`, `applied` and `outcome`
  (`applied`, `not_applied` or `no_answer`). A write that is not applied, or gets
  no answer, raises a translated error, and the entity goes back to the word the
  controller held. The service code, a register whose value was never published
  and a write that changes nothing are sent and not reported. When the controller
  is silent nothing is sent and the caller gets an error. The last 20 writes are
  kept in the diagnostics, with the secret registers redacted.
- **Last successful read:** a diagnostic timestamp sensor,
  `sensor.jablotron_futura_last_successful_read`, the same entity as the Modbus
  integration's. It moves on every published value that is not a boot
  placeholder and whenever a channel reports a good read, and it stays available
  while the controller is silent.
