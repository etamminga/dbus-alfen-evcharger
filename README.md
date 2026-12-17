# dbus-alfen-evcharger

Venus OS (Cerbo GX etc.) driver for the Alfen Eve Single Pro-line (NG9xx platform) over Modbus TCP.
Shows the charger as a native EV charger in the GX GUI and VRM, with Manual, Auto (PV surplus)
and Scheduled modes, plus main fuse protection from the Victron grid meter.

Tested registers: firmware 7.4.6-4416, NG910.

## Alfen prerequisites (ACE Service Installer)

- Active Load Balancing license.
- Data source: **Energy Management System** (Modbus TCP/IP). In "Meter + EMS monitoring" the Alfen
  refuses writes (`modbus exception 1, fc 16`); the driver then still works, but only as monitor
  (set `control = false` to stop it from trying).
- Safe current set (yours: 10 A). This is what the Alfen falls back to when the GX stops writing.
- "Modbus slave max current valid time": keep it well above `poll_interval` (default 60 s is fine).

In EMS mode the Alfen no longer does P1 load balancing, so the driver's `[FUSE]` section takes over:
it lowers the charge current so no phase exceeds `main_fuse - margin`, using the per-phase currents
of the Victron grid meter. This assumes the charger is downstream of the grid meter's clamps.

- The grid meter is checked every `check_interval` (1 s). When the fuse leaves less room than the
  current setpoint, the Alfen is updated right away instead of at the next poll. Worst case from a
  load step to a lower setpoint is then about 1-2 s, plus up to 5 s for the car to follow
  (IEC 61851).
- When the meter is offline, or its readings have not changed at all for `stale_timeout` seconds,
  the charger is limited to `fallback_current`.
- After the fuse limit paused charging, charging only resumes once the limit has stayed at or
  above `min_current` for `resume_delay` seconds.
- If the driver or GX stops, the Alfen falls back to its own *safe current* once the Modbus setpoint
  expires. Set the safe current (e.g. 6 A) and the setpoint validity time (e.g. 30-60 s, well above
  `poll_interval`) in the Alfen configuration (ACE Service Installer).

## Install

1. Root access on the GX (Settings > General > access level Superuser, set a root password, enable SSH).
2. Edit `config.ini` (host, max_current, fuse).
3. Publish to the GX (copies only the runtime files, installs and restarts the service):

```
./deploy.sh <gx-ip>             # keeps an existing config.ini on the GX
./deploy.sh --config <gx-ip>    # also overwrites config.ini on the GX
```

Use the same command to publish updates. Manual alternative: copy the folder with
`scp -r dbus-alfen-evcharger root@<gx-ip>:/data/` (this also copies `.git` and `tests`, which the
GX does not need) and run `/data/dbus-alfen-evcharger/install.sh` on the GX.

Log: `tail -f /var/log/dbus-alfen-evcharger/current | tai64nlocal`
After changing config.ini: `/data/dbus-alfen-evcharger/restart.sh`
Remove: `/data/dbus-alfen-evcharger/uninstall.sh`

Venus OS updates keep /data, and install.sh adds the service link to /data/rc.local, so it survives updates.

## Modes

| GUI | Behaviour |
|---|---|
| Start/Stop | Master switch in every mode. Stop = pause current. |
| Manual | Charges at the set current. |
| Auto | Charges from surplus: charger power - grid import + battery charge power. Only above `min_soc`. Starts after `start_delay` s with enough for `min_current` + `start_margin`, stops after `stop_delay` s below `min_current`. |
| Scheduled | Charges at the set current between `[SCHEDULE] start` and `end`. |

The fuse limit applies on top of every mode. Below `min_current` the driver sends `pause_current`
(0 by default; if your Alfen rejects 0, set it to 5).

## GX Opportunity Loads / Dynamic ESS (S2)

From Venus OS 3.80 the GX can steer loads with the S2 protocol (EN 50491-12-2). The driver exports
an S2 Resource Manager on `/S2/0/Rm` (interface `com.victronenergy.S2`), so the charger shows up in
**Settings > Opportunity Loads** and can be used by Dynamic ESS (only one of the two at a time).

- Offered as Operation Mode Based Control: `Standby` plus one fixed-power mode per ampere from
  `min_current` to the GUI max current (power = A x 230 V x phases). When the GUI max current is
  below `min_current`, or Start/Stop is off, only `Standby` is offered.
- The number of phases follows what the car actually draws (stable for 20 s), and falls back to
  `[CHARGER] phases` when unplugged. The GX gets a new system description when this changes.
- The CEM only steers the charger in **Auto** mode; instructions in Manual/Scheduled are refused.
  While a CEM is connected it replaces the built-in PV-surplus logic; when it disconnects (or misses
  keep-alives) the built-in Auto logic takes over again. Start/Stop and the fuse limit still apply.
  Missed keep-alives are detected even while the charger itself cannot be reached.
- A newly plugged-in car starts in Standby before any setpoint is written, so the CEM decides
  whether to charge. Instructions scheduled before the plug-in are dropped.
- Instructions with a future `execution_time` are applied at that time (Victron's CEMs send
  immediate ones).
- `[S2] min_on` / `min_off` set how long the charger stays on/off after a start/stop.
- `[S2] enabled = false` turns it off; it is also off when `control = false`.

`/S2/0/Active` is 1 while a CEM controls the charger, `/Alfen/S2Mode` shows the active mode, and
`/Alfen/AutoReason` reads `s2:<mode>`. Unit tests: `python3 -m unittest discover tests`
(install `s2-python`, Python >= 3.11, to also check every message against the S2 schema).

Extra dbus paths for troubleshooting: `/Alfen/Mode3State`, `/Alfen/Setpoint`, `/Alfen/FuseLimit`,
`/Alfen/AppliedMaxCurrent`, `/Alfen/AutoReason`, `/Alfen/S2Mode`. Read them with
`dbus -y com.victronenergy.evcharger.alfen_<serial> /Alfen/Setpoint GetValue`.
When the fuse protection limits the current, `/Alfen/AutoReason` reads `fuse_limit`, `fuse_hold`
(waiting out `resume_delay`) or `grid_meter_stale`.

## Tools

`alfen_dump.py <ip>` reads everything once; `--set 6` writes 6 A once and re-reads (write test).
