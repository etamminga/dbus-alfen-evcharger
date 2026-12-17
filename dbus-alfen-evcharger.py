#!/usr/bin/env python3
"""
Venus OS driver: Alfen Eve (NG9xx) over Modbus TCP -> com.victronenergy.evcharger

Modes (GUI /Mode): 0 = Manual, 1 = Auto (PV surplus), 2 = Scheduled.
/StartStop is the master enable in every mode. Main fuse protection applies in every mode.
In Auto mode a Victron CEM (GX Opportunity Loads, Dynamic ESS) can take over via S2 (/S2/0/Rm).
"""
import configparser
import logging
import os
import sys
import time
from datetime import datetime

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, '/opt/victronenergy/dbus-systemcalc-py/ext/velib_python')
from vedbus import VeDbusService  # noqa: E402
from settingsdevice import SettingsDevice  # noqa: E402

from alfen_modbus import AlfenCharger, ModbusError  # noqa: E402
from control import AutoController  # noqa: E402
from fuse import FuseHold, GridWatch, fuse_limit, signed_current  # noqa: E402
from s2_rm import S2ResourceManager, S2DbusExport  # noqa: E402

VERSION = '0.2.0'
log = logging.getLogger('alfen')

# Victron evcharger /Status values
ST_DISCONNECTED, ST_CONNECTED, ST_CHARGING, ST_CHARGED = 0, 1, 2, 3
ST_WAIT_SUN, ST_WAIT_START, ST_LOW_SOC = 4, 6, 7


def read_config():
    cfg = configparser.ConfigParser(inline_comment_prefixes=(';', '#'))
    cfg.read(os.path.join(HERE, 'config.ini'))
    return cfg


def in_window(now, start, end):
    t = now.strftime('%H:%M')
    return start <= t < end if start <= end else (t >= start or t < end)


