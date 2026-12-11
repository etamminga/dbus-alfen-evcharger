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

## Install

1. Root access on the GX (Settings > General > access level Superuser, set a root password, enable SSH).
2. Edit `config.ini` (host, max_current, fuse).
3. Copy the folder to the GX and install:

```
scp -r dbus-alfen-evcharger root@<gx-ip>:/data/
ssh root@<gx-ip> /data/dbus-alfen-evcharger/install.sh
```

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

Extra dbus paths for troubleshooting: `/Alfen/Mode3State`, `/Alfen/Setpoint`, `/Alfen/FuseLimit`,
`/Alfen/AppliedMaxCurrent`, `/Alfen/AutoReason`. Read them with
`dbus -y com.victronenergy.evcharger.alfen_<serial> /Alfen/Setpoint GetValue`.

## Tools

`alfen_dump.py <ip>` reads everything once; `--set 6` writes 6 A once and re-reads (write test).