class AlfenEvCharger(object):
    def __init__(self, cfg):
        self.cfg = cfg
        a = cfg['ALFEN']
        c = cfg['CHARGER']
        self.control = c.getboolean('control', True)
        self.hw_max = c.getfloat('max_current', 16)
        self.min_current = c.getfloat('min_current', 6)
        self.pause_current = c.getfloat('pause_current', 0)
        self.voltage = c.getfloat('voltage', 230)
        self.poll_ms = int(c.getfloat('poll_interval', 5) * 1000)
        f = cfg['FUSE']
        self.fuse_on = f.getboolean('enabled', True)
        self.main_fuse = f.getfloat('main_fuse', 25)
        self.fuse_margin = f.getfloat('margin', 2)
        self.fuse_fallback = f.getfloat('fallback_current', 6)
        self.grid_watch = GridWatch(f.getfloat('stale_timeout', 30))
        self.fuse_hold = FuseHold(f.getfloat('resume_delay', 60))
        self.fuse_check_ms = int(f.getfloat('check_interval', 1) * 1000)
        self.last_amps = [0.0, 0.0, 0.0]    # charger currents from the last poll
        self.last_written = None            # last setpoint the Alfen accepted
        s = cfg['SCHEDULE']
        self.sched_start, self.sched_end = s.get('start', '01:00'), s.get('end', '06:00')
        au = cfg['AUTO']
        self.auto = AutoController(self.min_current, c.getint('phases', 3), self.voltage,
                                   au.getfloat('min_soc', 50), au.getfloat('start_delay', 120),
                                   au.getfloat('stop_delay', 300), au.getfloat('start_margin', 300))

        self.alfen = AlfenCharger(a.get('host'), a.getint('port', 502),
                                  a.getint('socket_unit', 1), a.getfloat('timeout', 3))
        ident = self.alfen.read_identity()  # raises if unreachable -> service restarts
        log.info('Connected to %s %s fw %s serial %s', ident['manufacturer'], ident['name'],
                 ident['firmware'], ident['serial'])

        self.bus = dbus.SessionBus() if 'DBUS_SESSION_BUS_ADDRESS' in os.environ else dbus.SystemBus()
        d = cfg['DBUS']
        inst = d.getint('device_instance', 40)
        self.settings = SettingsDevice(self.bus, {
            'mode': ['/Settings/AlfenEv/%d/Mode' % inst, 0, 0, 2],
            'startstop': ['/Settings/AlfenEv/%d/StartStop' % inst, 1, 0, 1],
            'setcurrent': ['/Settings/AlfenEv/%d/SetCurrent' % inst, self.hw_max, 0, self.hw_max],
            'maxcurrent': ['/Settings/AlfenEv/%d/MaxCurrent' % inst, self.hw_max, 0, self.hw_max],
        }, self._on_setting)

        name = 'com.victronenergy.evcharger.alfen_%s' % ident['serial'].lower()
        try:
            svc = VeDbusService(name, bus=self.bus, register=False)
        except TypeError:  # older velib without register kwarg
            svc = VeDbusService(name, bus=self.bus)
        self.svc = svc
        svc.add_path('/Mgmt/ProcessName', __file__)
        svc.add_path('/Mgmt/ProcessVersion', VERSION)
        svc.add_path('/Mgmt/Connection', 'Modbus TCP %s' % a.get('host'))
        svc.add_path('/DeviceInstance', inst)
        svc.add_path('/ProductId', 0xFFFF)
        svc.add_path('/ProductName', 'Alfen %s' % ident['platform'])
        svc.add_path('/CustomName', d.get('custom_name', 'Alfen Eve'))
        svc.add_path('/FirmwareVersion', ident['firmware'])
        svc.add_path('/Serial', ident['serial'])
        svc.add_path('/Model', ident['name'])
        svc.add_path('/Connected', 1)
        svc.add_path('/Position', d.getint('position', 1))
        for p in ('/Ac/Power', '/Ac/L1/Power', '/Ac/L2/Power', '/Ac/L3/Power',
                  '/Ac/Energy/Forward', '/Ac/Energy/Total', '/Ac/PhaseCount', '/Current',
                  '/ChargingTime', '/Status', '/Alfen/Mode3State', '/Alfen/AppliedMaxCurrent',
                  '/Alfen/Setpoint', '/Alfen/FuseLimit', '/Alfen/AutoReason', '/Alfen/S2Mode'):
            svc.add_path(p, None)
        svc.add_path('/Mode', self.settings['mode'], writeable=True, onchangecallback=self._on_write)
        svc.add_path('/StartStop', self.settings['startstop'], writeable=True, onchangecallback=self._on_write)
        svc.add_path('/SetCurrent', self.settings['setcurrent'], writeable=True, onchangecallback=self._on_write)
        svc.add_path('/MaxCurrent', self.settings['maxcurrent'], writeable=True, onchangecallback=self._on_write)

        # S2 lets GX Opportunity Loads / Dynamic ESS control the charger (needs control = true)
        self.s2 = None
        s2_on = self.control and cfg.getboolean('S2', 'enabled', fallback=True)
        if s2_on:
            svc.add_path('/S2/0/Active', 0)
        if hasattr(svc, 'register'):
            svc.register()
        if s2_on:
            self.s2 = S2ResourceManager(
                send=lambda *a: self.s2_export.emit(*a),
                on_change=lambda: GLib.idle_add(self._update_once),
                # a scheduled OMBC instruction falls due: run an extra update (tick) on time
                schedule=lambda delay: GLib.timeout_add(max(0, int(delay * 1000)) + 50,
                                                        self._update_once),
                auto_mode=lambda: self.settings['mode'] == 1,
                details={'name': d.get('custom_name', 'Alfen Eve'), 'manufacturer': 'Alfen',
                         'model': ident['name'], 'serial_number': ident['serial'],
                         'firmware_version': ident['firmware']},
                phases=c.getint('phases', 3),
                min_on_s=cfg.getfloat('S2', 'min_on', fallback=120),
                min_off_s=cfg.getfloat('S2', 'min_off', fallback=120))
            self.s2_export = S2DbusExport(self.bus, self.s2)
            log.info('S2 resource manager exported on /S2/0/Rm')

        self.errors = 0
        self.write_error = None     # last setpoint write error, logged once until it changes
        self.car_was_connected = False
        log.info('Control %s', 'enabled: writing the charge current to the Alfen' if self.control
                 else 'disabled (control = false): monitor only')
        self.session_start_wh = None
        self.charging_since = None
        self.charging_time = 0
        self.last_tick = time.time()
        GLib.timeout_add(self.poll_ms, self._update)
        if self.fuse_on and self.control and self.fuse_check_ms > 0:
            GLib.timeout_add(self.fuse_check_ms, self._fuse_watch)

    # ---- GUI writes / settings -------------------------------------------------

    def _on_write(self, path, value):
        try:
            value = int(value) if path in ('/Mode', '/StartStop') else float(value)
        except (TypeError, ValueError):
            return False
        if path == '/Mode':
            if value not in (0, 1, 2):
                return False
            self.auto.reset()
            self.settings['mode'] = value
        elif path == '/StartStop':
            if value not in (0, 1):
                return False
            self.settings['startstop'] = value
        elif path == '/MaxCurrent':
            value = max(0.0, min(value, self.hw_max))
            self.settings['maxcurrent'] = value
            if self.settings['setcurrent'] > value:
                self.settings['setcurrent'] = value
                self.svc['/SetCurrent'] = value
        elif path == '/SetCurrent':
            value = max(0.0, min(value, self.settings['maxcurrent']))
            self.settings['setcurrent'] = value
        GLib.idle_add(self._update_once)
        return True

    def _on_setting(self, setting, old, new):
        path = {'mode': '/Mode', 'startstop': '/StartStop',
                'setcurrent': '/SetCurrent', 'maxcurrent': '/MaxCurrent'}.get(setting)
        if path:
            self.svc[path] = new

    # ---- helpers -----------------------------------------------------------------

    def _get(self, service, path):
        try:
            v = self.bus.get_object(service, path, introspect=False).GetValue()
            return None if isinstance(v, dbus.Array) else float(v)
        except (dbus.DBusException, TypeError, ValueError):
            return None

    def _grid_service(self):
        try:
            names = self.bus.list_names()
        except dbus.DBusException:
            return None
        grids = sorted(str(n) for n in names if str(n).startswith('com.victronenergy.grid.'))
        return grids[0] if grids else None

    def _grid_currents(self, now):
        """Signed per-phase grid currents, or None when the meter is offline or frozen."""
        svc = self._grid_service()
        currents, powers = None, ()
        if svc:
            powers = tuple(self._get(svc, '/Ac/%s/Power' % ph) for ph in ('L1', 'L2', 'L3'))
            currents = [signed_current(self._get(svc, '/Ac/%s/Current' % ph), powers[i])
                        for i, ph in enumerate(('L1', 'L2', 'L3'))]
        was_stale = self.grid_watch.stale
        out = self.grid_watch.update(now, currents, powers)
        if self.grid_watch.stale != was_stale:
            if self.grid_watch.stale:
                log.warning('Grid meter values unchanged for %ds, using fallback current %g A',
                            self.grid_watch.stale_s, self.fuse_fallback)
            else:
                log.info('Grid meter values update again')
        return out

    def _fuse_watch(self):
        """Fast fuse check between polls: when the grid current leaves less room than the
        setpoint the Alfen has, run a full update now instead of waiting for the next poll."""
        if self.last_written is None or self.last_written < self.min_current:
            return True
        now = time.time()
        if now - self.last_tick < 1.0:
            return True
        flimit = fuse_limit(self._grid_currents(now), self.last_amps, self.main_fuse,
                            self.fuse_margin, self.fuse_fallback)
        if flimit < self.last_written - 0.5:
            log.debug('Fuse limit %.1f A below setpoint %.1f A, updating now', flimit, self.last_written)
            self._update()
        return True

    def _system(self):
        grid = [self._get('com.victronenergy.system', '/Ac/Grid/%s/Power' % ph) for ph in ('L1', 'L2', 'L3')]
        grid = None if all(g is None for g in grid) else sum(g or 0.0 for g in grid)
        return (grid, self._get('com.victronenergy.system', '/Dc/Battery/Power'),
                self._get('com.victronenergy.system', '/Dc/Battery/Soc'))

    # ---- main loop ---------------------------------------------------------------

    def _update_once(self):
        self._update()
        return False

    def _update(self):
        now = time.time()
        dt, self.last_tick = now - self.last_tick, now
        if self.s2 is not None:
            self.s2.tick()      # watchdog + scheduled instructions, also when reads fail
        try:
            m = self.alfen.read_measurements()
            st = self.alfen.read_status()
            self.errors = 0
            self.svc['/Connected'] = 1
        except (ModbusError, OSError) as e:
            self.errors += 1
            log.warning('Alfen read failed (%d): %s', self.errors, e)
            if self.errors >= 3:
                self.svc['/Connected'] = 0
                self.svc['/Status'] = ST_DISCONNECTED
            return True

        volts = [v or self.voltage for v in m['voltage']]
        amps = [c or 0.0 for c in m['current']]
        self.last_amps = amps
        phase_power = [p if p is not None else volts[i] * amps[i] for i, p in enumerate(m['power'])]
        total_power = m['power_sum'] if m['power_sum'] is not None else sum(phase_power)
        mode3 = st['mode3'] or 'A'
        car = mode3 not in ('A', 'E', 'F')   # this Alfen reports E when idle
        charging = mode3 in ('C2', 'D2')

        # session tracking
        total_wh = m['energy_delivered_wh']
        if car:
            if self.session_start_wh is None:
                self.session_start_wh = total_wh
                self.charging_time = 0
            if charging:
                self.charging_time += dt
        else:
            self.session_start_wh = None
        session_kwh = ((total_wh - self.session_start_wh) / 1000.0
                       if car and total_wh is not None and self.session_start_wh is not None else 0.0)

        if self.s2 is not None:
            # before the setpoint is chosen: a new car starts in S2 Standby, so it never gets
            # the previous session's charge current
            self.s2.car_state(car, car and not self.car_was_connected)

        # decide setpoint
        mode = self.settings['mode']
        enabled = self.settings['startstop'] == 1
        setcur = self.settings['setcurrent']
        maxcur = self.settings['maxcurrent']
        reason = ''
        s2_ctrl = False
        if not enabled:
            target = 0.0
        elif mode == 0:
            target = setcur
        elif mode == 1 and self.s2 is not None and self.s2.requested_current() is not None:
            # a Victron CEM (Opportunity Loads / Dynamic ESS) drives the charger through S2
            self.auto.reset()
            s2_ctrl = True
            target = float(self.s2.requested_current()) if car else 0.0
            reason = 's2:%s' % self.s2.active_label()
        elif mode == 1:
            grid, batt, soc = self._system()
            if car:
                target = self.auto.update(now, total_power, grid, batt, soc, maxcur)
            else:
                self.auto.reset()
                target = 0.0
            reason = self.auto.reason
        else:
            target = setcur if in_window(datetime.now(), self.sched_start, self.sched_end) else 0.0

        flimit = None
        if self.fuse_on:
            flimit = fuse_limit(self._grid_currents(now), amps, self.main_fuse,
                                self.fuse_margin, self.fuse_fallback)
            flimit = self.fuse_hold.apply(now, flimit, self.min_current)
            if target > flimit:
                reason = ('grid_meter_stale' if self.grid_watch.stale else
                          'fuse_hold' if self.fuse_hold.holding else 'fuse_limit')
                target = flimit
        target = min(target, maxcur, self.hw_max)
        if target < self.min_current:
            target = self.pause_current

        if self.control:
            try:
                self.alfen.set_max_current(target)
                self.last_written = target
                if self.write_error is not None:
                    log.info('Setpoint writes work again')
                    self.write_error = None
            except (ModbusError, OSError) as e:
                self.last_written = None    # no fast fuse updates while writes fail
                if str(e) != self.write_error:
                    hint = (' (is the Alfen data source set to "Energy Management System" only? '
                            'Set control = false for monitor only)' if 'exception 1' in str(e) else '')
                    log.warning('Setpoint write failed: %s%s; not logging this again until it '
                                'changes', e, hint)
                    self.write_error = str(e)

        # status
        if not car:
            status = ST_DISCONNECTED
        elif charging:
            status = ST_CHARGING
        elif not enabled:
            status = ST_WAIT_START
        elif mode == 1 and reason == 'low_soc':
            status = ST_LOW_SOC
        elif s2_ctrl and target != self.pause_current:
            status = ST_CONNECTED
        elif mode == 1:
            status = ST_WAIT_SUN
        elif mode == 2 and target == self.pause_current:
            status = ST_WAIT_START
        elif session_kwh > 0.1:
            status = ST_CHARGED
        else:
            status = ST_CONNECTED

        s = self.svc
        for key, path in (('mode', '/Mode'), ('startstop', '/StartStop'),
                          ('setcurrent', '/SetCurrent'), ('maxcurrent', '/MaxCurrent')):
            if s[path] != self.settings[key]:
                s[path] = self.settings[key]
        s['/Ac/Power'] = round(total_power or 0.0)
        s['/Ac/L1/Power'], s['/Ac/L2/Power'], s['/Ac/L3/Power'] = [round(p) for p in phase_power]
        s['/Ac/PhaseCount'] = sum(1 for c in amps if c > 0.5)
        s['/Current'] = round(max(amps), 1)
        s['/Ac/Energy/Forward'] = round(session_kwh, 2)
        s['/Ac/Energy/Total'] = round(total_wh / 1000.0, 2) if total_wh is not None else None
        s['/ChargingTime'] = int(self.charging_time) if car else 0
        s['/Status'] = status
        s['/Alfen/Mode3State'] = mode3
        s['/Alfen/AppliedMaxCurrent'] = st['applied_max_current']
        s['/Alfen/Setpoint'] = target if self.control else None
        s['/Alfen/FuseLimit'] = flimit
        s['/Alfen/AutoReason'] = reason

        if self.s2 is not None:
            # offer the CEM only Standby when the charger may not charge (StartStop off)
            s2_max = min(maxcur, self.hw_max) if enabled else 0.0
            self.s2.update(phase_power, amps, self.min_current, s2_max, car)
            s['/S2/0/Active'] = 1 if self.s2.active else 0
            s['/Alfen/S2Mode'] = self.s2.active_label() if self.s2.active else None
        self.car_was_connected = car
        return True


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    DBusGMainLoop(set_as_default=True)
    try:
        AlfenEvCharger(read_config())
    except (ModbusError, OSError) as e:
        log.error('Cannot reach Alfen: %s; retrying in 30 s', e)
        time.sleep(30)
        sys.exit(1)
    GLib.MainLoop().run()


if __name__ == '__main__':
    main()
